"""From a local device result or clock delivery to the real root selection loop.

Failure cases in docs/history/2026-12/work-wake-followup.md. Observe the actual
selection timeout, never use machine latency as the acceptance threshold.
"""

import asyncio
import json
import time
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import insert
from tests.integration import test_delegation_next_result_e2e as delegation
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.support.social_identity_cases import social_env
from tests.unit.test_work_query_scaling import task

from yuki.conversation.hydrate import ensure_canonical_conversation
from yuki.identity.canonical_repository import find_space_binding
from yuki.persistence import commit_hints
from yuki.runtime.work_repository import WorkRepository, deliver_notices, move_work
from yuki.runtime.work_scheduler import _MAX_IN_FLIGHT, WorkScheduler
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_source import parse_work_source
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.sandbox.task_repository import SandboxTaskRepository


def _observe_idle(scheduler, monkeypatch, timeouts):
    idle = asyncio.Queue()
    wait = scheduler._selection_ready.wait

    async def observe_idle():
        idle.put_nowait(None)
        since = time.monotonic()
        try:
            return await wait()
        except asyncio.CancelledError:
            if scheduler.running:
                timeouts.append(round((time.monotonic() - since) * 1000, 2))
            raise

    monkeypatch.setattr(scheduler._selection_ready, "wait", observe_idle)
    return idle


@pytest.mark.parametrize("case", ["external", "timer", "lease", "in_flight", "sandbox"])
async def test_committed_signal_selects_without_idle_poll(database, bridge, monkeypatch, case):
    scene = await delegation._open(case, database, bridge)
    repo = WorkRepository(database)
    started = asyncio.Event()
    checked = asyncio.Event()
    targeted = []
    timeouts = []
    selected = []
    rounds = []
    report = {"idle_timeouts_ms": timeouts, "selected": selected}
    lease = None

    async def resume(item):
        if case == "in_flight" and not rounds:
            scene.responder.steps = [scene.wait("again", seconds=60)]
            rounds.append(await scene.drain("first timer"))
            assert await scene.tick("second timer", now=time.time() + 61) == 1
            return None
        selected.append(scene.name_of(item["id"]))
        report["dispatch_ms"] = round((time.monotonic() - before) * 1000, 2)
        started.set()
        # Hold this slot until close. No artificial Work admission or receipt.
        await asyncio.Event().wait()

    scheduler = WorkScheduler(repo, resume, chat_admission_enabled=True)
    poll = scheduler._waits.deliver_due

    async def observe_poll(*args, **kwargs):
        if kwargs.get("work_ids"):
            targeted.append(sorted(map(scene.name_of, kwargs["work_ids"])))
        count = await poll(*args, **kwargs)
        checked.set()
        return count

    idle = _observe_idle(scheduler, monkeypatch, timeouts)
    monkeypatch.setattr(scheduler._waits, "deliver_due", observe_poll)
    try:
        children = "AB" if case == "external" else ""
        wait_for = (
            scene.wait("wait", *children, all=True) if children else scene.wait("wait", seconds=60)
        )
        await scene.begin("验证等待交付", children, wait_for)
        parent = await scene.parent()
        (binding,) = await scene.bindings()
        conditions = json.loads(binding["conditions_json"])
        if case == "sandbox":
            run = str(uuid4())
            tasks = SandboxTaskRepository(database)
            await tasks.prepare(
                "local-run",
                {},
                {
                    "conversation_id": parent["conversation_id"],
                    "generation": parent["generation"],
                    "work_id": parent["id"],
                    "trigger_event_id": json.loads(parent["source_json"])["trigger_event_id"],
                },
                run_id=run,
            )
            owner = await repo.acquire(parent["conversation_id"], parent["generation"])
            assert owner
            await WorkWaitRepository(repo).register(
                owner,
                work_id=parent["id"],
                source=parse_work_source(parent["source_json"]),
                call_key="sandbox",
                mode="any",
                conditions=[{"kind": "owned_run", "run_id": run}],
                deadline_at=None,
            )
            await repo.release(owner)
        if case == "lease":
            lease = await repo.acquire(parent["conversation_id"], parent["generation"])
            assert lease is not None
        await scheduler.start()
        async with asyncio.timeout(12):
            await checked.wait()
            await idle.get()
            before = time.monotonic()
            if case == "external":
                checked.clear()
                first = await scene.peer.fact(
                    scene.ops["A"], "completed", {"status": "completed", "text": "A"}
                )
                await checked.wait()
                await scene.peer.replay(first)
                assert (await scene.parent())["state"] == "waiting_external"
                assert idle.qsize() == len(timeouts) and not selected
                before = time.monotonic()
                await scene.peer.fact(
                    scene.ops["B"], "completed", {"status": "completed", "text": "B"}
                )
            elif case == "sandbox":
                event = {
                    "request_id": "local-run",
                    "run_id": run,
                    "result": {"run_id": run, "status": "succeeded", "pending": False},
                }
                await tasks.receive(event)
                await tasks.receive(event)
                await started.wait()
                await repo.route_child_completion("local-run")
                assert targeted == [["P"]]
                assert not scheduler._results_ready.is_set()
            elif case in {"timer", "in_flight"}:
                due = conditions[0]["due"]
                assert await scene.tick("early", now=due - 1) == 0
                before = time.monotonic()
                assert await scene.tick("due", now=due) == 1
                assert await scene.tick("duplicate", now=due) == 0
            else:
                # Exercise the original writer, including both rollback paths,
                # successful savepoint release, an unrelated public hint and
                # a competing lease in the same scope.
                async def deliver(writer):
                    assert await WorkWaitRepository._deliver(
                        writer, binding, conditions, "expired", time.time()
                    )

                with pytest.raises(RuntimeError, match="abort"):
                    async with database.immediate_session() as writer:
                        await deliver(writer)
                        raise RuntimeError("abort")
                async with database.immediate_session() as writer:
                    nested = await writer.begin_nested()
                    await deliver(writer)
                    await nested.rollback()
                    commit_hints.mark_change(writer, "delivery", conversation=lease.conversation_id)
                assert (await scene.parent())["state"] == "waiting_external"
                assert idle.empty() and not scheduler._selection_ready.is_set()
                async with database.immediate_session() as writer:
                    async with writer.begin_nested():
                        await deliver(writer)
                    commit_hints.mark_change(writer, "delivery", conversation=lease.conversation_id)
                    assert not scheduler._selection_ready.is_set()
                await idle.get()
                assert not selected
                before = time.monotonic()
                await repo.release(lease)
                lease = None
            await started.wait()
        assert selected == ["P"]
        assert rounds == ([1] if case == "in_flight" else [])
        assert [m["kind"] for m in await scene.mailbox()].count("wait_signal") == 1 + len(rounds)
        assert not timeouts
    finally:
        await scheduler.close()
        if lease:
            await repo.release(lease)
        await scene.peer.close()
        _artifact(case, {**report, "targeted": targeted})


def _artifact(case, report):
    artifact = Path("test-results/work-signal-dispatch") / f"{case}.json"
    artifact.parent.mkdir(parents=True, exist_ok=True)
    artifact.write_text(json.dumps(report, indent=2) + "\n")


@pytest.mark.parametrize("advances", [True, False])
async def test_more_ready_scopes_than_slots(database, tmp_path, monkeypatch, advances):
    environment = await social_env(database, tmp_path)
    ids = [f"owner-{i}" for i in range(_MAX_IN_FLIGHT + 1)]
    async with database.immediate_session() as writer:
        binding = await find_space_binding(writer, "20001")
        roots = []
        for identity in ids:
            thread = await ensure_canonical_conversation(
                writer,
                kind="space",
                space_id=environment.space,
                space_binding_id=binding.id,
                primary_scope_key=f"burst:{identity}",
                thread_id=identity,
            )
            roots.append(
                {**task(identity, conversation=thread.conversation_id), "state": "waiting_external"}
            )
        await writer.execute(insert(work), roots)

    done = asyncio.Event()
    timeouts = []
    resumed = []
    turns = []

    async def resume(item):
        resumed.append(item["id"])
        turns.append(asyncio.current_task())
        if advances:
            async with database.immediate_session() as writer:
                await writer.execute(move_work(work.c.id == item["id"], state="completed"))
        if len(resumed) == (len(ids) if advances else _MAX_IN_FLIGHT):
            done.set()

    scheduler = WorkScheduler(WorkRepository(database), resume, chat_admission_enabled=True)

    idle = _observe_idle(scheduler, monkeypatch, timeouts)
    try:
        await scheduler.start()
        async with asyncio.timeout(10):
            await idle.get()
            async with database.immediate_session() as writer:
                await deliver_notices(
                    writer,
                    [
                        {
                            "conversation_id": root["conversation_id"],
                            "generation": 1,
                            "source_key": "notice:" + root["id"],
                            "work_id": root["id"],
                            "kind": "completion",
                            "payload_json": "{}",
                        }
                        for root in roots
                    ],
                )
            await done.wait()
            await asyncio.gather(*turns)
        assert not timeouts
        if advances:
            assert sorted(resumed) == sorted(ids)
        else:
            assert len(resumed) == _MAX_IN_FLIGHT
            assert not scheduler._selection_ready.is_set()
    finally:
        await scheduler.close()
        _artifact(
            "slots" if advances else "stationary", {"turns": resumed, "idle_timeouts": timeouts}
        )


async def test_result_burst_survives_the_wait_page_boundary(database, bridge, monkeypatch):
    from yuki.runtime.work_wait_schema import waits

    scene = await delegation._open("pages", database, bridge)
    repository = WorkRepository(database)
    scheduler = WorkScheduler(repository, None, chat_admission_enabled=True)
    checked = asyncio.Event()
    counts = []
    poll = scheduler._waits.deliver_due
    lease = None
    size = 129  # One more than the existing wait page.

    async def observed(*args, **kwargs):
        count = await poll(*args, **kwargs)
        counts.append(("owner" if kwargs.get("work_ids") else "clock", count))
        checked.set()
        return count

    monkeypatch.setattr(scheduler._waits, "deliver_due", observed)
    try:
        await scene.begin("等待同批回执", "", scene.wait("wait", seconds=60))
        parent = await scene.parent()
        (binding,) = await scene.bindings()
        lease = await repository.acquire(parent["conversation_id"], parent["generation"])
        assert lease
        await scheduler.start()
        async with asyncio.timeout(12):
            await checked.wait()
            checked.clear()
            ids = [str(uuid4()) for _ in range(size)]
            conditions = json.loads(binding["conditions_json"])
            conditions[0]["due"] = time.time()
            async with database.immediate_session() as writer:
                await writer.execute(
                    insert(work), [{**parent, "id": i, "source_key": i} for i in ids]
                )
                await writer.execute(
                    insert(waits),
                    [
                        {
                            **binding,
                            "id": i,
                            "work_id": i,
                            "call_key": i,
                            "conditions_json": json.dumps(conditions),
                        }
                        for i in ids
                    ],
                )
                await deliver_notices(
                    writer,
                    [
                        {
                            "conversation_id": lease.conversation_id,
                            "generation": lease.generation,
                            "source_key": i,
                            "work_id": i,
                            "kind": "completion",
                            "payload_json": "{}",
                        }
                        for i in ids
                    ],
                    run_result=True,
                )
            while sum(n for _, n in counts) < size:
                await checked.wait()
                checked.clear()
            assert sum(n for kind, n in counts if kind == "owner") == size
    finally:
        await scheduler.close()
        if lease:
            await repository.release(lease)
        await scene.peer.close()
        _artifact("pages", {"polls": counts})


async def test_direct_question_reply_wakes_original_work(database, monkeypatch):
    from tests.integration import test_work_reply_ownership_e2e as replies

    repository = WorkRepository(database)
    scope = await replies._scope(database, "qq")
    original = await replies._event(database, scope, "request")
    control = await replies._control(repository, original, "question")
    question = await replies._question(control, scope, "ask")
    owner = await replies._park(control, question)
    reply = await replies._event(database, scope, "answer", quote=question)
    selected = asyncio.Queue()
    timeouts = []
    report = {}

    async def resume(item):
        report["idle_at_dispatch"] = len(timeouts)
        await selected.put(item["id"])
        await asyncio.Event().wait()

    scheduler = WorkScheduler(repository, resume, chat_admission_enabled=True)
    work_ready = scheduler._work_ready

    def observe_commit(scopes, owners):
        # Polls before the reply is committed cannot dispatch it. Measure from
        # the first hint for this scope through actual selection, not fixture IO.
        if original.canonical_conversation_id in scopes and "idle_at_dispatch" not in report:
            report.setdefault("idle_at_commit", len(timeouts))
        work_ready(scopes, owners)

    idle = _observe_idle(scheduler, monkeypatch, timeouts)
    monkeypatch.setattr(scheduler, "_work_ready", observe_commit)
    try:
        await scheduler.start()
        async with asyncio.timeout(10):
            await idle.get()
            row = await replies._match(repository, reply)
            assert row["work_id"] == owner and row["ready"]
            assert await selected.get() == owner
        assert "idle_at_commit" in report
        assert report["idle_at_commit"] == report["idle_at_dispatch"]
    finally:
        await scheduler.close()
        _artifact("question", {**report, "idle_timeouts": len(timeouts)})
