"""#984. Failure cases are listed in docs/history/2026-12/checkpoint-cost.md.

Measure actual file reads during hot publication, not cold reader IO. Verify the
durable refs with a fresh reader, including old formats and an interrupted compact.
"""

import json
import time
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select, update
from tests.integration.test_chatgpt_plan_e2e import _PIXEL
from tests.integration.test_checkpoint_growth_e2e import accept, publish
from tests.integration.test_context_assembly_e2e import restore
from tests.unit.test_work_protocol_continuity import _control

from yuki.domain.messages import ChatMessage
from yuki.runtime.protocol_schema import refs
from yuki.runtime.protocol_store import ProtocolStore
from yuki.runtime.work_journal import WorkJournal, decode_transcript
from yuki.runtime.work_media import hydrate
from yuki.runtime.work_repository import WorkConflict
from yuki.runtime.work_schema_v1 import journal
from yuki.services.turn_transcript import TurnTranscript


def report(name, **facts):
    target = Path("test-results/checkpoint-cost") / f"{name}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(facts, indent=2) + "\n")


async def durable(control):
    work_id = control.current["id"]
    async with control.repository.database.read_session() as reader:
        raw = await reader.scalar(
            select(journal.c.payload_json).where(journal.c.work_id == work_id)
        )
        owned = set(await reader.scalars(select(refs.c.sha256).where(refs.c.work_id == work_id)))
    return json.loads(raw), owned, len(raw.encode())


@pytest.mark.parametrize("length", [64, 512, 1536])
async def test_hot_prefix_does_not_reread_unchanged_files(database, tmp_path, monkeypatch, length):
    control = await _control(database, tmp_path, worker=True)
    active = WorkJournal(control.repository)
    root = active.objects.root
    items = tuple(ChatMessage("user", f"{i}-" + "x" * 512) for i in range(length))
    transcript = TurnTranscript(items)
    await publish(control, active, transcript)
    initial, held, _ = await durable(control)
    initial_paths = {active.objects._path(digest) for digest in held}
    read = Path.read_bytes
    reads = []

    def track(path):
        data = read(path)
        if path.is_relative_to(root):
            reads.append((path, len(data)))
        return data

    samples = []
    for extra in (0, 1, 8):
        transcript = TurnTranscript((*items, *(ChatMessage("user", str(i)) for i in range(extra))))
        with monkeypatch.context() as patch:
            patch.setattr(Path, "read_bytes", track)
            reads.clear()
            start = time.perf_counter()
            await publish(control, active, transcript)
            elapsed = time.perf_counter() - start
        manifest, owned, size = await durable(control)
        assert await ProtocolStore(database).reads(manifest) == owned
        assert (await restore(control)).request() == transcript.request()
        samples.append(
            dict(
                extra=extra,
                save_ms=round(elapsed * 1000, 3),
                manifest_bytes=size,
                read_bytes=sum(length for _, length in reads),
                prefix_read_bytes=sum(n for path, n in reads if path in initial_paths),
            )
        )

    # A file replaced outside the store must be checked even with a warm prefix.
    path = active.objects._path(initial["transcript"]["items"][-1])
    source = path.read_bytes()
    path.unlink()
    path.write_bytes(b"!" * len(source))
    with pytest.raises(ValueError, match="work_protocol_object_corrupt"):
        await publish(control, active, transcript)
    path.unlink()
    await publish(control, active, transcript)
    assert path.read_bytes() == source
    assert (await restore(control)).request() == transcript.request()

    # Release all prior refs, then restore the earlier input after collection.
    await publish(control, active, TurnTranscript((ChatMessage("user", "replacement"),)))
    while await active.objects.cleanup(grace_seconds=0):
        pass
    assert not path.exists()
    await publish(control, active, transcript)
    assert (await restore(control)).request() == transcript.request()
    report(f"prefix-{length}", initial=length, samples=samples)
    assert not any(row["prefix_read_bytes"] for row in samples), samples


@pytest.mark.parametrize("layout", ["unindexed", "complete", "current"])
@pytest.mark.parametrize("collect", [False, True])
async def test_nested_compact_refs_and_failed_switch(database, tmp_path, layout, collect):
    control = await _control(database, tmp_path, worker=True)
    owner = control.current["id"]
    active = WorkJournal(control.repository)
    store = active.objects
    shared = ChatMessage("user", "shared")
    old = TurnTranscript((shared, ChatMessage("user", "old")))
    accept(old, ({"item": "original", "image": _PIXEL},))
    prior = {"content": "shared result"}
    metadata = {"progress": {"model_observations": [prior, {"content": "old"}, prior]}}

    async def commit(transcript, data, lease=control.lease):
        await active.save(
            lease,
            owner,
            "same",
            transcript,
            phase="paired",
            pending=[],
            source_revision=0,
            metadata=data,
        )

    await commit(old, metadata)
    original, owned, _ = await durable(control)
    media = set(original["file_media"])
    assert media and media <= owned
    held = owned - media
    # Preserve all original fields understood by the unindexed reader.
    legacy = {k: v for k, v in original.items() if k not in {"held", "indirect_refs"}}
    assert await ProtocolStore(database).reads(legacy) == held
    if layout != "current":
        original = {**legacy, "held": sorted(held)} if layout == "complete" else legacy
        async with database.immediate_session() as session:
            await session.execute(
                update(journal)
                .where(journal.c.work_id == owner)
                .values(payload_json=json.dumps(original))
            )
    assert (await restore(control)).request() == old.request()
    assert await store.reads(original) == held

    replacement = TurnTranscript((shared, ChatMessage("user", "new"), shared))
    accept(replacement, ({"item": "after compact"},))
    saved = await store.put(original)
    progress = {
        "model_observations": [prior, prior],
        "context_compaction": {"previous_protocol_ref": saved},
    }
    await commit(replacement, {"progress": progress})
    intermediate, combined, _ = await durable(control)
    assert owned | {saved} <= combined
    assert combined - media == await ProtocolStore(database).reads(intermediate)
    assert combined - media == await ProtocolStore(database).reads(
        {k: v for k, v in intermediate.items() if k not in {"held", "indirect_refs"}}
    )
    with pytest.raises(WorkConflict, match="work_activation_obsolete"):
        await commit(replacement, {}, replace(control.lease, owner="obsolete"))
    after_failure, unchanged, _ = await durable(control)
    assert unchanged == combined and after_failure == intermediate
    if collect:
        await store.cleanup(grace_seconds=0)
    cold = ProtocolStore(database)
    previous = await cold.hydrate(await cold.get(saved))
    blobs = {digest: await cold.get_bytes(digest) for digest in media}
    assert decode_transcript(hydrate(previous["transcript"], blobs)).request() == old.request()
    assert previous["metadata"] == metadata
    assert (await cold.hydrate(after_failure))["metadata"] == {"progress": progress}

    progress.pop("context_compaction")
    await commit(replacement, {"progress": progress})
    await store.cleanup(grace_seconds=0)
    current, final, size = await durable(control)
    assert held & final and saved not in final
    assert final == await cold.reads(current) | media
    assert {digest: await cold.get_bytes(digest) for digest in media} == blobs
    assert not store._path(saved).exists()
    assert (await restore(control)).request() == replacement.request()
    assert (await cold.hydrate(current))["metadata"] == {"progress": progress}
    report(
        f"{layout}-gc-{collect}",
        initial=len(held),
        compact=len(combined),
        final=len(final),
        manifest_bytes=size,
    )
