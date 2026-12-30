"""Live memory settings via the actual yuki tool, SQLite and loopback HTTP provider.

Failures to reproduce before the change:
* A saved upper bound fails to reach the next attempt. A lower bound interrupts an
  in-flight request, a retry resets spending, replays a completed cluster, loses a
  budget-deferred cluster, or reports stale completion/failure counts.
* A resume of a finalized partial run buys more resident selections and republishes
  without new work. A conflicting retry mutates the queue before admission.
* Disabled schedulers cannot be enabled without restarting the app. Changed hours
  or quiet time leave a scheduler asleep until its old timer expires.

* A timezone switch forgets paid attempts or counts yesterday's attempts twice.
  Status and admission disagree, local days are treated as exactly 24 hours across
  DST, or reprojecting the day rewrites an existing request receipt.

Run pytest -q tests/integration/test_memory_live_settings_e2e.py and inspect
test-results/memory-live-settings-e2e.json.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from tests.support.manage_scene import ManageScene, chat_answer, refusal, tool_calls
from tests.unit.test_memory_dream import _empty_dream_statistics, _fact_with_evidence

from yuki.memory.dream.models import DreamRunMode
from yuki.memory.dream.repository import DreamRepository
from yuki.memory.dream.service import DreamService
from yuki.memory.self_reflection import control
from yuki.persistence.models import (
    MemorySelfReflectionRequestModel,
    MemorySelfReflectionRuntimeModel,
)

ARTIFACT = Path("test-results/memory-live-settings-e2e.json")
RESULTS = {}
pytestmark = pytest.mark.usefixtures("loopback_provider")
LIMIT = "memory.dream_max_model_calls_per_run"


@pytest.fixture(scope="module", autouse=True)
def artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(json.dumps(RESULTS, indent=2, sort_keys=True) + "\n", encoding="utf-8")


async def _plan(scene, repo):
    store = scene.app.persistence
    facts = [
        await _fact_with_evidence(
            store.memories,
            store.ledger,
            message_id=f"night-{i}",
            memory_key=f"fact-{i}",
            content=f"Fact number {i}",
        )
        for i in range(3)
    ]
    return await repo.create_run(
        mode=DreamRunMode.FULL,
        statistics=_empty_dream_statistics().model_copy(
            update={"candidate_clusters": len(facts), "estimated_model_calls": len(facts)}
        ),
        clusters=tuple(
            (
                f"group-{f.id}",
                "partition",
                "8000",
                "fact",
                (f.id,),
                DreamService._cluster_fingerprint((f,)),
            )
            for f in facts
        ),
        snapshot_max_fact_id=facts[-1].id,
        actor_user_id=None,
        scheduled_slot=None,
    )


def _decision(body):
    if body.get("tools"):
        return tool_calls(("emit_result", {"actions": []}), prefix="night")
    return chat_answer('{"actions":[]}')


async def _state(repo, run):
    row = await repo.get_run(run.public_id)
    groups = (await repo.run_page(run.public_id)).clusters
    return {
        "status": row.status.value,
        "calls": row.model_calls,
        "done": row.completed_clusters,
        "failed": row.failed_clusters,
        "deferred": row.statistics.budget_deferred_clusters,
        "attempts": [group.model_calls for group in groups],
    }


async def test_only_unfinished_dream_groups_use_raised_limit(database, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="yuki.memory.resident_selection")
    async with ManageScene(
        database,
        tmp_path,
        names=("main", "night"),
        overrides={"memory_dream_max_model_calls_per_run": 2},
    ) as scene:
        await scene.admin("model route memory_dream night")
        repo = DreamRepository(database)
        worker = scene.app.memory_dream_worker
        run = await _plan(scene, repo)
        requests = []

        def night(body):
            requests.append(body)
            if len(requests) == 2:
                return refusal(402, "account balance")
            return _decision(body)

        scene.models["night-model"] = night
        await worker.start_run(run.public_id)
        await worker._drain_active()
        original = await _state(repo, run)
        assert original == {
            "status": "partial_failed",
            "calls": 2,
            "done": 1,
            "failed": 1,
            "deferred": 1,
            "attempts": [1, 1, 0],
        }
        before = await repo.get_run(run.public_id)
        await scene.admin(f"memory dream resume {run.public_id}")
        assert await repo.get_run(run.public_id) == before
        full = await worker.plan_full(actor_user_id="9000")
        await worker.start_run(full.public_id)
        before_groups = (await repo.run_page(run.public_id)).clusters
        await scene.admin(f"memory dream retry {run.public_id}")
        assert await _state(repo, run) == original
        assert (await repo.run_page(run.public_id)).clusters == before_groups
        assert await worker.cancel(full.public_id)

        await scene.say(
            "提高预算并补跑原任务",
            [f"config set {LIMIT} 3"],
            [f"memory dream retry {run.public_id}"],
        )
        await worker._drain_active()
        retry = await _state(repo, run)
        assert retry["attempts"] == [1, 2, 0]
        assert retry["calls"] == 3 and retry["done"] == 2 and retry["failed"] == 0
        assert retry["deferred"] == 1

        await scene.say("再调高一次", [f"config set {LIMIT} 4"])
        await scene.admin("config set memory.dream_enabled false")
        await scene.admin(f"operation retry dream:{run.public_id}")
        assert await _state(repo, run) == retry
        await scene.admin("config set memory.dream_enabled true")
        await scene.admin(f"operation retry dream:{run.public_id}")
        await worker._drain_active()
        final = await _state(repo, run)
        assert final == {
            "status": "completed",
            "calls": 4,
            "done": 3,
            "failed": 0,
            "deferred": 0,
            "attempts": [1, 2, 1],
        }
        await scene.say("恢复原上限", [f"config unset {LIMIT}"])
        assert (await scene.app.runtime_config.get_effective(LIMIT)).value == 2
        assert (await repo.get_run(run.public_id)).model_calls == 4
        selections = [
            r
            for r in caplog.records
            if r.name == "yuki.memory.resident_selection"
            and r.funcName == "run"
            and run.public_id in r.args
        ]
        assert len(selections) == 1
        RESULTS["resident_batches"] = len(selections)
        RESULTS["retry"] = [original, retry, final]


async def test_lower_dream_budget_while_request_is_in_flight(database, tmp_path):
    async with ManageScene(database, tmp_path, names=("main", "night")) as scene:
        await scene.admin("model route memory_dream night")
        worker = scene.app.memory_dream_worker
        repo = DreamRepository(database)
        run = await _plan(scene, repo)
        entered, release = threading.Event(), threading.Event()

        def blocked(body):
            entered.set()
            release.wait(10)
            return _decision(body)

        scene.models["night-model"] = blocked
        await worker.start_run(run.public_id)
        work = asyncio.create_task(worker._drain_active())
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            await scene.admin(f"config set {LIMIT} 1")
        finally:
            release.set()
            await work
        actual = await _state(repo, run)
        assert actual["calls"] == actual["done"] == 1 and actual["deferred"] == 2
        assert actual["attempts"] == [1, 0, 0]
        RESULTS["lowered"] = actual


async def test_disabled_schedulers_wake_and_recompute_timers(database, tmp_path):
    async with ManageScene(
        database,
        tmp_path,
        overrides={
            "memory_dream_enabled": False,
            "memory_self_reflection_enabled": False,
            "memory_dream_poll_seconds": 3600,
            "memory_self_reflection_poll_seconds": 3600,
            "memory_self_reflection_quiet_seconds": 3600,
        },
    ) as scene:
        worker = scene.app.memory_dream_worker
        reflection = scene.app.memory_self_reflection_worker
        await worker.start()
        await reflection.start()
        try:
            await scene.admin("config set memory.self_reflection_schedule_hours 1,5")
            await scene.admin("config set memory.self_reflection_timezone UTC")
            await scene.admin("config set memory.self_reflection_enabled true")
            health = await reflection.health()
            assert health.running and health.schedule_hours == (1, 5) and health.timezone == "UTC"
            idle = asyncio.create_task(scene.app.models.wait_for_background_idle())
            await asyncio.sleep(0)
            assert not idle.done()
            await scene.admin("config set memory.self_reflection_quiet_seconds 0")
            await asyncio.wait_for(idle, timeout=5)
            assert not await worker.list_runs()
            await scene.admin("config set memory.dream_schedule_hour 12")
            await scene.admin("config set memory.dream_timezone UTC")
            commits = database.commit_hints.subscribe()
            try:
                await scene.admin("config set memory.dream_enabled true")
                async with asyncio.timeout(5):
                    while (
                        not (runs := await worker.list_runs()) or runs[0].status.value == "running"
                    ):
                        await commits.get()
            finally:
                database.commit_hints.unsubscribe(commits)
            assert len(runs) == 1 and runs[0].scheduled_slot.endswith(":12")
            await scene.admin("config set memory.dream_enabled false")
            await scene.admin("config set memory.self_reflection_enabled false")
            assert not (await worker.health()).enabled
            assert not (await reflection.health()).running
            async with database.read_session() as reader:
                assert await reader.get(MemorySelfReflectionRuntimeModel, 1) is not None
            RESULTS["schedules"] = {"reflection": health.schedule_hours, "dream": 12}
        finally:
            await reflection.close()
            await worker.close()


@pytest.mark.parametrize(
    ("first", "next_day"),
    [
        ("2026-03-08T08:00:00+00:00", "2026-03-09T07:00:00+00:00"),
        ("2026-11-01T07:00:00+00:00", "2026-11-02T08:00:00+00:00"),
    ],
)
async def test_self_reflection_day_follows_hot_timezone(
    database, tmp_path, monkeypatch, first, next_day
):
    """Budget and status use the same half-open local day after a timezone change."""
    start = datetime.fromisoformat(first)
    end = datetime.fromisoformat(next_day)

    class Clock(datetime):
        value = start

        @classmethod
        def now(cls, tz=UTC):
            return cls.value.astimezone(tz)

    monkeypatch.setattr(control, "datetime", Clock)
    settings = {
        "memory_self_reflection_timezone": "Asia/Shanghai",
        "memory_self_reflection_max_daily_calls": 2,
    }
    async with ManageScene(database, tmp_path, overrides=settings) as scene:
        worker = scene.app.memory_self_reflection_worker
        repository = worker._repository
        await repository.scan_new_events()
        await scene.say("查看自省时区", ["config get memory.self_reflection_timezone"])
        await repository.scan_new_events()
        (batch,) = await repository.claim_due(
            scheduled_slot="real-day",
            event_threshold=1,
            character_threshold=1,
            max_wait_seconds=0,
            max_events=10,
            max_characters=10000,
            self_name="Yuki",
        )
        first_id = await worker.control.reserve_request(batch.run_id)
        await worker.control.finish_request(first_id, "succeeded", 10)
        Clock.value = end - timedelta(microseconds=1)
        await worker.control.reserve_request(batch.run_id, "retry")
        await scene.say(
            "将自省时区改为洛杉矶",
            ["config set memory.self_reflection_timezone America/Los_Angeles"],
        )
        health = await worker.health()
        assert health.timezone == "America/Los_Angeles"
        assert health.calls_today == 2
        with pytest.raises(control.ReflectionDailyLimit):
            await worker.control.reserve_request(batch.run_id, "retry")
        Clock.value = end
        assert (await worker.health()).calls_today == 0
        await worker.control.reserve_request(batch.run_id, "retry")
        assert (await worker.health()).calls_today == 1
        records = await scene.rows(MemorySelfReflectionRequestModel)
        days = [row.local_date for row in records]
        assert days == [start.date().isoformat(), end.date().isoformat(), end.date().isoformat()]
        RESULTS["timezone_" + first] = {
            "day_hours": (end - start).total_seconds() / 3600,
            "original_receipts": days,
            "at_limit": health.calls_today,
            "at_midnight": 0,
        }
