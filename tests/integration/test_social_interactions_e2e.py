"""Native interactions through actual gateway profiles and durable Social claims."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from nonebot.adapters.onebot.v11 import ActionFailed
from sqlalchemy import select
from tests.integration.test_canonical_social_history import private_entry
from tests.integration.test_feishu_runtime import drain, update
from tests.integration.test_feishu_runtime import feishu_env as feishu_fixture
from tests.integration.test_native_social_delivery import native_env as telegram_fixture
from tests.integration.test_social_outbox_recovery_e2e import scene

from yuki.domain.messages import ChatResponse, ToolCall, ToolFunction
from yuki.identity.db_models import AccountAssignmentModel, CanonicalSpaceModel
from yuki.identity.routing import RouteSendError
from yuki.persistence.models import ChatEventModel
from yuki.social.agent_adapter import members_view, receipt_view
from yuki.social.models import SocialError
from yuki.social.repository import SocialOperationRepository

feishu_env = feishu_fixture
native_env = telegram_fixture


@pytest.fixture
def proof(request):
    data = {"calls": []}
    yield data
    path = Path("test-results/interactions") / f"{request.node.name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2))


async def member(env):
    items = members_view(await env.service.execute("get_members", {}, env.context))["items"]
    return next(row["assignment_id"] for row in items if row["account_id"] == env.account)


async def direct(env):
    event = await private_entry(env, env.bot.self_id, "private-01")
    return replace(
        env.context,
        trigger_event_id=event.id,
        space_id=None,
        conversation_id=event.canonical_conversation_id,
        person_refs={"current_speaker": env.person},
    )


@pytest.mark.parametrize("action", ["private", "group", "reaction"])
@pytest.mark.parametrize("result", ["succeeded", "uncertain", "failed"])
async def test_native_action_once(database, tmp_path, proof, action, result):
    env = await scene(database, tmp_path, proof)
    context = env.context
    args = {"action": "poke"}
    expected = ("send_poke", {"user_id": 10001})
    if action == "private":
        context = await direct(env)
    elif action == "group":
        args["assignment_id"] = await member(env)
        expected[1]["group_id"] = 20001
    else:
        args = {"action": "react", "event_id": context.trigger_event_id, "emoji": "128077"}
        expected = (
            "set_msg_emoji_like",
            {"message_id": "inbound", "emoji_id": "128077", "set": True},
        )
    options = await env.service.execute("interact", {"action": "list"}, context)
    proof["catalog"] = options
    assert set(options["actions"]) == ({"poke"} if action == "private" else {"poke", "react"})
    api = env.bot.call_api

    async def execute(name, **kwargs):
        if name not in {"send_poke", "set_msg_emoji_like"}:
            return await api(name, **kwargs)
        proof["calls"].append((name, kwargs))
        if result == "uncertain":
            raise TimeoutError
        if result == "failed":
            raise ActionFailed(status="failed", retcode=100, msg="unsupported")
        return None

    env.bot.call_api = execute
    receipt = await env.service.execute("interact", args, context)
    proof["receipt"] = receipt_view(receipt)
    assert receipt["status"] == result
    assert proof["calls"] == [expected]
    env.service.receipts = SocialOperationRepository(database)
    await env.service.receipts.recover_interrupted()
    env.registry.disconnect(env.bot)
    assert await env.service.execute("interact", args, context) == receipt
    assert proof["calls"] == [expected]
    history = await env.service.execute(
        "read_chat", {"target": {"operation_id": receipt["operation_id"]}}, context
    )
    assert history["receipt"]["receipt_status"] == proof["receipt"]["status"]
    async with database.read_session() as session:
        rows = list(
            await session.scalars(
                select(ChatEventModel).where(ChatEventModel.direction == "outbound")
            )
        )
    assert len(rows) == int(result == "succeeded")
    if rows:
        (row,) = rows
        assert row.native_message_id is None and not row.content and not row.reply_to_event_id
        assert row.id == receipt["event_id"]
        events = (await env.service.execute("read_chat", {}, context))["events"]
        record = next(e for e in events if e["event_id"] == row.id)
        proof["action"] = record["interaction"]
        assert record["interaction"]["action"] == args["action"]
        assert "content" not in record and "reply_to" not in record


@pytest.mark.parametrize(
    "case",
    ["left", "revoked", "switched", "off", "other", "unsupported", "missing", "arbitrary", "extra"],
)
async def test_current_target_only(database, tmp_path, proof, case):
    env = await scene(database, tmp_path, proof)
    context = env.context
    assignment = await member(env)
    args = {"action": "poke", "assignment_id": assignment}
    if case == "left":
        env.bot.missing.add("10001")
    elif case in {"revoked", "switched"}:
        original = env.bot.call_api

        async def change(name, **params):
            response = await original(name, **params)
            if name == "get_group_member_info" and params["user_id"] == 10001:
                if case == "revoked":
                    async with database.immediate_session() as session:
                        (await session.get(AccountAssignmentModel, assignment)).status = "disabled"
                else:
                    env.registry.disconnect(env.bot)
            return response

        env.bot.call_api = change
    elif case == "off":
        async with database.immediate_session() as session:
            (await session.get(CanonicalSpaceModel, env.space)).enabled = False
    elif case == "other":
        args = {"action": "react", "event_id": (await direct(env)).trigger_event_id, "emoji": "42"}
    elif case == "unsupported":
        context = await direct(env)
        args = {"action": "react", "event_id": context.trigger_event_id, "emoji": "42"}
    elif case == "missing":
        args = {"action": "poke"}
    elif case == "arbitrary":
        args = {"action": "delete_group"}
    elif case == "extra":
        args["event_id"] = context.trigger_event_id
    try:
        result = await env.service.execute("interact", args, context)
    except (SocialError, RouteSendError) as exc:
        proof["error"] = str(exc)
    else:
        proof["receipt"] = result
        assert result["status"] == "failed"
    proof["calls"] = env.bot.calls
    assert not any(name in {"send_poke", "set_msg_emoji_like"} for name, _ in env.bot.calls)


async def test_telegram_reaction(native_env, proof):
    env = native_env
    args = {"action": "react", "event_id": env.event.id, "emoji": "👍"}
    with pytest.raises(SocialError, match="interaction_unsupported"):
        await env.service.execute("interact", {"action": "poke"}, env.context)
    receipt = await env.service.execute("interact", args, env.context)
    proof["receipt"] = receipt_view(receipt)
    proof["calls"] = [(method, params) for method, params, _ in env.wire]
    assert receipt["status"] == "succeeded"
    chat, message = env.event.native_message_id.rsplit(":", 1)
    assert (
        "setMessageReaction",
        {
            "chat_id": chat,
            "message_id": int(message),
            "reaction": [{"type": "emoji", "emoji": "👍"}],
        },
    ) in proof["calls"]


async def test_feishu_main_interaction(feishu_env, proof):
    env = feishu_env

    def respond(request):
        if len(env.model.requests) > 1:
            proof["last_role"] = request.messages[-1].role
            proof["receipt"] = json.loads(
                next(m.content for m in request.messages if m.role == "tool")
            )
            return "NO_REPLY"
        args = {"action": "react", "event_id": 1, "emoji": "THUMBSUP"}
        return ChatResponse(
            "", 0, tool_calls=(ToolCall("add", ToolFunction("interact", json.dumps(args))),)
        )

    env.model._responder = respond
    await env.gateway.receive(update())
    await drain(env)
    proof["calls"] = [item for item in env.wire if item[1].startswith("/open-apis/im/")]
    assert proof["receipt"]["status"] == "succeeded"
    assert proof["last_role"] == "tool" and proof["receipt"]["interaction"] == {
        "action": "react",
        "event_id": 1,
        "emoji": "THUMBSUP",
    }
    assert proof["calls"] == [
        (
            "POST",
            "/open-apis/im/v1/messages/om_1/reactions",
            {},
            {"reaction_type": {"emoji_type": "THUMBSUP"}},
        )
    ]


async def test_merged_member_keeps_original_owner_and_current_access(database, tmp_path, proof):
    from tests.support.canonical_identity import ensure_person

    from yuki.identity.db_models import CanonicalPersonModel
    from yuki.identity.person_identity import merge_persons, prepare_person_merge

    env = await scene(database, tmp_path, proof)
    assignment = await member(env)
    async with database.immediate_session() as writer:
        root = await ensure_person(writer, "10002")
        (await writer.get(CanonicalPersonModel, env.person)).enabled = False
    async with database.read_session() as reader:
        prepared = await prepare_person_merge(reader, env.person, root)
    async with database.immediate_session() as writer:
        await merge_persons(writer, env.person, root, prepared=prepared)
    result = await env.service.execute(
        "interact", {"action": "poke", "assignment_id": assignment}, env.context
    )
    proof["receipt"] = receipt_view(result)
    assert result["status"] == "succeeded"
    actions = (await env.service.execute("read_chat", {}, env.context))["events"]
    record = next(item["interaction"] for item in actions if item["event_id"] == result["event_id"])
    proof["interaction"] = record
    assert record["assignment_id"] == assignment and record["person_id"] == env.person


async def test_private_interaction_in_paired_client(database, tmp_path, proof):
    from tests.unit.test_client_identity import code_for

    from yuki.client_api.responses import Events
    from yuki.client_api.views import ClientViews
    from yuki.client_api.works import ClientWorks

    env = await scene(database, tmp_path, proof)
    context = await direct(env)
    identity, _, issued = await code_for(database, "10001")
    device = await identity.pair(issued["code"], "pc")
    reader = await identity.authenticate(device["token"])
    client = ClientViews(identity, ClientWorks(identity, {}, external_agents=None))
    receipt = await env.service.execute("interact", {"action": "poke"}, context)
    data = await client.events(reader, context.conversation_id)
    page = Events.model_validate(data)
    displayed = next(item for item in page.items if item.id == receipt["event_id"])
    assert not displayed.text and not displayed.content and displayed.direction == "outbound"
    proof["view"] = displayed.model_dump(exclude_none=True)["interaction"]
    assert proof["view"] == {"action": "poke"}
