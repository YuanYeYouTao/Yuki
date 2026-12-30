"""#984. Checkpoint and effect ownership under parallel reads and cold restart.

Failure matrix before implementation (speed-context-study C2–C4):
- A submitted receipt consumes quota or gains references for a pending sibling.
  Cancellation, generation revocation or cleanup loses an accepted image. Two
  accepted calls swap their images or charge identical objects twice.
- Every append searches the old transcript. A prefix just before, on or after a
  checkpoint uses future material or forgets prior results after another append.
- Restoring a long checkpoint submits one worker job per message or observation,
  aliases mutable occurrences, loses ordering or rendering hints, decodes an
  invalid object, waits for files with a SQLite reader held or masks cancellation.
- A prepared continuation rewrites native dict order or media, fails to retain an
  earlier payload, or reuses a mutable value across a second save. Check original
  phase, source, contract and restored bytes. Replay work_protocol_continuity,
  runtime_dispatch_cost and runtime_checkpoint_reuse for cold and legacy cases.
"""

import asyncio
import json
import threading
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path

import pytest
from sqlalchemy import select
from tests.integration.test_chatgpt_plan_e2e import _PIXEL
from tests.integration.test_tool_surface_prep2_e2e import PIXEL
from tests.unit.test_work_protocol_continuity import _control

from yuki.admin.models import WorkStorageRuntimeConfig
from yuki.capabilities.media import MediaResultText, result_images
from yuki.domain.messages import ChatImage, ChatMessage, ProviderContinuation
from yuki.runtime.protocol_schema import refs, usage
from yuki.runtime.protocol_store import ProtocolStore
from yuki.runtime.work_journal import JournalUnavailable, WorkJournal, decode_transcript
from yuki.runtime.work_media import externalize
from yuki.runtime.work_repository import WorkConflict
from yuki.runtime.work_schema_v1 import journal as checkpoints
from yuki.services.turn_transcript import TurnTranscript


def save(case, **facts):
    path = Path("test-results/speed") / f"context-{case}.json"
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(json.dumps(facts, indent=2, sort_keys=True) + "\n")


def image_bytes(image):
    blobs = {}
    value = externalize([asdict(image)], blobs)
    return sum(map(len, blobs.values())) + len(json.dumps(value, ensure_ascii=False).encode())


@pytest.mark.parametrize("case", ["quota", "cancel", "revoked", "both", "identical"])
async def test_independent_media_receipts(database, tmp_path, monkeypatch, case):
    control = await _control(database, tmp_path)
    repo, lease, owner = control.repository, control.lease, control.current["id"]
    images = {"a": ChatImage(_PIXEL), "b": ChatImage(_PIXEL if case == "identical" else PIXEL)}
    for key in images:
        assert await repo.prepare_effect(lease, owner, key, "tool")

    async def policy():
        size = max(map(image_bytes, images.values()))
        return WorkStorageRuntimeConfig(total_max_bytes=size if case == "quota" else size * 2)

    journal = WorkJournal(repo, storage_policy=policy)
    prepared, release = asyncio.Event(), asyncio.Event()
    publish = ProtocolStore.publication

    @asynccontextmanager
    async def pause_second(store, work_id):
        if asyncio.current_task() is second:
            prepared.set()
            await release.wait()
        async with publish(store, work_id) as rows:
            yield rows

    monkeypatch.setattr(ProtocolStore, "publication", pause_second)

    async def accept(key):
        privacy = 1 if case == "revoked" and key == "b" else 0
        await journal.record_effect(
            key,
            "accepted",
            {
                "result": MediaResultText(key, (images[key],)),
                "outcome": {"ok": True, "executed": True, "tool": "read_file"},
            },
            media_source=(lease.conversation_id, lease.generation, privacy),
        )

    second = asyncio.create_task(accept("b"))
    try:
        await asyncio.wait_for(prepared.wait(), 5)
        await accept("a")
        if case in {"both", "identical"}:
            release.set()
            await second
        elif case == "revoked":
            release.set()
            with pytest.raises(WorkConflict, match="work_effect_media_source_changed"):
                await second
    finally:
        second.cancel()
        await asyncio.gather(second, return_exceptions=True)
        await repo.release(lease)

    expected = images if case in {"both", "identical"} else {"a": images["a"]}
    await journal.objects.cleanup(grace_seconds=0)
    cold = WorkJournal(repo)
    async with database.read_session() as reader:
        held = set(await reader.scalars(select(refs.c.sha256).where(refs.c.work_id == owner)))
        used = await reader.scalar(select(usage.c.byte_size))
    states = {key: await cold.effect_state(key) for key in images}
    save(f"media-{case}", effects=states, held=len(held), used=used)
    assert states == {key: "accepted" if key in expected else "prepared" for key in images}
    distinct = set(expected.values())
    assert len(held) == len(distinct) * 2
    assert used == sum(map(image_bytes, distinct))
    for key, expected_image in expected.items():
        result = await cold.effect_result(key)
        assert result == key
        assert result_images(result) == (expected_image,)


async def checkpoint(control, transcript, metadata):
    repo, lease, owner = control.repository, control.lease, control.current["id"]
    await WorkJournal(repo).save(
        lease,
        owner,
        "same",
        transcript,
        phase="paired",
        pending=[],
        source_revision=0,
        metadata=metadata,
    )
    async with repo.database.read_session() as reader:
        return json.loads(
            await reader.scalar(
                select(checkpoints.c.payload_json).where(checkpoints.c.work_id == owner)
            )
        )


async def restore(control):
    saved = await WorkJournal(control.repository).load(control.lease, control.current["id"], "same")
    assert saved.reason == "resume" and saved.record["phase"] == "paired"
    return decode_transcript(json.loads(saved.record["payload_json"])["transcript"])


@pytest.mark.parametrize("native", [False, True])
async def test_appending_results_and_cutting_before_a_checkpoint(database, tmp_path, native):
    # Count actual lookups through the existing append-only entry sequence.
    class Entries(list):
        visited = 0

        def __reversed__(self):
            for entry in super().__reversed__():
                self.visited += 1
                yield entry

    control = await _control(database, tmp_path, worker=True)
    start = tuple(ChatMessage("user", f"message-{i}") for i in range(32))
    transcript = TurnTranscript(start)
    first = ProviderContinuation("openai", "responses", ({"id": "first"},), "frozen")
    if native:
        transcript.accept(first)
    transcript._entries = entries = Entries(transcript.entries())
    for n in range(32):
        transcript.append_result(str(n), f"result-{n}")
    visits = entries.visited
    before = transcript.request()
    boundary = len(transcript.entries())
    second = ProviderContinuation("openai", "responses", ({"id": "second"},), "frozen")
    transcript.accept(second)
    transcript.append_result("last", "tail")
    prefix = transcript.prefix(boundary)
    assert prefix.request() == before
    assert transcript.prefix(boundary + 1).continuation == second
    assert transcript.prefix(len(start)).request().messages == start
    assert transcript.prefix(len(start)).continuation is None
    assert transcript.request().continuation == second
    assert len(transcript.request().items) == 1
    prefix.append_result("extra", "from branch")
    await checkpoint(control, prefix, {})
    cold = await restore(control)
    assert cold.request() == prefix.request()
    assert cold.chain_id == transcript.chain_id
    save("native" if native else "plain", appended=32, old_entries_visited=visits)
    assert visits == 0


async def test_single_read_of_repeated_checkpoint_files(database, tmp_path, monkeypatch):
    control = await _control(database, tmp_path, worker=True)
    messages = tuple(ChatMessage("user", f"item-{i}") for i in range(32))
    transcript = TurnTranscript((*messages, *messages))
    metadata = {"progress": {"model_observations": [{"content": "repeated"}] * 16}}
    manifest = await checkpoint(control, transcript, metadata)
    store = ProtocolStore(database)
    calls = 0
    reads = Counter()
    to_thread, read_bytes = asyncio.to_thread, Path.read_bytes

    async def submit(*args, **kwargs):
        nonlocal calls
        calls += 1
        return await to_thread(*args, **kwargs)

    def read(path):
        if path.is_relative_to(store.root):
            reads[path] += 1
        return read_bytes(path)

    with monkeypatch.context() as patch:
        patch.setattr(asyncio, "to_thread", submit)
        patch.setattr(Path, "read_bytes", read)
        restored = await store.hydrate(manifest)
    assert decode_transcript(restored["transcript"]).request() == transcript.request()
    assert restored["metadata"] == metadata
    observations = restored["metadata"]["progress"]["model_observations"]
    observations[0]["content"] = "changed"
    assert observations[-1]["content"] == "repeated"
    save("cold", calls=calls, reads=reads.total(), files=len(reads))
    path = store._path(manifest["transcript"]["items"][-1])
    path.write_bytes(b"corrupt")
    with pytest.raises(JournalUnavailable, match="work_journal_corrupt"):
        await restore(control)
    assert calls == 1
    assert reads.total() == len(reads) == len(await store.reads(manifest))


async def test_hot_save_owns_mutable_native_order_and_media(database, tmp_path, monkeypatch):
    class Opaque(dict):
        visits = 0

        def items(self):
            Opaque.visits += 1
            return super().items()

    control = await _control(database, tmp_path, worker=True)
    transcript = TurnTranscript((ChatMessage("user", "read"),))
    item = Opaque(z=[{"image": _PIXEL}], a="earlier")
    transcript.accept(ProviderContinuation("openai", "responses", (item,), "original"))
    owned = transcript.continuation.payload[0]
    visits = []
    encodings = 0
    dumps = json.dumps

    def encode(value, *args, **kwargs):
        nonlocal encodings
        if isinstance(value, dict) and {"transcript", "metadata", "pending"} <= value.keys():
            encodings += 1
        return dumps(value, *args, **kwargs)

    monkeypatch.setattr(json, "dumps", encode)
    for image in (_PIXEL, PIXEL):
        owned["z"][0]["image"] = image
        if image == PIXEL:
            owned["z"] = owned.pop("z")
        Opaque.visits = 0
        await checkpoint(control, transcript, {})
        visits.append(Opaque.visits)
        current = (await restore(control)).continuation
        assert current.profile_id == "original"
        assert json.dumps(current.payload) == json.dumps(transcript.continuation.payload)
    save("opaque", visits=visits, encodings=encodings)
    assert visits == [1, 1]
    assert encodings == len(visits)


async def test_shutdown_waits_for_the_read_worker(database, tmp_path, monkeypatch):
    control = await _control(database, tmp_path, worker=True)
    transcript = TurnTranscript((ChatMessage("user", "first"), ChatMessage("user", "last")))
    manifest = await checkpoint(control, transcript, {})
    store = ProtocolStore(database)
    loop = asyncio.get_running_loop()
    started, release = asyncio.Event(), threading.Event()
    read_bytes = Path.read_bytes

    def read(path):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return read_bytes(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", read)
        worker = asyncio.create_task(store.hydrate(manifest))
        try:
            await asyncio.wait_for(started.wait(), 5)
            worker.cancel()
            await asyncio.sleep(0)
            exited_early = worker.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await worker
    assert (await restore(control)).request() == transcript.request()
    save("cancel", exited_while_reading=exited_early)
    assert not exited_early
