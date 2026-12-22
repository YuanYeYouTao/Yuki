"""Actorless plugin wakeups keep real sends, and cannot archive anonymously."""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from tests.conftest import build_harness, make_settings
from tests.support.background_authority import approve_background_plugin
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.social_identity_cases import social_env

from yuki.capabilities.results import ToolExecutionResult, ToolResultBudgeter
from yuki.conversation.scope import ConversationTurnSnapshot
from yuki.domain.conversations import ConversationScope
from yuki.domain.messages import ChatResponse, ToolCall, ToolFunction
from yuki.llm.fake import FakeLLMProvider
from yuki.persistence.models import ChatEventModel, ToolArtifactModel
from yuki.runtime.effect_outcomes import ResultCapture, current_result_capture
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.trigger import ExternalEventTurnTrigger
from yuki.services.agent_tools import ToolRuntime
from yuki.social.db_models import SocialOperationModel
from yuki.tool_results.access import ArtifactAccess
from yuki.tool_results.artifacts import ToolArtifactRepository
from yuki_plugin_sdk.models import NotificationTarget, PublishNotificationRequest


@pytest.mark.parametrize(
    # 40 characters is below even the short send receipt, so it is truncated.
    ("budget", "artifacts_enabled"),
    [(24000, True), (40, False), (40, True)],
)
async def test_group_notification_archives_a_long_receipt_as_yukis_own(
    database, tmp_path, monkeypatch, budget, artifacts_enabled
):
    env = await social_env(database, tmp_path)
    # Background sends now recheck the current installation and canonical
    # target grant at the actual Social claim, including this direct fixture.
    notifications = await approve_background_plugin(
        database,
        plugin_id="test.result-access",
        bot_user_id="80001",
        group_id="20001",
        creator_user_id="10001",
    )
    scope = ConversationScope.group(
        env.bot.self_id,
        "20001",
        presence_id=env.presence,
        conversation_id=env.context.conversation_id,
    )
    publication = await notifications.publish(
        plugin_id="test.result-access",
        request=PublishNotificationRequest(
            target=NotificationTarget(
                target_type="group",
                target_id=env.space,
                conversation_id=env.context.conversation_id,
            ),
            external_source="fixture",
            event_key="one-original-event",
            event_type="fixture.created",
            payload={"id": "one-original-event"},
            summary="A plugin asks the main agent to acknowledge this update.",
            occurred_at=datetime.now(UTC),
            ask_agent=True,
            agent_intent="Acknowledge once with the send tool.",
        ),
    )
    responses = iter(
        (
            ChatResponse(
                "",
                0,
                tool_calls=(
                    ToolCall("original-send", ToolFunction("send", '{"text":"已收到更新。"}')),
                ),
            ),
            ChatResponse("", 0),
        )
    )
    provider = FakeLLMProvider(lambda _: next(responses))
    harness = build_harness(
        database,
        make_settings(
            database.url,
            runtime_work_enabled=False,
            agent_tool_result_max_characters=24000,
            tooling_result_token_budget=budget // 4,
            tooling_result_artifact_enabled=artifacts_enabled,
        ),
        provider,
    )
    chat = harness.processor._chat
    bind_main_contract(harness, tmp_path)
    chat._tools.social_service = env.service
    store = ToolArtifactRepository(database, tmp_path / "tool-artifacts", retention_seconds=60)
    chat._tool_artifacts = store
    event = await harness.ledger.get_event(publication.source_event_id)
    state = await harness.conversation_scopes.get(scope)
    config = await chat._runtime_config.snapshot(group_id=env.space)
    actor_checks = []
    original = ToolRuntime.require_actor

    def require_actor(runtime):
        if runtime.origin is TurnOrigin.PLUGIN_BACKGROUND:
            actor_checks.append(runtime)
            assert runtime.inbound is None and runtime.actor_context is None
            assert not runtime.actor_user_id and not runtime.actor_is_superuser
        return original(runtime)

    monkeypatch.setattr(ToolRuntime, "require_actor", require_actor)
    async with chat._turn_coordinator.background_turn(state.runtime_scope_key) as token:
        snapshot = ConversationTurnSnapshot(
            state.id,
            state.runtime_scope_key,
            state.generation,
            event.id,
            token.version,
            transport_scope_key=scope.key,
        )
        invocation = chat.generate_main_agent_wakeup(
            event=event,
            trigger=ExternalEventTurnTrigger(
                plugin_id="test.result-access",
                source_event_id=event.id,
                target_type="group",
                target_id=env.space,
                agent_intent="Acknowledge once with the send tool.",
            ),
            identity=scope,
            runtime=config,
            turn_token=token,
            turn_snapshot=snapshot,
            gateway=env.bot,
            space_id=env.space,
            presence_id=env.presence,
            conversation_id=event.canonical_conversation_id,
        )
        # A group has no counterpart: the round goes on and never borrows a person (#920).
        archived = artifacts_enabled and budget == 40
        result = await invocation
        assert result.model_requests == 2 and result.tool_calls_used == 1
        assert not actor_checks
        replies = [message for message in provider.requests[1].messages if message.role == "tool"]
        assert len(replies) == 1 and replies[0].tool_call_id == "original-send"
        receipt = json.loads(replies[0].content)
        assert "ok" not in receipt and receipt["status"] == "succeeded"
        assert ("artifact_handle" in receipt) is archived
        if budget == 40 and not archived:
            assert receipt["truncated"] is True
    # Rendering cannot invalidate or repeat the already confirmed transport effect.
    assert [action for action, _ in env.bot.calls].count("send_group_msg") == 1
    async with database.read_session() as session:
        operations = (await session.scalars(select(SocialOperationModel))).all()
        assert len(operations) == 1
        operation = operations[0]
        assert operation.status == "succeeded"
        assert (
            operation.source_turn_id == f"{event.canonical_conversation_id}:plugin-event:{event.id}"
        )
        assert operation.event_id is not None and operation.platform_reference
        delivered = await session.get(ChatEventModel, operation.event_id)
        assert delivered.content == "已收到更新。" and delivered.caused_by_event_id == event.id
        artifacts = (await session.scalars(select(ToolArtifactModel))).all()
        assert len(artifacts) == archived
        for artifact in artifacts:
            owner = json.loads(artifact.access_json)
            assert (owner["principal_kind"], owner["actor_person_id"]) == ("self", "")
    assert (tmp_path / "tool-artifacts").exists() is archived


@pytest.mark.parametrize("name", ["web_search", "read_webpage"])
async def test_small_research_resolves_original_scope_and_archives_complete_result(name):
    access = ArtifactAccess("original-conversation", 3, "original-person")
    checks = []

    def resolve():
        checks.append(access)
        return access

    writer = SimpleNamespace(write_artifact=AsyncMock(return_value="immutable-original"))
    outcome = ToolExecutionResult(ok=True, data={"text": "complete research"}, tool_name=name)
    rendered = await ToolResultBudgeter(
        max_characters=24000, artifacts=writer, artifact_access_resolver=resolve
    ).render(outcome)
    assert checks == [access] and rendered.artifact_id == "immutable-original"
    writer.write_artifact.assert_awaited_once()
    written = writer.write_artifact.await_args.kwargs
    assert written["access"] is access
    assert json.loads(written["content"]) == outcome.data


async def test_oversized_artifact_read_does_not_resolve_or_recursively_archive():
    def resolve():
        raise AssertionError("paged artifact reads must not acquire a new archive identity")

    writer = SimpleNamespace(write_artifact=AsyncMock())
    rendered = await ToolResultBudgeter(
        max_characters=512, artifacts=writer, artifact_access_resolver=resolve
    ).render(
        ToolExecutionResult(
            ok=True,
            data="original-page " * 1000,
            provider_id="artifacts",
            tool_name="read_result",
        )
    )
    assert rendered.truncated and rendered.artifact_id is None
    writer.write_artifact.assert_not_awaited()


async def test_archive_identity_rejection_keeps_original_typed_outcome_without_anonymous_write():
    def resolve():
        raise PermissionError("tool_actor_unavailable")

    writer = SimpleNamespace(write_artifact=AsyncMock())
    outcome = ToolExecutionResult(
        ok=True, data="complete original receipt " * 1000, mutation_committed=True
    )
    capture = ResultCapture("original-work", "original-effect")
    token = current_result_capture.set(capture)
    try:
        with pytest.raises(PermissionError, match="tool_actor_unavailable"):
            await ToolResultBudgeter(
                max_characters=512, artifacts=writer, artifact_access_resolver=resolve
            ).render(outcome)
        assert capture.outcome is outcome and capture.outcome.mutation_committed is True
        assert capture.artifact_handle is None
        writer.write_artifact.assert_not_awaited()
    finally:
        current_result_capture.reset(token)


async def test_scheduled_main_reads_complete_original_memory_fact_on_demand(
    database, tmp_path, tool_delivery_evidence
):
    from tests.support.automation_unified_delivery_helpers import setup_run

    from yuki.automation.models import RunStatus
    from yuki.memory.enums import MemoryKind, MemoryScopeType, MemorySourceType
    from yuki.memory.models import MemoryFactCreate
    from yuki.tool_results.artifacts import ToolArtifactRepository

    case = await setup_run(database, tmp_path, mode="silent", work_enabled=False)
    _, evidence = tool_delivery_evidence
    store = ToolArtifactRepository(database, tmp_path / "artifacts", retention_seconds=60)
    case.chat._tool_artifacts = store
    original = "original person fact " + "长期资料" * 300 + "MEMORY_BODY_TAIL"
    fact = await case.chat._memories.remember(
        MemoryFactCreate(
            scope_type=MemoryScopeType.PERSON,
            subject_user_id="10001",
            group_id=None,
            kind=MemoryKind.FACT,
            memory_key="original-long-fact",
            category="test",
            content=original,
            importance=4,
            confidence=0.9,
            source_type=MemorySourceType.AUTOMATIC,
        )
    )
    case.provider._responder = lambda _: (
        ChatResponse(
            "",
            0,
            tool_calls=(
                ToolCall(
                    "original-fact",
                    ToolFunction("search_memory", json.dumps({"fact_id": fact.id})),
                ),
            ),
        )
        if len(case.provider.requests) == 1
        else "读完原始记忆"
    )
    case.clock.advance(2)
    result = await case.dispatch()
    assert result.status is RunStatus.SUCCEEDED and result.tool_calls == 1
    reply = next(m for m in case.provider.requests[1].messages if m.role == "tool")
    rendered = json.loads(reply.content)
    evidence.update(
        {
            "scenario": "scheduled-memory-inline",
            "original": original,
            "fact_id": fact.id,
            "model_result": rendered,
        }
    )
    assert "ok" not in rendered, rendered
    assert not rendered.get("truncated", False), rendered
    assert rendered["memories"][0]["content"] == original
    assert original not in "\n".join(m.content or "" for m in case.provider.requests[0].messages)


@pytest.mark.parametrize("promoted", [False, True])
async def test_scheduled_main_does_not_redeclare_retired_raw_tool_for_admin(
    database, tmp_path, promoted
):
    from tests.support.automation_unified_delivery_helpers import setup_run

    from yuki.automation.models import RunStatus

    case = await setup_run(database, tmp_path, mode="silent", privileged=False)
    if promoted:
        from yuki.identity.db_models import CanonicalPersonModel

        async with database.immediate_session() as writer:
            person = await writer.get(CanonicalPersonModel, case.env.person)
            person.is_superuser = True
    args = {"action": "get_status", "params": {}}
    case.provider._responder = lambda _: (
        ChatResponse(
            "",
            0,
            tool_calls=(
                ToolCall("original-config", ToolFunction("call_onebot_api", json.dumps(args))),
            ),
        )
        if len(case.provider.requests) == 1
        else "处理配置结果"
    )
    case.clock.advance(2)
    result = await case.dispatch()
    assert result.status is RunStatus.SUCCEEDED
    reply = next(m for m in case.provider.requests[1].messages if m.role == "tool")
    rendered = json.loads(reply.content)
    assert not rendered["ok"] and rendered["error"] == "tool_not_declared", rendered
    assert all(
        "call_onebot_api" not in [tool.name for tool in request.tools]
        for request in case.provider.requests
    )
    assert sum(action == "get_status" for action, _ in case.env.bot.calls) == 0
    assert await case.dispatch() == result and len(case.provider.requests) == 2
