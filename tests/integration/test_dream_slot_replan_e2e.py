"""E2E: a scheduled Dream slot that already has a run is never planned again.

Production evidence (2026-12-05, slot ``2026-12-06:05``): the run finished at 05:01:49
local time, then the worker re-ran the incremental plan (embedding reconcile, full
candidate load, clustering, writer transaction) on every poll for the rest of the hour;
each attempt failed on ``uq_memory_dream_runs_scheduled_slot`` and the conflict was
swallowed.

Real SQLite, real embedding jobs (fake vectors), the real incremental plan, the real
Dream repository and the real worker loop (``DreamWorker.start``); only the model
replies and the wall clock are stand-ins. The clock is frozen at 05:30 Asia/Shanghai so
the slot cannot roll over mid-test.

Failure cases, written before the fix:
  S1  after the slot's run completed, a later tick in the same hour enters planning
      again (embedding reconcile / candidate load);
  S2  a later tick attempts a second insert for the slot (unique conflict 2067);
  S3  a wasted tick dispatches a paid model request beyond the completed run's calls;
  S4  a slot whose run ended cancelled is planned again in the same hour (one scheduled
      run per slot whatever its outcome, as the unique constraint already says);
  S5  a worker restart inside the same hour plans the slot again;
  S6  the next day's slot is no longer planned (the fix suppresses real scheduling);
  S7  while another run is running the slot is planned anyway, or it is not planned
      once that run has finished inside the hour;
  S8  the per-tick check is not one indexed lookup (a scan of ``memory_dream_runs``);
  S9  a slot conflict that should no longer happen (another process took the slot
      while this one planned) is swallowed without a log line.

Each case writes normalized JSON to ``test-results/dream-slot-replan/<case>.json``;
identical input gives byte-identical artifacts.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event, select
from tests.integration.test_memory_extraction_tightening_e2e import (
    _keep_all,
    _OrthogonalEmbedding,
    _pending_facts,
    _scheduled_dream,
)
from tests.support.memory_resident_scene import ResidentScene, build_dream_worker

from yuki.memory.dream import worker as worker_module
from yuki.memory.dream.db_models import MemoryDreamRunModel
from yuki.memory.dream.models import DreamPlanStatistics, DreamRunMode

RESULTS = Path(__file__).resolve().parents[2] / "test-results" / "dream-slot-replan"
SLOT = "2026-12-06:05"
NEXT_SLOT = "2026-12-07:05"
IDLE_TICKS = 5


class _Clock(datetime):
    current = datetime(2026, 12, 5, 21, 30, tzinfo=UTC)

    @classmethod
    def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
        return cls.current if tz is None else cls.current.astimezone(tz)


@pytest.fixture
async def scene(database, tmp_path, monkeypatch):
    _Clock.current = datetime(2026, 12, 5, 21, 30, tzinfo=UTC)
    monkeypatch.setattr(worker_module, "datetime", _Clock)
    return await ResidentScene(database, tmp_path).build(
        memory_dream_timezone="Asia/Shanghai",
        memory_dream_schedule_hour=5,
        memory_dream_poll_seconds=0.01,
    )


class _Observed:
    """Counts real planning entries and loop ticks of one Dream stack."""

    def __init__(self, scene: ResidentScene, repository, service) -> None:
        self.scene = scene
        self.repository = repository
        self.service = service
        self.plans = 0
        self.loads = 0
        load = repository.load_candidates
        plan = service.plan_incremental

        async def counted_load(**kwargs):
            self.loads += 1
            return await load(**kwargs)

        async def counted_plan(**kwargs):
            self.plans += 1
            return await plan(**kwargs)

        repository.load_candidates = counted_load
        service.plan_incremental = counted_plan

    def worker(self):
        worker = build_dream_worker(self.scene, self.repository, self.service, self._selection())
        worker.ticks = 0
        worker.ticked = asyncio.Event()
        drain = worker._drain_active

        async def counted_drain():
            await drain()
            worker.ticks += 1
            worker.ticked.set()

        worker._drain_active = counted_drain
        return worker

    def _selection(self):
        from tests.support.memory_resident_scene import build_selection
        from tests.support.model_executor import HttpBoundaryModelExecutor

        return build_selection(self.scene, HttpBoundaryModelExecutor(self.scene.provider))


async def _ticks(worker, count: int) -> None:
    target = worker.ticks + count
    while worker.ticks < target:
        worker.ticked.clear()
        await asyncio.wait_for(worker.ticked.wait(), timeout=20)


async def _runs(scene: ResidentScene) -> list[dict[str, Any]]:
    async with scene.database.read_session() as reader:
        rows = await reader.execute(
            select(
                MemoryDreamRunModel.mode,
                MemoryDreamRunModel.status,
                MemoryDreamRunModel.scheduled_slot,
                MemoryDreamRunModel.model_calls,
                MemoryDreamRunModel.completed_clusters,
            ).order_by(MemoryDreamRunModel.id)
        )
        return [dict(row._mapping) for row in rows]


def _conflicts(caplog) -> int:
    return sum(
        "sqlite_errorcode=2067" in record.getMessage()
        for record in caplog.records
        if record.name == "yuki.persistence.sqlite_diagnostics"
    )


def _artifact(case: str, payload: dict[str, Any]) -> Path:
    RESULTS.mkdir(parents=True, exist_ok=True)
    path = RESULTS / f"{case}.json"
    path.write_text(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    return path


async def _stack(scene: ResidentScene, facts: int) -> _Observed:
    await _pending_facts(scene, facts)
    repository, service, _worker = await _scheduled_dream(scene, _OrthogonalEmbedding())
    scene.dream_responder = _keep_all
    scene.selection_responder = lambda request: json.dumps({"selected": []})
    return _Observed(scene, repository, service)


def _empty_statistics() -> DreamPlanStatistics:
    return DreamPlanStatistics(
        eligible_facts=0,
        ready_facts=0,
        missing_embeddings=0,
        ambiguous_bot_facts=0,
        partitions=0,
        candidate_clusters=0,
        isolated_facts=0,
        estimated_model_calls=0,
    )


async def test_completed_slot_restart_and_next_day(scene, caplog):
    """S1, S2, S3, S5, S6."""
    caplog.set_level(logging.WARNING)
    observed = await _stack(scene, 30)
    worker = observed.worker()
    await worker.start()
    try:
        await _ticks(worker, 1 + IDLE_TICKS)
    finally:
        await worker.close()
    first_runs = await _runs(scene)
    first_requests = len(scene.dream_requests) + len(scene.selection_requests)
    after_completion = {"plans": observed.plans, "loads": observed.loads}

    restarted = observed.worker()
    await restarted.start()
    try:
        await _ticks(restarted, IDLE_TICKS)
        after_restart = {"plans": observed.plans, "loads": observed.loads}
        _Clock.current += timedelta(days=1)
        await _ticks(restarted, 1 + IDLE_TICKS)
    finally:
        await restarted.close()
    runs = await _runs(scene)

    assert [run["scheduled_slot"] for run in first_runs] == [SLOT]
    assert first_runs[0]["status"] == "completed"
    assert after_completion == {"plans": 1, "loads": 1}, after_completion
    assert first_requests == first_runs[0]["model_calls"]
    assert after_restart == after_completion, after_restart
    assert [run["scheduled_slot"] for run in runs] == [SLOT, NEXT_SLOT]
    assert [run["status"] for run in runs] == ["completed", "completed"]
    assert observed.plans == observed.loads == 2
    assert len(scene.dream_requests) == sum(run["model_calls"] for run in runs)
    assert _conflicts(caplog) == 0
    _artifact(
        "S1-S6-completed-slot",
        {
            "idle_ticks_per_phase": IDLE_TICKS,
            "after_first_slot": after_completion,
            "after_restart_same_hour": after_restart,
            "after_next_day": {"plans": observed.plans, "loads": observed.loads},
            "dream_requests": len(scene.dream_requests),
            "selection_requests": len(scene.selection_requests),
            "slot_conflicts": _conflicts(caplog),
            "runs": runs,
        },
    )


async def test_cancelled_slot_is_not_planned_again(scene, caplog):
    """S4."""
    caplog.set_level(logging.WARNING)
    observed = await _stack(scene, 3)
    run = await observed.repository.create_run(
        mode=DreamRunMode.INCREMENTAL,
        statistics=_empty_statistics(),
        clusters=(),
        snapshot_max_fact_id=0,
        actor_user_id=None,
        scheduled_slot=SLOT,
    )
    assert await observed.repository.cancel(run.public_id)
    worker = observed.worker()
    await worker.start()
    try:
        await _ticks(worker, IDLE_TICKS)
    finally:
        await worker.close()
    runs = await _runs(scene)

    assert [(row["scheduled_slot"], row["status"]) for row in runs] == [(SLOT, "cancelled")]
    assert (observed.plans, observed.loads) == (0, 0)
    assert not scene.dream_requests and _conflicts(caplog) == 0
    _artifact(
        "S4-cancelled-slot",
        {
            "idle_ticks": IDLE_TICKS,
            "plans": observed.plans,
            "loads": observed.loads,
            "dream_requests": len(scene.dream_requests),
            "slot_conflicts": _conflicts(caplog),
            "runs": runs,
        },
    )


async def test_running_run_defers_the_slot_then_it_runs_once(scene, caplog):
    """S7 and S8."""
    caplog.set_level(logging.WARNING)
    observed = await _stack(scene, 3)
    full = await observed.repository.create_run(
        mode=DreamRunMode.FULL,
        statistics=_empty_statistics(),
        clusters=(),
        snapshot_max_fact_id=0,
        actor_user_id=None,
        scheduled_slot=None,
    )
    assert await observed.repository.start_run(full.public_id)
    worker = observed.worker()
    plans_while_running: list[int] = []
    drain = worker._drain_active

    async def first_tick_records_plans():
        if worker.ticks == 0:
            plans_while_running.append(observed.plans)
        await drain()

    worker._drain_active = first_tick_records_plans
    statements: dict[str, Any] = {}

    def record(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT") and "memory_dream_runs" in statement:
            statements.setdefault(statement, parameters)

    await worker.start()
    try:
        await _ticks(worker, 2)
        event.listen(scene.database.engine.sync_engine, "before_cursor_execute", record)
        try:
            await _ticks(worker, IDLE_TICKS)
        finally:
            event.remove(scene.database.engine.sync_engine, "before_cursor_execute", record)
    finally:
        await worker.close()
    runs = await _runs(scene)
    plan: list[str] = []
    async with scene.database.read_session() as reader:
        connection = await reader.connection()
        for statement, parameters in statements.items():
            plan.extend(
                str(row[-1])
                for row in await connection.exec_driver_sql(
                    f"EXPLAIN QUERY PLAN {statement}", parameters
                )
            )

    assert plans_while_running == [0]
    assert [(row["mode"], row["scheduled_slot"]) for row in runs] == [
        ("full", None),
        ("incremental", SLOT),
    ]
    assert [row["status"] for row in runs] == ["completed", "completed"]
    assert (observed.plans, observed.loads) == (1, 1)
    assert _conflicts(caplog) == 0
    assert plan and not any(line.startswith("SCAN memory_dream_runs") for line in plan), plan
    _artifact(
        "S7-S8-running-defers",
        {
            "idle_ticks": IDLE_TICKS,
            "plans_during_running_run": plans_while_running,
            "plans": observed.plans,
            "loads": observed.loads,
            "slot_conflicts": _conflicts(caplog),
            "idle_tick_run_queries_plan": sorted(set(plan)),
            "runs": runs,
        },
    )


async def test_slot_taken_while_planning_is_logged(scene, caplog):
    """S9: another writer takes the slot between the check and the insert."""
    caplog.set_level(logging.WARNING)
    observed = await _stack(scene, 3)
    repository = observed.repository
    load = repository.load_candidates
    taken: list[str] = []

    async def competing_writer_then_load(**kwargs):
        if not taken:
            competitor = await repository.create_run(
                mode=DreamRunMode.INCREMENTAL,
                statistics=_empty_statistics(),
                clusters=(),
                snapshot_max_fact_id=0,
                actor_user_id=None,
                scheduled_slot=SLOT,
            )
            taken.append(competitor.public_id)
        return await load(**kwargs)

    repository.load_candidates = competing_writer_then_load
    worker = observed.worker()
    await worker.start()
    try:
        await _ticks(worker, IDLE_TICKS)
    finally:
        await worker.close()
    loop_failures = [
        record.getMessage()
        for record in caplog.records
        if record.name == "yuki.memory.dream.worker"
        and record.getMessage().startswith("memory_dream_loop_failed")
    ]
    runs = await _runs(scene)

    assert loop_failures == ["memory_dream_loop_failed error_category=IntegrityError"]
    assert observed.plans == 1 and _conflicts(caplog) == 1
    assert [row["scheduled_slot"] for row in runs] == [SLOT]
    _artifact(
        "S9-slot-taken-while-planning",
        {
            "idle_ticks": IDLE_TICKS,
            "plans": observed.plans,
            "slot_conflicts": _conflicts(caplog),
            "loop_failures": loop_failures,
            "runs": runs,
        },
    )
