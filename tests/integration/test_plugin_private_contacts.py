"""A plugin publication stays in QQ while Yuki can contact its recipient on Telegram.

Failure cases: a fixed tool catalog must not expose other contacts, groups, or the
other entry's chat history. Offline QQ must neither auto-switch nor preclude an
explicit same-person delivery. Replays, an invalid source and revocation must not
produce a second effect. Only the source conversation has a notification grant.
"""

import json
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select
from tests.support.background_authority import approve_background_plugin
from tests.support.canonical_identity import ensure_person
from tests.support.event_seed import seed_scoped_event
from tests.support.social_history_cases import stored_private_entry
from tests.support.social_identity_cases import social_env

from yuki.capabilities.invocation import ToolInvocationContext, current_invocation
from yuki.domain.conversations import ConversationScope, ScopeType
from yuki.gateway.providers.telegram import TelegramClient
from yuki.identity.canonical_repository import find_identity_binding
from yuki.persistence.models import ChatEventModel
from yuki.runtime.origin import TurnOrigin
from yuki.services.agent_tools import ToolRuntime
from yuki.social.agent_adapter import invoke_social
from yuki.social.db_models import SocialOperationModel
from yuki.social.history import read_history
from yuki.social.models import SocialError
from yuki.social.service import SocialContext
from yuki_plugin_sdk.models import NotificationTarget, PublishNotificationRequest


@pytest.fixture
async def notice(database, tmp_path, tool_delivery_evidence):
    _, evidence = tool_delivery_evidence
    env = await social_env(database, tmp_path)
    assert await env.router.cas_takeover_person(env.person) == "taken"
    async with database.immediate_session() as session:
        other = await ensure_person(session, "10002", display_name="Foreign")
        foreign_binding = (await find_identity_binding(session, "10002")).id

    async def private(peer):
        result = await seed_scoped_event(
            env.service.writer,
            scope=ConversationScope.private(env.bot.self_id, peer),
            origin_key=f"private-{peer}",
            sender_user_id=peer,
            direction="inbound",
            content="QQ",
        )
        return result.event.canonical_conversation_id

    qq = await private("10001")
    foreign = await private("10002")
    telegram = await stored_private_entry(env, "telegram")
    tg = telegram.event.canonical_conversation_id
    repository = await approve_background_plugin(
        database, plugin_id="test", bot_user_id="80001", group_id="20001", creator_user_id="10001"
    )
    target = NotificationTarget(target_type="private", target_id=env.person, conversation_id=qq)
    await repository.grant_target(
        plugin_id="test",
        target=target,
        bot_user_id=env.bot.self_id,
        created_by_user_id=env.person,
        presence_id=env.presence,
    )
    publication = await repository.publish(
        plugin_id="test",
        request=PublishNotificationRequest(
            target=target,
            event_key="mention",
            event_type="mentioned",
            payload={},
            summary="notice",
            occurred_at=datetime.now(UTC),
            ask_agent=True,
            agent_intent="Tell the recipient",
            external_source="test",
        ),
    )
    runtime = ToolRuntime(
        inbound=None,
        origin=TurnOrigin.PLUGIN_BACKGROUND,
        scope_type=ScopeType.PRIVATE,
        conversation_id=qq,
        conversation_key=ConversationScope.private("80001", "10001").key,
        trigger_event_id=publication.source_event_id,
        person_id=env.person,
        target_presence_id=env.presence,
        context_plugin_id="test",
    )

    async def invoke(key, name, arguments, source=runtime):
        token = current_invocation.set(ToolInvocationContext(source, invocation_key=key))
        try:
            return await invoke_social(env.service, name, arguments, source)
        finally:
            current_invocation.reset(token)

    wire = []

    def http(request):
        assert request.url.path.endswith("/sendMessage")
        wire.append(json.loads(request.content)["chat_id"])
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 500 + len(wire)}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(http)) as client:
        bot = TelegramClient("offline-test", client=client)
        bot.self_id = telegram.scope.bot_user_id
        env.registry.connect(bot, provider_id="telegram", presence_id=telegram.scope.presence_id)
        env.bot.calls.clear()
        evidence.update(source=publication.source_event_id, routes={"qq": qq, "telegram": tg})
        yield SimpleNamespace(
            env=env,
            qq=qq,
            tg=tg,
            telegram=telegram,
            runtime=runtime,
            invoke=invoke,
            repository=repository,
            target=target,
            wire=wire,
            evidence=evidence,
            forbidden=[
                {"person_id": other},
                {"binding_id": foreign_binding},
                {"conversation_id": foreign},
                {"space_id": env.space},
                {"conversation_id": env.context.conversation_id},
            ],
        )


async def test_private_contact_discovery_is_scoped_without_widening_history(notice):
    env = notice.env
    env.registry.disconnect(env.bot)
    for args in ({}, {"target": {"person_id": env.person}}, {"platform": "telegram"}):
        result = await notice.invoke("contacts", "find_contacts", args)
        (person,) = result["items"]
        assert person["id"] == env.person
        assert {entry["conversation_id"] for entry in person["conversations"]} == (
            {notice.tg} if "platform" in args else {notice.qq, notice.tg}
        )
        assert {"platform": "telegram", "binding_id": notice.telegram.binding_id} in person[
            "entries"
        ]
    notice.evidence["platforms"] = [entry["platform"] for entry in person["entries"]]
    by_name = await notice.invoke("name", "find_contacts", {"name": "Foreign"})
    assert {item["id"] for item in by_name["items"]} <= {env.person}
    with pytest.raises(SocialError, match="history_scope_denied"):
        await read_history(
            env.db,
            {"target": {"conversation_id": notice.tg}},
            SocialContext("plugin", "history", notice.qq, origin="plugin_background"),
            router=env.router,
            runtime=notice.runtime,
        )


async def test_private_notice_cannot_address_others_or_groups(notice):
    for i, target in enumerate(notice.forbidden):
        with pytest.raises(SocialError, match=r"permission_denied|history_scope_denied"):
            await notice.invoke(f"lookup-{i}", "find_contacts", {"target": target})
        with pytest.raises(SocialError, match="permission_denied"):
            await notice.invoke(f"send-{i}", "send", {"target": target, "text": "wrong target"})
    with pytest.raises(SocialError, match="permission_denied"):
        await notice.invoke(
            "forged", "find_contacts", {}, replace(notice.runtime, conversation_id=notice.tg)
        )
    assert not notice.wire and not notice.env.bot.calls
    async with notice.env.db.read_session() as session:
        assert await session.scalar(select(SocialOperationModel.id).limit(1)) is None
    notice.evidence["rejected_targets"] = notice.forbidden


async def test_explicit_recipient_remains_in_original_private_conversation(notice):
    env = notice.env
    result = await notice.invoke(
        "same", "send", {"target": {"person_id": env.person}, "text": "same person"}
    )
    assert result["status"] == "succeeded"
    assert env.bot.calls[-1][0] == "send_private_msg" and not notice.wire
    notice.evidence["qq_event"] = result["event_id"]


@pytest.mark.parametrize("selector", ["conversation_id", "binding_id"])
async def test_explicit_entry_after_qq_disconnect_preserves_source_and_receipt(notice, selector):
    env = notice.env
    env.registry.disconnect(env.bot)
    with pytest.raises(SocialError, match="original_presence_unavailable"):
        await notice.invoke("offline", "send", {"text": "original"})
    assert not notice.wire
    entry = notice.tg if selector == "conversation_id" else notice.telegram.binding_id
    args = {"target": {selector: entry}, "text": "explicitly selected"}
    result = await notice.invoke("telegram", "send", args)
    assert result["status"] == "succeeded"
    assert await notice.invoke("telegram", "send", args) == result
    async with env.db.read_session() as session:
        receipt = await session.get(SocialOperationModel, result["operation_id"])
        source = await session.get(ChatEventModel, notice.runtime.trigger_event_id)
        sent = await session.get(ChatEventModel, receipt.event_id)
        assert source.canonical_conversation_id == receipt.source_conversation_id == notice.qq
        assert sent.canonical_conversation_id == receipt.original_conversation_id == notice.tg
        assert sent.caused_by_event_id == source.id and sent.origin == "plugin_background"
        notice.evidence.update(
            event=sent.id, caused_by=sent.caused_by_event_id, status=receipt.status
        )
    history = await read_history(
        env.db,
        {"target": {"person_id": env.person}},
        SocialContext("plugin", "history", notice.qq, origin="plugin_background"),
        router=env.router,
        runtime=notice.runtime,
    )
    assert {s["conversation_id"] for s in history["sources"]} == {notice.qq}
    assert result["event_id"] not in {event["event_id"] for event in history["events"]}
    assert await notice.repository.revoke_target(plugin_id="test", target=notice.target)
    for tool, arguments in (("find_contacts", {}), ("send", args)):
        with pytest.raises(SocialError, match="permission_denied"):
            await notice.invoke(f"revoked-{tool}", tool, arguments)
    assert notice.wire == [notice.telegram.scope.private_peer_user_id]
    notice.evidence["telegram_sends"] = len(notice.wire)


async def test_failed_send_gives_agent_actionable_entry_choice(notice):
    from tests.conftest import build_harness, make_settings

    env = notice.env
    env.registry.disconnect(env.bot)
    harness = build_harness(env.db, make_settings(env.db.url))
    tools = harness.processor._chat._tools
    tools.social_service = env.service
    token = current_invocation.set(ToolInvocationContext(notice.runtime, invocation_key="offline"))
    try:
        failure = await tools.execute("send", '{"text": "notice"}', notice.runtime)
    finally:
        current_invocation.reset(token)
    assert failure.error_code == "original_presence_unavailable"
    assert "find_contacts" in failure.public_message and "binding_id" in failure.public_message
    assert "撤回" not in failure.public_message
    assert not notice.wire
    notice.evidence["error"] = failure.public_message


async def test_new_account_owner_does_not_receive_pending_notice(notice):
    from yuki.identity.canonical_repository import replace_assignment
    from yuki.identity.db_models import AccountModel, CanonicalPersonModel, IdentityBindingModel

    env = notice.env
    stale = notice.telegram.binding_id
    async with env.db.immediate_session() as session:
        owner = await session.get(CanonicalPersonModel, notice.forbidden[0]["person_id"])
        binding = await session.get(IdentityBindingModel, stale)
        account = await session.get(AccountModel, binding.account_id)
        changed = await replace_assignment(session, account, stale, owner, now=datetime.now(UTC))
        replacement = changed.id
    result = await notice.invoke("refresh", "find_contacts", {"platform": "telegram"})
    assert all(not row["entries"] and not row["conversations"] for row in result["items"])
    for i, selected in enumerate(
        (
            {"binding_id": stale},
            {"binding_id": replacement},
            {"conversation_id": notice.tg},
        )
    ):
        with pytest.raises(SocialError):
            await notice.invoke(f"stale-{i}", "send", {"target": selected, "text": "private"})
    assert not notice.wire and not env.bot.calls
    notice.evidence["transferred_account_sends"] = len(notice.wire)


async def test_same_person_merge_keeps_destination_and_confirmed_text(notice):
    from tests.support.person_merge import merge_persons

    from yuki.social.repository import SocialOperationRepository

    env = notice.env
    async with env.db.immediate_session() as session:
        await merge_persons(session, notice.forbidden[0]["person_id"], env.person)
    destination = notice.forbidden[2]["conversation_id"]
    sent = await notice.invoke(
        "merged", "send", {"target": {"conversation_id": destination}, "text": "notice"}
    )
    async with env.db.read_session() as session:
        facts = await SocialOperationRepository.delivery_facts(
            session,
            sent["operation_id"],
            conversation_id=notice.qq,
            tool_call_id="merged",
            planned_file_parts=None,
            origin="plugin_background",
            caused_by_event_id=notice.runtime.trigger_event_id,
        )
        row = await session.get(ChatEventModel, sent["event_id"])
        assert row.canonical_conversation_id == destination
        assert row.caused_by_event_id == notice.runtime.trigger_event_id
    assert facts["status"] == "succeeded" and facts["parts"][0]["delivered_text"] == "notice"
    notice.evidence["merge_delivery"] = facts["status"]
