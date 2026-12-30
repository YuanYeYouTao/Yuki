"""#984. Replay a paid continuation through the real journal, refs, GC and a cold reader.

Before changing the store, see the failure matrix in checkpoint-growth.md. In particular
a mutable 'equal' prefix may reorder opaque fields, change numeric spelling or replace
pixels. A repeat may lose its old file, alias another position, survive an aborted
publication or be collected before a reader can restore it. Count actual encoded
bytes separately from the manifest. No timing threshold is part of this test.
"""

import json
from hashlib import sha256
from pathlib import Path

import pytest
from sqlalchemy import select
from tests.integration.test_chatgpt_plan_e2e import _PIXEL
from tests.integration.test_context_assembly_e2e import restore
from tests.integration.test_tool_surface_prep2_e2e import PIXEL
from tests.unit.test_work_protocol_continuity import _control

from yuki.admin.models import WorkStorageRuntimeConfig
from yuki.domain.messages import ChatMessage, ProviderContinuation
from yuki.runtime import protocol_store
from yuki.runtime.protocol_schema import refs
from yuki.runtime.protocol_store import ProtocolStore
from yuki.runtime.work_journal import JournalUnavailable, WorkJournal
from yuki.runtime.work_schema_v1 import journal
from yuki.services.turn_transcript import TurnTranscript


def save(name, **facts):
    path = Path("test-results/checkpoint-growth") / f"{name}.json"
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(json.dumps(facts, indent=2, sort_keys=True) + "\n")


def accept(transcript, payload):
    transcript.accept(ProviderContinuation("native", "responses", payload, "paid-profile"))


def wire(transcript):
    return json.dumps(transcript.continuation.payload, ensure_ascii=False, allow_nan=False).encode()


async def publish(control, active, transcript, phase="paired"):
    await active.save(
        control.lease,
        control.current["id"],
        "same",
        transcript,
        phase=phase,
        pending=[],
        source_revision=0,
        metadata={},
    )


async def inspect_checkpoint(control, transcript):
    owner = control.current["id"]
    database = control.repository.database
    async with database.read_session() as reader:
        raw = await reader.scalar(select(journal.c.payload_json).where(journal.c.work_id == owner))
        owned = set(await reader.scalars(select(refs.c.sha256).where(refs.c.work_id == owner)))
    manifest = json.loads(raw)
    cold = ProtocolStore(database)
    held = await cold.reads(manifest)
    unindexed = {k: v for k, v in manifest.items() if k not in {"held", "indirect_refs"}}
    assert held == await cold.reads(unindexed)
    assert held | set(manifest["file_media"]) <= owned
    restored = await restore(control)
    assert restored.chain_id == transcript.chain_id
    assert restored.request() == transcript.request()
    assert wire(restored) == wire(transcript)
    return len(raw.encode()), held


@pytest.mark.parametrize("width", [64, 8192])
async def test_prefix_growth_and_cold_restore(database, tmp_path, monkeypatch, width):
    control = await _control(database, tmp_path, worker=True)
    active = WorkJournal(control.repository)
    transcript = TurnTranscript((ChatMessage("user", "request"),))
    encode = protocol_store._json_bytes
    encoded = previous = manifests = 0
    marker = "p" * width
    series = []

    def observe(value):
        nonlocal encoded, previous
        data = encode(value)
        encoded += len(data)
        previous += data.count(marker.encode())
        return data

    monkeypatch.setattr(protocol_store, "_json_bytes", observe)
    items = []
    for i in range(16):
        items.append({"call_id": str(i), "output": marker if not i else "y" * width})
        accept(transcript, tuple(items))
        await publish(control, active, transcript, "response")
        await publish(control, active, transcript)
        size, held = await inspect_checkpoint(control, transcript)
        manifests += size
        if i + 1 in {1, 2, 4, 8, 16}:
            series.append(
                dict(
                    rounds=i + 1,
                    encoded_bytes=encoded,
                    first_output_copies=previous,
                    held_files=len(held),
                    paired_manifests_bytes=manifests,
                    stored_bytes=sum(p.stat().st_size for p in active.objects.root.glob("*/*")),
                    restored_sha256=sha256(wire(transcript)).hexdigest(),
                )
            )
    save(f"growth-{width}", width=width, checkpoints=series)
    assert series[-1]["first_output_copies"] == series[0]["first_output_copies"]


async def test_mutable_prefix_order_numbers_and_media(database, tmp_path):
    control = await _control(database, tmp_path, worker=True)
    active = WorkJournal(control.repository)
    transcript = TurnTranscript((ChatMessage("user", "question"),))
    hashes = []

    async def check():
        await publish(control, active, transcript)
        await inspect_checkpoint(control, transcript)
        hashes.append(sha256(wire(transcript)).hexdigest())

    first = {"opaque": [{"signature": "paid", "value": True}]}
    accept(transcript, (first,))
    await check()
    accept(transcript, (first, {"image": _PIXEL}, {"tail": ["last"]}))
    await check()
    payload = transcript.continuation.payload
    nested = payload[0]["opaque"][0]
    for value in (1, 1.0, 0.0, -0.0):
        nested["value"] = value
        await check()
    nested["signature"] = nested.pop("signature")
    await check()
    payload[1]["image"] = PIXEL
    await check()
    payload[2]["tail"].append("later")
    await check()
    nested["value"] = float("nan")
    with pytest.raises(ValueError):
        await publish(control, active, transcript)
    assert sha256(wire(await restore(control))).hexdigest() == hashes[-1]
    nested["value"] = -0.0
    for branch in (payload[:2], (first,), (), {"opaque": "non-array"}):
        accept(transcript, branch)
        await check()
    save("mutation", checked=hashes)


async def test_repeated_segments_repair_corruption_and_release(database, tmp_path):
    control = await _control(database, tmp_path, worker=True)
    active = WorkJournal(control.repository)
    transcript = TurnTranscript((ChatMessage("user", "question"),))
    entry = {"signature": ["paid"], "opaque": "old"}
    accept(transcript, (entry,))
    await publish(control, active, transcript)
    _, original = await inspect_checkpoint(control, transcript)
    accept(transcript, (entry, entry))
    await publish(control, active, transcript)
    cold = await restore(control)
    cold.continuation.payload[0]["signature"].append("changed")
    assert cold.continuation.payload[1] == entry
    accept(transcript, (entry, entry, {"result": "new"}))
    await publish(control, active, transcript)
    store = active.objects
    await store.cleanup(grace_seconds=0)
    _, extended = await inspect_checkpoint(control, transcript)
    assert original <= extended
    old = next(d for d in original if b'"opaque"' in store._path(d).read_bytes())
    path = store._path(old)
    path.unlink()
    with pytest.raises(JournalUnavailable, match="work_journal_corrupt"):
        await restore(control)
    await publish(control, active, transcript)
    await inspect_checkpoint(control, transcript)
    content = path.read_bytes()
    path.write_bytes(b"x" * len(content))
    with pytest.raises(JournalUnavailable, match="work_journal_corrupt"):
        await restore(control)
    with pytest.raises(ValueError, match="work_protocol_object_corrupt"):
        await publish(control, active, transcript)
    path.write_bytes(content)
    await publish(control, active, transcript)
    accept(transcript, ({"branch": "new"},))
    await publish(control, active, transcript)
    await store.cleanup(grace_seconds=0)
    _, final = await inspect_checkpoint(control, transcript)
    assert not path.exists()
    save("gc", original=len(original), extended=len(extended), released=len(extended - final))


async def test_append_quota_retry_preserves_original(database, tmp_path):
    control = await _control(database, tmp_path, worker=True)
    policy = WorkStorageRuntimeConfig()

    async def current():
        return policy

    active = WorkJournal(control.repository, storage_policy=current)
    transcript = TurnTranscript((ChatMessage("user", "question"),))
    item = {"signature": "original"}
    accept(transcript, (item,))
    await publish(control, active, transcript)
    saved = wire(transcript)
    accept(transcript, (item, {"next": "opaque"}))
    policy = WorkStorageRuntimeConfig(total_max_bytes=1)
    with pytest.raises(ValueError, match="work_protocol_storage_capacity"):
        await publish(control, active, transcript)
    assert wire(await restore(control)) == saved
    policy = WorkStorageRuntimeConfig()
    await publish(control, active, transcript)
    _, held = await inspect_checkpoint(control, transcript)
    save("quota", held=len(held), restored_sha256=sha256(saved).hexdigest())


@pytest.mark.parametrize("preselect", [False, True])
async def test_cold_child_can_keep_published_objects_after_limit_change(database, preselect):
    from dataclasses import replace

    from tests.unit.test_protocol_recovery_preparation import as_child
    from tests.unit.test_work_journal_source_retry import _session

    from yuki.runtime.context_preparation import select_protocol_recovery
    from yuki.runtime.work_repository import WorkCapacityError
    from yuki.runtime.work_session import WorkSession

    parent, initial, *_ = await _session(database)
    control, first = await as_child(parent, initial)
    segments = ({"output": "x" * 8192}, {"output": "y" * 8192})
    for end in (1, 2):
        accept(first.transcript, segments[:end])
        await first.save("paired")

    async def reduced():
        return WorkStorageRuntimeConfig(object_max_bytes=4096)

    control.deployment = replace(control.deployment, storage_policy=reduced)
    if preselect:
        recovery = await select_protocol_recovery(control, first.contract)
        assert recovery is not None
        control.hold_protocol_recovery(recovery)
    control.session = resumed = WorkSession(control, first.contract)
    restored = await resumed.restore(TurnTranscript((ChatMessage("user", "fresh"),)))
    assert wire(restored) == wire(first.transcript)
    accept(restored, (*segments, {"output": "small"}))
    await resumed.save("paired")
    retained = wire(restored)
    accept(restored, (*restored.continuation.payload, {"output": "z" * 8192}))
    with pytest.raises(WorkCapacityError, match="work_protocol_object_capacity"):
        await resumed.save("paired")
    control.session = again = WorkSession(control, first.contract)
    assert wire(await again.restore(TurnTranscript(()))) == retained
    save(f"restart-{preselect}", restored_sha256=sha256(retained).hexdigest())
