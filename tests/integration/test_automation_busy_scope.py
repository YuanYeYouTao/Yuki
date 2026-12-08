"""A due automation waits for a held Work lease without writer churn (#815).

Failure cases written before the change:

* while another activation holds the Conversation's Work lease, every poll claims the
  automation and releases it again: writer transactions grow with the wait;
* the occurrence runs while that lease is held, beside the other activation;
* once the lease is released, the occurrence does not run on the next poll, runs twice,
  or loses its run;
* the wait marks the occurrence blocked or failed, or moves its schedule.
"""

import inspect
from contextlib import asynccontextmanager

from sqlalchemy import select
from tests.support.automation_unified_delivery_helpers import sent, setup_run

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.persistence.models import AutomationModel


def _count_writers(database, monkeypatch):
    writers: list[str] = []
    original = database.immediate_session

    @asynccontextmanager
    async def counted():
        writers.append(inspect.stack()[3].function)
        async with original() as session:
            yield session

    monkeypatch.setattr(database, "immediate_session", counted)
    return writers


async def test_due_automation_waits_for_a_held_work_lease(database, tmp_path, monkeypatch):
    case = await setup_run(database, tmp_path)
    conversation = case.env.context.conversation_id
    async with database.read_session() as reader:
        generation = await reader.scalar(
            select(CanonicalConversationModel.generation).where(
                CanonicalConversationModel.id == conversation
            )
        )
        scheduled = await reader.scalar(
            select(AutomationModel.next_run_at).where(AutomationModel.id == case.row.id)
        )
    held = await case.works.acquire(conversation, generation)
    assert held is not None
    case.clock.advance(2)

    writers = _count_writers(database, monkeypatch)
    for _ in range(3):
        assert await case.dispatch() is None
    assert writers == []
    assert sent(case.env) == []
    async with database.read_session() as reader:
        row = await reader.get(AutomationModel, case.row.id)
        assert (row.next_run_at, row.claimed_by) == (scheduled, None)

    await case.works.release(held)
    run = await case.dispatch()
    assert run is not None and run.status == "succeeded"
    assert [params["message"] for params in sent(case.env)] == [
        [{"type": "text", "data": {"text": "PUBLIC_RESULT"}}]
    ]
    await case.dispatch()
    assert await case.repository.run_history(case.row.id) == (run,)
    assert len(sent(case.env)) == 1
