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
- O20: the CLI starts a turn by itself while an input of ours is still queued (the
  turn has no owner): a task it starts before that input is taken up is filed under
  the previous owner, whose turn had ended;
- O13: after its owner is detached, a task's frames reach the next owner of the same
  SDK process (or anyone);
- O19: ``output_file`` or the notification ``summary`` leaves this computer.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from test_claude_driver import _driver, _result, _until_finished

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


@pytest.mark.asyncio
async def test_a_task_of_an_ownerless_turn_reaches_no_previous_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O20."""
    driver, transports, events = await _driver(tmp_path, monkeypatch)
    try:
        opened = await driver.execute(
            {"id": "x", "action": "prompt", "arguments": {"prompt": "work"}}
        )
        session_id = opened["session_id"]
        await next_event(events)
        transport = transports[0]
        await transport.incoming.put(_result(session_id, "x done"))
        await _until_finished(events)
        transport.echo = False
        await driver.execute(
            {
                "id": "y",
                "action": "prompt",
                "session_id": session_id,
                "arguments": {"prompt": "next"},
            }
        )
        # The CLI starts a turn by itself before taking up y.
        await transport.incoming.put(
            {
                "type": "system",
                "subtype": "session_state_changed",
                "state": "running",
                "uuid": "own-turn",
                "session_id": session_id,
            }
        )
        await transport.incoming.put(started(session_id, "early", "local_bash", "Early"))
        # y is taken up into that turn; its text is the sync point.
        await transport.take_up()
        await transport.incoming.put(assistant(session_id, "y working"))
        seen = await until_text(events, "y working")
        assert task_events(seen) == [], seen
        assert {value["operation_id"] for _, value in seen} == {"y"}, seen
    finally:
        await asyncio.wait_for(driver.stop(), 3)
