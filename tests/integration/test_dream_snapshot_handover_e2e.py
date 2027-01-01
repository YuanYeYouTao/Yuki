"""Dream snapshot loss, ordinary incremental coverage and actual watchdog delivery.

Failure cases and rerun instructions in docs/history/2026-12/phase2-dream.md.
"""

import asyncio
import json
import threading
import time
from pathlib import Path

import pytest
from sqlalchemy import select, update
from tests.integration import test_memory_distill_e2e as episodes
from tests.integration import test_memory_live_settings_e2e as live
from tests.support.manage_scene import ManageScene, refusal

from yuki.memory.dream.repository import DreamRepository
from yuki.memory.enums import MemoryInvalidationReason
from yuki.persistence.models import MemoryFactModel
from yuki.runtime.proactive_schema import proactive_turns, watchdog_issues


@pytest.fixture
def trace(request):
    record = {}
    yield record
    folder = Path("test-results/dream-snapshot-handover")
    folder.mkdir(exist_ok=True, parents=True)
    (folder / f"{request.node.name}.json").write_text(json.dumps(record, indent=2) + "\n")


def groups(page):
    return [
        {
            "step": row.step,
            "sources": row.fact_ids,
            "state": row.status,
            "calls": row.model_calls,
            "attempts": row.attempts,
            "operations": row.operation_count,
            "error": row.error_category,
        }
        for row in page.clusters
    ]


async def test_deferred_correction_reaches_next_incremental_plan(database, tmp_path, trace):
    scene = await episodes._build(
        database,
        tmp_path,
        memory_dream_max_model_calls_per_run=1,
        memory_dream_max_clusters_per_run=3,
    )
    dream = scene.dream()
    old = "要求回复他的消息不超过三句话"
    new = "要求回复他的消息不超过五句话"
    await episodes._private_episode(scene, "A", "只回三句", "他说只回三句")
    scene.distill_responder = episodes._writes(episodes._preference("只回三句", old))
    await episodes._night(scene, "prior")
    (original,) = await episodes._written(scene)
    peer = await scene.fact("similar", "A", "要求回复他的消息不要超过三句话", **episodes.PREFERENCE)
    await episodes._private_episode(scene, "B", "去公园散步", "今天在公园散步")
    await episodes._private_episode(scene, "A", "改成五句", "他希望改成五句")

    def distill(request):
        if "改成五句" in json.dumps(episodes._payload(request), ensure_ascii=False):
            return episodes._writes(episodes._preference("改成五句", new, updates=old))(request)
        return episodes.NOTHING

    scene.distill_responder = distill
    deferred, before = await episodes._night(scene, "deferred")
    trace["plan"] = groups(before)
    assert [row.error_category for row in before.clusters] == [
        None,
        "budget_deferred",
        "budget_deferred",
    ]
    scene.settings.memory_dream_max_model_calls_per_run = 8
    await dream.worker.retry(deferred.public_id)
    await dream.worker._drain_active()
    run = await dream.worker.status(deferred.public_id)
    page = await dream.worker.show(run.public_id)
    health = await dream.worker.health()
    (operation,) = page.operations
    changed = operation.output_fact_id
    trace.update(
        after=groups(page),
        versions=[operation.source_fact_ids, changed],
        published=run.published_at >= deferred.published_at,
        calls=[deferred.model_calls, run.model_calls],
        health_error=health.last_error_category,
        unreviewed=health.unreviewed_facts,
    )
    assert operation.source_fact_ids == (original["id"],) and changed != original["id"]
    assert page.clusters[0] == before.clusters[0]
    assert page.clusters[-1].status == "stale" and page.clusters[-1].model_calls == 0
    assert trace["calls"] == [1, 2] and trace["published"]
    assert run.failed_clusters == 0 and run.completed_clusters == 2 and run.stale_clusters == 1
    assert health.last_error_category is None and health.unreviewed_facts
    with pytest.raises(RuntimeError):
        await dream.worker.retry(run.public_id)
    assert await dream.worker.status(run.public_id) == run
    assert await dream.worker.show(run.public_id) == page
    scene.dream_responder = episodes._keep_all
    next_run, after = await episodes._night(scene, "next")
    trace["next"] = groups(after)
    assert next_run.mode == "incremental"
    assert any(set(row.fact_ids) == {peer, changed} for row in after.clusters)
    assert all(original["id"] not in row.fact_ids for row in after.clusters)
    assert await dream.worker.show(run.public_id) == page


@pytest.mark.usefixtures("loopback_provider")
@pytest.mark.parametrize("change", ["correct", "retract", "quarantine"])
async def test_snapshot_changes_during_execution(database, tmp_path, trace, change):
    async with ManageScene(database, tmp_path, names=("main", "night")) as scene:
        await scene.admin("model route memory_dream night")
        repo, worker = DreamRepository(database), scene.app.memory_dream_worker
        run = await live._plan(scene, repo)
        first = (await worker.show(run.public_id)).clusters[0]
        (old,) = first.fact_ids
        entered, release = threading.Event(), threading.Event()

        def decide(body):
            if change != "quarantine":
                entered.set()
                release.wait(10)
            return live._decision(body)

        scene.models["night-model"] = decide
        if change == "quarantine":
            await worker.preview(run.public_id, cluster_id=first.id)
            health = await worker.health()
            trace.update(previews=health.preview_ready, backlog=health.pending_clusters)
            async with database.immediate_session() as writer:
                await writer.execute(
                    update(MemoryFactModel)
                    .where(MemoryFactModel.id == old)
                    .values(review_state="quarantined", updated_at=MemoryFactModel.updated_at)
                )
        await worker.start_run(run.public_id)
        work = asyncio.create_task(worker._drain_active())
        try:
            if change != "quarantine":
                assert await asyncio.to_thread(entered.wait, 5)
                facts = scene.app.persistence.memories
                if change == "correct":
                    corrected = await facts.correct_fact(
                        old, content="corrected fact", actor_user_id="9000"
                    )
                    trace["replacement"] = corrected.id
                else:
                    assert await facts.invalidate_fact(
                        old, reason=MemoryInvalidationReason.USER_RETRACTED, actor_user_id="1001"
                    )
        finally:
            release.set()
            await work
        run = await worker.status(run.public_id)
        page = await worker.show(run.public_id)
        health = await worker.health()
        trace.update(groups=groups(page), ready=health.preview_ready, stale=health.preview_stale)
        assert page.clusters[0].status == "stale" and not page.operations
        assert health.preview_ready == 0 and health.preview_stale == 1
        assert run.stale_clusters == 1 and run.completed_clusters == 2 and run.failed_clusters == 0
        if change == "quarantine":
            assert trace["previews"] == 1 and trace["backlog"] == 0
            assert page.clusters[0].model_calls == 0
        for command in ("memory dream retry ", "operation retry dream:"):
            await scene.admin(command + run.public_id)
            assert await worker.status(run.public_id) == run


@pytest.mark.usefixtures("loopback_provider")
async def test_actual_failure_recurrence_and_receipts(database, tmp_path, trace):
    async with ManageScene(database, tmp_path, names=("main", "night")) as scene:
        await scene.admin("model route memory_dream night")
        repo, worker = DreamRepository(database), scene.app.memory_dream_worker
        run = await live._plan(scene, repo)
        page = await worker.show(run.public_id)
        await scene.app.persistence.memories.invalidate_fact(
            page.clusters[-1].fact_ids[0],
            reason=MemoryInvalidationReason.USER_RETRACTED,
            actor_user_id="1001",
        )
        calls = []

        def answer(body):
            calls.append(body)
            return live._decision(body) if len(calls) in (1, 4) else refusal(402, "provider")

        scene.models["night-model"] = answer
        await worker.start_run(run.public_id)
        await worker._drain_active()
        await scene.say("查一下", [("send", {"text": "报告", "end_turn": True})])
        await scene.app.presence_router.cas_takeover_person(scene.owner)
        dog = scene.app.watchdog
        components = dog._components

        async def only_dream():
            return {k: v for k, v in (await components()).items() if k.startswith("memory_dream")}

        async def no_loops():
            return {}

        dog._components, dog._loops = only_dream, no_loops
        now = time.time()
        dog._clock = lambda: now
        interval = (await scene.app.runtime_config.snapshot()).watchdog.notify_min_interval_seconds
        outcomes = trace["notifications"] = []
        statuses = trace["execution"] = []
        for attempt in range(3):
            if attempt:
                await worker.retry(run.public_id)
                await worker._drain_active()
            statuses.append(groups(await worker.show(run.public_id)))
            for _ in range(2):
                scene.batches = [[("send", {"text": "整理失败"})]]
                await dog.tick()
                outcomes.append(await dog.drain())
                now += interval + 1
        async with database.read_session() as reader:
            turns = (await reader.execute(select(proactive_turns))).mappings().all()
            issues = (await reader.execute(select(watchdog_issues))).mappings().all()
        trace["confirmed"] = [
            [
                part["status"]
                for delivery in json.loads(row["result_json"])["deliveries"]
                for part in delivery["parts"]
            ]
            for row in turns
        ]
        trace["owner"] = all(row["person_id"] == scene.owner for row in (*turns, *issues))
        assert outcomes == [["finished"], [], ["finished"], [], [], []]
        assert trace["confirmed"] == [["succeeded"], ["succeeded"]] and trace["owner"]
        assert len(calls) == 4
        assert all(rows[0] == statuses[0][0] and rows[-1] == statuses[0][-1] for rows in statuses)
