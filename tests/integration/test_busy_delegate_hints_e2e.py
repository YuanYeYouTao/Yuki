"""What Yuki reads when a busy Agent takes no further text, and when a notification arrived.

Seen in production on 2026-12-22: a second notification brought more requirements for a
delegation that was still running on an ACP Agent, which declares neither queue nor steer.
Four paid requests went into two refusals that point at each other, and the notification's
time was repeated to the user eight hours off.

Failure cases, written before the change:

H1  ``message_task`` to a running delegation whose Agent declares neither queue nor steer:
    the refusal lists native actions no tool offers here (``prompt`` among them), and does
    not say that the way on is ``manage_task resume`` after the round ends.
H2  The Agent declares steer but not queue: the refusal does not name ``mode=steer``.
H3  ``start_subtask`` on the busy session answers "use message_task", which H1 refuses,
    with no word about the Agents that take no text while they run.
H4  The advice is untrue: after the round ends, ``manage_task resume`` does not reach the
    same native session with the new text.
H5  A refused text is registered or dispatched anyway.
H6  An Agent that declares queue is refused, or its text no longer reaches the session.

A steer is not refused here: it controls the original operation, and the device decides.

T1  A notification's time is shown as naive UTC beside a current time in UTC+8.
T2  Near midnight the shown date is the wrong day.

Real TLS device WebSocket, real SQLite and the real Work control tools for H; the real
plugin notification job, Main, Prompt and scheduler for T. The native peer is the bridge
suite's protocol double, the model is scripted and no paid model is called. What each case
read is written to ``test-results/busy-delegate-hints.json``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from tests.integration.test_delegation_resume_parent_e2e import _delegate, _prompt
from tests.integration.test_external_agent_bridge import (
    NativeComputer,
    accepted_work,
    directory,
    settled,
)
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_work_authority_e2e import room as room

from yuki.external_agents.db_models import AgentOperationModel

BASE = ["list", "get", "watch", "prompt", "respond", "cancel", "detach", "scope", "release"]
EVIDENCE: dict[str, Any] = {}


@pytest.fixture(scope="module", autouse=True)
def _artifact():
    yield
    path = Path(__file__).resolve().parents[2] / "test-results" / "busy-delegate-hints.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(EVIDENCE, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )


async def _operations(bridge) -> list[tuple[str, str]]:
    async with bridge.database.read_session() as reader:
        rows = await reader.scalars(
            select(AgentOperationModel).order_by(AgentOperationModel.created_at)
        )
        return [(row.id, row.action) for row in rows]


def _refusal(outcome) -> dict[str, Any]:
    assert not outcome.ok, outcome
    return {"error": outcome.error_code, "message": outcome.public_message}


async def _computer(bridge, *modes: str) -> NativeComputer:
    computer = NativeComputer(bridge)
    computer.capabilities = [*BASE, *modes]
    return await computer.start()


async def test_agent_that_takes_no_text_while_running_names_the_way_on(bridge):
    """H1, H3, H4, H5."""
    computer = await _computer(bridge)
    try:
        instance, session = await directory(bridge)
        async with accepted_work(bridge) as control:
            record, first = await _delegate(bridge, control, instance, session)
            before = await _operations(bridge)
            sent = len(computer.commands)
            refused = await control.tool_outcome(
                "message_task", {"id": record, "text": "再补三项"}, "more-1"
            )
            busy = await control.tool_outcome(
                "start_subtask",
                {"goal": "再补三项", "executor": {"agent": instance}, "session": session},
                "more-2",
            )
            assert await _operations(bridge) == before and len(computer.commands) == sent
            refused, busy = _refusal(refused), _refusal(busy)
            EVIDENCE["neither queue nor steer"] = {"message_task": refused, "start_subtask": busy}
            assert (refused["error"], busy["error"]) == ("unsupported_action", "conflict")
            for answer in (refused, busy):
                assert "manage_task" in answer["message"] and "resume" in answer["message"]
            assert "prompt" not in refused["message"] and "watch" not in refused["message"]
            assert record in busy["message"]

            # The way on is real: the same native session takes the text in its next round.
            await computer.event(first.id, "completed", {"status": "completed", "text": "1"})
            resumed = await control.tool_outcome(
                "manage_task", {"action": "resume", "id": record, "text": "再补三项"}, "more-3"
            )
            assert resumed.ok, resumed
            await settled(bridge)
            second = await _prompt(bridge, record, skip=[first.id])
            assert second.session_id == first.session_id
            assert json.loads(second.command_json)["arguments"]["prompt"] == "再补三项"
    finally:
        await computer.close()


@pytest.mark.parametrize("declared", ["steer", "queue"])
async def test_text_goes_the_way_the_agent_declares(bridge, declared):
    """H2 and H6."""
    computer = await _computer(bridge, declared)
    try:
        instance, session = await directory(bridge)
        async with accepted_work(bridge) as control:
            record, _ = await _delegate(bridge, control, instance, session)
            if declared == "steer":
                refused = await control.tool_outcome(
                    "message_task", {"id": record, "text": "再补三项"}, "more-1"
                )
                refused = EVIDENCE["steer only"] = _refusal(refused)
                assert refused["error"] == "unsupported_action"
                assert "mode=steer" in refused["message"]
            taken = await control.tool_outcome(
                "message_task", {"id": record, "text": "再补三项", "mode": declared}, "more-2"
            )
            assert taken.ok, taken
            await settled(bridge)
            assert computer.commands[-1]["action"] == declared
    finally:
        await computer.close()


@pytest.mark.parametrize(
    ("happened", "shown"),
    [
        (datetime(2026, 12, 22, 18, 24, 5, tzinfo=UTC), "2026-12-23T02:24:05+08:00"),
        (datetime(2026, 12, 22, 3, 0, 0, tzinfo=UTC), "2026-12-22T11:00:00+08:00"),
    ],
    ids=["next-day", "same-day"],
)
async def test_notification_time_is_shown_in_the_users_timezone(room, happened, shown):
    """T1 and T2."""
    room.published_at = happened
    room.script = lambda _request: "知道了"
    await room.notify("owner")
    texts = [
        message.content
        for _, request in room.requests
        for message in request.messages
        if message.role == "user" and "External event wakeup\n" in str(message.content)
    ]
    assert texts
    payload = json.loads(texts[0].split("External event wakeup\n", 1)[1])
    EVIDENCE[f"notification at {happened.isoformat()}"] = payload
    assert payload["occurred_at"] == shown
