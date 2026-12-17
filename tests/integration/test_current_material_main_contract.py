"""Current deployment contracts through real Chat, SELF and due-slot Main calls."""

import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from tests.conftest import MemorySender, make_settings
from tests.integration.test_self_common_capabilities import runtime, self_actor
from tests.support.automation_claims import collect_due
from tests.support.automation_runtime_helpers import FakeClock
from tests.support.event_seed import seed_scoped_event
from tests.support.model_profiles import write_fake_profiles
from tests.support.plugin_services import plugin_context
from tests.support.projection import projection_record
from tests.support.runtime_execution import make_child_executor
from tests.support.social_identity_cases import social_env
from tests.support.work_sources import message_source

from yuki.automation.models import RunStatus
from yuki.container import ApplicationContainer
from yuki.conversation.projection_models import PromptProjectionModel
from yuki.conversation.scope import ConversationTurnSnapshot
from yuki.domain.conversations import ConversationScope, ScopeType
from yuki.domain.messages import InboundMessage, SenderIdentity
from yuki.domain.tool_actor import ToolActor
from yuki.llm.fake import FakeLLMProvider
from yuki.llm.gemini import GeminiProvider
from yuki.model_runtime.db_models import ModelInvocationModel
from yuki.model_runtime.models import (
    ModelCapability,
    ModelProfile,
    ModelProtocol,
    ModelRoute,
    ModelTask,
)
from yuki.model_runtime.pool import ModelClientPool, create_model_provider
from yuki.model_runtime.profiles import ModelProfileCatalog
from yuki.persistence.models import ChatEventModel
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.protocol_store import ProtocolStore
from yuki.runtime.subagent_repository import SubagentRepository
from yuki.runtime.trigger import SelfInitiativeTrigger
from yuki.runtime.work_activation import activate_work
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_journal import WorkJournal, decode_transcript
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import effects, journal, work
from yuki.runtime.work_source import SelfWorkSource
from yuki.sandbox.environment_tools import SANDBOX_TOOLS
from yuki.workspace.tools import WORKSPACE_TOOLS
from yuki_plugin_sdk.permissions import PluginPermission


def _catalog(profile):
    return ModelProfileCatalog(
        profiles={profile.id: profile},
        routes={task: ModelRoute(task=task, profile_id=profile.id) for task in ModelTask},
    )


def _profile():
    return ModelProfile(
        id="main",
        provider="gemini",
        protocol=ModelProtocol.GEMINI,
        base_url="https://wire.invalid/",
        api_key_env="SYNTHETIC_ONLY",
        model="gemini-main",
        timeout_seconds=2,
        max_retries=0,
        default_temperature=0.2,
        default_max_output_tokens=4096,
        capabilities=frozenset({ModelCapability.TOOLS, ModelCapability.REASONING}),
    )


async def _deployment(database, tmp_path, provider, **overrides):
    env = await social_env(database, tmp_path)
    app = ApplicationContainer(
        make_settings(
            database.url,
            model_profiles_file=write_fake_profiles(tmp_path / "models.toml"),
            plugin_system_enabled=False,
            plugin_directory=tmp_path / "plugins",
            workspace_directory=tmp_path / "main-workspace",
            conversation_media_cache_directory=tmp_path / "media-cache",
            social_transfer_directory=tmp_path / "transfer",
            runtime_work_enabled=True,
            automation_enabled=True,
            enabled_groups_csv="20001",
            llm_max_output_tokens=4096,
            **overrides,
        ),
        database=database,
    )
    await app.character.initialize("Yuki")
    app.models.apply_catalog(
        _catalog(_profile()), ModelClientPool(injected_profiles={"main": provider})
    )
    app.gateway_registry.connect(env.bot, provider_id="snowluma", presence_id=env.presence)
    await app.model_invocations.writer.start()
    message = InboundMessage(
        ingress_key="full-deployment-inbound",
        native_message_id="full-deployment-inbound",
        event_type="message:group:normal",
        scope_type=ScopeType.GROUP,
        sender=SenderIdentity("10001", nickname="真实参与者"),
        text="CURRENT_CHAT_INSTRUCTION",
        bot_user_id="80001",
        group_id="20001",
        mentions_bot=True,
    )
    sender = MemorySender()
    sender.bot = env.bot
    return app, env, message, sender


def _text(body):
    return "\n".join(part.get("text", "") for item in body["contents"] for part in item["parts"])


def _fixed(body):
    return {key: value for key, value in body.items() if key != "contents"}


@pytest.mark.parametrize("protocol", ["gemini", "deepseek", "openai"])
async def test_actual_main_http_separates_host_material_before_final_user_body(
    database, tmp_path, protocol
):
    wire = []

    def transport(request):
        wire.append(json.loads(request.content))
        if protocol == "openai":
            functions = {
                tool["name"]: tool for tool in wire[-1]["tools"] if tool["type"] == "function"
            }
            # Responses otherwise makes optional fields required upstream, forcing
            # an empty device into calls intended for Yuki's own environment.
            assert all(tool.get("strict") is False for tool in functions.values())
            assert "device" not in functions["get_environment"]["parameters"]["required"]
            for item in wire[-1]["input"]:
                if item.get("role") == "assistant" and isinstance(item.get("content"), list):
                    assert all(block["type"] == "output_text" for block in item["content"])
                    assert all("prompt_cache_breakpoint" not in block for block in item["content"])
            if len(wire) == 1:
                return httpx.Response(
                    200,
                    json={
                        "id": "cache-send-response",
                        "status": "completed",
                        "output": [
                            {
                                "type": "function_call",
                                "call_id": "cache-send",
                                "name": "send",
                                "arguments": json.dumps({"text": "HISTORY_ASSISTANT_REPLY"}),
                            }
                        ],
                        "usage": {"input_tokens": 30, "output_tokens": 1, "total_tokens": 31},
                    },
                )
        if protocol == "gemini":
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "finishReason": "STOP",
                            "content": {"role": "model", "parts": [{"text": ""}]},
                        }
                    ],
                    "usageMetadata": {
                        "promptTokenCount": 30,
                        "candidatesTokenCount": 1,
                        "totalTokenCount": 31,
                    },
                },
            )
        return httpx.Response(
            200,
            json={
                "id": "original-layout-response",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "id": "original-layout-message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": ""}],
                    }
                ],
                "usage": {
                    "input_tokens": 30,
                    "output_tokens": 1,
                    "total_tokens": 31,
                    **(
                        {"input_tokens_details": {"cached_tokens": 11, "cache_write_tokens": 7}}
                        if protocol == "openai" and len(wire) == 3
                        else {}
                    ),
                },
            },
        )

    async with httpx.AsyncClient(
        base_url="https://wire.invalid/", transport=httpx.MockTransport(transport)
    ) as client:
        profile = _profile()
        if protocol != "gemini":
            profile = profile.model_copy(
                update={
                    "provider": protocol,
                    "protocol": ModelProtocol.RESPONSES,
                    "model": f"{protocol}-main",
                    "capabilities": profile.capabilities
                    | (
                        {ModelCapability.PROMPT_CACHE_BREAKPOINTS}
                        if protocol == "openai"
                        else set()
                    ),
                }
            )
        provider = create_model_provider(profile, "synthetic", client=client)
        app, _env, message, sender = await _deployment(database, tmp_path, provider)
        try:
            app.models.apply_catalog(
                _catalog(profile), ModelClientPool(injected_profiles={"main": provider})
            )
            before = datetime.now(UTC)
            assert (await app.processor.handle(message, sender)).reason == "chat"
            app.main_agent_contract.state.update({"slot": 1, "text": "CURRENT_MATERIAL_VALUE"})
            current = replace(
                message,
                ingress_key="layout-second-current",
                native_message_id="layout-second-current",
                text="FINAL_CURRENT_USER_BODY\nEND_CURRENT_USER_BODY",
            )
            assert (await app.processor.handle(current, sender)).reason == "chat"
            after = datetime.now(UTC)
            assert len(wire) == (3 if protocol == "openai" else 2)
            if protocol == "gemini":
                assert wire[-1]["contents"][-1]["role"] == "user"
                texts = [part["text"] for part in wire[-1]["contents"][-1]["parts"]]
            else:
                assert wire[-1]["input"][-1]["role"] == "user"
                texts = [
                    item["content"]
                    if isinstance(item["content"], str)
                    else "".join(block["text"] for block in item["content"])
                    for item in wire[-1]["input"]
                ]
            if protocol == "openai":
                assert "instructions" not in wire[-1]
                assert wire[0]["input"][0] == wire[-1]["input"][0]
                assert wire[-1]["input"][0]["role"] == "developer"
                points = [
                    index
                    for index, item in enumerate(wire[-1]["input"])
                    if isinstance(item["content"], list)
                    and item["content"][-1].get("prompt_cache_breakpoint") == {"mode": "explicit"}
                ]
                assert points == [0, len(wire[-1]["input"]) - 4]
                assert "CURRENT_CHAT_INSTRUCTION" in texts[points[-1]]
                assert wire[-1]["input"][points[-1]]["role"] == "user"
                assert "HISTORY_ASSISTANT_REPLY" in texts[points[-1] + 1]
                assert wire[-1]["input"][points[-1] + 1]["role"] == "assistant"
                assert sum(action == "send_group_msg" for action, _ in _env.bot.calls) == 1
                await app.model_invocations.writer.drain()
                async with database.read_session() as reader:
                    rows = list(
                        await reader.scalars(
                            select(ModelInvocationModel).order_by(ModelInvocationModel.id)
                        )
                    )
                    assert [row.cache_creation_input_tokens for row in rows] == [None, None, 7]
                    assert rows[-1].cached_prompt_tokens == 11
                    assert rows[-1].cache_creation_5m_input_tokens is None
                    assert rows[-1].cache_creation_1h_input_tokens is None
            else:
                assert "prompt_cache_breakpoint" not in json.dumps(wire)
            joined = "".join(texts[1:] if protocol == "openai" else texts)
            host = texts[-2]
            assert host.startswith("\n\n<runtime_context>\n")
            assert host.endswith("\n</runtime_context>\n\n")
            state_json = host.partition("<runtime_context>\n")[2].removesuffix(
                "\n</runtime_context>\n\n"
            )
            state = json.loads(state_json)
            assert state["state"] == "no_active_work"
            assert next(reversed(state)) == "reply_hint"
            hint = state["reply_hint"]
            assert "send" in hint and "最终正文" in hint
            assert joined.count(hint) == 1
            # #566: every prepared runtime context carries the absolute current time.
            shown = re.fullmatch(
                r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) 星期(.) \(UTC\+8\)",
                state["current_time"],
            )
            assert shown is not None, state
            local = datetime.fromisoformat(shown[1]).replace(tzinfo=timezone(timedelta(hours=8)))
            assert shown[2] == "一二三四五六日"[local.weekday()]
            assert before.replace(microsecond=0) <= local <= after
            evidence = Path("test-results") / "runtime-current-time" / f"{protocol}.json"
            evidence.parent.mkdir(parents=True, exist_ok=True)
            evidence.write_text(
                json.dumps(
                    {
                        "protocol": protocol,
                        "runtime_context": state,
                        "request_window_utc": [before.isoformat(), after.isoformat()],
                        "requests": wire,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            assert joined.count("<runtime_context>") == joined.count("CURRENT_MATERIAL_VALUE") == 1
            assert joined.index("</runtime_context>") < joined.index("CURRENT_MATERIAL_VALUE")
            assert joined.index("CURRENT_MATERIAL_VALUE") < joined.index(current.text)
            assert joined.endswith(current.text) and texts[-1].endswith(current.text)
            assert texts[-3] + host + texts[-1] in joined
            async with database.read_session() as reader:
                saved = await projection_record(
                    reader, (await reader.scalars(select(PromptProjectionModel))).one()
                )
                assert "<runtime_context>" not in saved.payload_json
                assert hint not in saved.payload_json
                assert "CURRENT_MATERIAL_VALUE" not in saved.payload_json
                assert "cache_breakpoint" not in saved.payload_json
        finally:
            assert not await app.lifecycle._close_entries(app.lifecycle._entries)


async def test_current_deployment_three_entries_share_full_contract_and_fresh_material(
    database, tmp_path, tool_delivery_evidence
):
    # The deployment must expose the completion/wait guidance on the actual
    # Provider wire.
    evidence_dir, evidence = tool_delivery_evidence
    wire = []
    sessions = []

    def transport(request):
        wire.append(json.loads(request.content))
        sessions.append(request.headers["x-session-id"])
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {"role": "model", "parts": [{"text": "NO_REPLY"}]},
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 30,
                    "candidatesTokenCount": 1,
                    "totalTokenCount": 31,
                },
            },
        )

    async with httpx.AsyncClient(
        base_url="https://wire.invalid/", transport=httpx.MockTransport(transport)
    ) as client:
        provider = GeminiProvider(
            base_url="https://wire.invalid/",
            api_key="synthetic",
            timeout_seconds=2,
            max_retries=0,
            client=client,
        )
        app, env, message, sender = await _deployment(
            database, tmp_path, provider, subagents_enabled=True
        )
        try:
            state = app.main_agent_contract.state
            state.update({"slot": 1, "text": "CHAT_CURRENT_STATE"})
            assert (await app.processor.handle(message, sender)).reason == "chat"
            assert len(wire) == 1 and "CHAT_CURRENT_STATE" in _text(wire[0])
            async with database.read_session() as reader:
                original_public = await projection_record(
                    reader, (await reader.scalars(select(PromptProjectionModel))).one()
                )
                original_epoch = original_public.epoch_id
                original_items = json.loads(original_public.payload_json)

            identity = ConversationScope.group("80001", "20001")
            scope = await app.conversation_scopes.get(identity)
            actor = await self_actor(database, env)
            source = runtime(actor, env)
            config = await app.runtime_config.snapshot(group_id=env.space)
            token = await app.turn_coordinator.notify_message(
                scope.runtime_scope_key, TurnOrigin.SELF_INITIATIVE
            )
            snapshot = ConversationTurnSnapshot(
                conversation_id=scope.id,
                scope_key=scope.runtime_scope_key,
                generation=scope.generation,
                trigger_event_id=None,
                coordinator_version=token.version,
                initiative_run_id=actor.initiative_run_id,
            )
            state.update({"slot": 1, "text": "SELF_CURRENT_STATE"})

            async def validate():
                assert app.turn_coordinator.is_current(token)

            # Production runs SELF under the control work_resume activates with the
            # persisted SelfWorkSource the participation admission wrote.
            self_source = SelfWorkSource(
                origin="self_initiative",
                principal_kind="self",
                initiative_run_id=actor.initiative_run_id,
                conversation_id=scope.id,
                generation=scope.generation,
                space_id=env.space,
                presence_id=env.presence,
                bot_user_id="80001",
                actor_user_id="",
                instruction=actor.instruction,
                delivery_contract="return_to_caller",
                group_id="20001",
            )
            async with activate_work(
                WorkRepository(database),
                scope.id,
                scope.generation,
                f"initiative:{actor.initiative_run_id}",
                self_source,
                validate,
                deployment=app.chat.work_deployment,
            ):
                await app.chat.generate_self_initiative(
                    trigger=SelfInitiativeTrigger(
                        run_id=actor.initiative_run_id,
                        conversation_id=scope.id,
                        generation=scope.generation,
                        space_id=env.space,
                        presence_id=env.presence,
                        group_id="20001",
                        bot_user_id="80001",
                        instruction=actor.instruction,
                    ),
                    runtime=config,
                    turn_token=token,
                    turn_snapshot=snapshot,
                    before_model_request=validate,
                    source_runtime=source,
                )
            assert len(wire) == 2 and "SELF_CURRENT_STATE" in _text(wire[1])
            assert "CHAT_CURRENT_STATE" not in _text(wire[1])
            assert actor.instruction in _text(wire[1])
            async with database.read_session() as reader:
                self_public = await projection_record(
                    reader, (await reader.scalars(select(PromptProjectionModel))).one()
                )
                assert self_public.view_key == scope.id and self_public.epoch_id == original_epoch
                assert json.loads(self_public.payload_json) == original_items

            async with database.read_session() as reader:
                current = await reader.scalar(
                    select(ChatEventModel).where(ChatEventModel.origin_key == message.ingress_key)
                )
            clock = FakeClock(datetime.now(UTC))
            app.time_context._clock = clock
            task = await app.automation.create_task(
                {
                    "name": "完整当前合同",
                    "goal": "SCHEDULE_CURRENT_INSTRUCTION",
                    "trigger": {"type": "after", "seconds": 1},
                },
                actor=ToolActor(
                    user_id="10001",
                    bot_user_id="80001",
                    group_id="20001",
                    origin=TurnOrigin.USER_MESSAGE,
                    instruction=message.text,
                    event_id=current.id,
                    person_id=env.person,
                    conversation_id=scope.id,
                    presence_id=env.presence,
                ),
                conversation_key=scope.runtime_scope_key,
            )
            state.update({"slot": 1, "text": ""})
            clock.advance(2)
            due = await collect_due(
                app.automation_repository,
                worker_id="contract-fixture",
                now=clock.now(),
                lease_seconds=30,
                clock=clock.now,
            )
            assert len(due) == 1
            await app.automation_worker._process_guarded(due[0])
            scheduled_run = (await app.automation_repository.run_history(task.id))[0]
            assert scheduled_run.status is RunStatus.SUCCEEDED
            assert len(wire) == 3 and "SCHEDULE_CURRENT_INSTRUCTION" in _text(wire[2])
            assert "SELF_CURRENT_STATE" not in _text(wire[2]) and "短记录" not in _text(wire[2])
            async with database.read_session() as reader:
                schedule_public = await projection_record(
                    reader, (await reader.scalars(select(PromptProjectionModel))).one()
                )
                assert schedule_public.view_key == scope.id
                assert schedule_public.epoch_id == original_epoch
                assert json.loads(schedule_public.payload_json) == original_items

            # Every actual entry uses this application's deployed manifest and system.
            assert _fixed(wire[0]) == _fixed(wire[1]) == _fixed(wire[2])
            assert sessions == [f"yuki:{scope.id}:g{scope.generation}:main"] * 3
            assert wire[0]["generationConfig"]["maxOutputTokens"] == 4096

            # Admit an independent parent from the actual inbound source and run
            # its child through this application's executor and HTTP adapter.
            # The child has its own Work and Provider session; no VM is invoked.
            repository = WorkRepository(database)
            lease = await repository.acquire(scope.id, scope.generation)
            assert lease is not None
            parent_source = message_source(
                conversation_id=scope.id,
                generation=scope.generation,
                trigger_event_id=current.id,
                actor_person_id=current.author_person_id,
                actor_user_id=current.sender_user_id,
                presence_id=current.ingress_presence_id,
                bot_user_id=current.bot_user_id,
                principal_kind="person",
            )
            try:
                parent = await repository.accept(
                    lease,
                    source_key=f"event:{scope.id}:{current.id}",
                    source=parent_source,
                    goal="核对当前部署的子任务提示合同",
                )
                child_id = await SubagentRepository(repository).start(
                    lease,
                    parent["id"],
                    "current-contract-worker",
                    {"goal": "WORKER_CURRENT_INSTRUCTION"},
                    admission_enabled=True,
                )
            finally:
                await repository.release(lease)
            before_child = await repository.get(child_id)
            evidence["worker"] = {
                "parent_work_id": parent["id"],
                "child_work_id": child_id,
                "original_source": json.loads(before_child["source_json"]),
                "initial_state": before_child["state"],
            }
            executor = make_child_executor(
                repository,
                chat=app.chat,
                config=app.runtime_config,
                runner=app.chat.runtime.runner,
                load_tools=app.main_agent_contract.definitions,
            )
            assert await executor.run(child_id) is None
            final_child = await repository.get(child_id)
            evidence["worker"]["final_state"] = final_child["state"]
            assert final_child["state"] == "completed"
            assert final_child["source_json"] == before_child["source_json"]
            assert len(wire) == 4 and "WORKER_CURRENT_INSTRUCTION" in _text(wire[3])
            assert "reply_hint" in _text(wire[0])
            assert all("reply_hint" not in _text(body) for body in wire[1:])
            assert sessions[3] == f"yuki:{scope.id}:g{scope.generation}:work:{child_id}"
            assert wire[3]["tools"] == wire[0]["tools"]
            guidance_checks = []
            for body in wire:
                declared = {
                    item["name"]: item
                    for group in body["tools"]
                    for item in group.get("functionDeclarations", [])
                }
                wait_items = declared["wait"]["parametersJsonSchema"]["properties"]["for"]
                system_text = "\n".join(
                    part.get("text", "") for part in body["systemInstruction"]["parts"]
                )
                guidance_checks.append(
                    {
                        "child_id_guidance": "id" in declared["start_subtask"]["description"],
                        "wait_signals": sorted(
                            key
                            for item in wait_items["items"]["oneOf"]
                            for key in item["properties"]
                        )
                        == ["at", "message", "plugin_event", "question_event_id", "run", "seconds"],
                        "original_goal_and_delivery_guidance": all(
                            text in system_text for text in ("原目标", "交付")
                        ),
                    }
                )
            evidence.update(
                provider="GeminiProvider over MockTransport",
                entries=["chat", "self", "schedule", "worker"],
                entry_sources=[
                    {"entry": "chat", "source_event_id": current.id},
                    {"entry": "self", "initiative_run_id": actor.initiative_run_id},
                    {
                        "entry": "schedule",
                        "automation_id": task.id,
                        "automation_run_id": scheduled_run.id,
                    },
                    {
                        "entry": "worker",
                        "source_event_id": current.id,
                        "parent_work_id": parent["id"],
                        "child_work_id": child_id,
                    },
                ],
                guidance_checks=guidance_checks,
                code_program_executed=False,
            )
            assert all(all(checks.values()) for checks in guidance_checks), guidance_checks
            full = {tool.name: tool for tool in await app.main_agent_contract.definitions()}
            assert SANDBOX_TOOLS | WORKSPACE_TOOLS <= full.keys()
            assert {
                "manage_schedule",
                "manage_task",
                "set_short_note",
                "send",
            } <= full.keys()
            schema = full["manage_schedule"].parameters
            assert "steps" not in json.dumps(schema) and "goal" in json.dumps(schema)
            async with database.read_session() as reader:
                public = "\n".join(
                    [
                        (await projection_record(reader, row)).payload_json
                        for row in await reader.scalars(select(PromptProjectionModel))
                    ]
                )
                events = list(await reader.scalars(select(ChatEventModel)))
            assert all(
                value not in public
                for value in (
                    "CHAT_CURRENT_STATE",
                    "SELF_CURRENT_STATE",
                    actor.instruction,
                    "SCHEDULE_CURRENT_INSTRUCTION",
                )
            )
            assert len(events) == 2  # the actual seed and ordinary inbound only
            assert not sender.messages and not any(
                action.startswith("send_") for action, _ in env.bot.calls
            )
        finally:
            (evidence_dir / "wire.json").write_text(
                json.dumps({"sessions": sessions, "requests": wire}, ensure_ascii=False, indent=2)
                + "\n",
                encoding="utf-8",
            )
            evidence["wire_requests"] = len(wire)
            assert not await app.lifecycle._close_entries(app.lifecycle._entries)


async def test_original_gemini_work_provider_rename_keeps_contract_and_receipts(
    database, tmp_path, monkeypatch
):
    from tests.unit.test_history_dispatch_ownership import yield_each_activation_after

    wire, sessions, neutral = [], [], []

    def transport(request):
        wire.append(json.loads(request.content))
        sessions.append(request.headers["x-session-id"])
        if len(wire) == 1:
            parts = [
                {
                    "functionCall": {
                        "id": "original-accept",
                        "name": "manage_task",
                        "args": {"action": "start", "goal": "完成原始任务"},
                    },
                    "thoughtSignature": "original-paid-accept-signature",
                },
                {
                    "functionCall": {
                        "id": "original-send",
                        "name": "send",
                        "args": {"text": "ORIGINAL_SENT_RESULT"},
                    },
                    "thoughtSignature": "original-paid-send-signature",
                },
            ]
        elif len(wire) == 2:
            parts = [
                {
                    "functionCall": {"id": "original-read", "name": "get_schedules", "args": {}},
                    "thoughtSignature": "original-paid-private-read-signature",
                }
            ]
        else:
            parts = [
                {
                    "functionCall": {
                        "id": "renamed-complete",
                        "name": "manage_task",
                        "args": {"action": "finish"},
                    }
                }
            ]
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {"finishReason": "STOP", "content": {"role": "model", "parts": parts}}
                ],
                "usageMetadata": {
                    "promptTokenCount": 30,
                    "candidatesTokenCount": 5,
                    "totalTokenCount": 35,
                },
            },
        )

    class ObservedGemini(GeminiProvider):
        async def complete(self, request):
            neutral.append(request)
            return await super().complete(request)

    async with httpx.AsyncClient(
        base_url="https://wire.invalid/", transport=httpx.MockTransport(transport)
    ) as client:
        original = ObservedGemini(
            base_url="https://wire.invalid/",
            api_key="synthetic",
            timeout_seconds=2,
            max_retries=0,
            client=client,
            provider_name="gemini",
        )
        app, env, message, sender = await _deployment(database, tmp_path, original)
        yield_each_activation_after(monkeypatch, 2)
        try:
            config = await app.runtime_config.snapshot(group_id=env.space)
            original_contract = await app.runtime.main_turns.recovery_contract(config)
            original_profile_revision = app.models.profile_revision(ModelTask.CHAT_AGENT)
            assert (await app.processor.handle(message, sender)).reason == "chat"
            await app.model_invocations.writer.drain()
            repository = WorkRepository(database)
            async with database.read_session() as reader:
                old_work = dict((await reader.execute(select(work))).mappings().one())
                old_journal = dict((await reader.execute(select(journal))).mappings().one())
                old_budget = dict((await reader.execute(select(budgets))).mappings().one())
                old_effects = [
                    dict(row) for row in (await reader.execute(select(effects))).mappings()
                ]
                old_invocations = [
                    (row.id, row.profile_id, row.provider, row.model, row.prompt_tokens)
                    for row in await reader.scalars(
                        select(ModelInvocationModel).order_by(ModelInvocationModel.id)
                    )
                ]
            assert old_work["state"] == "queued" and old_work["model_requests"] == 2
            assert old_budget["models"] == 2 and len(wire) == 2
            assert old_journal["contract"] == original_contract
            store = ProtocolStore(database)
            old_private = await store.hydrate(json.loads(old_journal["payload_json"]))
            transcript = decode_transcript(old_private["transcript"])
            assert transcript.request().continuation.provider == "gemini"
            assert transcript.request().continuation.profile_id == "main"
            assert "original-paid-private-read-signature" in json.dumps(old_private)
            assert sum(action == "send_group_msg" for action, _ in env.bot.calls) == 1

            renamed_profile = _profile().model_copy(update={"provider": "agm"})
            assert renamed_profile.model_dump(exclude={"provider"}) == _profile().model_dump(
                exclude={"provider"}
            )
            renamed = ObservedGemini(
                base_url="https://wire.invalid/",
                api_key="synthetic",
                timeout_seconds=2,
                max_retries=0,
                client=client,
                provider_name="agm",
            )
            app.models.apply_catalog(
                _catalog(renamed_profile), ModelClientPool(injected_profiles={"main": renamed})
            )
            next_contract = await app.runtime.main_turns.recovery_contract(config)
            assert next_contract == original_contract
            assert app.models.profile_revision(ModelTask.CHAT_AGENT) == original_profile_revision
            # A connection label does not retire the original paid protocol contract.
            lease = await repository.acquire(old_work["conversation_id"], old_work["generation"])
            try:
                assert (
                    await WorkJournal(repository).load(lease, old_work["id"], next_contract)
                ).reason == "resume"
            finally:
                await repository.release(lease)
            await app.work_resumer.resume(await repository.get(old_work["id"]))
            await app.model_invocations.writer.drain()
            final = await repository.get(old_work["id"])
            assert final["id"] == old_work["id"] and final["source_key"] == old_work["source_key"]
            assert final["source_json"] == old_work["source_json"]
            assert final["state"] == "completed" and final["model_requests"] == 3
            # The paired root wake starts from the current composition (option D): the
            # renamed connection keeps the same fixed contract and Work, the original
            # native calls and signatures stay in the journal and leave with the old
            # chain; the last unobserved round is portable evidence with its original key.
            # neutral[2] is the original activation's yielded attempt on its own chain.
            assert len(wire) == 3 and neutral[2].request_chain_id == old_journal["chain_id"]
            assert neutral[2].continuation == transcript.request().continuation
            assert neutral[-1].request_chain_id != old_journal["chain_id"]
            assert neutral[-1].continuation is None
            resumed_parts = [part for item in wire[2]["contents"] for part in item["parts"]]
            assert not any(
                "functionCall" in part or "functionResponse" in part or "thoughtSignature" in part
                for part in resumed_parts
            )
            [evidence] = [
                json.loads(part["text"].strip())
                for part in resumed_parts
                if part.get("text", "").strip().startswith('{"kind": "work_unobserved_tool_round"')
            ]
            assert [(call["call_id"], call["tool"]) for call in evidence["calls"]] == [
                ("original-read", "get_schedules")
            ]
            assert evidence["calls"][0]["effect_key"] in {row["effect_key"] for row in old_effects}
            assert "ORIGINAL_SENT_RESULT" in json.dumps(wire[2], ensure_ascii=False)
            assert _fixed(wire[1]) == _fixed(wire[2])
            main_session = f"yuki:{old_work['conversation_id']}:g{old_work['generation']}"
            assert sessions == [
                f"{main_session}:main",
                f"{main_session}:work:{old_work['id']}",
                f"{main_session}:work:{old_work['id']}",
            ]
            assert sum(action == "send_group_msg" for action, _ in env.bot.calls) == 1
            async with database.read_session() as reader:
                final_budget = dict((await reader.execute(select(budgets))).mappings().one())
                retained = [
                    dict(row)
                    for row in (
                        await reader.execute(
                            select(effects).where(
                                effects.c.effect_key.in_([row["effect_key"] for row in old_effects])
                            )
                        )
                    ).mappings()
                ]
                records = [
                    (row.id, row.profile_id, row.provider, row.model, row.prompt_tokens)
                    for row in await reader.scalars(
                        select(ModelInvocationModel).order_by(ModelInvocationModel.id)
                    )
                ]
            assert final_budget["root_id"] == old_budget["root_id"] and final_budget["models"] == 3
            assert retained == old_effects
            # Two paid requests plus the synthetic pre-dispatch failure statistic.
            assert records[:3] == old_invocations and [row[2] for row in records] == [
                "gemini",
                "gemini",
                "gemini",
                "agm",
            ]
            assert await store.hydrate(json.loads(old_journal["payload_json"])) == old_private
        finally:
            assert not await app.lifecycle._close_entries(app.lifecycle._entries)


@pytest.mark.parametrize(
    ("read_history", "source_kind", "evicted"),
    [
        (False, "self", False),
        (True, "self", False),
        (False, "person", False),
        (True, "person", False),
        (True, "person", True),
    ],
)
async def test_sdk_history_grant_uses_common_conversation_without_scope_fork(
    database, tmp_path, monkeypatch, read_history, source_kind, evicted
):
    from tests.unit.test_history_dispatch_ownership import _scene, _tool

    provider = FakeLLMProvider(lambda request: "内部结束")
    env, harness, chat, _, message = await _scene(database, tmp_path, provider)
    original_runtime = []
    run = chat._run_agent

    async def capture_runtime(conversation_key, initial_messages, tool_runtime, **kwargs):
        original_runtime.append(tool_runtime)
        return await run(conversation_key, initial_messages, tool_runtime, **kwargs)

    monkeypatch.setattr(chat, "_run_agent", capture_runtime)
    await harness.processor.handle(message, MemorySender())
    async with database.read_session() as reader:
        before = await projection_record(
            reader, (await reader.scalars(select(PromptProjectionModel))).one()
        )
        original = (before.epoch_id, before.revision, before.payload_json)
    if source_kind == "person":
        source = original_runtime[0]
        assert source.require_actor().event_id is not None
    else:
        actor = await self_actor(database, env)
        source = replace(runtime(actor, env), runtime_config=await chat._runtime_config.snapshot())
    from yuki.persistence.scoped_event_uow import ScopedEventLedgerUnitOfWork

    scoped = ScopedEventLedgerUnitOfWork(database)
    added = await seed_scoped_event(
        scoped,
        scope=ConversationScope.group("80001", "20001"),
        origin_key="new-public-source-before-sdk",
        sender_user_id="10001",
        direction="inbound",
        content="SDK先采用的真实新公共事件",
        occurred_at=datetime(2026, 10, 12, 23, 11, 12, tzinfo=UTC),
    )
    event = added.event
    host = plugin_context(
        database,
        plugin_id="test.common-history",
        approved_permissions=(PluginPermission.AGENT_RUN,)
        + ((PluginPermission.MESSAGE_HISTORY_READ,) if read_history else ()),
        approval_revision="actual-offline-grant",
        ledger=harness.ledger,
        agent_runner=chat.runtime.runner,
        runtime_config=chat._runtime_config,
    )
    provider._responder = lambda request: _tool(
        "manage_task", {"action": "finish", "result": "SDK original result"}, "complete-sdk"
    )
    if evicted:
        await chat.runtime.main_turns._projections.invalidate_view(
            message.conversation_id, reason="capacity"
        )
    with host.invocation_scope(host.plugin_id, source):
        result = await host.agent.run("当前插件实际要求")
    assert result.ok and result.data["state"] == "completed"
    actual = provider.requests[-1].messages
    public = json.loads(original[2])
    for item in public:
        assert (item["message"]["content"] in [m.content for m in actual]) is read_history
    async with database.read_session() as reader:
        rows = [
            await projection_record(reader, row)
            for row in await reader.scalars(select(PromptProjectionModel))
        ]
        assert len(rows) == 1 and rows[0].view_key == message.conversation_id
        if not read_history:
            assert (rows[0].epoch_id, rows[0].revision, rows[0].payload_json) == original
        else:
            latest = json.loads(rows[0].payload_json)
            assert latest[: len(public)] == public
            new = [item for item in latest if event.id in item["event_ids"]]
            assert len(new) == 1 and "[07:11:12" in new[0]["message"]["content"]
            assert "SDK先采用的真实新公共事件" in "\n".join(m.content or "" for m in actual)
        adopted = json.loads(rows[0].payload_json)
        epoch = rows[0].epoch_id
    provider._responder = lambda request: "内部结束"
    await harness.processor.handle(
        replace(
            message,
            ingress_key="ordinary-after-sdk",
            native_message_id="ordinary-after-sdk",
            text="SDK之后的普通当前输入",
        ),
        MemorySender(),
    )
    async with database.read_session() as reader:
        final = await projection_record(
            reader, (await reader.scalars(select(PromptProjectionModel))).one()
        )
        assert final.epoch_id == epoch
        assert json.loads(final.payload_json)[: len(adopted)] == adopted
        assert "当前插件实际要求" not in final.payload_json
