"""Explicit compaction task anchors and exact persisted provider request replay."""

import asyncio
import hashlib
import json
import sqlite3
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import delete, select, update
from tests.conftest import build_harness, make_settings

# P10: explicit Invocation fixture contract; existing assertions are retained.
from tests.support.agent_backend import StubAgentBackend
from tests.support.social_identity_cases import social_env
from tests.support.work_session import WorkSession, invoke_tool
from tests.support.work_sources import message_source

from yuki.admin.models import WorkStorageRuntimeConfig
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.domain.messages import (
    ChatImage,
    ChatMessage,
    ChatRequest,
    ChatResponse,
    ChatTool,
    ProviderContinuation,
    ReasoningEffort,
    ToolCall,
    ToolFunction,
)
from yuki.identity.db_models import PresenceModel
from yuki.llm.anthropic_messages import AnthropicMessagesProvider
from yuki.llm.deepseek_responses import DeepSeekResponsesProvider
from yuki.llm.fake import FakeLLMProvider
from yuki.llm.gemini import GeminiProvider
from yuki.llm.openai_compatible import OpenAICompatibleProvider
from yuki.llm.openai_responses import OpenAIResponsesProvider
from yuki.llm.vendor_policy import ChatWireOptions
from yuki.model_runtime.executor import TaskModelExecutor
from yuki.model_runtime.models import (
    ModelCapability,
    ModelProfile,
    ModelProtocol,
    ModelRoute,
    ModelSearchMode,
    ModelTask,
)
from yuki.model_runtime.pool import ModelClientPool
from yuki.model_runtime.profiles import ModelProfileCatalog
from yuki.model_runtime.routes import ModelRouter
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.protocol_schema import objects, refs, usage
from yuki.runtime.protocol_store import ProtocolStore
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_journal import encode_transcript
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import journal
from yuki.runtime.work_source import parse_work_source
from yuki.services.agent_runner import AgentRunResult, AgentRuntime
from yuki.services.main_agent_turns import MainAgentTurnService
from yuki.services.native_tool_binder import NativeToolBinder
from yuki.services.turn_execution import TurnExecution
from yuki.services.turn_transcript import TurnTranscript
from yuki.social.models import OperationStatus, SocialTarget
from yuki.social.repository import SocialOperationRepository
from yuki.web.models import WebMode


async def _control(database, tmp_path, *, worker=False):
    env = await social_env(database, tmp_path)
    repo = WorkRepository(database)
    lease = await repo.acquire(env.context.conversation_id, 1)

    async def validate():
        assert await repo.valid(lease)

    control = WorkControl(
        repo,
        lease,
        "anchor-test",
        message_source(trigger_event_id=1),
        validate,
        deployment=WorkDeployment(subagents_enabled=True),
    )
    control.current = await repo.accept(
        lease, source_key="anchor-test", source=control.source, goal="retain the actual task"
    )
    if worker:
        from yuki.runtime.subagent_repository import SubagentRepository

        children = SubagentRepository(repo)
        identity = await children.start(
            lease,
            control.current["id"],
            "private-protocol-child",
            {"goal": "retain the actual task"},
            admission_enabled=True,
        )
        await repo.release(lease)
        child_lease = await children.acquire(identity)
        assert child_lease is not None

        async def validate_child():
            assert await repo.valid(child_lease)

        current = await repo.get(identity)
        control = WorkControl(
            repo,
            child_lease,
            current["source_key"],
            parse_work_source(current["source_json"]),
            validate_child,
            deployment=WorkDeployment(subagents_enabled=True),
        )
        control.current = current
    return control


async def preserve_paid_activation(control, session, transcript):
    """Exercise the new material supplier against a real restored protocol."""
    control.session = session
    supplier = Mock(side_effect=AssertionError("paid protocol cannot receive new activation facts"))
    runtime = SimpleNamespace(
        origin=TurnOrigin.SCHEDULED_AUTOMATION,
        visible_event_ids=frozenset(),
        work_control=control,
        activation_context=supplier,
    )
    execution = TurnExecution(
        SimpleNamespace(),
        (ChatMessage("user", "new activation must not replace paid input"),),
        runtime,
        None,
    )
    execution.state.transcript = transcript
    original = transcript.entries()
    assert not await execution._finalize_initial_layout()
    supplier.assert_not_called()
    assert execution.state.transcript.entries() == original


async def test_new_work_reuses_prepared_object_marked_for_deletion(database, tmp_path):
    control = await _control(database, tmp_path)
    identity = control.current["id"]
    original = ProtocolStore(database)
    value = {"items": [], "private": "same source"}
    digest = await original.put(value)
    async with original.publication(identity) as prepared:
        async with database.immediate_session() as writer:
            await original.publish_refs(writer, identity, prepared)
    async with database.immediate_session() as writer:
        await writer.execute(delete(refs).where(refs.c.work_id == identity))
        await writer.execute(
            update(objects).where(objects.c.sha256 == digest).values(deleting=True)
        )
    current = ProtocolStore(
        database, policy=WorkStorageRuntimeConfig(total_max_bytes=1, object_max_bytes=1)
    )
    assert await current.put(value) == digest
    async with current.publication(identity) as prepared:
        async with database.immediate_session() as writer:
            await current.publish_refs(writer, identity, prepared)
    assert await current.get(digest) == value
    async with database.read_session() as reader:
        assert (
            await reader.scalar(select(objects.c.deleting).where(objects.c.sha256 == digest))
            is False
        )
        assert (
            await reader.scalar(select(usage.c.byte_size)) == current._path(digest).stat().st_size
        )
    assert await original.cleanup(grace_seconds=0) == 0


async def test_gc_rechecks_object_reused_before_file_fence(database, tmp_path, monkeypatch):
    import yuki.runtime.protocol_store as module

    control = await _control(database, tmp_path)
    identity = control.current["id"]
    original = ProtocolStore(database)
    value = {"original": "paid response"}
    digest = await original.put(value)
    async with original.publication(identity) as prepared:
        async with database.immediate_session() as writer:
            await original.publish_refs(writer, identity, prepared)
    async with database.immediate_session() as writer:
        await writer.execute(delete(refs).where(refs.c.work_id == identity))
    marked = asyncio.Event()
    continue_gc = asyncio.Event()
    original_lock = module.timed_lock
    gc_task = None

    @asynccontextmanager
    async def file_fence(lock, phase):
        if asyncio.current_task() is gc_task:
            marked.set()
            await continue_gc.wait()
        async with original_lock(lock, phase):
            yield

    monkeypatch.setattr(module, "timed_lock", file_fence)
    gc_task = asyncio.create_task(original.cleanup(grace_seconds=0))
    try:
        await asyncio.wait_for(marked.wait(), timeout=5)
        current = ProtocolStore(database)
        assert await current.put(value) == digest
        async with current.publication(identity) as prepared:
            async with database.immediate_session() as writer:
                await current.publish_refs(writer, identity, prepared)
        continue_gc.set()
        assert await gc_task == 0
        assert await current.get(digest) == value
        async with database.read_session() as reader:
            assert (
                await reader.scalar(select(refs.c.sha256).where(refs.c.work_id == identity))
                == digest
            )
    finally:
        continue_gc.set()
        await asyncio.gather(gc_task, return_exceptions=True)


async def test_checkpoint_upgrade_removes_fixed_ceiling_and_preserves_media(tmp_path, monkeypatch):
    path = tmp_path / "deployed.sqlite3"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{path.as_posix()}")
    config = Config("alembic.ini")
    await asyncio.to_thread(command.upgrade, config, "0103")
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO runtime_work_media VALUES (?,?)", ("a" * 64, b"original"))
        db.commit()
        original = db.execute("SELECT * FROM runtime_work_media").fetchall()
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE runtime_checkpoint_quota SET bytes=67108865")
        db.rollback()
    await asyncio.to_thread(command.upgrade, config, "head")
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT * FROM runtime_work_media").fetchall() == original
        assert not db.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'quota_runtime_work_%' "
            "OR name = 'runtime_checkpoint_quota'"
        ).fetchall()
        content = b"x" * 67108865
        db.execute("UPDATE runtime_work_media SET content=?", (content,))
        assert db.execute("SELECT length(content) FROM runtime_work_media").fetchone() == (
            len(content),
        )
        assert {row[1] for row in db.execute("PRAGMA table_info(runtime_delivery_intents)")} == {
            "id",
            "work_id",
            "kind",
            "message_count",
            "state",
            "payload_json",
            "receipt_json",
            "created",
            "updated",
        }
        assert db.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.asyncio
@pytest.mark.parametrize("contract_changed", [False, True])
async def test_root_resume_uses_current_chat_and_task_material(
    database, tmp_path, contract_changed
):
    control = await _control(database, tmp_path)
    task = ChatMessage(
        "user",
        "original task plus its compiled runtime data",
        images=(ChatImage("data:image/png;base64,YXVkaXQ="),),
    )
    initial = (
        ChatMessage("system", "original fixed contract"),
        ChatMessage("user", "old rollup or historical user message"),
        ChatMessage("assistant", "old response"),
        task,
        ChatMessage("user", "transient work status"),
    )
    first = WorkSession(control, "original")
    transcript = await first.restore(TurnTranscript(initial))
    await control.repository.checkpoint(
        control.lease, control.current["id"], None, models=3, tools=2
    )
    control.current = await control.repository.get(control.current["id"])
    key = first.call_key("original-execution")
    await control.repository.prepare_effect(control.lease, control.current["id"], key, "tool")
    await control.repository.record_effect(
        key,
        "accepted",
        {
            "outcome": {
                "tool": "terminal_exec",
                "run_id": "original-execution",
                "pending": True,
                "uncertain": False,
                "side_effecting": True,
                "ok": True,
            },
            "result": "original execution accepted",
        },
    )
    first.record_search_sources(
        [
            (
                "https://example.org/verified-source",
                "Earlier public source",
                "Public search excerpt from the earlier investigation",
            ),
            ("file:///private/secret", "must not migrate"),
        ]
    )
    await first.save("paired")
    control.current = await control.repository.get(control.current["id"])
    fresh_task = ChatMessage("user", "new wakeup and refreshed runtime data")
    fresh_system = ChatMessage(
        "system", "new fixed contract" if contract_changed else initial[0].content
    )
    resumed = WorkSession(control, "new-contract" if contract_changed else "original")
    restored = await resumed.restore(TurnTranscript((fresh_system, fresh_task)))
    assert restored.chain_id != transcript.chain_id
    assert restored.request().messages[:2] == (fresh_system, fresh_task)
    assert all(
        task.content not in (message.content or "") for message in restored.request().messages
    )
    material = json.loads(restored.request().messages[-1].content)
    assert (await control.runtime_state())["goal"] == "retain the actual task"
    assert material["original_request"] == {"event_id": 1, "text": "hello"}
    assert material["execution_evidence"][0]["run_id"] == "original-execution"
    if contract_changed:
        source_message = restored.request().messages[2].content
        assert "https://example.org/verified-source" in source_message
        assert "Public search excerpt from the earlier investigation" in source_message
        assert '"truncated": false' in source_message
        assert "file:///private/secret" not in source_message
    current_initial = restored.request().messages
    for _ in range(20):
        restored.append(ChatMessage("assistant", "Completed public investigation notes. " * 200))
    for _ in range(16):
        restored.append(ChatMessage("assistant", "Recent completed check."))
    from tests.support.current_compact import compact_session

    control.session = resumed
    compacted, provider = await compact_session(database, control, current_initial)
    assert len(provider.requests) == 1
    assert compacted.chain_id != restored.chain_id
    assert compacted.request().messages[:2] == (fresh_system, fresh_task)
    assert resumed.progress["task_material"]["execution_checkpoint"].startswith("Verified results")
    row = await control.repository.get(control.current["id"])
    assert row["model_requests"] == 4 and row["tool_calls"] == 2
    again = WorkSession(control, resumed.contract)
    control.session = again
    again_initial = (fresh_system, fresh_task)
    await again.restore(TurnTranscript(again_initial))
    assert "execution_checkpoint" in again.progress["task_material"]
    for _ in range(20):
        again.transcript.append(ChatMessage("assistant", "Further completed checks. " * 200))
    twice, provider = await compact_session(database, control, again_initial)
    assert len(provider.requests) == 1
    assert twice.request().messages[:2] == again_initial
    await control.repository.release(control.lease)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider_type, protocol",
    [
        (GeminiProvider, ModelProtocol.GEMINI),
        (AnthropicMessagesProvider, ModelProtocol.ANTHROPIC_MESSAGES),
    ],
)
async def test_native_provider_brand_rename_resumes_paid_work(
    database, tmp_path, monkeypatch, provider_type, protocol
):
    control = await _control(database, tmp_path, worker=True)
    work_id = control.current["id"]
    old_profile = ModelProfile(
        id="original-connection",
        provider=provider_type.provider_name,
        protocol=protocol,
        base_url="https://wire.invalid/v1",
        api_key_env="TEST_KEY",
        model="thinking-model",
        timeout_seconds=2,
        max_retries=0,
        default_temperature=0.5,
        default_max_output_tokens=8192,
        headers={"x-client-label": "unchanged"},
        capabilities=frozenset({ModelCapability.REASONING, ModelCapability.TOOLS}),
    )

    def catalog(profile):
        return ModelProfileCatalog(
            profiles={profile.id: profile},
            routes={task: ModelRoute(task=task, profile_id=profile.id) for task in ModelTask},
        )

    captured = []

    def transport(request):
        captured.append((request.url, request.headers["x-session-id"], request.content))
        if provider_type is GeminiProvider:
            parts = (
                [
                    {
                        "functionCall": {"name": "workspace_read", "args": {}},
                        "thoughtSignature": "original-paid-signature",
                    }
                ]
                if len(captured) == 1
                else [{"text": "done"}]
            )
            body = {
                "candidates": [
                    {"finishReason": "STOP", "content": {"role": "model", "parts": parts}}
                ]
            }
        else:
            blocks = (
                [
                    {
                        "type": "thinking",
                        "thinking": "original private reasoning",
                        "signature": "original-paid-signature",
                    },
                    {
                        "type": "tool_use",
                        "id": "original-call",
                        "name": "workspace_read",
                        "input": {},
                    },
                ]
                if len(captured) == 1
                else [{"type": "text", "text": "done"}]
            )
            body = {
                "stop_reason": "tool_use" if len(captured) == 1 else "end_turn",
                "content": blocks,
            }
        return httpx.Response(200, json=body)

    mock_transport = httpx.MockTransport(transport)

    async def handle(_transport, request):
        return await mock_transport.handle_async_request(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    old_pool = ModelClientPool(secret_overrides={"TEST_KEY": "synthetic"})
    models = TaskModelExecutor(router=ModelRouter(catalog(old_profile)), pool=old_pool)
    old_adapter = old_pool.get(old_profile)
    first_contract = models.profile_revision(ModelTask.CHAT_AGENT)
    first = WorkSession(control, first_contract)
    task = ChatMessage("user", "original task")
    transcript = await first.restore(TurnTranscript((ChatMessage("system", "fixed"), task)))
    session_id = f"yuki:{control.lease.conversation_id}:g1:work:{work_id}"
    initial = ChatRequest(
        messages=transcript.request().messages,
        model=old_profile.model,
        tools=(ChatTool("workspace_read", "Read", {"type": "object"}),),
        request_chain_id=transcript.chain_id,
        provider_session_id=session_id,
    )
    try:
        await control.reserve_request()
        answer = await models.execute(ModelTask.CHAT_AGENT, initial)
        original_continuation = answer.continuation
        assert original_continuation is not None
        transcript.accept(original_continuation)
        call = answer.tool_calls[0]
        executions = 0

        async def execute_once():
            nonlocal executions
            executions += 1
            return '{"ok":true,"data":{"status":"succeeded","run_id":"original-execution"}}'

        await invoke_tool(first, call, execute_once, side_effecting=False)
        # Crash after accepting the original effect, before pairing its result.
        await first.save("response", (call,))
        async with database.read_session() as reader:
            raw = await reader.scalar(
                select(journal.c.payload_json).where(journal.c.work_id == work_id)
            )
        manifest = json.loads(raw)
        original_ref = manifest["transcript"]["continuation"]
        original_object = await first.journal.objects.get(original_ref)

        renamed = old_profile.model_copy(update={"provider": "agm"})
        new_pool = ModelClientPool(secret_overrides={"TEST_KEY": "synthetic"})
        models.apply_catalog(catalog(renamed), new_pool)
        next_contract = models.profile_revision(ModelTask.CHAT_AGENT)
        assert next_contract == first_contract
        for fields in (
            {"base_url": "https://different.invalid/v1"},
            {"model": "different-model"},
            {"api_key_env": "DIFFERENT_KEY"},
            {"provider": "fake"},
            {"headers": {"x-client-label": "different"}},
            {"wire_options": ChatWireOptions(reasoning="budget", thinking_budget_tokens=2048)},
        ):
            different = renamed.model_copy(update=fields)
            router = ModelRouter(catalog(different))
            actual_revision = TaskModelExecutor.profile_revision(
                SimpleNamespace(_runtime=lambda router=router: (router, new_pool)),
                ModelTask.CHAT_AGENT,
            )
            assert actual_revision != first_contract

        resumed_control = WorkControl(
            control.repository,
            control.lease,
            control.source_key,
            control.source,
            control.validate,
            deployment=WorkDeployment(subagents_enabled=True),
        )
        resumed_control.current = await control.repository.get(work_id)
        resumed = WorkSession(resumed_control, next_contract)
        loaded = await resumed.journal.load(control.lease, work_id, next_contract)
        assert loaded.reason == "resume"
        restored = await resumed.restore(TurnTranscript((ChatMessage("user", "new wakeup"),)))
        assert restored.chain_id == transcript.chain_id
        assert restored.continuation == original_continuation
        assert restored.continuation.provider == provider_type.provider_name
        assert resumed.uses_recovery_transcript and "chain_links" not in resumed.progress
        assert executions == 1 and len(captured) == 1
        sequence = restored.request()
        continuation_request = replace(
            initial,
            messages=sequence.messages,
            continuation=sequence.continuation,
            continuation_items=sequence.items,
        )
        expected = httpx.Request(
            "POST",
            "https://wire.invalid",
            json=old_adapter._build_payload(
                models.capacity_request(ModelTask.CHAT_AGENT, continuation_request)
            ),
        ).content
        for wrong in (
            replace(original_continuation, profile_id="different-connection"),
            replace(original_continuation, protocol=ModelProtocol.RESPONSES.value),
        ):
            with pytest.raises(ValueError, match="different model profile"):
                await models.execute(
                    ModelTask.CHAT_AGENT, replace(continuation_request, continuation=wrong)
                )
        assert len(captured) == 1
        await resumed_control.reserve_request()
        continued = await models.execute(ModelTask.CHAT_AGENT, continuation_request)
        assert continued.continuation is not None and continued.continuation.provider == "agm"
        restored.accept(continued.continuation)
        await resumed.save("paired")
        assert captured[1][0] == captured[0][0] and captured[1][1] == session_id
        assert captured[1][2] == expected
        assert b"original-paid-signature" in expected and b"original-execution" in expected
        assert executions == 1 and len(captured) == 2
        assert await first.journal.objects.get(original_ref) == original_object
        row = await control.repository.get(work_id)
        assert (row["model_requests"], row["tool_calls"]) == (2, 1)
    finally:
        await models.close()
        await control.repository.release(control.lease)


@pytest.mark.asyncio
async def test_work_changes_from_deepseek_to_gemini_without_replaying_old_effect(
    database, tmp_path
):
    control = await _control(database, tmp_path)
    capabilities = frozenset({ModelCapability.REASONING, ModelCapability.TOOLS})

    def catalog(profile):
        return ModelProfileCatalog(
            profiles={profile.id: profile},
            routes={task: ModelRoute(task=task, profile_id=profile.id) for task in ModelTask},
        )

    old_profile = ModelProfile(
        id="pro",
        provider="deepseek",
        protocol=ModelProtocol.RESPONSES,
        base_url="https://deepseek.invalid",
        api_key_env="TEST_KEY",
        model="deepseek-chat",
        timeout_seconds=2,
        max_retries=0,
        default_temperature=0.5,
        default_max_output_tokens=8192,
        capabilities=capabilities,
    )
    models = TaskModelExecutor(router=ModelRouter(catalog(old_profile)), pool=ModelClientPool())
    first_contract = models.profile_revision(ModelTask.CHAT_AGENT)
    task = ChatMessage("user", "Finish the original Work")
    first = WorkSession(control, first_contract)
    previous = await first.restore(
        TurnTranscript((ChatMessage("system", "Old DeepSeek contract"), task)),
    )
    previous.accept(
        ProviderContinuation("deepseek", "responses", ({"id": "opaque-old-provider"},), "pro")
    )
    await control.repository.checkpoint(control.lease, control.current["id"], None, models=3)
    control.current = await control.repository.get(control.current["id"])
    old_call = ToolCall("already-done", ToolFunction("workspace_read", "{}"))
    executions = 0

    async def execute_once():
        nonlocal executions
        executions += 1
        return '{"ok":true,"data":{"run_id":"run-fixed","status":"succeeded"}}'

    await invoke_tool(first, old_call, execute_once, side_effecting=False)
    first.record_search_sources(
        [
            (
                "https://example.org/source",
                "Public source",
                "Published public excerpt " + "a" * 530,
            ),
            ("http://localhost/private", "Internal source"),
            ("file:///private/data", "Local file"),
        ]
    )
    # Simulate a crash after the effect was accepted, before its result was paired.
    await first.save("response", (old_call,))
    old_id = control.current["id"]

    captured = []

    def transport(request):
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {"role": "model", "parts": [{"text": "continuing"}]},
                    }
                ]
            },
        )

    async with httpx.AsyncClient(
        base_url="https://gemini.invalid", transport=httpx.MockTransport(transport)
    ) as client:
        gemini = GeminiProvider(
            base_url="https://gemini.invalid",
            api_key="synthetic",
            timeout_seconds=2,
            max_retries=0,
            client=client,
        )
        new_profile = ModelProfile(
            id="gemini",
            provider="gemini",
            protocol=ModelProtocol.GEMINI,
            base_url="https://gemini.invalid",
            api_key_env="TEST_KEY",
            model="gemini-3.8-flash",
            timeout_seconds=2,
            max_retries=0,
            default_temperature=0.5,
            default_max_output_tokens=8192,
            search_mode=ModelSearchMode.NATIVE,
            capabilities=capabilities | {ModelCapability.NATIVE_WEB_SEARCH},
        )
        models.apply_catalog(
            catalog(new_profile), ModelClientPool(injected_profiles={"gemini": gemini})
        )
        next_contract = models.profile_revision(ModelTask.CHAT_AGENT)
        assert next_contract != first_contract
        resumed_control = WorkControl(
            control.repository,
            control.lease,
            control.source_key,
            control.source,
            control.validate,
            deployment=WorkDeployment(subagents_enabled=True),
        )
        resumed_control.current = await control.repository.get(old_id)
        resumed = WorkSession(resumed_control, next_contract)
        resumed_control.session = resumed
        fresh_task = ChatMessage("user", "Fresh wakeup")
        restored = await resumed.restore(
            TurnTranscript((ChatMessage("system", "New Gemini contract"), fresh_task)),
        )
        sequence = restored.request()
        assert sequence.continuation is None and not sequence.items
        assert all(message.response_item is None for message in sequence.messages)
        assert sequence.messages[0].content == "New Gemini contract"
        material = json.loads(sequence.messages[-1].content)
        assert (await resumed_control.runtime_state())["goal"] == "retain the actual task"
        assert material["original_request"] == {"event_id": 1, "text": "hello"}
        assert not any(task.content in (message.content or "") for message in sequence.messages)
        assert any("run-fixed" in (message.content or "") for message in sequence.messages)
        assert any(
            "https://example.org/source" in (message.content or "") for message in sequence.messages
        )
        assert any(
            '"truncated": true' in (message.content or "")
            and "Published public excerpt" in (message.content or "")
            for message in sequence.messages
        )
        assert all("localhost" not in (message.content or "") for message in sequence.messages)
        assert resumed_control.known_effects[0]["run_id"] == "run-fixed"
        assert executions == 1
        assert resumed_control.current["id"] == old_id
        assert (
            resumed_control.current["model_requests"],
            resumed_control.current["tool_calls"],
        ) == (3, 1)

        common_tools = (
            ChatTool("workspace_read", "Read workspace", {"type": "object"}),
            ChatTool("web_search", "Search externally", {"type": "object"}),
            ChatTool("read_webpage", "Read page externally", {"type": "object"}),
        )
        binder = NativeToolBinder()
        excluded = binder.excluded_function_names(
            protocol=models.protocol(ModelTask.CHAT_AGENT),
            capabilities=models.capabilities(ModelTask.CHAT_AGENT),
            allowed_capabilities=frozenset({"web"}),
            web_mode=WebMode.NATIVE,
            search_mode=models.search_mode(ModelTask.CHAT_AGENT),
        )
        tools = tuple(tool for tool in common_tools if tool.name not in excluded)
        native = binder.bind(
            protocol=models.protocol(ModelTask.CHAT_AGENT),
            capabilities=models.capabilities(ModelTask.CHAT_AGENT),
            allowed_capabilities=frozenset({"web"}),
            web_mode=WebMode.NATIVE,
            search_mode=models.search_mode(ModelTask.CHAT_AGENT),
        )
        assert [tool.name for tool in tools] == ["workspace_read"]
        await resumed_control.reserve_request()
        await models.execute(
            ModelTask.CHAT_AGENT,
            ChatRequest(
                messages=sequence.messages,
                continuation=sequence.continuation,
                continuation_items=sequence.items,
                model="gemini-3.8-flash",
                tools=tools,
                native_tools=native,
                thinking_enabled=True,
                reasoning_effort=ReasoningEffort.LOW,
                request_chain_id=restored.chain_id,
            ),
        )
    assert executions == 1 and len(captured) == 1
    payload = captured[0]
    assert payload["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}
    assert payload["tools"] == [
        {
            "functionDeclarations": [
                {
                    "name": "workspace_read",
                    "description": "Read workspace",
                    "parametersJsonSchema": {"type": "object"},
                }
            ]
        },
        {"googleSearch": {}},
    ]
    assert "opaque-old-provider" not in json.dumps(payload)
    assert "run-fixed" in json.dumps(payload)
    current = await control.repository.get(old_id)
    assert (current["model_requests"], current["tool_calls"]) == (4, 1)
    await control.repository.release(control.lease)


@pytest.mark.asyncio
async def test_runner_resumes_gemini_work_on_deepseek_without_old_send_or_native_tool(
    database, tmp_path
):
    control = await _control(database, tmp_path)
    old_id = control.current["id"]
    task = ChatMessage("user", "Finish the original task after checking sources")
    first = WorkSession(control, "gemini-contract")
    transcript = await first.restore(
        TurnTranscript((ChatMessage("system", "old Gemini contract"), task)),
    )
    transcript.accept(
        ProviderContinuation(
            "gemini",
            "gemini",
            ({"role": "model", "parts": [{"text": "private", "thoughtSignature": "opaque"}]},),
            "gemini-old",
        )
    )
    sent = 0

    async def confirmed_send():
        nonlocal sent
        sent += 1
        return '{"ok":true,"data":{"status":"succeeded","target":"original"}}'

    await invoke_tool(
        first,
        ToolCall("sent-before-cutover", ToolFunction("send_message", '{"text":"delivered"}')),
        confirmed_send,
    )
    assert control.known_effects[-1]["delivered_message"] is True
    first.record_search_sources(
        [
            ("https://example.org/public", "Verified public source", "Public excerpt"),
            ("http://localhost/private", "Never migrate"),
        ]
    )
    await control.repository.checkpoint(control.lease, old_id, None, models=2)
    control.current = await control.repository.get(old_id)
    await first.save("paired")

    captured = []

    def transport(request):
        captured.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "response-new",
                "status": "completed",
                "output": [
                    {
                        "type": "function_call",
                        "id": "call-new",
                        "call_id": "call-new",
                        "name": "workspace_read",
                        "arguments": "{}",
                        "status": "completed",
                    }
                ],
            },
        )

    async with httpx.AsyncClient(
        base_url="https://deepseek.invalid", transport=httpx.MockTransport(transport)
    ) as client:
        deepseek = DeepSeekResponsesProvider(
            base_url="https://deepseek.invalid",
            api_key="synthetic",
            timeout_seconds=2,
            max_retries=0,
            client=client,
        )
        profile = ModelProfile(
            id="deepseek-new",
            provider="deepseek",
            protocol=ModelProtocol.RESPONSES,
            base_url="https://deepseek.invalid",
            api_key_env="SYNTHETIC_KEY",
            model="deepseek-flash",
            timeout_seconds=2,
            max_retries=0,
            default_temperature=0.5,
            default_max_output_tokens=1024,
            capabilities=frozenset({ModelCapability.REASONING, ModelCapability.TOOLS}),
            search_mode=ModelSearchMode.EXTERNAL,
        )
        catalog = ModelProfileCatalog(
            profiles={profile.id: profile},
            routes={task: ModelRoute(task=task, profile_id=profile.id) for task in ModelTask},
        )
        models = TaskModelExecutor(
            router=ModelRouter(catalog),
            pool=ModelClientPool(injected_profiles={profile.id: deepseek}),
        )
        harness = build_harness(
            database,
            make_settings(
                database.url,
                web_enabled=True,
                web_mode=WebMode.BOTH,
                tavily_api_key="synthetic",
            ),
            FakeLLMProvider(),
        )
        chat = harness.processor._chat
        chat.runtime.runner._models = models
        resumed = WorkControl(
            control.repository,
            control.lease,
            control.source_key,
            control.source,
            control.validate,
            deployment=WorkDeployment(subagents_enabled=True),
        )
        resumed.current = await control.repository.get(old_id)
        common_tools = (
            ChatTool("workspace_read", "Read workspace", {"type": "object"}),
            ChatTool("web_search", "Search externally", {"type": "object"}),
        )
        reads = 0

        class Backend(StubAgentBackend):
            def parallel_safe(self, *args):
                return False

            def is_side_effecting(self, *args):
                return False

            async def execute_call(self, invocation):
                nonlocal reads
                reads += 1
                return '{"ok":true,"data":{"read":"current"}}'

        runtime = AgentRuntime(
            origin=TurnOrigin.USER_MESSAGE,
            actor_user_id="1001",
            actor_is_superuser=False,
            conversation_key="cutover-runner",
            current_group_id=None,
            bot_user_id="9999",
            gateway=None,
            runtime_config=await chat._runtime_config.snapshot(),
            allowed_capabilities=frozenset({"web"}),
            fixed_tools=common_tools,
            work_control=resumed,
        )
        from yuki.runtime.work_budget import limit

        # One new request on top of the two paid ones: an explicit root total.
        async with control.repository.database.immediate_session() as writer:
            await limit(writer, old_id, models=3, tools=None)
        result = await chat.runtime.runner.run(
            (ChatMessage("system", "new DeepSeek contract"), ChatMessage("user", "wakeup")),
            runtime,
            Backend(),
        )

    assert result.work_state == "suspended" and result.suppress_delivery
    assert sent == 1 and reads == 1 and len(captured) == 1
    assert resumed.current["id"] == old_id
    payload = captured[0]
    assert [tool["name"] for tool in payload["tools"]] == ["workspace_read", "web_search"]
    assert "opaque" not in json.dumps(payload)
    assert "https://example.org/public" in json.dumps(payload)
    assert "localhost" not in json.dumps(payload)
    assert "delivered_message" in json.dumps(payload)
    assert payload["input"][-1] == {"role": "user", "content": "wakeup"}
    new_material = payload["input"][-2]["content"]
    assert new_material.startswith("\n\n{") and new_material.endswith("\n\n")
    assert json.loads(new_material)["kind"] == "work_current_material"
    row = await control.repository.get(old_id)
    assert (row["model_requests"], row["tool_calls"]) == (3, 2)
    await control.repository.release(control.lease)


@pytest.mark.asyncio
@pytest.mark.parametrize("last_part", ["succeeded", "missing", "uncertain"])
@pytest.mark.parametrize("boundary", ["contract_changed", "source_changed"])
async def test_provider_change_keeps_original_sequence_unknown_and_allows_new_owned_calls(
    database, tmp_path, last_part, boundary
):
    control = await _control(database, tmp_path)
    task = ChatMessage("user", "Continue this Work without sending again")
    first = WorkSession(control, "deepseek-contract")
    await first.restore(
        TurnTranscript((ChatMessage("system", "DeepSeek"), task)),
    )
    call = ToolCall("sequence-call", ToolFunction("send", '{"text":"four parts"}'))
    effect_key = first.call_key(call.id)
    assert await control.repository.prepare_effect(
        control.lease, control.current["id"], effect_key, "tool"
    )
    async with database.read_session() as session:
        conversation = await session.get(CanonicalConversationModel, control.lease.conversation_id)
        assert conversation is not None and conversation.space_id is not None
        target = SocialTarget(kind="space", id=conversation.space_id)
        presence_id = await session.scalar(select(PresenceModel.id).limit(1))
        assert presence_id is not None
    receipts = SocialOperationRepository(database)
    source_turn_id = f"{control.lease.conversation_id}:event:1"
    chunks = ("part one", "part two", "part three", "part four")
    await receipts.prepare(
        source_turn_id=source_turn_id,
        tool_call_id=call.id,
        source_conversation_id=control.lease.conversation_id,
        action="send_message_sequence",
        target=target,
        payload={"original": {"text": "four parts"}, "chunks": chunks},
    )
    prefix = hashlib.sha256(call.id.encode()).hexdigest()[:24]
    for index, chunk in enumerate(chunks):
        if index == 3 and last_part == "missing":
            continue
        part = await receipts.prepare(
            source_turn_id=source_turn_id,
            tool_call_id=f"seq:{prefix}:{index}",
            source_conversation_id=control.lease.conversation_id,
            action="send_message",
            target=target,
            payload={"text": chunk},
        )
        assert await receipts.claim(part.operation_id, presence_id=presence_id)
        async with database.immediate_session() as session:
            await receipts.finish(
                part.operation_id,
                status=OperationStatus.UNCERTAIN
                if index == 3 and last_part == "uncertain"
                else OperationStatus.SUCCEEDED,
                session=session,
            )
    await first.save("response", (call,))
    original = await control.repository.get(control.current["id"])
    if boundary == "source_changed":
        async with database.immediate_session() as session:
            conversation = await session.get(
                CanonicalConversationModel, control.lease.conversation_id
            )
            conversation.prompt_source_revision += 1

    async def restart():
        restarted_control = WorkControl(
            control.repository,
            control.lease,
            control.source_key,
            control.source,
            control.validate,
            deployment=WorkDeployment(subagents_enabled=True),
        )
        restarted_control.current = await control.repository.get(control.current["id"])
        resumed = WorkSession(
            restarted_control,
            "gemini-contract" if boundary == "contract_changed" else "deepseek-contract",
        )
        transcript = await resumed.restore(
            TurnTranscript((ChatMessage("system", "Gemini"), ChatMessage("user", "wakeup"))),
        )
        return restarted_control, resumed, transcript

    invoked = 0

    async def new_operation():
        nonlocal invoked
        invoked += 1
        return '{"ok":true}'

    for attempt in range(2):
        restarted_control, resumed, transcript = await restart()
        assert transcript.request().continuation is None
        assert any(
            '"status": "unknown"' in (message.content or "")
            and effect_key in (message.content or "")
            for message in transcript.request().messages
        )
        assert any(effect.get("uncertain") for effect in restarted_control.known_effects)
        original_receipt = json.loads(await resumed.journal.effect_result(effect_key))
        assert original_receipt.get("uncertain") is True
        assert await resumed.journal.effect_state(effect_key) == "prepared"
        allowed = await invoke_tool(
            resumed,
            ToolCall(f"new-operation-{attempt}", ToolFunction("workspace_write", "{}")),
            new_operation,
            side_effecting=True,
        )
        assert json.loads(allowed).get("ok") is not False
    assert invoked == 2
    current = await control.repository.get(control.current["id"])
    assert (current["model_requests"], current["tool_calls"]) == (
        original["model_requests"],
        original["tool_calls"] + 2,
    )
    await control.repository.release(control.lease)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider_type", [OpenAICompatibleProvider, AnthropicMessagesProvider, GeminiProvider]
)
async def test_native_checkpoint_replays_exact_http_after_sqlite_restart(
    database, tmp_path, provider_type
):
    control = await _control(database, tmp_path, worker=True)
    task = ChatMessage("user", "original task")
    first = WorkSession(control, "unchanged-profile")
    transcript = await first.restore(TurnTranscript((ChatMessage("system", "fixed"), task)))
    if provider_type is AnthropicMessagesProvider:
        tail = (
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "private", "signature": "original-signature"},
                    {"type": "tool_use", "id": "original-call", "name": "read", "input": {}},
                ],
            },
        )
        answer = {"content": [{"type": "text", "text": "done"}], "stop_reason": "end_turn"}
    elif provider_type is GeminiProvider:
        tail = (
            {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {"name": "read", "args": {}},
                        "thoughtSignature": "original-signature",
                    }
                ],
                "_call_ids": ["original-call"],
            },
        )
        answer = {
            "candidates": [
                {"finishReason": "STOP", "content": {"role": "model", "parts": [{"text": "done"}]}}
            ]
        }
    else:
        tail = (
            {
                "role": "assistant",
                "content": None,
                "reasoning_details": [
                    {"type": "reasoning.encrypted", "data": "original-signature"}
                ],
                "tool_calls": [
                    {
                        "id": "original-call",
                        "type": "function",
                        "function": {"name": "read", "arguments": "{}"},
                    }
                ],
            },
        )
        answer = {"choices": [{"finish_reason": "stop", "message": {"content": "done"}}]}
    transcript.accept(
        ProviderContinuation(provider_type.provider_name, provider_type.protocol, tail)
    )
    transcript.append_result("original-call", '{"ok":true,"execution_id":"original-execution"}')
    transcript.append(ChatMessage("user", "redirect after receipt"))
    await control.repository.checkpoint(
        control.lease, control.current["id"], None, models=3, tools=1
    )
    control.current = await control.repository.get(control.current["id"])
    captured = []

    def transport(req):
        captured.append(req.content)
        return httpx.Response(200, json=answer)

    async with httpx.AsyncClient(
        base_url="https://wire.invalid/v1/", transport=httpx.MockTransport(transport)
    ) as client:
        adapter = provider_type(
            base_url="https://wire.invalid/v1/",
            api_key="synthetic",
            timeout_seconds=1,
            max_retries=0,
            client=client,
        )

        async def capture(value):
            sequence = value.request()
            await adapter.complete(
                ChatRequest(
                    messages=sequence.messages,
                    continuation=sequence.continuation,
                    continuation_items=sequence.items,
                    model="thinking-model",
                    tools=(ChatTool("read", "Read", {"type": "object"}),),
                    thinking_enabled=True,
                    max_output_tokens=8192,
                    request_chain_id=value.chain_id,
                )
            )

        await capture(transcript)
        await first.save("paired")
        resumed_session = WorkSession(control, "unchanged-profile")
        restored = await resumed_session.restore(
            TurnTranscript((ChatMessage("user", "new wakeup"),))
        )
        assert restored.chain_id == transcript.chain_id
        await preserve_paid_activation(control, resumed_session, restored)
        await capture(restored)
    assert captured[0] == captured[1]
    assert b"original-signature" in captured[1] and b"original-execution" in captured[1]
    assert b"new wakeup" not in captured[1]
    row = await control.repository.get(control.current["id"])
    assert row["model_requests"] == 3 and row["tool_calls"] == 1
    await control.repository.release(control.lease)


@pytest.mark.asyncio
@pytest.mark.parametrize("contract_changed", [False, True])
@pytest.mark.parametrize(
    "bad_anchor", [[], encode_transcript(TurnTranscript((ChatMessage("invalid", "invalid role"),)))]
)
async def test_retired_compaction_anchor_does_not_block_original_recovery(
    database, tmp_path, contract_changed, bad_anchor
):
    control = await _control(database, tmp_path, worker=True)
    task = ChatMessage("user", "task")
    first = WorkSession(control, "same")
    await first.restore(TurnTranscript((task,)))
    await first.save("paired")
    async with database.immediate_session() as session:
        raw = await session.scalar(
            select(journal.c.payload_json).where(journal.c.work_id == control.current["id"])
        )
        payload = await first.journal.objects.hydrate(json.loads(raw))
        payload["metadata"]["compaction_anchor"] = bad_anchor
        await session.execute(
            update(journal)
            .where(journal.c.work_id == control.current["id"])
            .values(payload_json=json.dumps(payload))
        )
    resumed = WorkSession(control, "changed" if contract_changed else "same")
    refreshed = await resumed.restore(TurnTranscript((task,)))
    assert refreshed.request().messages[0] == task
    await control.repository.release(control.lease)


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [False, True])
async def test_worker_without_legacy_anchor_resumes_original_task(
    database, tmp_path, monkeypatch, native
):
    control = await _control(database, tmp_path, worker=True)
    first = WorkSession(control, "same")
    transcript = await first.restore(TurnTranscript((ChatMessage("user", "historical input"),)))
    continuation = ProviderContinuation(
        "gemini",
        "gemini",
        (
            {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {"id": "original-call", "name": "read", "args": {}},
                        "thoughtSignature": "original-paid-signature",
                    }
                ],
            },
        ),
    )
    if native:
        transcript.accept(continuation)
        transcript.append_result("original-call", '{"ok":true,"result":"original finding"}')
    original_chain = transcript.chain_id
    assert first.source_guard is None  # Private worker has no public chat read set.
    await first.save("paired")
    resumed = WorkSession(control, "same")
    restored = await resumed.restore(
        TurnTranscript((ChatMessage("user", "fresh wakeup"),)),
    )
    assert restored.request() == transcript.request()
    actual_brief = ChatMessage("user", control.current["goal"])
    changed = WorkSession(control, "changed-contract")
    refreshed = await changed.restore(TurnTranscript((actual_brief,)))
    assert refreshed.request().messages[0] == actual_brief
    original = await WorkSession(control, "same").restore(TurnTranscript(()))
    assert original.request() == transcript.request()
    row = await control.repository.get(control.current["id"])
    assert row["model_requests"] == 0 and row["tool_calls"] == 0
    from tests.support.work_compaction_capacity_helpers import _runtime

    provider = FakeLLMProvider(lambda _request: ChatResponse("valid internal final", 0))
    initial = (ChatMessage("system", "fixed"), ChatMessage("user", "current task"))
    runner, runtime = await _runtime(database, control, initial, provider)
    monkeypatch.setattr(runner, "work_contract", lambda *_args, **_kwargs: "same")
    result = await runner.run(
        initial,
        runtime,
        StubAgentBackend(
            finalize=lambda content, _runtime: content,
        ),
    )
    assert result.text == "valid internal final" and len(provider.requests) == 1
    assert control.session.transcript.chain_id == original_chain
    if native:
        request = provider.requests[0]
        assert request.continuation == continuation
        assert [(item.call_id, item.output) for item in request.continuation_items] == [
            ("original-call", '{"ok":true,"result":"original finding"}')
        ]
    assert control.accepted_ending() == "completed"
    assert "context_compaction" not in control.session.progress
    await control.repository.release(control.lease)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_type", [DeepSeekResponsesProvider, OpenAIResponsesProvider])
async def test_responses_journal_replays_identical_http_bytes(database, tmp_path, provider_type):
    control = await _control(database, tmp_path, worker=True)
    task = ChatMessage("user", "task", images=(ChatImage("data:image/png;base64,YXVkaXQ="),))
    first = WorkSession(control, "same")
    transcript = await first.restore(TurnTranscript((ChatMessage("system", "fixed"), task)))
    transcript.accept(
        ProviderContinuation(
            provider_type.provider_name,
            "responses",
            (
                {
                    "id": "reason-1",
                    "type": "reasoning",
                    "summary": [{"type": "summary_text", "text": "synthetic"}],
                },
                {
                    "id": "call-1",
                    "type": "function_call",
                    "call_id": "original-call",
                    "name": "read",
                    "arguments": "{}",
                    "status": "completed",
                },
            ),
        )
    )
    transcript.append_result("original-call", '{"ok":true}')
    captured = []

    def transport(request):
        captured.append(request.content)
        return httpx.Response(
            200,
            json={
                "id": "r-next",
                "status": "completed",
                "output": [
                    {
                        "id": "message-next",
                        "type": "message",
                        "role": "assistant",
                        "status": "completed",
                        "content": [{"type": "output_text", "text": "done"}],
                    }
                ],
            },
        )

    async with httpx.AsyncClient(
        base_url="https://audit.invalid", transport=httpx.MockTransport(transport)
    ) as client:
        provider = provider_type(
            base_url="https://audit.invalid",
            api_key="synthetic",
            timeout_seconds=1,
            max_retries=0,
            client=client,
        )

        async def capture(value):
            sequence = value.request()
            await provider.complete(
                ChatRequest(
                    messages=sequence.messages,
                    continuation=sequence.continuation,
                    continuation_items=sequence.items,
                    model="synthetic",
                    request_chain_id=value.chain_id,
                    tools=(
                        ChatTool(
                            "read",
                            "read",
                            {
                                "type": "object",
                                "properties": {"z": {"type": "string"}, "a": {"type": "integer"}},
                            },
                        ),
                    ),
                    tool_choice="auto",
                )
            )

        await capture(transcript)
        await first.save("paired")
        resumed_session = WorkSession(control, "same")
        restored = await resumed_session.restore(TurnTranscript(()))
        assert restored.chain_id == transcript.chain_id
        await preserve_paid_activation(control, resumed_session, restored)
        await capture(restored)
    assert captured[0] == captured[1]
    await control.repository.release(control.lease)


@pytest.mark.asyncio
async def test_main_entry_captures_current_task_before_work_status(database, tmp_path):
    control = await _control(database, tmp_path)
    runner = SimpleNamespace(run=AsyncMock(return_value=AgentRunResult("", 0, 0)))
    turns = MainAgentTurnService(
        SimpleNamespace(_settings=SimpleNamespace(runtime_work_enabled=False)),
        runner,
        deployment=WorkDeployment(subagents_enabled=True),
    )
    harness = build_harness(database, make_settings(database.url), FakeLLMProvider())
    chat = harness.processor._chat
    runner._models = chat._models
    runtime = AgentRuntime(
        origin=TurnOrigin.USER_MESSAGE,
        actor_user_id="1001",
        actor_is_superuser=False,
        conversation_key="main",
        current_group_id=None,
        bot_user_id="9999",
        gateway=None,
        runtime_config=await chat._runtime_config.snapshot(),
        allowed_capabilities=frozenset(),
        work_control=control,
    )
    current = ChatMessage("user", "current task plus dynamic context")
    await turns.run(
        (ChatMessage("system", "fixed"), ChatMessage("user", "history"), current), runtime, None
    )
    messages, prepared, _backend = runner.run.call_args.args
    assert prepared.work_control is control
    assert messages[-1] == current  # Host state freezes later, at first prepare_request.
    await control.repository.release(control.lease)


@pytest.mark.asyncio
async def test_original_trigger_requirements_survive_goal_rewrite_and_business_resume(
    database, tmp_path
):
    from yuki.persistence.models import ChatEventModel

    control = await _control(database, tmp_path)
    event_id = control.source.trigger_event_id
    original = "Investigate the full source. Do not deploy or resend the existing artifact."
    async with database.immediate_session() as writer:
        event = await writer.get(ChatEventModel, event_id)
        assert event.canonical_conversation_id == control.lease.conversation_id
        event.content = original
    initial = (ChatMessage("system", "fixed"), ChatMessage("user", "current conversation"))
    first = WorkSession(control, "same")
    control.session = first
    await first.restore(TurnTranscript(initial))
    result = json.loads(
        await control.execute(
            "manage_task", {"action": "update", "goal": "Verify the source"}, "rewrite"
        )
    )
    assert result.get("ok") is not False
    await first.save("paired")
    fresh = (initial[0], ChatMessage("user", "latest chat, with no copy of the old request"))
    resumed = WorkSession(control, "same")
    control.session = resumed
    restored = await resumed.restore(TurnTranscript(fresh))
    assert restored.request().messages[:2] == fresh
    material = json.loads(restored.request().messages[-1].content)
    assert (await control.runtime_state())["goal"] == "Verify the source"
    assert material["original_request"] == {"event_id": event_id, "text": original}
    current_initial = restored.request().messages
    for _ in range(20):
        restored.append(ChatMessage("assistant", "Old investigation body. " * 500))
    from tests.support.current_compact import compact_session

    candidate, provider = await compact_session(database, control, current_initial)
    assert len(provider.requests) == 1
    body = "\n".join(message.content or "" for message in candidate.request().messages)
    assert original in body
    assert str(event_id) in body
    await control.repository.release(control.lease)


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("kind", ["typed_unknown", "typed_refused", "legacy_success"])
async def test_pending_recovery_uses_original_evidence_not_display(
    database, tmp_path, monkeypatch, changed, kind
):
    from sqlalchemy import update

    from yuki.capabilities.results import ToolExecutionResult
    from yuki.runtime.effect_outcomes import execution_evidence
    from yuki.runtime.work_schema_v1 import effects

    control = await _control(database, tmp_path)
    initial = (ChatMessage("system", "fixed"), ChatMessage("user", "retain task"))
    first = WorkSession(control, "original")
    await first.restore(TurnTranscript(initial))
    call = ToolCall("original-call", ToolFunction("terminal_exec", "{}"))
    first.transcript.append(ChatMessage("assistant", tool_calls=(call,)))
    await first.save("response", (call,))
    key = first.call_key(call.id)
    await control.repository.prepare_effect(control.lease, control.current["id"], key, "tool")
    stored = {"result": "{}"}
    run_id = "original-run:" + "opaque-provider-identity" * 8
    if kind == "legacy_success":
        stored = {
            "result": json.dumps({"ok": True, "data": {"status": "succeeded", "run_id": run_id}})
        }
    elif kind != "legacy_empty":
        outcome = ToolExecutionResult(
            ok=False,
            data={"executed": kind != "typed_refused", "run_id": run_id},
            uncertain=kind == "typed_unknown",
            mutation_committed=False if kind == "typed_refused" else None,
        )
        stored = {
            "result": '{"ok":true,"uncertain":false}',
            "outcome": execution_evidence(
                outcome,
                tool="typed_original" if kind == "typed_original_name" else "terminal_exec",
                side_effecting=True,
            ),
        }
    raw = json.dumps(stored)
    async with database.immediate_session() as writer:
        await writer.execute(
            update(effects)
            .where(effects.c.effect_key == key)
            .values(state="accepted", receipt_json=raw)
        )
    observed = []
    observe = type(control).observe_evidence

    def record(owner, fact):
        observed.append(dict(fact))
        observe(owner, fact)

    monkeypatch.setattr(type(control), "observe_evidence", record)
    before = await control.repository.get(control.current["id"])
    resumed = WorkSession(control, "changed" if changed else "original")
    await resumed.restore(TurnTranscript(initial))
    assert observed
    original = observed[0]
    assert original["run_id"] == run_id
    assert original["tool"] == (
        "typed_original" if kind == "typed_original_name" else "terminal_exec"
    )
    if kind == "legacy_success":
        assert original.get("ok") is not False and original["uncertain"] is False
    elif kind == "typed_original_name":
        assert original["ok"] is False and original["uncertain"] is False
    elif kind == "typed_refused":
        assert original["executed"] is False and original["uncertain"] is False
    else:
        assert original["uncertain"] is True and original["ok"] is False
    if changed:
        messages = resumed.transcript.request().messages
        audit = next(
            message.content
            for message in messages
            if "旧模型链未配对调用的原始执行状态" in (message.content or "")
        )
        status = (
            "not_dispatched"
            if kind == "typed_refused"
            else "recorded"
            if kind in {"legacy_success", "typed_original_name"}
            else "unknown"
        )
        assert f'"status": "{status}"' in audit
        assert run_id in audit
    after = await control.repository.get(control.current["id"])
    assert after["tool_calls"] == before["tool_calls"]
    assert after["model_requests"] == before["model_requests"]
    assert await resumed.journal.effect_state(key) == "accepted"


@pytest.mark.asyncio
async def test_private_note_keeps_normal_resume_without_public_history_publication(
    database, tmp_path
):
    from tests.conftest import MemorySender
    from tests.support.runtime_execution import make_work_resumer
    from tests.unit.test_history_dispatch_ownership import _scene, _tool

    from yuki.conversation.observation_models import ContextObservationModel
    from yuki.runtime.work_schema_v1 import work

    provider = FakeLLMProvider()

    def respond(_request):
        count = len(provider.requests)
        if count == 1:
            return _tool(
                "manage_task", {"action": "start", "goal": "continue actual work"}, "accept"
            )
        if count == 2:
            return _tool(
                "manage_task",
                {
                    "action": "update",
                    "note": {
                        "facts": [{"text": "optional sourced note", "refs": ["goal"]}],
                        "unresolved": [],
                        "next_steps": [],
                    },
                },
                "optional-note",
            )
        assert count == 3, "paid request was replayed"
        return ChatResponse("actual internal result", 0)

    provider._responder = respond
    env, harness, chat, _state, inbound = await _scene(database, tmp_path, provider, yield_after=2)
    await harness.processor.handle(inbound, MemorySender())
    repository = WorkRepository(database)
    async with database.read_session() as reader:
        identity = await reader.scalar(select(work.c.id))
    queued = await repository.get(identity)
    assert queued["state"] == "queued" and queued["model_requests"] == 2
    saved = json.loads(queued["checkpoint_json"])["context_note"]
    resumer = make_work_resumer(
        repository,
        ledger=harness.ledger,
        scopes=chat._conversation_scopes,
        turns=chat._turn_coordinator,
        router=env.router,
        config=chat._runtime_config,
        generate_self=chat.generate_self_initiative,
        generate_wakeup=chat.generate_main_agent_wakeup,
        bindings=chat.runtime.bindings,
    )
    assert await resumer.resume(queued) is None
    completed = await repository.get(identity)
    assert completed["state"] == "completed" and len(provider.requests) == 3
    assert json.loads(completed["checkpoint_json"])["context_note"] == saved
    async with database.read_session() as reader:
        observations = (await reader.scalars(select(ContextObservationModel))).all()
    assert not any(observation.source_key.startswith("work-note:") for observation in observations)
