"""What one activation reports when it settles, recovers or meets unready Work input."""

import pytest
from tests.support.work_runner_helpers import case, run, tool

from yuki.domain.messages import ChatResponse
from yuki.llm.base import LLMUnavailableError
from yuki.runtime.activation_outcome import ActivationOutcome, ExitReason, classify_failure
from yuki.runtime.work_repository import WorkConflict


async def _pending_run(probe, run_id):
    """A durable launch receipt whose run still executes for the current Work."""
    control = probe.control
    outcome = {"tool": "terminal_exec", "side_effecting": True, "run_id": run_id, "pending": True}
    key = f"launch:{run_id}"
    await probe.repository.prepare_effect(
        control.lease, control.current["id"], key, "tool", outcome=outcome
    )
    await probe.repository.record_effect(key, "accepted", {"outcome": outcome})


async def test_settlement_reports_this_activation_once(database, tmp_path):
    calls = (
        tool("manage_task", {"action": "finish", "result": "original result"}, "decision"),
        tool("write_fixture", {}, "write"),
    )
    probe = await case(database, tmp_path, [ChatResponse("", 0, tool_calls=calls)])
    control = probe.control
    await run(probe)
    await _pending_run(probe, "still-running")
    await control.settle(pending_inputs=False)
    row = await probe.repository.get(control.current["id"])
    assert control.settled and control.current == row
    assert control.ending == row["state"] == "completed"
    assert control.outcome == ActivationOutcome(
        ExitReason.COMPLETED,
        row["id"],
        None,
        activation_id=control.lease.owner,
        checkpoint_id=control.session.call_key("checkpoint"),
        pending_execution_ids=("still-running",),
        model_requests=1,
        tool_calls=1,
    )
    assert row["model_requests"] == 1 and row["tool_calls"] == 1
    await control.settle(pending_inputs=False)
    assert await probe.repository.get(row["id"]) == row


async def test_failure_recovery_reports_the_failure_and_this_activation(database, tmp_path):
    probe = await case(database, tmp_path, [])
    control = probe.control

    def unavailable(_request):
        raise LLMUnavailableError("provider down")

    probe.provider._responder = unavailable
    result = await run(probe)
    outcome = result.outcome
    row = await probe.repository.get(control.current["id"])
    assert control.settled and control.current == row and outcome is control.outcome
    assert result.work_state == control.ending == row["state"] == "queued"
    assert outcome == ActivationOutcome(
        ExitReason.RETRY,
        row["id"],
        classify_failure(LLMUnavailableError("provider down")),
        activation_id=control.lease.owner,
        checkpoint_id=control.session.call_key("checkpoint"),
        pending_execution_ids=(),
        model_requests=1,
        tool_calls=0,
    )


async def test_cancelled_work_recovers_as_cancelled_without_a_failure(database, tmp_path):
    probe = await case(database, tmp_path, [])
    control = probe.control
    identity = control.current["id"]
    await probe.repository.cancel(control.lease.conversation_id)
    outcome = await control.recover_failure(WorkConflict("work_activation_obsolete"))
    assert control.settled and control.current["id"] == identity
    assert control.ending == control.current["state"] == "cancelled"
    assert outcome == ActivationOutcome(
        ExitReason.CANCELLED,
        identity,
        None,
        activation_id=control.lease.owner,
        checkpoint_id=None,
        pending_execution_ids=(),
        model_requests=0,
        tool_calls=0,
    )


@pytest.mark.parametrize("discarded", [False, True])
async def test_unready_input_ends_the_run_and_settles_as_preparing(database, tmp_path, discarded):
    probe = await case(database, tmp_path, [])
    control = probe.control
    input_id = await probe.repository.enqueue(
        control.lease.conversation_id,
        control.lease.generation,
        "still-preparing",
        kind="message",
        work_id=control.current["id"],
        ready=False,
    )
    result = await run(probe)
    assert result.work_state == "waiting_external" and result.suppress_delivery
    assert result.model_requests == 0 and probe.provider.requests == []
    if discarded:
        # Preparation gave up between the run and settlement: no input remains.
        await probe.repository.discard_input(input_id)
    await control.settle(pending_inputs=bool(await control.pending()))
    row = await probe.repository.get(control.current["id"])
    assert (row["state"], row["reason"]) == (
        ("queued", "input_preparation_cleared")
        if discarded
        else ("waiting_external", "work_input_preparing")
    )
    assert control.ending == row["state"]
