"""M05–07. A historical failure is not evidence of an outstanding request.

Before implementation: a later claim moves the run to a different cycle, a read
may accidentally schedule a request, scan all runs, expose a stale retry date,
or assume chat IDs for tool evidence. Keep unknown and isolated distinct. Verify
a second worker with no fresh messages, including the already used slot.
"""

import json
from datetime import date
from pathlib import Path

from sqlalchemy import event, select
from tests.integration import test_self_reflection_one_episode_e2e as fixture
from tests.integration.test_self_reflection_one_episode_e2e import Scene
from tests.support.model_executor import HttpBoundaryModelExecutor
from tests.unit.test_memory_mutation import _event

from yuki.llm.base import LLMRateLimitError
from yuki.memory.self_reflection.reporting import format_report
from yuki.persistence.models import MemorySelfReflectionCycleModel as Cycle
from yuki.persistence.models import MemorySelfReflectionRequestModel as Request
from yuki.persistence.models import MemorySelfReflectionRunModel as Run


class Limited(Scene):
    def _respond(self, request):
        if json.loads(request.messages[-1].content)["scope_type"] == "group":
            raise LLMRateLimitError("fixture")
        return super()._respond(request)


async def test_historical_failure_reports_current_progress_by_original_id(database, monkeypatch):
    # The original one-episode fixture bypasses HTTP accounting.
    monkeypatch.setattr(fixture, "SchemaExecutor", HttpBoundaryModelExecutor)
    scene = await Limited(database).start()
    await scene.say(private=2)
    for index in (2001, 2002, 2999, 3001, 3002, 20001):
        await _event(
            scene.ledger,
            message_id=f"wait-{index}",
            sender_user_id="1001",
            content="共享阅读计划",
            group_id=str(index),
        )
    day = date(2026, 1, 1)
    await scene.cycle(day)
    async with database.read_session() as reader:
        original = (await reader.scalars(select(Cycle))).one()
        initial_requests = list(await reader.scalars(select(Request.id)))
    failures = json.loads(original.report_json)["failures"]
    assert len(failures) == 6
    assert json.loads(original.report_json)["completed_batches"] == 1
    assert await scene.cycle(day) == 0
    other = await Scene(database).start()
    control = other.worker.control
    queries = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if Run.__tablename__ in statement:
            queries.append((statement, parameters))

    event.listen(database.engine.sync_engine, "before_cursor_execute", capture)
    try:
        waiting = await control.get(original.id, page=2)
    finally:
        event.remove(database.engine.sync_engine, "before_cursor_execute", capture)
    assert len(queries) == 1 and tuple(queries[0][1]) == (failures[-1]["id"],)
    assert "snapshot" not in queries[0][0]
    first = format_report(waiting, page=2)
    assert "最早可重试" in first and "已到" in first and "下次 " not in first
    assert other.settings.memory_self_reflection_timezone in first
    assert f"批次 {failures[0]['id']}，" not in first
    assert "/ai admin memory self-reflection status " in first
    async with database.read_session() as reader:
        assert list(await reader.scalars(select(Request.id))) == initial_requests
    assert await other.cycle(date(2026, 1, 2)) == 6
    later = await control.get(original.id, page=2)
    final = format_report(later, page=2)
    async with database.read_session() as reader:
        assert (await reader.get(Cycle, original.id)).report_json == original.report_json
        last = await reader.get(Run, failures[-1]["id"])
        total = list(await reader.scalars(select(Request.id)))
    assert last.cycle_id != original.id and last.cycle_id in final
    assert len(total) == len(initial_requests) + 6
    assert last.status == "completed" and "completed" in final
    assert failures[-1]["error"] in final and "最早可重试" not in final
    assert "下次 " not in final and "2/2" in final
    assert "没有" in format_report(await control.get(original.id, page=3), page=3)
    # Render an older tool range for which no surviving run can be confirmed.
    missing = dict(
        failures[-1],
        id=-1,
        source_kind="initiative_tools",
        first_event_id=None,
        last_event_id=None,
        first_receipt_id=31,
        last_receipt_id=33,
    )
    unknown = format_report(dict(later, failures=[missing]))
    assert "回执 31–33" in unknown and "未知" in unknown and "None" not in unknown
    _write(first, final, unknown, initial_requests, total, queries)


def _write(first, final, unknown, initial_requests, total, queries):
    day = date(2026, 1, 1)
    path = Path("test-results/phase3/management/reflection.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            dict(
                slots=[str(day), "2026-01-02"],
                waiting=first,
                after=final,
                unknown=unknown,
                requests=[len(initial_requests), len(total)],
                page_query=queries,
            ),
            indent=2,
            ensure_ascii=False,
        ),
        "utf-8",
    )


async def test_deferred_daily_limit_keeps_the_original_run_across_cycles(database, monkeypatch):
    """Deferred work is neither a failed batch nor anonymous backlog.

    Fail if the original ID disappears, a status read spends a request, the same
    slot retries, the old report is overwritten or a legacy count fabricates an ID.
    """
    monkeypatch.setattr(fixture, "SchemaExecutor", HttpBoundaryModelExecutor)
    make = fixture.make_settings
    with monkeypatch.context() as small:
        small.setattr(
            fixture,
            "make_settings",
            lambda *a, **kw: make(*a, **kw, memory_self_reflection_max_daily_calls=1),
        )
        limited = await Scene(database).start()
    await limited.say(private=1, group=1)
    slot = date(2026, 1, 1)
    assert await limited.cycle(slot) == 1
    async with database.read_session() as reader:
        original = (await reader.scalars(select(Cycle))).one()
        batch = (await reader.scalars(select(Run).where(Run.status == "failed"))).one()
        assert batch.error_category == "daily_limit_reached"
        assert len(list(await reader.scalars(select(Request.id)))) == 1
    assert await limited.cycle(slot) == 0
    restarted = await Scene(database).start()
    before = await restarted.worker.control.get(original.id)
    assert before["deferred_batches"] == 1 and before["failed_batches"] == 0
    waiting = format_report(before)
    assert f"批次 {batch.id}，" in waiting and "当期延后" in waiting and "当期失败" not in waiting
    legacy = format_report({key: value for key, value in before.items() if key != "deferred"})
    assert f"批次 {batch.id}，" not in legacy and "延后 1" in legacy
    assert await restarted.cycle(date(2026, 1, 2)) == 1
    finished = format_report(await restarted.worker.control.get(original.id))
    async with database.read_session() as reader:
        current = await reader.get(Run, batch.id)
        assert current.status == "completed" and current.cycle_id != original.id
        assert current.cycle_id in finished and "completed" in finished
        assert len(list(await reader.scalars(select(Request.id)))) == 2
        assert (await reader.get(Cycle, original.id)).report_json == original.report_json
    _write_deferred(waiting, finished, legacy)


def _write_deferred(waiting, finished, legacy):
    path = Path("test-results/phase3/management/deferred.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {"waiting": waiting, "finished": finished, "legacy": legacy},
            ensure_ascii=False,
            indent=2,
        )
    )
