"""A retired manifest preserves original receipts, including lost private responses.

Failure boundary: a child with dispatched but unpersisted output must not buy a
replacement solely due to a changed manifest. A paired old delivery and settled
hashed tool result must remain readable on an otherwise legal fresh chain.
"""

import json

import pytest
from tests.support.work_session import WorkSession, invoke_tool
from tests.unit.test_work_protocol_continuity import _control

from yuki.domain.messages import ChatMessage, ProviderContinuation, ToolCall, ToolFunction
from yuki.runtime.work_journal import JournalUnavailable
from yuki.services.turn_transcript import TurnTranscript


@pytest.mark.parametrize("phase", ["dispatched", "delivery", "delivered"])
async def test_retired_checkpoint_resumes_original_work_without_old_protocol(
    database, tmp_path, phase
):
    control = await _control(database, tmp_path, worker=True)
    before = WorkSession(control, "retired-contract")
    await before.restore(TurnTranscript((ChatMessage("user", "retired private creation text"),)))
    before.transcript.accept(
        ProviderContinuation(
            provider="gemini",
            protocol="gemini",
            payload={
                "contents": [
                    {"role": "model", "parts": [{"thoughtSignature": "retired-signature"}]}
                ]
            },
        )
    )
    before.progress["delivery_plan"] = [{"text": "retired frozen body", "media": []}]
    await before.save(phase)
    await control.repository.checkpoint(control.lease, control.current["id"], None, models=3)
    original = await control.repository.get(control.current["id"])
    if phase == "dispatched":
        with pytest.raises(JournalUnavailable, match="work_response_not_persisted"):
            await before.journal.load(control.lease, original["id"], "retired-contract")
    resumed = WorkSession(control, "current-contract")
    current = TurnTranscript(
        (
            ChatMessage("system", "current contract"),
            ChatMessage("user", "current legal public input"),
        )
    )
    if phase == "dispatched":
        with pytest.raises(JournalUnavailable, match="work_response_not_persisted"):
            await resumed.restore(current)
        assert (await control.repository.get(original["id"]))["model_requests"] == 3
        return
    actual = await resumed.restore(current)
    rendered = repr(actual.request())
    assert "current legal public input" in rendered
    assert "retired-signature" not in rendered and "retired frozen body" not in rendered
    assert actual.chain_id != before.transcript.chain_id
    assert not resumed.pending
    now = await control.repository.get(original["id"])
    for key in (
        "id",
        "source_key",
        "source_json",
        "parent_work_id",
        "goal",
        "model_requests",
        "tool_calls",
        "sent_messages",
    ):
        assert now[key] == original[key]


@pytest.mark.parametrize(
    "name,arguments",
    [("retired_tool", "not current arguments"), ("find_contacts", '{"view":"entries"}')],
)
async def test_retired_long_call_uses_original_hashed_effect_key_without_replay(
    database, tmp_path, name, arguments
):
    control = await _control(database, tmp_path, worker=True)
    before = WorkSession(control, "retired-contract")
    await before.restore(TurnTranscript((ChatMessage("user", "original task"),)))
    call = ToolCall("provider-call-" + "a" * 400, ToolFunction(name, arguments))
    before.transcript.append(ChatMessage("assistant", tool_calls=(call,)))
    executions = 0

    async def original():
        nonlocal executions
        executions += 1
        return json.dumps(
            {"ok": True, "data": {"run_id": "original-external-run", "status": "succeeded"}}
        )

    await invoke_tool(before, call, original, side_effecting=False)
    original_key = before.call_key(call.id)
    assert original_key.startswith("invocation:v1:")
    await before.save("response", (call,))
    resumed = WorkSession(control, "current-contract")
    actual = await resumed.restore(TurnTranscript((ChatMessage("user", "current input"),)))
    rendered = repr(actual.request())
    assert original_key in rendered and "original-external-run" in rendered
    assert not any(
        message.tool_calls or message.role == "tool" for message in actual.request().messages
    )
    assert executions == 1 and not resumed.pending
    assert (await resumed.journal.effect_result(original_key)).find("original-external-run") >= 0
