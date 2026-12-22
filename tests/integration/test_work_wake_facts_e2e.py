"""#922 — a Work woken by someone's direct request is told who already handles it.

Several Works can wait for the next message of one conversation, and a direct
request wakes all of them while its own turn runs. Each of them used to learn
only that the request is "handled elsewhere". In production two Works then ran
the same installer over each other. Waking everyone is right; the wake must
carry what the backend already knows. The model stays free to act.

Failure cases, written before the change (2026-12-22):

* W1 The handler already runs an external command. The observer cannot see it
     and runs the command again.
* W2 The handler has not registered a Work yet. The signal says nothing, or
     claims that nobody handles the request.
* W3 The handler completed, failed or was cancelled after the wake and before
     the observer read it. The signal still shows the state of the wake.
* W4 The observer is the one who needs this message. It gives up because
     somebody else is named, or it no longer sees which message arrived.
* W5 One message wakes three Works. They are told different handlers, or one
     observer names another observer as the handler.
* W6 The message left the readable ledger. Its text is
     attached anyway. A message the observer can already read is repeated.
* W7 In a group the handler belongs to another member. The observer is given
     that member's steps, which get_tasks would not show it.
* W8 The process stops after the observer read the signal. Replaying it wakes
     or acts a second time.
* W9 The handler's state enters the reusable material. Every change of it then
     changes a later wake's cached prefix.
* W10 The request became an aside of a running Work instead of its own Work.
     The observer is told that no Work is registered.

Real processor, waits, scheduler and SQLite. The device is an isolated counter,
the model is scripted and decides only from what its request shows. Artifact:
``test-results/work-wake-facts-922.json`` lists every signal as the observer saw
it, the commands that ran and the paid requests of each Work.
Run: ``uv run pytest -q tests/integration/test_work_wake_facts_e2e.py``.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import update
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_foreground_exec_handover_e2e import Device, complete
from tests.integration.test_work_foreground_e2e import _drain, _reopen
from tests.support.canonical_identity import ensure_person

from yuki.domain.messages import SenderIdentity
from yuki.persistence.database import Database
from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_management import manage_work
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_wait import WorkWaitRepository

REQUEST = "把演示环境升级一下"
COMMAND = "upgrade-demo"
EVIDENCE: dict[str, Any] = {}


@pytest.fixture(scope="module", autouse=True)
def _artifact():
    yield
    path = Path(__file__).resolve().parents[2] / "test-results" / "work-wake-facts-922.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(EVIDENCE, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )


def _signals(request) -> list[dict[str, Any]]:
    return [
        json.loads(message.content.split("\n", 1)[1])
        for message in request.messages
        if (message.content or "").startswith("[Work 信号 ")
    ]


class Room:
    """One conversation with observers that wait for the next message."""

    def __init__(
        self, database, tmp_path, monkeypatch, *, observers=1, group=False, run="running"
    ) -> None:
        self.database, self.tmp_path = database, tmp_path
        self.device = Device(monkeypatch, {COMMAND: [run]})
        self.inbound = scene._group if group else scene._private
        self.goals = [f"observer-{index}" for index in range(observers)]
        self.observers: dict[str, str] = {}
        self.signals: dict[str, list[dict[str, Any]]] = {}
        self.provider = scene.ScriptedProvider(self.respond)
        # What the request's own turn does, and what an observer does on a wake.
        self.handler = [scene._call("run_command", {"command": COMMAND}, "own-run")]
        self.opened = 0

    async def open(self) -> None:
        self.env, self.harness, _, self.settings = await scene._private_scene(
            self.database, self.tmp_path, self.provider, conversation_auto_reply_enabled=False
        )
        for goal in self.goals:
            await self.receive(goal, goal)
        rows = await scene._rows(self.database, work)
        self.observers = {row["id"]: row["goal"] for row in rows}
        assert sorted(self.observers.values()) == self.goals
        # Opening a later observer is itself a message the earlier ones waited for.
        await self.drain()
        rows = await scene._rows(self.database, work)
        assert all(row["state"] == "waiting_user" for row in rows)
        self.signals.clear()

    async def receive(self, text: str, key: str, **changes: Any):
        message = replace(self.inbound(self.env, text, key), **changes)
        return await self.harness.processor.handle(message, MemorySender())

    async def drain(self) -> None:
        await _drain(self.database, self.harness, self.env.router)

    async def tick(self) -> None:
        await WorkWaitRepository(WorkRepository(self.database)).deliver_due(time.time() + 1)

    def respond(self, request) -> Any:
        owner = self.provider.ownership[-1]
        if self.opened < 2 * len(self.goals):
            goal = self.goals[self.opened // 2]
            self.opened += 1
            if self.opened % 2:
                args = {"action": "start", "goal": goal}
                return scene._call("manage_task", args, f"start-{goal}")
            return scene._call("wait", {"for": [{"message": True}]}, f"wait-{goal}")
        if owner in self.observers:
            seen = _signals(request)
            assert seen, "an observer is woken only by its own signal"
            self.signals.setdefault(owner, []).append(seen[-1])
            return self.observe(request, owner, seen[-1])
        if self.handler:
            return self.handler.pop(0)
        if owner is None:
            return "好的。"
        run = self.device.by_command(COMMAND)[0]
        if run["status"] != "running":
            return scene._call("manage_task", {"action": "finish"}, "own-finish")
        return scene._call("wait", {"for": [{"run": run["run_id"]}]}, "own-wait")

    def observe(self, request, owner: str, signal: dict[str, Any]) -> Any:
        """A model that repeats the work unless the wake shows it is being done."""
        name = self.observers[owner]
        if f"again-{name}" in scene._tool_results(request):
            return scene._call("wait", {"for": [{"message": True}]}, f"later-{name}")
        if any(item["handling"] for item in signal.get("requests", ())):
            return scene._call("wait", {"for": [{"message": True}]}, f"later-{name}")
        return scene._call("run_command", {"command": COMMAND}, f"again-{name}")

    async def request(self, key="E", **changes: Any) -> int:
        await self.receive(REQUEST, key, **changes)
        return await scene._event_id(self.database, key)

    def shown_to(self, owner: str) -> Any:
        """The latest request an observer paid for."""
        for request, work_id in zip(
            reversed(self.provider.entered), reversed(self.provider.ownership), strict=True
        ):
            if work_id == owner:
                return request
        raise AssertionError("the observer never ran")

    async def record(self, case: str, event: int) -> list[dict[str, Any]]:
        rows = await scene._rows(self.database, work)
        roles = {row["id"]: self.observers.get(row["id"], "handler") for row in rows}

        def readable(value: Any) -> Any:
            if isinstance(value, dict):
                return {
                    key: readable(item)
                    for key, item in value.items()
                    if key not in {"wait_id", "at", "run_id", "deadline"}
                }
            if isinstance(value, list):
                return [readable(item) for item in value]
            return "E" if value == event else roles.get(value, value)

        EVIDENCE[case] = {
            "signals": {
                self.observers[owner]: readable(items) for owner, items in self.signals.items()
            },
            "executions": dict(self.device.execs),
            "requests": {roles[row["id"]]: row["model_requests"] for row in rows},
            "states": {roles[row["id"]]: row["state"] for row in rows},
        }
        return rows


async def test_running_handler_is_named(database, tmp_path, monkeypatch):
    """W1, W4, W9. The production order: the request's own turn starts first."""
    room = Room(database, tmp_path, monkeypatch)
    await room.open()
    event = await room.request()
    await room.drain()
    rows = await room.record("running", event)
    (observer,) = room.observers
    (handler,) = [row for row in rows if row["id"] != observer]
    assert room.device.execs == {COMMAND: 1}
    (signal,) = room.signals[observer]
    (item,) = signal["requests"]
    assert item["event_id"] == event and "text" not in item
    (shown,) = item["handling"]
    assert shown["work_id"] == handler["id"] and shown["state"] == "waiting_external"
    # The run is on the record, with the identity that reads its result.
    run = room.device.by_command(COMMAND)[0]["run_id"]
    (step,) = [step for step in shown["recent_steps"] if step["tool"] == "run_command"]
    assert step["pending"] is True and step["run_id"] == run
    # The observer may still be the one who waited for these words.
    assert "正是你在等的内容" in signal["observation"]
    assert REQUEST in scene._plain(room.shown_to(observer))

    # W9: a later wake is built without the first wake's facts.
    await complete(database, room.device, run)
    await room.receive("另一件事", "F")
    await room.drain()
    later = room.shown_to(observer)
    (signal,) = _signals(later)
    assert [item["event_id"] for item in signal["requests"]] != [event]
    for message in later.messages:
        content = message.content or ""
        if not content.startswith("[Work 信号 "):
            assert '"handling"' not in content


@pytest.mark.parametrize("state", ["completed", "failed", "cancelled"])
async def test_state_is_read_when_the_signal_is_read(database, tmp_path, monkeypatch, state):
    """W3. The handler ended between the wake and the observer's activation."""
    room = Room(database, tmp_path, monkeypatch, run="done" if state == "completed" else "running")
    await room.open()
    if state == "completed":
        room.handler.append(scene._call("send", {"text": "升级好了。"}, "own-send"))
        room.handler.append(scene._call("manage_task", {"action": "finish"}, "own-finish"))
    if state == "failed":
        args = {"action": "fail", "result": "装不上"}
        room.handler.append(scene._call("manage_task", args, "own-fail"))
    event = await room.request()
    (handler,) = [r for r in await scene._rows(database, work) if r["id"] not in room.observers]
    if state == "cancelled":
        async with database.immediate_session() as writer:
            await manage_work(writer, handler["id"], handler["revision"], "cancel")
    await room.drain()
    await room.record(f"ended/{state}", event)
    (signal,) = room.signals[next(iter(room.observers))]
    ((shown,),) = [item["handling"] for item in signal["requests"]]
    assert shown["work_id"] == handler["id"] and shown["state"] == state
    assert room.device.execs == {COMMAND: 1}


@pytest.mark.parametrize("answered", [False, True])
async def test_handler_without_a_registered_work(database, tmp_path, monkeypatch, answered):
    """W2. Either the observer runs before the turn, or the turn only answered."""
    room = Room(database, tmp_path, monkeypatch)
    await room.open()
    room.handler = [scene._call("send", {"text": "这就看。"}, "own-send"), "done"]
    if not answered:
        match = WorkWaitRepository.match_input

        async def first(self, *args, **kwargs):
            result = await match(self, *args, **kwargs)
            await asyncio.create_task(room.drain())
            return result

        monkeypatch.setattr(WorkWaitRepository, "match_input", first)
    event = await room.request()
    await room.drain()
    await room.record(f"unregistered/answered={answered}", event)
    (signal,) = room.signals[next(iter(room.observers))]
    (item,) = signal["requests"]
    assert item["event_id"] == event
    assert item["handling"] == "由它自己的对话处理，尚未登记任务"
    assert not room.device.execs


async def test_every_observer_sees_the_same_handler(database, tmp_path, monkeypatch):
    """W5. Three Works wait for the same message."""
    room = Room(database, tmp_path, monkeypatch, observers=3)
    await room.open()
    event = await room.request()
    await room.drain()
    await room.drain()
    rows = await room.record("three", event)
    (handler,) = [row for row in rows if row["id"] not in room.observers]
    assert len(room.signals) == 3 and room.device.execs == {COMMAND: 1}
    for signals in room.signals.values():
        ((shown,),) = [item["handling"] for item in signals[0]["requests"]]
        assert shown["work_id"] == handler["id"]


async def test_unreadable_message_has_no_text(database, tmp_path, monkeypatch):
    """W6. The words left the ledger while the observer was queued."""
    room = Room(database, tmp_path, monkeypatch)
    await room.open()
    event = await room.request()
    async with database.immediate_session() as writer:
        await writer.execute(
            update(ChatEventModel)
            .where(ChatEventModel.id == event)
            .values(suppression_status="duplicate")
        )
    await room.drain()
    await room.record("unreadable", event)
    (signal,) = room.signals[next(iter(room.observers))]
    (item,) = signal["requests"]
    assert item["text"] == "原事件正文不可读"
    assert REQUEST not in json.dumps(signal, ensure_ascii=False)


async def test_group_member_sees_no_foreign_steps(database, tmp_path, monkeypatch):
    """W7. Another member's Work is named with the state any directory shows."""
    room = Room(database, tmp_path, monkeypatch, group=True)
    await room.open()
    async with database.immediate_session() as writer:
        other = await ensure_person(writer, "10002")
    event = await room.request(sender=SenderIdentity("10002", nickname="Other"), person_id=other)
    await room.drain()
    rows = await room.record("group", event)
    (handler,) = [row for row in rows if row["id"] not in room.observers]
    (signal,) = room.signals[next(iter(room.observers))]
    ((shown,),) = [item["handling"] for item in signal["requests"]]
    assert shown == {"work_id": handler["id"], "state": "waiting_external"}
    assert room.device.execs == {COMMAND: 1}


async def test_restart_does_not_replay_the_wake(database, tmp_path, monkeypatch):
    """W8. The observer went back to waiting; a new process finds nothing to do."""
    room = Room(database, tmp_path, monkeypatch)
    await room.open()
    event = await room.request()
    await room.drain()
    paid = len(room.provider.entered)
    await room.record("restart", event)
    await database.close()
    reopened = Database(database.url)
    try:
        harness, router = _reopen(reopened, room.settings, room.provider, room.env)
        await WorkWaitRepository(WorkRepository(reopened)).deliver_due()
        await _drain(reopened, harness, router)
        assert len(room.provider.entered) == paid and room.device.execs == {COMMAND: 1}
        rows = await scene._rows(reopened, inputs, inputs.c.kind == "control")
        assert [row["state"] for row in rows] == ["consumed"]
    finally:
        await reopened.close()


async def test_aside_names_the_work_that_took_it(database, tmp_path, monkeypatch):
    """W10. The request visited a Work that was already running."""
    room = Room(database, tmp_path, monkeypatch)
    await room.open()
    await room.receive("先准备升级", "D")
    await room.drain()
    (host,) = [r for r in await scene._rows(database, work) if r["id"] not in room.observers]
    room.signals.clear()
    await complete(database, room.device, room.device.by_command(COMMAND)[0]["run_id"])
    await room.tick()
    # The host is running again when the request arrives; the observer waits.
    # Its paid send is held back, so it reads the request before it finishes.
    room.handler = [scene._call("send", {"text": "快好了。"}, "own-send")]
    number = len(room.provider.entered) + 1
    room.provider.arrived[number] = asyncio.Event()
    room.provider.release[number] = asyncio.Event()
    waking = asyncio.create_task(room.drain())
    try:
        await room.provider.wait(number)
        assert room.provider.ownership[-1] == host["id"]
        event = await room.request()
    finally:
        room.provider.release[number].set()
        await waking
    await room.drain()
    rows = await room.record("aside", event)
    assert len(rows) == 2
    (signal,) = room.signals[next(iter(room.observers))]
    ((shown,),) = [item["handling"] for item in signal["requests"]]
    assert shown["work_id"] == host["id"] and shown["state"] == "completed"
    assert room.device.execs == {COMMAND: 1}
