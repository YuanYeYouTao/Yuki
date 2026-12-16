"""Claude background tasks reach the operation whose turn started them (#843).

Real SDK parsing (``NativeTransport`` feeds raw stream-json ``system/task_*`` frames,
SDK 0.2.172 ``TaskStartedMessage``/``TaskProgressMessage``/``TaskNotificationMessage``/
``TaskUpdatedMessage``); no CLI, no model. Failure cases written before the driver change:

- O1: the four task frames are dropped (only ``session_state_changed`` was read), or
  frames after the turn's result reach nobody because the result cleared the turn's
  operation; a frame carries anything but the nested ``native_task`` keys, or a
  top-level ``status``/``pending`` (the journal would fold it into the operation and a
  nested native ``status`` would read as a lost executor);
- O2/O3: the completed payload has no ``background_tasks``; lists a task already ended
  (``task_notification``, or only ``task_updated`` with a terminal status); omits one
  started and never ended; or says ``running``/``failed`` for it;
- O6: a turn without tasks has no ``background_tasks`` (empty list and unknown would
  read the same) or anything else changes in its completion;
- O7: a task started inside a turn the CLI started by itself is filed under the held
  operation instead of that follow-up, or a later frame moves to another turn;
- O8: after an explicit new prompt on the session, a frame of a task the first prompt
  started goes to the new prompt, or the new prompt's completion lists it;
- O9: a task started after a queued input merged into the running turn goes to the
  queued input instead of the turn's owner, or the queue's earlier receipt is taken
  for the running prompt's result;
- O10: a repeated ``task_started`` or a second terminal frame (``task_updated`` then
  ``task_notification``) moves the task to another operation, or reopens it;
- O13: after its owner is detached, a task's frames reach the next owner of the same
  SDK process (or anyone);
- O19: ``output_file`` or the notification ``summary`` leaves this computer.

Ownership and release review of the #843 candidate, written before any driver change
(artifacts ``test-results/connector-stability/claude-native-<case>.json``: receivers,
dispositions, task IDs and the scripted turn texts only, no descriptions, paths or
session IDs):

- O20: a task started inside a turn nobody owns (an input whose operation was detached
  while still queued in the CLI, taken up after the owner's result: running, no
  operation, no follow-up) is filed under the held owner or a later holder: its start,
  progress or end reaches either, or the next holder's completion lists it. Controls:
  a frame of a task routed earlier keeps its receiver; a task started while the session
  is truly idle goes to the held owner with no execution;
- O21: the same for a turn the CLI started by itself while an input of ours was still
  queued (the turn is nobody's); after that input merges into it
  (``merged_into_unowned_turn``, still the contract) the earlier task reaches neither
  the held owner nor the merged input, and the input's completion does not list it.
  Also when the CLI only reports ``running`` with the input still queued (no turn is
  active yet): a task frame before the input is taken up reaches the previous owner,
  whose turn had ended;
- O22: an input taken up inside a self-started turn the held owner's follow-up already
  owns is reported ``merged_into_unowned_turn``: the input's operation then also
  receives the follow-up's text, requests and result (a request offered to two
  receivers, a result delivered twice), or a task started after the merge is filed
  under the input. Expected: the input gets only its merge receipt
  (``merged_into_running_turn`` naming the self-started execution) and its own
  ``work_finished``; the follow-up keeps the turn, its tasks and its single result;
- O23: once an SDK owner has ended (CLI exit), the driver still holds its tasks'
  descriptions for the driver's lifetime. Control: inside a live owner an ended task
  keeps its route, so a late frame never reaches the next prompt. No time-based
  expiry is the answer.
"""

from __future__ import annotations

import asyncio
import gc
import json
import re
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from test_claude_driver import _driver, _permission, _result, _until_finished

from yuki_agent_connector.drivers import claude as module

Events = asyncio.Queue[tuple[str, dict[str, Any]]]
ALLOWED = {
    "frame",
    "ended",
    "task_id",
    "task_type",
    "tool_use_id",
    "status",
    "description",
    "last_tool_name",
    "usage",
}
USAGE = {"total_tokens": 120, "tool_uses": 3, "duration_ms": 4000}


def frame(session_id: str, subtype: str, task_id: str, **fields: Any) -> dict[str, Any]:
    return {
        "type": "system",
        "subtype": subtype,
        "task_id": task_id,
        "uuid": str(uuid4()),
        "session_id": session_id,
        **fields,
    }


def started(session_id: str, task_id: str, task_type: str, description: str) -> dict[str, Any]:
    return frame(
        session_id,
        "task_started",
        task_id,
        description=description,
        tool_use_id=f"toolu-{task_id}",
        task_type=task_type,
    )


def notified(session_id: str, task_id: str, status: str = "completed") -> dict[str, Any]:
    return frame(
        session_id,
        "task_notification",
        task_id,
        status=status,
        output_file=f"/Users/someone/private/{task_id}.output",
        summary=f"secret summary of {task_id}",
        tool_use_id=f"toolu-{task_id}",
        usage=USAGE,
    )


def progressed(session_id: str, task_id: str) -> dict[str, Any]:
    return frame(
        session_id,
        "task_progress",
        task_id,
        description="Explore the repository",
        usage=USAGE,
        tool_use_id=f"toolu-{task_id}",
        last_tool_name="Grep",
    )


def assistant(session_id: str, text: str) -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "model": "native",
            "content": [{"type": "text", "text": text}],
        },
        "session_id": session_id,
    }


async def next_event(events: Events) -> tuple[str, dict[str, Any]]:
    return await asyncio.wait_for(events.get(), 3)


async def until_text(events: Events, text: str) -> list[tuple[str, dict[str, Any]]]:
    """Every event up to and including the progress carrying ``text`` (a sync point)."""
    seen = []
    while True:
        item = await next_event(events)
        seen.append(item)
        if item[1]["payload"].get("text") == text:
            return seen


def task_events(seen: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    return [value for _, value in seen if "native_task" in value.get("payload", {})]


def native(value: dict[str, Any]) -> dict[str, Any]:
    payload = value["payload"]
    # Only the nested key: a top-level status/pending would be folded by the journal.
    assert set(payload) == {"native_task"}, payload
    assert set(payload["native_task"]) <= ALLOWED, payload
    return dict(payload["native_task"])


@pytest.mark.asyncio
async def test_task_frames_follow_the_turn_that_started_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O1, O2, O3, O10, O19."""
    driver, transports, events = await _driver(tmp_path, monkeypatch)
    try:
        opened = await driver.execute(
            {"id": "owner", "action": "prompt", "arguments": {"prompt": "work"}}
        )
        session_id, turn = opened["session_id"], opened["execution_id"]
        assert (await next_event(events))[1]["payload"]["disposition"] == "started_new_turn"
        transport = transports[0]
        agent = started(session_id, "agent-1", "local_agent", "Explore the repository")
        for item in (
            agent,
            # O10: the same start again (a replayed frame).
            {**agent, "uuid": str(uuid4())},
            started(session_id, "quick-1", "local_bash", "Lint"),
            notified(session_id, "quick-1"),
            started(session_id, "bash-1", "local_bash", "Watch the build"),
            frame(session_id, "task_updated", "bash-1", patch={"status": "running"}),
            assistant(session_id, "in turn"),
        ):
            await transport.incoming.put(item)
        in_turn = await until_text(events, "in turn")
        frames = task_events(in_turn)
        assert [value["operation_id"] for value in frames] == ["owner"] * 6
        assert {value["execution_id"] for value in frames} == {turn}
        assert [native(value) for value in frames] == [
            {
                "frame": "started",
                "task_id": "agent-1",
                "task_type": "local_agent",
                "tool_use_id": "toolu-agent-1",
                "description": "Explore the repository",
            },
            {
                "frame": "started",
                "task_id": "agent-1",
                "task_type": "local_agent",
                "tool_use_id": "toolu-agent-1",
                "description": "Explore the repository",
            },
            {
                "frame": "started",
                "task_id": "quick-1",
                "task_type": "local_bash",
                "tool_use_id": "toolu-quick-1",
                "description": "Lint",
            },
            # O19: no output_file, no summary.
            {
                "frame": "notification",
                "task_id": "quick-1",
                "status": "completed",
                "ended": True,
                "tool_use_id": "toolu-quick-1",
                "usage": USAGE,
            },
            {
                "frame": "started",
                "task_id": "bash-1",
                "task_type": "local_bash",
                "tool_use_id": "toolu-bash-1",
                "description": "Watch the build",
            },
            {"frame": "updated", "task_id": "bash-1", "status": "running"},
        ]
        await transport.incoming.put(_result(session_id, "turn done"))
        kind, completed = await next_event(events)
        assert kind == "completed" and completed["operation_id"] == "owner"
        # O2/O3: started and not seen ending, in start order; quick-1 ended before.
        assert completed["payload"]["background_tasks"] == [
            {
                "task_id": "agent-1",
                "task_type": "local_agent",
                "description": "Explore the repository",
            },
            {"task_id": "bash-1", "task_type": "local_bash", "description": "Watch the build"},
        ]
        assert completed["payload"]["status"] == "completed"
        await _until_finished(events)
        # After the result: frames still reach the operation whose turn started them.
        for item in (
            progressed(session_id, "agent-1"),
            frame(session_id, "task_updated", "agent-1", patch={"status": "killed"}),
            # O10: the notification after a terminal task_updated (SDK: either may come).
            notified(session_id, "agent-1", "stopped"),
        ):
            await transport.incoming.put(item)
        late = [await next_event(events) for _ in range(3)]
        assert [kind for kind, _ in late] == ["progress"] * 3
        assert [value["operation_id"] for _, value in late] == ["owner"] * 3
        assert [native(value) for _, value in late] == [
            {
                "frame": "progress",
                "task_id": "agent-1",
                "tool_use_id": "toolu-agent-1",
                "description": "Explore the repository",
                "last_tool_name": "Grep",
                "usage": USAGE,
            },
            {"frame": "updated", "task_id": "agent-1", "status": "killed", "ended": True},
            {
                "frame": "notification",
                "task_id": "agent-1",
                "status": "stopped",
                "ended": True,
                "tool_use_id": "toolu-agent-1",
                "usage": USAGE,
            },
        ]
        assert "secret" not in repr(late + in_turn) and "private" not in repr(late + in_turn)
        # O6: a turn without new tasks says so with an empty list (the open bash-1
        # belongs to the first prompt's turn, not to this one).
        nothing = await driver.execute(
            {
                "id": "plain",
                "action": "prompt",
                "session_id": session_id,
                "arguments": {"prompt": "plain"},
            }
        )
        assert nothing["status"] == "submitted"
        assert (await next_event(events))[1]["operation_id"] == "plain"
        await transport.incoming.put(_result(session_id, "plain done"))
        kind, plain = await next_event(events)
        assert kind == "completed" and plain["operation_id"] == "plain"
        assert plain["payload"]["background_tasks"] == []
    finally:
        await asyncio.wait_for(driver.stop(), 3)


@pytest.mark.asyncio
async def test_tasks_of_a_self_started_turn_belong_to_its_follow_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O7: the follow-up owns the task, during its turn and after its result."""
    driver, transports, events = await _driver(tmp_path, monkeypatch)
    try:
        opened = await driver.execute(
            {"id": "owner", "action": "prompt", "arguments": {"prompt": "work"}}
        )
        session_id = opened["session_id"]
        await next_event(events)
        transport = transports[0]
        await transport.incoming.put(_result(session_id, "done"))
        await _until_finished(events)
        await transport.incoming.put(
            {
                "type": "system",
                "subtype": "session_state_changed",
                "state": "running",
                "uuid": "self-turn",
                "session_id": session_id,
            }
        )
        kind, woke = await next_event(events)
        assert kind == "progress" and woke["payload"].get("self_started") is True
        await transport.incoming.put(started(session_id, "follow-1", "local_bash", "Re-run"))
        kind, value = await next_event(events)
        assert kind == "progress" and native(value)["task_id"] == "follow-1"
        assert value["operation_id"] is None
        assert value["owner_operation_id"] == "owner"
        assert value["followup_execution"] == value["execution_id"] == "self-turn"
        await transport.incoming.put(_result(session_id, "follow-up done"))
        kind, completed = await next_event(events)
        assert kind == "completed" and completed["followup_execution"] == "self-turn"
        assert completed["payload"]["background_tasks"] == [
            {"task_id": "follow-1", "task_type": "local_bash", "description": "Re-run"}
        ]
        await transport.incoming.put(
            frame(session_id, "task_updated", "follow-1", patch={"status": "completed"})
        )
        kind, late = await next_event(events)
        assert kind == "progress" and late["operation_id"] is None
        assert late["owner_operation_id"] == "owner"
        assert late["followup_execution"] == "self-turn"
        assert native(late) == {
            "frame": "updated",
            "task_id": "follow-1",
            "status": "completed",
            "ended": True,
        }
    finally:
        await asyncio.wait_for(driver.stop(), 3)


@pytest.mark.asyncio
async def test_a_task_started_before_an_explicit_prompt_stays_with_its_operation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O8."""
    driver, transports, events = await _driver(tmp_path, monkeypatch)
    try:
        opened = await driver.execute(
            {"id": "first", "action": "prompt", "arguments": {"prompt": "work"}}
        )
        session_id = opened["session_id"]
        await next_event(events)
        transport = transports[0]
        await transport.incoming.put(started(session_id, "t1", "local_agent", "Review"))
        assert (await next_event(events))[1]["operation_id"] == "first"
        await transport.incoming.put(_result(session_id, "first done"))
        kind, first = await next_event(events)
        assert kind == "completed" and [
            item["task_id"] for item in first["payload"]["background_tasks"]
        ] == ["t1"]
        await _until_finished(events)
        await driver.execute(
            {
                "id": "second",
                "action": "prompt",
                "session_id": session_id,
                "arguments": {"prompt": "continue"},
            }
        )
        kind, taken = await next_event(events)
        assert taken["operation_id"] == "second"
        await transport.incoming.put(progressed(session_id, "t1"))
        await transport.incoming.put(assistant(session_id, "second working"))
        seen = await until_text(events, "second working")
        [moved] = task_events(seen)
        assert moved["operation_id"] == "first"
        await transport.incoming.put(_result(session_id, "second done"))
        kind, second = await next_event(events)
        assert kind == "completed" and second["operation_id"] == "second"
        assert second["payload"]["background_tasks"] == []
    finally:
        await asyncio.wait_for(driver.stop(), 3)


@pytest.mark.asyncio
async def test_a_task_started_after_a_merged_queue_belongs_to_the_turn_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O9."""
    driver, transports, events = await _driver(tmp_path, monkeypatch)
    try:
        opened = await driver.execute(
            {"id": "owner", "action": "prompt", "arguments": {"prompt": "long work"}}
        )
        session_id = opened["session_id"]
        await next_event(events)
        await driver.execute(
            {
                "id": "appender",
                "action": "queue",
                "session_id": session_id,
                "arguments": {"prompt": "also this"},
            }
        )
        kind, merged = await next_event(events)
        # The queue's receipt lands first, on its own operation; the prompt still runs.
        assert kind == "completed" and merged["operation_id"] == "appender"
        assert merged["payload"]["disposition"] == "merged_into_running_turn"
        await _until_finished(events)
        await transports[0].incoming.put(started(session_id, "after-merge", "local_bash", "Test"))
        kind, value = await next_event(events)
        assert kind == "progress" and native(value)["task_id"] == "after-merge"
        assert value["operation_id"] == "owner"
        await transports[0].incoming.put(_result(session_id, "owner done"))
        kind, completed = await next_event(events)
        assert kind == "completed" and completed["operation_id"] == "owner"
        assert [item["task_id"] for item in completed["payload"]["background_tasks"]] == [
            "after-merge"
        ]
    finally:
        await asyncio.wait_for(driver.stop(), 3)


@pytest.mark.asyncio
async def test_frames_of_a_detached_owners_task_reach_nobody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O13: the next owner of the same SDK process never receives them."""
    driver, transports, events = await _driver(tmp_path, monkeypatch)
    try:
        opened = await driver.execute(
            {"id": "a", "action": "prompt", "arguments": {"prompt": "work"}}
        )
        session_id = opened["session_id"]
        await next_event(events)
        transport = transports[0]
        await transport.incoming.put(started(session_id, "a-task", "local_agent", "Audit"))
        assert (await next_event(events))[1]["operation_id"] == "a"
        await transport.incoming.put(_result(session_id, "a done"))
        await _until_finished(events)
        await driver.execute(
            {
                "id": "detach-a",
                "action": "detach",
                "session_id": session_id,
                "arguments": {"operation_id": "a"},
            }
        )
        await driver.execute(
            {
                "id": "b",
                "action": "prompt",
                "session_id": session_id,
                "arguments": {"prompt": "new owner"},
            }
        )
        assert (await next_event(events))[1]["operation_id"] == "b"
        for item in (
            progressed(session_id, "a-task"),
            notified(session_id, "a-task"),
            assistant(session_id, "b working"),
        ):
            await transport.incoming.put(item)
        seen = await until_text(events, "b working")
        assert task_events(seen) == []
        await transport.incoming.put(_result(session_id, "b done"))
        kind, completed = await next_event(events)
        assert kind == "completed" and completed["operation_id"] == "b"
        assert completed["payload"]["background_tasks"] == []
    finally:
        await asyncio.wait_for(driver.stop(), 3)


# O20–O23: every wait below ends on an event that must arrive (a sync frame routed to a
# known receiver); absence is read from the ordered event log, never from a timeout.
QA = Path(__file__).resolve().parents[3] / "test-results" / "connector-stability"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-")
Log = list[tuple[str, dict[str, Any]]]


def _receiver(value: dict[str, Any]) -> str:
    if value.get("operation_id"):
        return str(value["operation_id"])
    if value.get("followup_execution"):
        return f"followup:{value['owner_operation_id']}:{value['followup_execution']}"
    return "nobody"


def _label(execution: str | None) -> str | None:
    # Written inputs are named by random UUIDs; self-started turns by the test.
    return "input" if execution and _UUID.match(execution) else execution


def brief(kind: str, value: dict[str, Any]) -> dict[str, Any]:
    """Receiver and structured facts only: no descriptions, paths or session IDs."""
    payload = value.get("payload") or {}
    item: dict[str, Any] = {
        "kind": kind,
        "to": _receiver(value),
        "execution": _label(value.get("execution_id")),
    }
    for key in ("disposition", "self_started", "native_request_id", "status", "reason", "text"):
        if key in payload:
            item[key] = payload[key]
    if "merged_into_execution" in payload:
        item["merged_into"] = _label(payload["merged_into_execution"])
    if task := payload.get("native_task"):
        item["task"] = f"{task['task_id']}/{task['frame']}"
    if "background_tasks" in payload:
        item["background"] = [entry["task_id"] for entry in payload["background_tasks"]]
    return item


def qa(case: str, log: Log, **facts: Any) -> None:
    QA.mkdir(parents=True, exist_ok=True)
    (QA / f"claude-native-{case}.json").write_text(
        json.dumps({"events": [brief(*item) for item in log], **facts}, indent=2, sort_keys=True)
        + "\n"
    )


async def collect(events: Events, done: Any) -> Log:
    """Every event up to and including the first one ``done`` accepts."""
    seen: Log = []
    while True:
        item = await next_event(events)
        seen.append(item)
        if done(item):
            return seen


def task_is(task_id: str, name: str) -> Any:
    def match(item: tuple[str, dict[str, Any]]) -> bool:
        task = (item[1].get("payload") or {}).get("native_task") or {}
        return task.get("task_id") == task_id and task.get("frame") == name

    return match


def disposed(name: str) -> Any:
    return lambda item: (item[1].get("payload") or {}).get("disposition") == name


def finished(item: tuple[str, dict[str, Any]]) -> bool:
    return item[0] == "work_finished"


def frames_of(seen: list[dict[str, Any]], task_id: str) -> list[dict[str, Any]]:
    return [item for item in seen if item.get("task", "").startswith(f"{task_id}/")]


def running_by_itself(session_id: str, turn: str) -> dict[str, Any]:
    return {
        "type": "system",
        "subtype": "session_state_changed",
        "state": "running",
        "uuid": turn,
        "session_id": session_id,
    }


@pytest.mark.asyncio
async def test_a_task_started_in_a_turn_nobody_owns_reaches_nobody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O20, with the controls: an earlier route is kept, a truly idle frame goes to the holder."""
    driver, transports, events = await _driver(tmp_path, monkeypatch)
    log: Log = []
    try:
        opened = await driver.execute(
            {"id": "owner", "action": "prompt", "arguments": {"prompt": "long work"}}
        )
        session_id, transport = opened["session_id"], transports[0]
        log += await collect(events, disposed("started_new_turn"))
        await transport.incoming.put(started(session_id, "a-early", "local_agent", "Audit"))
        log += await collect(events, task_is("a-early", "started"))
        transport.echo = False
        await driver.execute(
            {
                "id": "appender",
                "action": "queue",
                "session_id": session_id,
                "arguments": {"prompt": "later"},
            }
        )
        await driver.execute(
            {
                "id": "release",
                "action": "detach",
                "session_id": session_id,
                "arguments": {"operation_id": "appender"},
            }
        )
        await transport.incoming.put(_result(session_id, "owner done"))
        log += await collect(events, finished)
        # The CLI takes the detached input up after the owner's result: nobody's turn.
        await transport.take_up()
        for item in (
            started(session_id, "b-task", "local_bash", "Unowned build"),
            progressed(session_id, "b-task"),
            # Sync and control: the owner's earlier task keeps its receiver.
            frame(session_id, "task_updated", "a-early", patch={"status": "running"}),
        ):
            await transport.incoming.put(item)
        log += await collect(events, task_is("a-early", "updated"))
        await transport.incoming.put(_result(session_id, "unowned done"))
        await transport.incoming.put(notified(session_id, "a-early"))
        log += await collect(events, task_is("a-early", "notification"))
        # A new holder of the same SDK owner.
        transport.echo = True
        await driver.execute(
            {
                "id": "holder",
                "action": "prompt",
                "session_id": session_id,
                "arguments": {"prompt": "next"},
            }
        )
        for item in (
            progressed(session_id, "b-task"),
            notified(session_id, "b-task"),
            assistant(session_id, "holder working"),
            _result(session_id, "holder done"),
        ):
            await transport.incoming.put(item)
        log += await collect(events, finished)
        # Control: truly idle, the held owner receives a task between turns.
        await transport.incoming.put(started(session_id, "idle-1", "local_bash", "Between"))
        log += await collect(events, task_is("idle-1", "started"))
    finally:
        qa("unowned-turn", log)
        await asyncio.wait_for(driver.stop(), 3)
    seen = [brief(*item) for item in log]
    assert [item["to"] for item in frames_of(seen, "a-early")] == ["owner"] * 3
    [idle] = frames_of(seen, "idle-1")
    assert idle["to"] == "holder" and idle["execution"] is None
    [holder] = [item for item in seen if item["kind"] == "completed" and item["to"] == "holder"]
    assert holder["background"] == []
    # O20: the unowned turn's task reaches neither the earlier owner nor the new holder.
    assert frames_of(seen, "b-task") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("how", "disposition"),
    [("text", "merged_into_unowned_turn"), ("state", "started_new_turn")],
)
async def test_a_task_of_a_self_started_turn_nobody_owns_reaches_nobody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str, disposition: str
) -> None:
    """O21: the turn is nobody's because an input of ours was still queued.

    ``text``: the CLI's own turn emits text first, the input merges into it. ``state``:
    the CLI only reports ``running``, no turn is active until the input is taken up.
    """
    driver, transports, events = await _driver(tmp_path, monkeypatch)
    log: Log = []
    try:
        opened = await driver.execute(
            {"id": "owner", "action": "prompt", "arguments": {"prompt": "work"}}
        )
        session_id, transport = opened["session_id"], transports[0]
        log += await collect(events, disposed("started_new_turn"))
        await transport.incoming.put(started(session_id, "a-early", "local_agent", "Audit"))
        await transport.incoming.put(_result(session_id, "owner done"))
        log += await collect(events, finished)
        transport.echo = False
        await driver.execute(
            {
                "id": "late-input",
                "action": "queue",
                "session_id": session_id,
                "arguments": {"prompt": "also"},
            }
        )
        for item in (
            # The CLI starts a turn by itself before taking the input up.
            assistant(session_id, "self text")
            if how == "text"
            else running_by_itself(session_id, "own-turn"),
            started(session_id, "u-task", "local_bash", "Unowned rerun"),
            progressed(session_id, "a-early"),  # sync: an earlier route
        ):
            await transport.incoming.put(item)
        log += await collect(events, task_is("a-early", "progress"))
        await transport.take_up()
        for item in (
            progressed(session_id, "u-task"),
            notified(session_id, "u-task"),
            assistant(session_id, "merged working"),
            _result(session_id, "merged done"),
        ):
            await transport.incoming.put(item)
        log += await collect(events, finished)
    finally:
        qa(f"unowned-self-started-{how}", log)
        await asyncio.wait_for(driver.stop(), 3)
    seen = [brief(*item) for item in log]
    assert [item["to"] for item in frames_of(seen, "a-early")] == ["owner"] * 2
    assert [
        item["disposition"] for item in seen if "disposition" in item and item["to"] != "owner"
    ] == [disposition]
    [done] = [item for item in seen if item["kind"] == "completed" and item["to"] == "late-input"]
    assert done["background"] == []
    # O21: the task reaches neither the previous owner nor the input taken up after it.
    assert frames_of(seen, "u-task") == []


@pytest.mark.asyncio
async def test_input_taken_up_inside_a_held_follow_up_gets_only_its_merge_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O22: O7 with O9; the follow-up keeps its turn, tasks, request and result."""
    driver, transports, events = await _driver(tmp_path, monkeypatch)
    log: Log = []
    follow = "followup:owner:self-turn"
    try:
        opened = await driver.execute(
            {"id": "owner", "action": "prompt", "arguments": {"prompt": "work"}}
        )
        session_id, transport = opened["session_id"], transports[0]
        log += await collect(events, disposed("started_new_turn"))
        await transport.incoming.put(_result(session_id, "owner done"))
        log += await collect(events, finished)
        await transport.incoming.put(running_by_itself(session_id, "self-turn"))
        log += await collect(
            events, lambda item: (item[1].get("payload") or {}).get("self_started")
        )
        transport.echo = False
        await driver.execute(
            {
                "id": "appender",
                "action": "queue",
                "session_id": session_id,
                "arguments": {"prompt": "also this"},
            }
        )
        await transport.take_up()
        for item in (
            started(session_id, "f-task", "local_bash", "Re-run"),
            assistant(session_id, "follow working"),
            _permission("f-ask", "make test"),
        ):
            await transport.incoming.put(item)
        asked = await collect(events, lambda item: item[0] == "permission")
        log += asked
        await driver.execute(
            {
                "id": "answer",
                "action": "respond",
                "session_id": session_id,
                "arguments": {
                    "connection_id": asked[-1][1]["payload"]["connection_id"],
                    "permission_id": "f-ask",
                    "option_id": "deny",
                },
            }
        )
        for item in (
            assistant(session_id, "after ask"),
            _result(session_id, "follow-up done"),
            frame(session_id, "task_updated", "f-task", patch={"status": "completed"}),
        ):
            await transport.incoming.put(item)
        log += await collect(events, task_is("f-task", "updated"))
    finally:
        qa("merge-into-held-follow-up", log)
        await asyncio.wait_for(driver.stop(), 3)
    seen = [brief(*item) for item in log]
    # Control: the follow-up still hears its own turn.
    assert [item.get("text") for item in seen if item["to"] == follow and "text" in item] == [
        "follow working",
        "after ask",
        "follow-up done",
    ]
    # O22: the input learns only where it went; the request and result have one receiver.
    assert [
        (item["kind"], item.get("disposition"), item.get("merged_into"))
        for item in seen
        if item["to"] == "appender"
    ] == [
        ("completed", "merged_into_running_turn", "self-turn"),
        ("work_finished", None, None),
    ]
    assert [item["to"] for item in seen if item["kind"] == "permission"] == [follow]
    # Every result after the owner's own first turn, other than the merge receipt.
    [result] = [
        item
        for item in seen
        if item["kind"] == "completed" and item["to"] != "owner" and "disposition" not in item
    ]
    assert result["to"] == follow and result["background"] == ["f-task"]
    assert [item["to"] for item in frames_of(seen, "f-task")] == [follow] * 2


@pytest.mark.asyncio
async def test_an_ended_sdk_owner_keeps_no_task_descriptions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O23, with the live control: an ended task keeps its route while the owner lives."""
    driver, transports, events = await _driver(tmp_path, monkeypatch)
    mark = f"qa-{uuid4()}"
    log: Log = []
    retained: list[str] = []
    try:
        opened = await driver.execute(
            {"id": "owner", "action": "prompt", "arguments": {"prompt": "work"}}
        )
        session_id, transport = opened["session_id"], transports[0]
        log += await collect(events, disposed("started_new_turn"))
        for item in (
            started(session_id, "t-open", "local_bash", f"{mark} serve"),
            started(session_id, "t-done", "local_agent", f"{mark} review"),
            notified(session_id, "t-done"),
            _result(session_id, "owner done"),
        ):
            await transport.incoming.put(item)
        log += await collect(events, finished)
        await driver.execute(
            {
                "id": "next",
                "action": "prompt",
                "session_id": session_id,
                "arguments": {"prompt": "go"},
            }
        )
        for item in (
            frame(session_id, "task_updated", "t-done", patch={"status": "completed"}),
            progressed(session_id, "t-open"),
            assistant(session_id, "next working"),
            _result(session_id, "next done"),
        ):
            await transport.incoming.put(item)
        log += await collect(events, finished)
        serving = driver.sessions[session_id].task
        await transport.close()  # the CLI exits
        await asyncio.wait_for(serving, 3)
        log += await collect(
            events,
            lambda item: (
                (item[1].get("payload") or {}).get("reason") == "native_sdk_connection_lost"
            ),
        )
        gc.collect()
        retained = [
            str(item.description)
            for item in gc.get_objects()
            if isinstance(item, module.NativeTask) and mark in (item.description or "")
        ]
    finally:
        qa("ended-owner-tasks", log, retained_task_descriptions=len(retained))
        await asyncio.wait_for(driver.stop(), 3)
    seen = [brief(*item) for item in log]
    # Control: in the live owner, late frames of ended and open tasks keep their receiver.
    late = {"t-done/updated", "t-open/progress"}
    assert [item["to"] for item in seen if item.get("task") in late] == ["owner", "owner"]
    [following] = [item for item in seen if item["kind"] == "completed" and item["to"] == "next"]
    assert following["background"] == []
    assert any(item.get("reason") == "native_sdk_connection_lost" for item in seen)
    # O23: once the owner ended, none of its task descriptions is kept.
    assert retained == []
