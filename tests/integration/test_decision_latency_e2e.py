"""Measure run ownership on the real wait tool, binding and SQLite reader.

A run must keep its owner even below a grandchild. Self, missing and unrelated
targets are refused. More closed siblings must not force visiting all of them.
Only a wait for future events needs the conversation's admission watermark.
"""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import event, insert
from tests.integration.test_work_reply_ownership_e2e import _control, _event, _scope
from tests.support.work_waits import match_event

from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.sandbox.db_models import SandboxTaskRunModel

OUT = Path("test-results/decision-latency")


def _save(name, facts):
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{name}.json").write_text(json.dumps(facts, indent=2, sort_keys=True) + "\n")


def _measure(database, queries):
    with closing(sqlite3.connect(database.engine.url.database)) as reader:
        plans = [
            r[3]
            for sql, params in queries
            for r in reader.execute("EXPLAIN QUERY PLAN " + sql, params)
        ]
        steps = 0

        def tick():
            nonlocal steps
            steps += 1
            return 0

        reader.set_progress_handler(tick, 1)
        results = [reader.execute(sql, params).fetchall() for sql, params in queries]
        return {"steps": steps, "plans": plans, "results": results}


async def test_wait_for_own_command_and_nested_work(database):
    repo = WorkRepository(database)
    waits = WorkWaitRepository(repo)
    scope = await _scope(database, "qq")
    control = await _control(repo, await _event(database, scope, "start"), "parent")
    parent = control.current["id"]

    def node(identity, owner):
        return {
            "id": identity,
            "parent_work_id": owner,
            "conversation_id": control.lease.conversation_id,
            "generation": control.lease.generation,
            "source_key": identity,
            "source_json": control.source.encode(),
            "goal": identity,
            "state": "completed",
            "created": 1,
            "updated": 1,
        }

    now = datetime.now(UTC)
    async with database.immediate_session() as writer:
        await writer.execute(
            insert(work),
            [node("child", parent), node("grandchild", "child"), node("other", None)],
        )
        for run, owner in (("my-run", parent), ("nested-run", "grandchild"), ("foreign", "other")):
            writer.add(
                SandboxTaskRunModel(
                    request_id=run,
                    run_id=run,
                    source_conversation_id=control.lease.conversation_id,
                    source_json=json.dumps({"work_id": owner}),
                    payload_hash="0" * 64,
                    status="completed",
                    completion_json=json.dumps({"run_id": run, "status": "succeeded"}),
                    created_at=now,
                    updated_at=now,
                )
            )

    for target in ("other", "missing", parent, "foreign"):
        rejected = await control.tool_outcome("wait", {"for": [{"run": target}]}, target)
        assert rejected.error_code == "waiting_requires_owned_execution", rejected
        assert await waits.describe(parent) is None

    targets = ["child", "grandchild", "my-run", "nested-run"]
    reads = []

    def capture(conn, cursor, statement, params, context, many):
        if context.compiled and context.compiled.statement.is_select:
            reads.append((statement, params))

    engine = database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        result = await control.tool_outcome(
            "wait", {"for": [{"run": target} for target in targets], "all": True}, "owned"
        )
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert result.ok, result
    await control.settle(pending_inputs=False)
    binding = await waits.describe(parent)
    assert binding["mode"] == "all"
    assert [c["run_id"] for c in binding["conditions"]] == targets
    assert all("after_event_id" not in c for c in binding["conditions"])

    # Replay the original reads with their real bind parameters on each history.
    queries = [
        (sql, args) for sql, args in reads if parent in args and any(t in args for t in targets)
    ]
    assert queries
    samples = []
    prior = 0
    for count in (0, 64, 512):
        if count:
            async with database.immediate_session() as writer:
                await writer.execute(
                    insert(work), [node(f"history-{n}", parent) for n in range(prior, count)]
                )
        samples.append({"siblings": count, **_measure(database, queries)})
        prior = count
    _save("ownership", {"samples": samples, "targets": targets, "reads": len(reads)})
    for sample in samples[1:]:
        assert sample["results"] == samples[0]["results"]
        # Even one VM operation per sibling would cover every unrelated row.
        assert sample["steps"] - samples[0]["steps"] < sample["siblings"]


@pytest.mark.parametrize("messages", [False, True])
async def test_only_future_messages_need_a_watermark(database, messages):
    repo = WorkRepository(database)
    waits = WorkWaitRepository(repo)
    scope = await _scope(database, "qq")
    control = await _control(repo, await _event(database, scope, "start"), "watch")
    before = await _event(database, scope, "already present")
    conditions = [{"seconds": 3600}]
    if messages:
        conditions.append({"message": True})
    event_reads = []

    def capture(conn, cursor, statement, params, context, many):
        query = context.compiled.statement if context.compiled else None
        if (
            query is not None
            and query.is_select
            and ChatEventModel.__table__ in query.get_final_froms()
        ):
            event_reads.append(statement)

    engine = database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        result = await control.tool_outcome("wait", {"for": conditions}, "timer")
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert result.ok, result
    await control.settle(pending_inputs=False)
    identity = control.current["id"]
    registered = (await waits.describe(identity))["conditions"]
    assert "after_event_id" not in registered[0]
    if messages:
        assert registered[1]["after_event_id"] == before.id
    await match_event(waits, event_id=before.id, kind="conversation")
    assert (await waits.describe(identity))["status"] == "active"
    after = await _event(database, scope, "later")
    await match_event(waits, event_id=after.id, kind="conversation")
    status = (await waits.describe(identity))["status"]
    _save(
        "message" if messages else "timer",
        {"conditions": conditions, "status": status, "event_reads": event_reads},
    )
    assert status == ("delivered" if messages else "active")
    if not messages:
        assert not event_reads
