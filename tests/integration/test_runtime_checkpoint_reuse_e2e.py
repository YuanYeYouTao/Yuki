"""#984. Keep input truth and publication ownership live while reusing construction.

Failure matrix written before changing the runtime:
- A completion sees stale input or inherits another work's answer. An unread child
  result disappears, redirects a non-completing turn, or is shown twice on restart.
- An answer held by an all-of wait wakes its parent or claims the rest of a user's
  message. A new interjection fails to interrupt stale tool dispatch. Also replay
  group_work_attribution, work_interruptions and delegation_parallel_requests.
- A warmed query accepts its old lease, generation or paid checkpoint after handoff.
- A fresh batch rewrites newly inserted metadata. A mixed batch loses an existing
  file to GC, miscounts usage, ignores capacity, or republishes after rollback.
- Classifying records once drops media, rendering hints or opaque content. Replay
  runtime_dispatch_cost and work_protocol_continuity with the same cold reader.
- Separate work counts from timing. Check semantic outcomes, not a fixed query plan.
"""

import json
import time
from pathlib import Path

import pytest
from sqlalchemy import delete, event, select, update
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration import test_unread_subtask_result_e2e as child
from tests.integration.test_unread_subtask_result_e2e import bridge as bridge
from tests.integration.test_unread_subtask_result_e2e import stage as stage
from tests.unit.test_work_protocol_continuity import _control

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.domain.messages import ChatMessage
from yuki.runtime.protocol_schema import objects, refs, usage
from yuki.runtime.protocol_store import ProtocolStore
from yuki.runtime.work_journal import WorkJournal, decode_transcript
from yuki.runtime.work_repository import WorkConflict, WorkRepository
from yuki.runtime.work_schema_v1 import journal
from yuki.services.turn_transcript import TurnTranscript


def save(name, **values):
    out = Path("test-results/phase3-followup/turns")
    out.mkdir(exist_ok=True, parents=True)
    (out / f"{name}.json").write_text(json.dumps(values, indent=2) + "\n")


async def test_returned_child_only_interrupts_completion_and_survives_restart(stage):
    await child._worker_scene(stage, child.finish("child-answer", "returned"))
    repo = WorkRepository(stage.database)
    parent = await repo.get(stage.labels["P"])
    lease = await repo.acquire(parent["conversation_id"], parent["generation"])
    assert lease is not None
    try:
        observations = [
            await repo.has_pending_business_inputs(lease, parent["id"], completing=ending)
            for ending in (False, True, False)
        ]
        assert observations == [False, True, False]
    finally:
        await repo.release(lease)
    stage.assemble()
    await child._reads_once_and_ends(stage, "A")
    save("returned", before=observations, shown=await stage.shown("A"), state=await stage.state())


@pytest.mark.parametrize("change", ["lease", "generation"])
async def test_checkpoint_fence_after_warm_query(database, tmp_path, change):
    control = await _control(database, tmp_path, worker=True)
    repo, lease, owner = control.repository, control.lease, control.current["id"]
    store = WorkJournal(repo)
    transcript = TurnTranscript((ChatMessage("user", "original"),))

    async def publish():
        await store.save(
            lease,
            owner,
            "contract",
            transcript,
            phase="paired",
            pending=[],
            source_revision=0,
            metadata={},
        )

    await repo.has_pending_business_inputs(lease, owner)
    await publish()
    if change == "lease":
        await repo.release(lease)
    else:
        async with database.immediate_session() as writer:
            await writer.execute(
                update(CanonicalConversationModel)
                .where(CanonicalConversationModel.id == lease.conversation_id)
                .values(generation=lease.generation + 1)
            )
    with pytest.raises(WorkConflict):
        await repo.has_pending_business_inputs(lease, owner)
    transcript.append(ChatMessage("user", "uncommitted"))
    with pytest.raises(WorkConflict):
        await publish()
    (row,) = await scene._rows(database, journal, journal.c.work_id == owner)
    restored = await ProtocolStore(database).hydrate(json.loads(row["payload_json"]))
    request = decode_transcript(restored["transcript"]).request()
    assert request.messages == (ChatMessage("user", "original"),)
    save(change, invalidated=change, restored=len(request.messages), phase=row["phase"])


async def test_new_and_retained_objects_published_together(database, tmp_path):
    control = await _control(database, tmp_path)
    owner = control.current["id"]
    store = ProtocolStore(database)
    writes = []

    def observe(_conn, _cursor, _statement, _args, context, _many):
        if (context.isinsert or context.isupdate) and context.compiled.statement.table is objects:
            writes.append("insert" if context.isinsert else "update")

    async def publish():
        async with store.publication(owner) as prepared:
            async with database.immediate_session() as writer:
                await store.publish_refs(writer, owner, prepared)

    engine = database.engine.sync_engine
    event.listen(engine, "after_cursor_execute", observe)
    try:
        retained = await store.put(["retained"])
        await publish()
        fresh_writes = writes.copy()
        async with database.immediate_session() as writer:
            await writer.execute(delete(refs).where(refs.c.work_id == owner))
            await writer.execute(
                update(objects)
                .where(objects.c.sha256 == retained)
                .values(deleting=True, prepared_at=0)
            )
        writes.clear()
        assert await store.put(["retained"]) == retained
        fresh = await store.put(["new"])
        # Rollback must undo both the deletion reprieve and the new object.
        with pytest.raises(RuntimeError, match="interrupted"):
            async with store.publication(owner) as prepared:
                async with database.immediate_session() as writer:
                    await store.publish_refs(writer, owner, prepared)
                    raise RuntimeError("interrupted")
        async with database.read_session() as reader:
            assert (await reader.execute(select(objects.c.sha256, objects.c.deleting))).one() == (
                retained,
                True,
            )
            assert await reader.scalar(select(refs.c.sha256)) is None
        writes.clear()
        earliest = time.time()
        await publish()
    finally:
        event.remove(engine, "after_cursor_execute", observe)
    async with database.read_session() as reader:
        held = set(await reader.scalars(select(refs.c.sha256).where(refs.c.work_id == owner)))
        assert held == {retained, fresh}
        rows = (await reader.execute(select(objects))).all()
        assert all(not row.deleting and row.prepared_at >= earliest for row in rows)
        assert await reader.scalar(select(usage.c.byte_size)) == sum(row.byte_size for row in rows)
    await store.cleanup(grace_seconds=0)
    cold = ProtocolStore(database)
    assert await cold.get(retained) == ["retained"]
    assert await cold.get(fresh) == ["new"]
    save("mixed", fresh=fresh_writes, mixed=writes, objects=len(rows), references=len(held))
