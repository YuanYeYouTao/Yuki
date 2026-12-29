"""Exercise the preparation hint against SQLite and replay its actual SQL for VM cost.

Unrelated roots must not be fetched or scanned. A handed-off owner, foreign scope,
terminal state, earlier generation or an ambiguous pair cannot resume on a new wake.
"""

import json
import sqlite3
from contextlib import closing

from sqlalchemy import event
from tests.integration.test_runtime_dispatch_cost_e2e import save
from tests.support.social_identity_cases import social_env

from yuki.runtime.origin import TurnOrigin
from yuki.runtime.work_activation import work_candidate_available
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_source import MessageWorkSource


async def test_activation_cost_does_not_follow_unrelated_goals(database, tmp_path):
    env = await social_env(database, tmp_path)
    conversation = env.context.conversation_id
    repo = WorkRepository(database)
    source = MessageWorkSource(
        conversation_id=conversation,
        actor_person_id=env.person,
        trigger_event_id=7,
        origin=TurnOrigin.USER_MESSAGE,
    )
    key = f"event:{conversation}:7"

    def root(identity, trigger=7, **fields):
        return (
            dict(
                id=identity,
                source_key=f"handoff:{identity}",
                conversation_id=conversation,
                source_json=source.model_copy(update={"trigger_event_id": trigger}).encode(),
                state="running",
                generation=1,
                goal="x" * 1024,
                created=1,
                updated=1,
            )
            | fields
        )

    async def add(*rows):
        async with database.immediate_session() as session:
            for row in rows:
                await session.execute(work.insert().values(**row))

    async def matches(actor=source, generation=1):
        return await work_candidate_available(repo, conversation, generation, key, actor)

    await add(
        root("ended", state="completed"),
        root("past", generation=2),
        root("old-owner", source_key=key, checkpoint_json=json.dumps({"handoff_work_id": "next"})),
    )
    assert not await matches()
    assert await matches(generation=2)
    await add(root("next"))
    assert await matches()
    assert not await matches(source.model_copy(update={"actor_person_id": "other"}))

    def capture(conn, cursor, statement, params, context, many):
        if statement.lstrip().startswith("SELECT"):
            reads.append((statement, params))

    samples = []
    for extra in (0, 256):
        await add(*(root(f"unrelated-{index}", trigger=100 + index) for index in range(extra)))
        reads = []
        event.listen(database.engine.sync_engine, "before_cursor_execute", capture)
        try:
            assert await matches()
        finally:
            event.remove(database.engine.sync_engine, "before_cursor_execute", capture)
        with closing(sqlite3.connect(database.engine.url.database)) as replay:
            steps = 0

            def tick():
                nonlocal steps
                steps += 1
                return 0

            replay.set_progress_handler(tick, 1)
            fetched = sum(len(replay.execute(sql, values).fetchall()) for sql, values in reads)
            replay.set_progress_handler(None, 0)
            plans = [
                row[3]
                for sql, values in reads
                for row in replay.execute("EXPLAIN QUERY PLAN " + sql, values)
            ]
        samples.append(dict(unrelated=extra, steps=steps, rows=fetched, plans=plans))

    await add(root("ambiguous"))
    assert not await matches()
    save("activation", samples)
    assert samples[0]["rows"] == samples[1]["rows"]
    assert samples[1]["steps"] - samples[0]["steps"] < samples[1]["unrelated"]
