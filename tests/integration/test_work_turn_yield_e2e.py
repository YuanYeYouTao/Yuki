"""Two QQ members, a real conversation lock, scheduler, journal and local Provider.

Cases fixed before implementation:
* A second actor queues after the final tool dispatch. The first owner buys
  another request before the waiter can enter, even on a scheduler wake.
* Admission before dispatch must still refuse the original call. After dispatch
  it must not undo or repeat it, including after a cold application restart.
* Cancellations, another waiter, nested holds and same-actor mailbox delivery
  must not leave a stale scheduling signal or steal the active input.
* A wait or explicit handoff in the last batch wins over a courtesy yield.
  A resumed timer's aside must not be abandoned until the original deadline.
* The rootless automation, provider pause and unpaired batch controls also run
  via test_execution_continuity_e2e and test_waiting_foreground_e2e.

Run pytest -q tests/integration/test_work_turn_yield_e2e.py. The QQ fixture
writes full receipts per scene to test-results/work-group-attribution/.
Request order and state snapshots go to test-results/work-turn-yield/.
"""

import asyncio
import json
import time
from pathlib import Path

import pytest
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration import test_group_work_attribution_e2e as group
from tests.integration.test_automation_lifecycle import resumer
from tests.integration.test_turn_drop_e2e import _replies
from tests.support.automation_unified_delivery_helpers import setup_run
from tests.unit.test_history_dispatch_ownership import retry_due_now

from yuki.automation.models import RunStatus
from yuki.llm.base import LLMUnavailableError
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_control import WorkControl
from yuki.runtime.work_scheduler import WorkScheduler
from yuki.runtime.work_schema_v1 import effects, inputs, journal, work
from yuki.runtime.work_session import WorkSession
from yuki.runtime.work_wait_schema import waits

room = group.room


class DispatchGate:
    """Hold outside SQLite. Signal the competing turn at actual lock acquisition."""

    def __init__(self, monkeypatch, app, call_id, *, before=False):
        self.arrived = asyncio.Event()
        self.release = asyncio.Event()
        self.entered = asyncio.Event()
        dispatch = WorkControl.admit_dispatch
        concurrency = app.processor._chat._concurrency
        lock_for = concurrency._lock_for

        async def pause():
            self.arrived.set()
            await self.release.wait()

        async def observed_dispatch(control, key, **kwargs):
            hit = key.endswith(":" + call_id)
            if hit and before:
                await pause()
            accepted = await dispatch(control, key, **kwargs)
            if hit and not before:
                assert accepted
                await pause()
            return accepted

        async def observe_lock(key):
            lock = await lock_for(key)
            if self.arrived.is_set() and not self.release.is_set() and lock.locked():
                self.entered.set()
            return lock

        monkeypatch.setattr(WorkControl, "admit_dispatch", observed_dispatch)
        monkeypatch.setattr(concurrency, "_lock_for", observe_lock)

    async def queue(self, tasks, room, number):
        self.entered.clear()
        other = tasks.create_task(room.receive(group._qq(number, 10002, " 有空吗", at=True)))
        await self.entered.wait()
        admitted = await room.app.processor.ordinary_admissions.get(room.events[number].id)
        assert admitted.route == "ordinary" and not other.done()
        return other


def _evidence(case, **facts):
    folder = Path("test-results/work-turn-yield")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{case}.json").write_text(
        json.dumps(facts, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


@pytest.mark.parametrize(
    "case",
    [
        "before",
        "after",
        "cancel",
        "cancel_before",
        "two",
        "mixed",
        "cold",
        "resume",
        "host",
        "unpaired",
    ],
)
async def test_last_tool_with_qq_waiter(database, room, monkeypatch, case):
    owner_steps = iter(
        ["draft", "probe", "finished"]
        if case != "resume"
        else ["draft", "timer", "probe", "finished"]
    )
    order = []

    def respond(request):
        if not order or provider.ownership[-1]:
            action = next(owner_steps)
            order.append(action)
            if action == "draft":
                if case == "host":
                    return scene._call("read_chat", {"limit": 1}, "read")
                return group._start("查文件")
            if action == "timer":
                return scene._call("wait", {"for": [{"seconds": 3600}]}, "timer")
            if action == "probe":
                return scene._call("send", {"text": "正在核对"}, "probe")
            return "finished"
        if "greet" in scene._tool_results(request):
            order.append("replied")
            return "replied"
        order.append("guest")
        return scene._call("send", {"text": "在的"}, "greet")

    provider = scene.ScriptedProvider(respond)
    app = await room.start(provider)
    before = case in {"before", "cancel_before"}
    gate = DispatchGate(monkeypatch, app, "probe", before=before)
    trigger = group._qq(1, 10001, " 帮我查文件", at=True)
    if case == "resume":
        assert await room.receive(trigger) == "chat"
        assert await app.work_scheduler._waits.deliver_due(time.time() + 7200) == 1
    if case == "unpaired":
        save = WorkSession.save

        async def interrupt(session, phase, calls=(), **kwargs):
            await save(session, phase, calls, **kwargs)
            if phase == "response" and calls and calls[0].id == "probe":
                raise LLMUnavailableError("interrupted after the paid response")

        with monkeypatch.context() as crash:
            crash.setattr(WorkSession, "save", interrupt)
            await room.receive(trigger)
        (paid,) = await scene._rows(database, journal)
        assert paid["phase"] == "response"
        assert not await scene._rows(database, effects, effects.c.effect_key.like("%:probe"))
        await retry_due_now(database)
    async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
        tasks.create_task(
            app.work_scheduler.drain_once()
            if case in {"resume", "unpaired"}
            else room.receive(trigger)
        )
        await gate.arrived.wait()
        (initial,) = await scene._rows(database, work)
        guest = await gate.queue(tasks, room, 2)
        guests = [guest]
        if case in {"two", "mixed"}:
            guests.append(await gate.queue(tasks, room, 3))
        if case in {"cancel", "cancel_before", "mixed"}:
            guest.cancel()
            await asyncio.gather(guest, return_exceptions=True)
            assert guest.cancelled()
            guests.remove(guest)
        gate.release.set()
    assert all(t.result() == "chat" for t in guests)
    (at_exit,) = await scene._rows(database, work)
    (checkpoint,) = await scene._rows(database, journal)
    if case == "cold":
        assert not await app.lifecycle._close_entries(app.lifecycle._entries)
        app = await room.start(provider)
    await group._drain(app)
    (final,) = await scene._rows(database, work)
    (budget,) = await scene._rows(database, budgets)
    (probe,) = await scene._rows(database, effects, effects.c.effect_key.like("%:probe"))
    _evidence(
        case,
        order=order,
        request_owners=provider.ownership,
        at_exit=at_exit["state"],
        checkpoint=checkpoint["phase"],
        final=final["state"],
        budget=budget,
        probe=probe["effect_key"],
        sends=_replies(room),
    )
    prefix = ["draft", "timer", "probe"] if case == "resume" else ["draft", "probe"]
    assert order == [*prefix, *(["guest", "replied"] * len(guests)), "finished"]
    assert at_exit["state"] == ("queued" if guests else "completed")
    assert checkpoint["phase"] == "paired"
    assert final["state"] == "completed"
    assert initial["id"] == final["id"] == probe["work_id"] == budget["root_id"]
    assert provider.ownership[-1] == initial["id"]
    assert budget["models"] == final["model_requests"] == len(prefix) + 1
    expected = [] if before else ["正在核对"]
    assert _replies(room) == expected + ["在的"] * len(guests)
    receipt = json.loads(probe["receipt_json"])["outcome"]
    if before:
        assert receipt["error_code"] == "new_input_before_execution"
    else:
        assert receipt["ok"]


@pytest.mark.parametrize("case", ["same", "timer", "handoff"])
async def test_last_tool_keeps_control_or_mailbox(database, room, monkeypatch, case):
    def respond(request):
        n = len(provider.entered)
        if n == 1:
            return group._start("原项")
        if n == 2:
            if case == "same":
                return scene._call("read_chat", {"limit": 2}, "probe")
            if case == "timer":
                return scene._call("wait", {"for": [{"seconds": 3600}]}, "probe")
            return scene._call(
                "manage_task",
                {"action": "start", "event_id": room.events[1].id, "goal": "另项"},
                "probe",
            )
        if n == 3 and case == "same":
            return scene._call("manage_task", {"action": "finish"}, "finish")
        return "done"

    provider = scene.ScriptedProvider(respond)
    app = await room.start(provider)
    gate = DispatchGate(monkeypatch, app, "probe")
    async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
        tasks.create_task(room.receive(group._qq(1, 10001, " 处理原项", at=True)))
        await gate.arrived.wait()
        if case == "same":
            assert (
                await room.receive(group._qq(2, 10001, " 加一页", at=True)) == "work_input_queued"
            )
        else:
            await gate.queue(tasks, room, 2)
        gate.release.set()
    state = {r["goal"]: r["state"] for r in await scene._rows(database, work)}
    await group._drain(app)
    final = {r["goal"]: r["state"] for r in await scene._rows(database, work)}
    _evidence(case, state=state, final=final, request_owners=provider.ownership)
    if case == "same":
        (aside,) = await scene._rows(database, inputs, inputs.c.event_id == room.events[2].id)
        assert aside["disposition"] == "closed"
        assert state == final == {"原项": "completed"}
    elif case == "timer":
        (timer,) = await scene._rows(database, waits)
        assert timer["status"] == "active"
        assert state == final == {"原项": "waiting_external"}
    else:
        assert state == {"原项": "queued", "另项": "queued"}
        assert final == {"原项": "completed", "另项": "completed"}


@pytest.mark.parametrize("before", [False, True], ids=["after", "before"])
async def test_waiter_cannot_strand_aside_inside_old_timer(database, room, monkeypatch, before):
    """A pending aside woke a timer owner. Its current read must lead to an answer."""

    def respond(request):
        n = len(provider.entered)
        if n == 1:
            return group._start("等一小时")
        if n == 2:
            return scene._call("wait", {"for": [{"seconds": 3600}]}, "timer")
        if not provider.ownership[-1]:
            return "guest"
        if n == 3:
            return scene._call("read_chat", {"limit": 1}, "probe")
        if "answer" not in scene._tool_results(request):
            return scene._call(
                "send", {"reply_to": room.events[2].id, "text": "还差一份"}, "answer"
            )
        return "done"

    provider = scene.ScriptedProvider(respond)
    app = await room.start(provider)
    timer = DispatchGate(monkeypatch, app, "timer")
    async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
        tasks.create_task(room.receive(group._qq(1, 10001, " 等一小时", at=True)))
        await timer.arrived.wait()
        assert await room.receive(group._qq(2, 10001, " 还差几份", at=True)) == "work_input_queued"
        timer.release.set()
    (original,) = await scene._rows(database, waits)
    probe = DispatchGate(monkeypatch, app, "probe", before=before)
    async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
        tasks.create_task(app.work_scheduler.drain_once())
        await probe.arrived.wait()
        guest = await probe.queue(tasks, room, 3)
        probe.release.set()
    assert guest.result() == "chat"
    await group._drain(app)
    (owner,) = await scene._rows(database, work)
    (aside,) = await scene._rows(database, inputs, inputs.c.event_id == room.events[2].id)
    _evidence(
        "old_timer_before" if before else "old_timer_after",
        status=owner["state"],
        aside=aside["disposition"],
        request_owners=provider.ownership,
        sends=_replies(room),
    )
    assert owner["state"] == "waiting_external"
    assert await scene._rows(database, waits) == [original]
    assert aside["disposition"] == "answered"
    assert _replies(room) == ["还差一份"]


@pytest.mark.parametrize("owned", [True, False], ids=["root", "rootless"])
async def test_scheduled_turn_can_only_yield_a_durable_root(database, tmp_path, monkeypatch, owned):
    case = await setup_run(database, tmp_path, principal="self", mode="silent")
    order = []

    def respond(request):
        control = current_work_control.get()
        if control is None or control.source.origin != "scheduled_automation":
            order.append("guest")
            return "guest"
        if owned and not order:
            order.append("start")
            return group._start("读取安排")
        if "probe" not in order:
            order.append("probe")
            return scene._call("get_schedules", {"id": case.row.id}, "probe")
        order.append("finished")
        return "done"

    case.provider._responder = respond
    case.clock.advance(2)
    gate = DispatchGate(monkeypatch, case.harness, "probe")
    if not owned:
        # An occurrence without a root has no T2, so stop at the same tool's return.
        runner = case.chat.runtime.runner
        execute = runner._execute_tool_batch

        async def pause(*args, **kwargs):
            result = await execute(*args, **kwargs)
            gate.arrived.set()
            await gate.release.wait()
            return result

        monkeypatch.setattr(runner, "_execute_tool_batch", pause)
    async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
        original = tasks.create_task(case.dispatch())
        await gate.arrived.wait()
        user = tasks.create_task(
            case.harness.processor.handle(
                scene._group(case.env, "有人在吗", "guest"), MemorySender()
            )
        )
        await gate.entered.wait()
        gate.release.set()
    assert user.result().reason == "chat"
    first = original.result()
    scheduler = WorkScheduler(case.works, resumer(case).resume, chat_admission_enabled=True)
    await scheduler.drain_once()
    (finished,) = await case.repository.run_history(case.row.id)
    _evidence(
        "schedule" if owned else "rootless",
        order=order,
        first=first.status,
        final=finished.status,
        run=finished.id,
        calls=finished.llm_calls,
    )
    assert first.status is (RunStatus.RUNNING if owned else RunStatus.SUCCEEDED)
    assert finished.id == first.id and finished.status is RunStatus.SUCCEEDED
    assert finished.llm_calls == (3 if owned else 2)
    assert order == (
        ["start", "probe", "guest", "finished"] if owned else ["probe", "finished", "guest"]
    )


# S1: B's signal is durable while A's tool is in flight, with no person queued.
# Failure: A buys a new request before yielding to a ready B, yields to an
# ineligible mailbox, double-runs the effect or gets stranded after B is cancelled.
@pytest.mark.parametrize(
    # A pending mailbox may become eligible without a new ID. Neither input
    # preparation nor an expiring backoff should postpone it to the next tick.
    "case",
    ["ready", "paused", "waiting", "delayed", "cancelled", "cold", "live", "prepared", "retry_due"],
)
async def test_work_mailbox_at_paired_boundary(database, room, monkeypatch, case):
    from sqlalchemy import update

    from yuki.runtime.work_management import manage_work
    from yuki.runtime.work_recovery_schema import recovery

    order = []
    plan = iter(
        [
            group._start("B"),
            scene._call("wait", {"for": [{"seconds": 60}]}, "timer-b"),
            group._start("A"),
            scene._call("send", {"text": "A 核对中"}, "probe"),
        ]
    )

    def respond(request):
        order.append({"at": time.perf_counter(), "owner": provider.ownership[-1]})
        return next(plan, "done")

    provider = scene.ScriptedProvider(respond)
    app = await room.start(provider)
    assert await room.receive(group._qq(1, 10001, " 准备 B", at=True)) == "chat"
    (b,) = await scene._rows(database, work)
    prior = case in {"prepared", "retry_due"}
    if prior:
        assert await app.work_scheduler._waits.deliver_due(time.time() + 61) == 1
        async with database.immediate_session() as writer:
            if case == "prepared":
                await writer.execute(
                    update(inputs).where(inputs.c.work_id == b["id"]).values(ready=False)
                )
            else:
                await writer.execute(
                    update(recovery)
                    .where(recovery.c.work_id == b["id"])
                    .values(not_before=time.time() + 3600)
                )
    gate = DispatchGate(monkeypatch, app, "probe")
    async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
        tasks.create_task(room.receive(group._qq(2, 10001, " 准备 A", at=True)))
        await gate.arrived.wait()
        if case == "live":
            # Run the production selection loop with A still inside the tool.
            # Both turns should continue before its next periodic tick.
            await app.work_scheduler.start()
        before = time.perf_counter()
        if prior:
            async with database.immediate_session() as writer:
                if case == "prepared":
                    await writer.execute(
                        update(inputs).where(inputs.c.work_id == b["id"]).values(ready=True)
                    )
                else:
                    await writer.execute(
                        update(recovery).where(recovery.c.work_id == b["id"]).values(not_before=0)
                    )
        else:
            assert await app.work_scheduler._waits.deliver_due(time.time() + 61) == 1
        (queued,) = await scene._rows(database, work, work.c.id == b["id"])
        assert queued["state"] == "queued" and len(order) == 4
        if case in {"paused", "waiting", "delayed"}:
            async with database.immediate_session() as writer:
                if case == "paused":
                    await manage_work(writer, b["id"], queued["revision"], "pause")
                elif case == "waiting":
                    await writer.execute(
                        update(work).where(work.c.id == b["id"]).values(state="waiting_external")
                    )
                else:
                    await writer.execute(
                        update(recovery)
                        .where(recovery.c.work_id == b["id"])
                        .values(not_before=time.time() + 3600)
                    )
        release = time.perf_counter()
        gate.release.set()
    if case == "live":
        try:
            async with asyncio.timeout(10):
                while len(order) < 6 or app.work_scheduler._in_flight:  # noqa: ASYNC110
                    await asyncio.sleep(0.01)
        finally:
            await app.work_scheduler.close()
    (a,) = await scene._rows(database, work, work.c.goal == "A")
    if case == "cold":
        assert not await app.lifecycle._close_entries(app.lifecycle._entries)
        app = await room.start(provider)
    if case == "cancelled":
        async with database.immediate_session() as writer:
            await manage_work(writer, b["id"], queued["revision"], "cancel")
    for _ in range(3):
        await app.work_scheduler.drain_once()
    final = await scene._rows(database, work)
    labels = {item["id"]: item["goal"] for item in final}
    observed = [labels[item["owner"]] for item in order[4:]]
    _evidence(
        "mailbox-" + case,
        arrival=before,
        release=release,
        requests=order,
        first_exit=a["state"],
        observed=observed,
        sends=_replies(room),
    )
    if case != "live":
        assert a["state"] == (
            "queued" if prior or case in {"ready", "cold", "cancelled"} else "completed"
        )
    assert observed == (["B", "A"] if prior or case in {"ready", "cold", "live"} else ["A"])
    assert _replies(room) == ["A 核对中"]
