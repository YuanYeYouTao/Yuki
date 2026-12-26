"""E2E: a cancelled delegation is not reported as stopped before it has stopped.

Production 2026-12-26: a delegation was cancelled at 14:54:04 while its agent was running a
script. The stop reached that computer at :06 and the script still posted its review at :08.
Yuki had only ``{"state": "cancelled"}`` to go by and told two people that nothing had been
posted.

Failure cases, written before the implementation:

S1  The tool result, or the notice to the parent when somebody else cancelled, says cancelled
    with no word that the stop is unconfirmed, or does not name the step that was running.
S2  The record's own card calls it ended while that turn is still out.
S3  A step that had finished is reported as still running.
S4  A record whose turn is over, or a turn the computer has since confirmed stopped, is
    still called unconfirmed.
S5  Someone whose share was revoked is shown a step that began after the revocation.

The artifact ``test-results/cancel-receipt/result.json`` is byte-identical for identical input.
"""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select, update
from tests.integration.test_agent_edit_copies_e2e import Computer
from tests.integration.test_external_agent_bridge import accepted_work, directory, settled
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_delegation import _delegate

from yuki.external_agents.db_models import AgentOperationModel
from yuki.external_agents.delegation import Delegations, unconfirmed_stop
from yuki.runtime.work_management import manage_work
from yuki.runtime.work_schema_v1 import inputs, work

OUTPUT = Path(__file__).resolve().parents[2] / "test-results" / "cancel-receipt"
FACTS = {}
COMMAND = {"CommandLine": "python3 post_review.py"}


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    OUTPUT.mkdir(parents=True, exist_ok=True)
    (OUTPUT / "result.json").write_text(
        json.dumps(FACTS, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )


def _step(status, *, first=False):
    return {
        "admitted": True,
        "native": {
            "sessionUpdate": "tool_call" if first else "tool_call_update",
            "toolCallId": "run-1",
            "title": "Run run_command",
            "kind": "execute",
            "status": status,
            "rawInput": COMMAND,
        },
    }


@pytest.fixture
async def running(bridge):
    computer = await Computer(bridge).start()
    try:
        instance, session_id = await directory(bridge)
        async with accepted_work(bridge) as control:
            identity, operation = await _delegate(bridge, control, instance, session_id)
            yield bridge, computer, control, identity, operation
    finally:
        await computer.close()


async def _card(bridge, identity):
    async with bridge.database.read_session() as reader:
        return (await Delegations(bridge.database).card(reader, identity))["status_line"]


async def _notice(bridge, parent):
    async with bridge.database.read_session() as reader:
        [payload] = await reader.scalars(
            select(inputs.c.payload_json).where(
                inputs.c.work_id == parent, inputs.c.kind == "subagent"
            )
        )
    return json.loads(json.loads(payload)["text"])


@pytest.mark.parametrize("by", ["parent", "someone_else"])
@pytest.mark.parametrize("step", ["running", "finished"])
async def test_a_cancel_says_what_is_not_confirmed(running, by, step):
    bridge, computer, control, identity, operation = running
    await computer.report(operation.id, _step("in_progress", first=True))
    if step == "finished":
        await computer.report(operation.id, _step("completed"))
    if by == "parent":
        outcome = await control.tool_outcome(
            "manage_task", {"action": "cancel", "id": identity}, "cancel"
        )
        assert outcome.ok, outcome
        told = outcome.data
        assert told["state"] == "cancelled"
    else:
        async with bridge.database.immediate_session() as writer:
            revision = await writer.scalar(select(work.c.revision).where(work.c.id == identity))
            await manage_work(writer, identity, revision, "cancel", reason="not needed")
        told = await _notice(bridge, control.current["id"])
        assert told["state"] == "cancelled" and told["reason"] == "not needed"
    FACTS[f"{by}/{step}"] = {"stop": told["stop"], "card": await _card(bridge, identity)}
    assert told["stop"]["confirmed"] is False
    assert told["stop"].get("running") == (
        {"title": "Run run_command", "input": COMMAND} if step == "running" else None
    )
    assert "已结束" not in FACTS[f"{by}/{step}"]["card"]


async def test_a_turn_that_is_over_is_simply_cancelled(running):
    bridge, computer, control, identity, operation = running
    await computer.report(operation.id, _step("in_progress", first=True))
    async with bridge.database.immediate_session() as writer:
        await writer.execute(
            update(AgentOperationModel)
            .where(AgentOperationModel.id == operation.id)
            .values(result_json=json.dumps({"pending": False, "status": "unknown"}))
        )
    outcome = await control.tool_outcome(
        "manage_task", {"action": "cancel", "id": identity}, "cancel"
    )
    FACTS["turn_over"] = {"told": sorted(outcome.data), "card": await _card(bridge, identity)}
    assert outcome.ok and "stop" not in outcome.data
    assert "已结束" in FACTS["turn_over"]["card"]


async def test_the_card_follows_the_computers_confirmation(running):
    bridge, computer, control, identity, operation = running
    await control.tool_outcome("manage_task", {"action": "cancel", "id": identity}, "cancel")
    before = await _card(bridge, identity)
    await computer.event(operation.id, "completed", {"status": "cancelled"})
    await settled(bridge)
    FACTS["confirmed"] = {"before": before, "after": await _card(bridge, identity)}
    assert "已结束" not in before and "已结束" in FACTS["confirmed"]["after"]


async def test_a_revoked_share_shows_no_later_step(running):
    bridge, computer, _control, identity, operation = running
    revoked = datetime.now(UTC)
    await computer.report(operation.id, _step("in_progress", first=True))
    async with bridge.database.read_session() as reader:
        shown = await unconfirmed_stop(reader, identity, until=revoked)
    FACTS["revoked"] = shown
    assert shown["confirmed"] is False and "running" not in shown
