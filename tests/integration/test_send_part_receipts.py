"""#876: send and its receipt query name each planned part, its kind and its own state.

Failure cases written before the change:

1. File first, its platform call loses the answer, the caption never leaves (the observed
   case): the model sees one ``unknown`` status and cannot tell that the file is the
   unconfirmed part and the caption was never dispatched, so it sends the whole thing again.
2. The immediate send result and ``read_chat(target.operation_id)`` describe the same
   parts differently (keys, order, states), or only one of them shows kinds.
3. Text first, picture explicitly rejected: the failed picture is reported as unknown or
   delivered, or the confirmed text is reported as unconfirmed.
4. Split text loses the answer mid-way: parts after the unknown one are reported as
   failed or unknown instead of not dispatched, or the unknown one as failed.
5. A PREPARED or absent child (never handed to the platform) reads as unknown.
6. The original account goes offline mid-sequence: the confirmed part is lost from the
   view, or the remaining parts read as anything but not dispatched.
7. The asynchronous sticker's own outcome is merged into, or overwrites, the text parts;
   or it cannot be checked later from the original operation.
8. After a restart (fresh router, no connection) the receipt query loses part states.
9. Any view copies chat text (``delivered_text``) or a physical send is repeated.

The send calls run through the real Main loop, tool kernel and SocialService on the
real SnowLuma operations with a recording, fault-injecting OneBot Bot. Evidence:
test-results/tool-result-delivery/<nodeid hash>/evidence.json (physical calls, raw
receipts and both model views).
"""

import asyncio
import io
import json

import pytest
from nonebot.adapters.onebot.v11 import ActionFailed
from PIL import Image
from sqlalchemy import select
from tests.integration.test_social_query_delivery import request_evidence
from tests.support.automation_unified_delivery_helpers import setup_run
from tests.support.sticker_delivery import make_delivery
from tests.support.workspace_snapshots import snapshot_bytes
from tests.unit.test_history_dispatch_ownership import _tool

from yuki.gateway.providers import builtin_provider_catalog
from yuki.gateway.registry import GatewayConnectionRegistry
from yuki.gateway.social import TransportEffectError
from yuki.identity.routing import PresenceRouter
from yuki.services.main_agent_contract import MainAgentContract
from yuki.social.db_models import SocialOperationModel
from yuki.social.history import read_history
from yuki.social.service import SocialContext
from yuki.workspace.short_state import ShortState


def _png() -> bytes:
    stream = io.BytesIO()
    Image.new("RGB", (4, 4), "blue").save(stream, format="PNG")
    return stream.getvalue()


def _texts(params):
    return "".join(
        item["data"].get("text", "") for item in params.get("message", ()) if item["type"] == "text"
    )


async def test_send_parts_name_kind_and_state_in_result_and_query(
    database, tmp_path, tool_delivery_evidence, monkeypatch
):
    _, evidence = tool_delivery_evidence
    case = await setup_run(database, tmp_path, mode="silent")
    env = case.env
    case.chat.runtime.runner.main_contract = MainAgentContract(case.chat, ShortState(env.store))
    monkeypatch.setattr("yuki.social.service.random.uniform", lambda low, high: 0)
    delivery, _ = make_delivery(env)
    lost_file = snapshot_bytes(env.store, "lost.txt", b"original file")["artifact_id"]
    picture = snapshot_bytes(env.store, "picture.png", _png())["artifact_id"]
    physical = []
    original_call = env.bot.call_api

    async def faulty(action, **params):
        physical.append({"action": action, "text": _texts(params), "name": params.get("name")})
        message = params.get("message", ())
        if action == "upload_group_file" and params.get("name") == "lost.txt":
            await original_call(action, **params)
            raise TimeoutError  # the platform took the call; its answer never came
        if any(item["type"] == "image" for item in message):
            raise TransportEffectError("image_rejected", uncertain=False)
        if "LOST" in _texts(params):
            await original_call(action, **params)
            raise TimeoutError
        result = await original_call(action, **params)
        if "OFFLINE" in _texts(params):
            env.registry.disconnect(env.bot)
        return result

    env.bot.call_api = faulty
    sends = {
        "file_first": {"text": "文件说明", "file": {"artifact_id": lost_file}},
        "text_first": {"text": "看这张图", "file": {"artifact_id": picture}},
        "split_lost": {"text": "第一句\nLOST 第二句\n第三句"},
        "sticker": {"text": "好耶", "sticker": {"goal": "开心"}},
        "offline": {"text": "OFFLINE 第一段\n第二段"},
    }
    plan = [("send", name, arguments) for name, arguments in sends.items()]
    plan.append(("read_chat", "query_file_first", None))
    replies: dict[str, dict] = {}
    evidence.update(sends=sends, replies=replies, physical=physical)

    def respond(request):
        evidence.setdefault("requests", []).append(request_evidence(request))
        index = len(case.provider.requests) - 1
        if index:
            replies[plan[index - 1][1]] = json.loads(request.messages[-1].content)
        if replies.get("offline") and not env.registry.connected_presence_ids("qq"):
            env.registry.connect(env.bot, provider_id="snowluma", presence_id=env.presence)
        if index == len(plan):
            return "NO_REPLY"
        tool, name, arguments = plan[index]
        if tool == "read_chat":
            arguments = {"target": {"operation_id": replies["file_first"]["operation_id"]}}
        return _tool(tool, arguments, f"parts-{name}")

    case.provider._responder = respond
    case.clock.advance(2)
    result = await case.dispatch()
    evidence["run"] = {"id": result.id, "status": str(result.status)}
    assert result.status.value == "succeeded"

    def parts(name):
        return [
            {key: part[key] for key in ("index", "kind", "status") if key in part}
            for part in replies[name]["parts"]
        ]

    # 1: the unconfirmed file and the never dispatched caption are told apart.
    assert parts("file_first") == [
        {"index": 0, "kind": "file", "status": "unknown"},
        {"index": 1, "kind": "text", "status": "not_sent"},
    ]
    assert replies["file_first"]["parts"][0]["operation_id"]
    assert "operation_id" not in replies["file_first"]["parts"][1]
    # 3: confirmed text first, explicitly rejected picture after it.
    assert parts("text_first") == [
        {"index": 0, "kind": "text", "status": "succeeded"},
        {"index": 1, "kind": "image", "status": "failed"},
    ]
    assert replies["text_first"]["parts"][0]["event_id"]
    assert replies["text_first"]["parts"][1]["error"]
    # 4/5: an unknown middle part; the rest was never dispatched.
    assert parts("split_lost") == [
        {"index": 0, "kind": "text", "status": "succeeded"},
        {"index": 1, "kind": "text", "status": "unknown"},
        {"index": 2, "kind": "text", "status": "not_sent"},
    ]
    # 6: account lost mid-sequence keeps the confirmed part.
    assert parts("offline") == [
        {"index": 0, "kind": "text", "status": "succeeded"},
        {"index": 1, "kind": "text", "status": "not_sent"},
    ]
    # 7: the sticker is its own asynchronous result.
    assert replies["sticker"]["status"] == "succeeded"
    assert replies["sticker"]["sticker"]["status"] == "accepted"
    # 2: the receipt query shows exactly the parts the immediate result showed.
    queried = replies["query_file_first"]["receipt"]
    assert queried["parts"] == replies["file_first"]["parts"]
    assert queried["receipt_status"] == "unknown"

    # 7/8: after a restart, the sticker settles on its own; the original operation's
    # query still shows every part and now the sticker's own outcome.
    await delivery.start()
    try:
        async with asyncio.timeout(5):
            while True:
                if not (await delivery.intents.pending()) and not delivery._deliveries:
                    break
                await asyncio.sleep(0.02)
    finally:
        await delivery.close()
    restarted = PresenceRouter(
        database, GatewayConnectionRegistry(providers=builtin_provider_catalog())
    )
    async with database.read_session() as session:
        parents = {
            row.tool_call_id: row
            for row in await session.scalars(
                select(SocialOperationModel).where(
                    SocialOperationModel.action.in_(("send_message", "send_message_sequence"))
                )
            )
        }
    queries = {}
    for name in sends:
        operation_id = replies[name]["operation_id"]
        operation = next(row for row in parents.values() if row.id == operation_id)
        context = SocialContext(
            "restart-check", f"restart-{name}", operation.source_conversation_id
        )
        queries[name] = (
            await read_history(
                database, {"target": {"operation_id": operation_id}}, context, router=restarted
            )
        )["receipt"]
    evidence["restart_queries"] = queries
    for name in ("file_first", "text_first", "split_lost", "offline"):
        assert queries[name]["parts"] == replies[name]["parts"], name
    assert "parts" not in queries["sticker"]
    assert queries["sticker"]["sticker"]["status"] == "failed"
    assert queries["sticker"]["receipt_status"] == "succeeded"

    # 9: no chat text is copied, and each physical call happened exactly once.
    for payload in (replies, queries):
        assert "delivered_text" not in json.dumps(payload, ensure_ascii=False)
    assert [call["action"] for call in physical if call["name"] == "lost.txt"] == [
        "upload_group_file"
    ]
    assert not any("文件说明" in call["text"] for call in physical)
    assert sum("LOST" in call["text"] for call in physical) == 1
    assert not any("第三句" in call["text"] or "第二段" in call["text"] for call in physical)


@pytest.mark.parametrize(
    ("code", "category", "parts"),
    [
        (1200, "onebot_action_failed_1200", ("LOST",)),
        (-23, "onebot_action_failed_neg_23", ("OK", "LOST", "TAIL")),
        pytest.param(100, "onebot_action_failed_100", ("OK", "LOST"), id="100-last"),
        pytest.param(100, "onebot_action_failed_100", ("OK", "LOST", "TAIL"), id="100-middle"),
        (None, "ActionFailed", ("LOST",)),
        ("secret", "ActionFailed", ("LOST",)),
        (False, "ActionFailed", ("LOST",)),
        (10**70, "ActionFailed", ("LOST",)),
    ],
)
async def test_onebot_failed_answer_keeps_original_unknown_receipt(
    database, tmp_path, tool_delivery_evidence, monkeypatch, code, category, parts
):
    _, evidence = tool_delivery_evidence
    case = await setup_run(database, tmp_path, mode="silent")
    env = case.env
    case.chat.runtime.runner.main_contract = MainAgentContract(case.chat, ShortState(env.store))
    monkeypatch.setattr("yuki.social.service.random.uniform", lambda low, high: 0)
    physical = []
    original_call = env.bot.call_api

    async def faulty(action, **params):
        result = await original_call(action, **params)
        physical.append(_texts(params))
        if _texts(params) == "LOST":
            info = {"status": "failed", "wording": "secret", "message": "secret", "data": result}
            if code is not None:
                info["retcode"] = code
            raise ActionFailed(**info)
        return result

    env.bot.call_api = faulty
    replies = []
    evidence.update(planned=parts, physical=physical, replies=replies)

    def respond(request):
        if len(case.provider.requests) == 1:
            return _tool("send", {"text": "\n".join(parts)}, "original-send")
        replies.append(json.loads(request.messages[-1].content))
        if len(replies) == 1:
            target = {"operation_id": replies[0]["operation_id"]}
            return _tool("read_chat", {"target": target}, "read-snapshot")
        return "NO_REPLY"

    case.provider._responder = respond
    case.clock.advance(2)
    run = await case.dispatch()
    assert run.status.value == "succeeded"
    sent, read = replies
    operation_id = sent["operation_id"]
    async with database.read_session() as session:
        row = await session.get(SocialOperationModel, operation_id)
        source = row.source_conversation_id
    restarted = PresenceRouter(
        database, GatewayConnectionRegistry(providers=builtin_provider_catalog())
    )
    evidence["restart"] = await read_history(
        database,
        {"target": {"operation_id": operation_id}},
        SocialContext("restart", "read-original", source),
        router=restarted,
    )
    assert physical == list(parts[:2])
    assert "secret" not in json.dumps(evidence)
    assert sent["status"] == "unknown"
    assert "event_id" not in sent
    for receipt in (read["receipt"], evidence["restart"]["receipt"]):
        assert receipt["operation_id"] == operation_id
        assert receipt["receipt_status"] == "unknown"
        if len(parts) > 1:
            assert receipt["parts"] == sent["parts"]
            assert [part["status"] for part in sent["parts"]] == [
                "succeeded",
                "unknown",
                "not_sent",
            ][: len(parts)]
            assert sent["parts"][0]["event_id"]
            assert sent["parts"][1]["error"] == category
        else:
            assert sent["error_category"] == receipt["error_category"] == category
