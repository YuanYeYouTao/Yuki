"""E2E: an agent's edit is kept as the edit, not as two copies of the whole file.

Production 2026-12-25/26: a coding agent reported 3,412 edits. Each event held both full
texts of the file next to the edit itself: 346 of the 380 MB stored in two days, up to
520 KB for a 1.5 KB change, and nothing reads them.

Failure cases, written before the implementation:

K1  The stored event still holds the full texts, before or after the edit.
K2  What was changed is lost: the edit, the path, the title, the status, or its place on
    the timeline.
K3  An agent that reports nothing but the two texts loses its only record of the edit.
K4  An event stored in full before the upgrade and sent again after it (its
    acknowledgement was lost) is refused as a different fact, so the computer sends it
    for ever; the same for one already stored without the copies. A different fact under
    the same ID is accepted.

The artifact ``test-results/agent-edit-copies/result.json`` is byte-identical for
identical input.
"""

import asyncio
import copy
import json
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select, update
from tests.integration.test_external_agent_bridge import NativeComputer, accepted_work, directory
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_delegation import _delegate

from yuki.external_agents.db_models import AgentEventModel
from yuki.external_agents.delegation import Delegations
from yuki.external_agents.repository import encode

RESULTS = Path(__file__).resolve().parents[2] / "test-results" / "agent-edit-copies"
FILE = "行 line\n" * 20_000
EDIT = {"Path": "/work/a.md", "Target": "old words", "Replacement": "new words"}


def _edit(*, raw: dict | None) -> dict:
    return {
        "admitted": True,
        "native": {
            "sessionUpdate": "tool_call_update",
            "toolCallId": "edit-1",
            "title": "Edit a.md",
            "status": "completed",
            "content": [
                {
                    "type": "diff",
                    "path": "/work/a.md",
                    "oldText": FILE + "old words",
                    "newText": FILE + "new words",
                },
                {"type": "content", "content": {"type": "text", "text": "1 replacement"}},
            ],
            **({"rawInput": raw} if raw is not None else {}),
        },
    }


class Computer(NativeComputer):
    """Reports as the connector does: the operation's state never repeats the native frame."""

    async def report(self, operation_id: str, payload: dict) -> dict:
        self.sequence += 1
        event = {
            "type": "event",
            "event_id": str(uuid4()),
            "instance_id": self.local_id,
            "operation_id": operation_id,
            "session_id": self.native_session,
            "execution_id": self.native_execution,
            "kind": "progress",
            "payload": payload,
            "sequence": self.sequence,
            "operation_state": {
                "admitted": True,
                "pending": True,
                "status": "running",
                "session_id": self.native_session,
                "execution_id": self.native_execution,
                "state_sequence": self.sequence,
            },
        }
        await self.socket.send(json.dumps(event))
        async with asyncio.timeout(5):
            assert await self.acknowledged.get() == event["event_id"]
        return event


async def _stored(bridge, event_id: str) -> dict:
    async with bridge.database.read_session() as reader:
        return json.loads(
            await reader.scalar(
                select(AgentEventModel.payload_json).where(AgentEventModel.event_id == event_id)
            )
        )


async def test_an_edit_is_stored_without_the_copies_of_the_file(bridge):
    computer = await Computer(bridge).start()
    try:
        instance, session_id = await directory(bridge)
        async with accepted_work(bridge) as control:
            identity, operation = await _delegate(bridge, control, instance, session_id)
            sent = await computer.report(operation.id, _edit(raw=EDIT))
            only = await computer.report(operation.id, _edit(raw=None))
            async with bridge.database.read_session() as reader:
                timeline = await Delegations(bridge.database).timeline(reader, identity, None, 20)
    finally:
        await computer.close()
    stored = await _stored(bridge, sent["event_id"])
    kept = copy.deepcopy(sent)
    for name in ("oldText", "newText"):
        del kept["payload"]["native"]["content"][0][name]
    observed = {
        "sent_characters": len(encode(sent)),
        "stored_characters": len(encode(stored)),
        "only_the_copies_are_gone": stored == kept,
        "sole_record_untouched": await _stored(bridge, only["event_id"]) == only,
        "on_the_timeline": sum(
            "Edit a.md" in json.dumps(item, ensure_ascii=False) for item in timeline["events"]
        ),
    }
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / "result.json").write_text(
        json.dumps(
            {
                key: value
                for key, value in observed.items()
                if key not in {"sent_characters", "stored_characters"}
            }
            | {"edit_kept": stored["payload"]["native"]["rawInput"], "file_characters": len(FILE)},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    assert observed["stored_characters"] < 2_000 < observed["sent_characters"]
    assert observed["only_the_copies_are_gone"] and observed["sole_record_untouched"]
    assert observed["on_the_timeline"] == 2


@pytest.mark.parametrize("before", ["in_full", "without_copies"])
async def test_the_same_edit_sent_again_is_the_same_fact(bridge, before):
    computer = await Computer(bridge).start()
    try:
        instance, session_id = await directory(bridge)
        async with accepted_work(bridge) as control:
            _identity, operation = await _delegate(bridge, control, instance, session_id)
            sent = await computer.report(operation.id, _edit(raw=EDIT))
            if before == "in_full":
                async with bridge.database.immediate_session() as writer:
                    await writer.execute(
                        update(AgentEventModel)
                        .where(AgentEventModel.event_id == sent["event_id"])
                        .values(payload_json=encode(sent))
                    )
            await bridge.service.receive_events(bridge.device["device_id"], [copy.deepcopy(sent)])
            other = copy.deepcopy(sent)
            other["payload"]["native"]["rawInput"]["Replacement"] = "something else"
            with pytest.raises(ValueError, match="external_agent_event_conflict"):
                await bridge.service.receive_events(bridge.device["device_id"], [other])
    finally:
        await computer.close()
