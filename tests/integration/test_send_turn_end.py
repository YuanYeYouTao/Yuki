"""#886: after speaking, ending the turn needs no send; an empty send says exactly that.

Failure cases written before the change:

1. After a confirmed send, an empty ``send({})`` or ``send(text="  ")`` is answered with
   "give the content to send" (the observed Gemini path), pushing the model to produce
   another message instead of ending; the refusal does not say that nothing was sent.
2. The fix lets an empty send reach the platform, records a receipt, or turns it into a
   success that a model can learn to use as an end marker.
3. Pure file and pure sticker sends (no text) are refused as empty.
4. A non-empty final text is delivered or inferred as speech (no auto send), or a turn
   without any send is treated as a failure.
5. The static speech contract still has no plain "end without send once done" rule, or
   keeps the duplicated final-text explanation.
6. Extra model requests: the scripted turn needs more requests than its own calls.

The turn runs through the real Main loop, tool kernel and SocialService on the real
SnowLuma operations with a recording OneBot Bot. Evidence:
test-results/tool-result-delivery/<nodeid hash>/evidence.json.
"""

import json

from sqlalchemy import func, select
from tests.integration.test_social_query_delivery import request_evidence
from tests.support.automation_unified_delivery_helpers import sent, setup_run
from tests.support.sticker_delivery import make_delivery
from tests.support.workspace_snapshots import snapshot_bytes
from tests.unit.test_history_dispatch_ownership import _tool

from yuki.prompting.contracts import _CORE_START
from yuki.services.main_agent_contract import MainAgentContract
from yuki.social.db_models import SocialEmojiIntentModel, SocialOperationModel
from yuki.workspace.short_state import ShortState


async def test_empty_send_after_speaking_ends_without_another_message(
    database, tmp_path, tool_delivery_evidence
):
    _, evidence = tool_delivery_evidence
    case = await setup_run(database, tmp_path, mode="silent")
    env = case.env
    case.chat.runtime.runner.main_contract = MainAgentContract(case.chat, ShortState(env.store))
    make_delivery(env)
    document = snapshot_bytes(env.store, "notes.txt", b"plain file")["artifact_id"]
    plan = [
        ("spoken", {"text": "好耶，辛苦啦"}),
        ("empty_object", {}),
        ("blank_text", {"text": "   "}),
        ("file_only", {"file": {"artifact_id": document}}),
        ("sticker_only", {"sticker": {"goal": "开心"}}),
    ]
    replies: dict[str, dict] = {}
    evidence.update(plan=plan, replies=replies)

    def respond(request):
        evidence.setdefault("requests", []).append(request_evidence(request))
        index = len(case.provider.requests) - 1
        if index:
            replies[plan[index - 1][0]] = json.loads(request.messages[-1].content)
        if index == len(plan):
            return "INTERNAL_FINAL_TEXT_MUST_NOT_DELIVER"
        name, arguments = plan[index]
        return _tool("send", arguments, f"turn-end-{name}")

    case.provider._responder = respond
    case.clock.advance(2)
    result = await case.dispatch()
    evidence["run"] = {"id": result.id, "status": str(result.status)}
    evidence["gateway_calls"] = [action for action, _ in env.bot.calls]
    assert result.status.value == "succeeded"
    # 6: one request per scripted call plus the final answer; nothing added.
    assert len(case.provider.requests) == len(plan) + 1
    assert replies["spoken"]["status"] == "succeeded"
    # 1/2: empty sends say nothing was sent and how to end, and reach no platform.
    for name in ("empty_object", "blank_text"):
        refused = replies[name]
        assert refused["ok"] is False, refused
        assert "未发送" in refused["message"] and "直接结束" in refused["message"], refused
        assert "给出实际要发送的内容" not in refused["message"]
    async with database.read_session() as session:
        operations = await session.scalar(select(func.count()).select_from(SocialOperationModel))
        intents = await session.scalar(select(func.count()).select_from(SocialEmojiIntentModel))
    evidence["counts"] = {"operations": operations, "intents": intents}
    # 3: pure file and pure sticker are real sends.
    assert replies["file_only"]["status"] == "succeeded", replies["file_only"]
    assert replies["sticker_only"]["sticker"]["status"] == "accepted", replies["sticker_only"]
    assert intents == 1
    # 2/4: exactly the text and the file reached the platform; the final text did not.
    texts = [
        "".join(
            item["data"].get("text", "") for item in params["message"] if item["type"] == "text"
        )
        for params in sent(env)
    ]
    assert texts == ["好耶，辛苦啦"]
    assert [action for action, _ in env.bot.calls].count("upload_group_file") == 1
    assert not any("INTERNAL_FINAL_TEXT" in json.dumps(params) for _, params in env.bot.calls)
    # 5: the static contract states the end rule once.
    system = evidence["requests"][0][0]["content"]
    assert "说完或无需回应时直接结束，不再调用 send" in _CORE_START
    assert "说完或无需回应时直接结束，不再调用 send" in system
    assert _CORE_START.count("不会发出去") == 1
    assert "不会自动作为聊天消息" not in _CORE_START
