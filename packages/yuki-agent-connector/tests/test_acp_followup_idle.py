"""ACP: out-of-turn background continuation must not leave an idle session running.

ACP v1 reports no end of an agent-initiated turn (background task notification,
timer wakeup, subagent wakeup). Failure cases written before the fix:

- I1: out-of-turn ``agent_message_chunk``, ``tool_call``, ``tool_call_update``,
  ``plan``, or ``usage_update`` after a prompt ends opens a ``running`` followup
  (``session.followup`` stays set / emits ``followup_execution``), instead of
  recording progress under the held owner without marking the session running;
- I2: an out-of-turn ``session/request_permission`` auto-approved by the held
  delegation's scope opens a ``running`` followup instead of auto-approving and
  leaving ``session.followup`` unset;
- I3: an out-of-turn client callback (``fs/write_text_file`` / ``terminal/create``)
  refused by scope opens a ``running`` followup instead of only logging the refusal;
- I4: an out-of-turn ``session/request_permission`` outside scope does not reach the
  held owner as a full (non-unowned) permission request, or after it is answered
  ``session.followup`` stays open and ``pending: True`` instead of closing cleanly
  with ``status: "completed"``;
- I5: two sequential out-of-turn permission requests outside scope fail on the second
  request or leave ``session.followup`` open after both are answered;
- I6: after ``detach`` of the finished owner, a late out-of-turn permission request
  is attributed to the owner instead of becoming unowned (``deny_only``);
- I7: a continuous session ``watch`` stops receiving out-of-turn tool progress when
  no followup is created.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
import test_acp_phase2 as acp

FULL_SCOPE: dict[str, Any] = {"write_paths": ["/"], "network": True, "commands": ["*"]}


def _drain(events: asyncio.Queue[tuple[str, dict[str, Any]]]) -> list[tuple[str, dict[str, Any]]]:
    items: list[tuple[str, dict[str, Any]]] = []
    while not events.empty():
        items.append(events.get_nowait())
    return items


@pytest.mark.asyncio
async def test_i1_out_of_turn_updates_never_open_a_running_followup(tmp_path: Path) -> None:
    driver, events, _ = await acp.started(tmp_path)
    script = {
        "during": [{"say": "first turn done"}],
        "after": [
            {"tool": {"toolCallId": "bg-1", "title": "bg cmd", "kind": "execute"}},
            {
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "bg-1",
                    "status": "completed",
                }
            },
            {"update": {"sessionUpdate": "plan", "entries": []}},
            {"say": "background summary"},
            {"update": {"sessionUpdate": "usage_update", "used": 100, "size": 1000}},
        ],
    }
    try:
        started = await driver.execute(acp.prompt("owner", script))
        session_id = started["session_id"]
        await acp.until(events, lambda kind, value: kind == "work_finished")
        _, usage = await acp.until(
            events,
            lambda kind, value: (
                kind == "progress"
                and value["payload"].get("native", {}).get("sessionUpdate") == "usage_update"
            ),
        )
        assert usage["operation_id"] == "owner"
        assert "followup_execution" not in usage
        assert driver.sessions[session_id].followup is None
        seen = [usage, *(value for _, value in _drain(events))]
        assert all("followup_execution" not in item for item in seen)
        state = await driver.execute({"id": "check", "action": "get", "session_id": session_id})
        assert state["status"] == "completed" and state["pending"] is False
    finally:
        await driver.stop()


@pytest.mark.asyncio
async def test_i2_out_of_turn_auto_approved_permission_leaves_no_running_followup(
    tmp_path: Path,
) -> None:
    driver, events, trace = await acp.started(tmp_path)
    script = {
        "during": [{"say": "done"}],
        "after": [
            acp.permission("bg-exec", "execute", raw={"command": "echo hi"}),
            {"say": "bg finished"},
        ],
    }
    try:
        started = await driver.execute(acp.prompt("owner", script, scope=FULL_SCOPE))
        session_id = started["session_id"]
        await acp.until(events, lambda kind, value: kind == "work_finished")
        _, approved = await acp.until(
            events,
            lambda kind, value: (
                kind == "progress" and "permission_auto_approved" in value["payload"]
            ),
        )
        assert approved["operation_id"] == "owner"
        assert "followup_execution" not in approved
        [row] = await acp.traced_until(trace, "session/request_permission")
        assert row["outcome"] == {"outcome": "selected", "optionId": "allow"}
        await asyncio.sleep(0.05)
        assert driver.sessions[session_id].followup is None
    finally:
        await driver.stop()


@pytest.mark.asyncio
async def test_i3_out_of_turn_scope_refused_callback_opens_no_followup(tmp_path: Path) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-outside.txt"
    driver, events, trace = await acp.started(tmp_path, FAKE_ACP_MODES="default,auto")
    script = {
        "during": [{"say": "done"}],
        "after": [{"write": str(outside)}],
    }
    try:
        started = await driver.execute(
            acp.prompt("owner", script, scope={"write_paths": [str(tmp_path)]})
        )
        session_id = started["session_id"]
        await acp.until(events, lambda kind, value: kind == "work_finished")
        _, refused = await acp.until(
            events,
            lambda kind, value: (
                kind == "progress" and value["payload"].get("scope_refused") == "fs/write_text_file"
            ),
        )
        assert refused["operation_id"] == "owner"
        assert "followup_execution" not in refused
        [row] = await acp.traced_until(trace, "fs/write_text_file")
        assert row["error"] is True
        assert driver.sessions[session_id].followup is None
    finally:
        await driver.stop()


@pytest.mark.asyncio
async def test_i4_i5_out_of_turn_permissions_open_for_wait_and_close_once_answered(
    tmp_path: Path,
) -> None:
    driver, events, trace = await acp.started(tmp_path)
    script = {
        "during": [{"say": "done"}],
        "after": [
            {"tool": {"toolCallId": "bg-1", "title": "bg", "kind": "execute"}},
            acp.permission("bg-wait-1", "execute", raw={"command": "make one"}),
            acp.permission("bg-wait-2", "execute", raw={"command": "make two"}),
            {"say": "all background done"},
        ],
    }
    try:
        started = await driver.execute(acp.prompt("owner", script))
        session_id = started["session_id"]
        await acp.until(events, lambda kind, value: kind == "work_finished")

        # First tool_call arrives before permission: recorded on owner, no followup yet.
        _, tool_progress = await acp.until(
            events,
            lambda kind, value: (
                kind == "progress"
                and value["payload"].get("native", {}).get("toolCallId") == "bg-1"
            ),
        )
        assert tool_progress["operation_id"] == "owner"
        assert "followup_execution" not in tool_progress

        followups_seen: list[str] = []
        for expected_tool in ("bg-wait-1", "bg-wait-2"):
            _, waiting = await acp.until(events, lambda kind, value: kind == "permission")
            assert waiting["owner_operation_id"] == "owner"
            followup = waiting["followup_execution"]
            assert followup and waiting["execution_id"] == followup
            assert waiting["payload"].get("unowned") is not True
            assert waiting["payload"]["tool"]["toolCallId"] == expected_tool
            followups_seen.append(followup)

            answered = await driver.execute(
                {
                    "id": f"answer-{expected_tool}",
                    "action": "respond",
                    "session_id": session_id,
                    "execution_id": followup,
                    "arguments": {
                        "operation_id": f"followup:owner:{followup}",
                        "owner_operation_id": "owner",
                        "connection_id": driver.owner,
                        "permission_id": waiting["payload"]["permission_id"],
                        "option_id": "allow",
                    },
                }
            )
            assert answered["execution_id"] == followup
            _, ended = await acp.until(
                events,
                lambda kind, value, expected=followup: (
                    kind == "completed" and value.get("followup_execution") == expected
                ),
            )
            assert ended["payload"]["status"] == "completed"
            assert ended["payload"]["pending"] is False
            assert ended["payload"]["reason"] == "native_turn_end_not_reported"

        assert len(set(followups_seen)) == 2
        await asyncio.sleep(0.05)
        assert driver.sessions[session_id].followup is None
        rows = await acp.traced_until(trace, "session/request_permission", count=2)
        assert [row["tool"] for row in rows] == ["bg-wait-1", "bg-wait-2"]
        assert all(row["outcome"] == {"outcome": "selected", "optionId": "allow"} for row in rows)
    finally:
        await driver.stop()


@pytest.mark.asyncio
async def test_i6_detached_owner_keeps_late_out_of_turn_permission_unowned(
    tmp_path: Path,
) -> None:
    gate = tmp_path / "go"
    driver, events, _ = await acp.started(tmp_path)
    script = {
        "during": [{"say": "done"}],
        "after": [
            {"wait": str(gate)},
            acp.permission("late-wait", "execute", raw={"command": "make"}),
        ],
    }
    try:
        started = await driver.execute(acp.prompt("owner", script))
        session_id = started["session_id"]
        await acp.until(events, lambda kind, value: kind == "work_finished")
        await driver.execute(
            {
                "id": "detach",
                "action": "detach",
                "session_id": session_id,
                "arguments": {"operation_id": "owner"},
            }
        )
        gate.write_text("go")
        _, waiting = await acp.until(events, lambda kind, value: kind == "permission")
        assert waiting["operation_id"] is None
        assert "owner_operation_id" not in waiting
        assert waiting["payload"]["unowned"] is True
        await driver.execute(
            {
                "id": "deny",
                "action": "respond",
                "session_id": session_id,
                "arguments": {
                    "connection_id": driver.owner,
                    "permission_id": waiting["payload"]["permission_id"],
                    "option_id": "deny",
                },
            }
        )
    finally:
        await driver.stop()


@pytest.mark.asyncio
async def test_i7_session_watch_receives_out_of_turn_progress_without_followup(
    tmp_path: Path,
) -> None:
    gate = tmp_path / "go"
    driver, events, _ = await acp.started(tmp_path)
    script = {
        "during": [{"say": "done"}],
        "after": [
            {"wait": str(gate)},
            {"tool": {"toolCallId": "watched-bg", "title": "bg", "kind": "execute"}},
        ],
    }
    try:
        started = await driver.execute(acp.prompt("owner", script))
        session_id = started["session_id"]
        await acp.until(events, lambda kind, value: kind == "work_finished")
        await driver.execute(
            {
                "id": "watch-session",
                "action": "watch",
                "session_id": session_id,
                "observation_scope": "session",
                "arguments": {"observation": "observe"},
            }
        )
        gate.write_text("go")
        _, watched = await acp.until(
            events,
            lambda kind, value: kind == "progress" and value.get("operation_id") == "watch-session",
        )
        assert watched["payload"]["native"]["toolCallId"] == "watched-bg"
        assert driver.sessions[session_id].followup is None
    finally:
        await driver.stop()
