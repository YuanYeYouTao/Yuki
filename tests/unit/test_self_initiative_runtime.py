"""SELF recovery preserves identity, original work and append-only request history."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update
from tests.support.canonical_identity import ensure_presence, ensure_space
from tests.support.work_session import WorkSession, invoke_tool

from yuki.conversation.autonomy_binding import InitiativeSource, InitiativeSourceKind
from yuki.conversation.autonomy_repository import AutonomyRepository
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.conversation.hydrate import ensure_canonical_conversation
from yuki.conversation.scope import ConversationTurnSnapshot
from yuki.domain.messages import (
    ChatMessage,
    ChatTool,
    ProviderContinuation,
    ToolCall,
    ToolFunction,
)
from yuki.domain.tool_actor import ToolActor
from yuki.identity.db_models import CanonicalSpaceModel, PresenceModel
from yuki.persistence.models import ChatEventModel
from yuki.runtime.errors import InvalidTurnContextError
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.subagent_repository import SubagentRepository
from yuki.runtime.work_activation import activate_work, current_work_control
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_repository import WorkConflict, WorkRepository
from yuki.runtime.work_schema_v1 import effects, inputs
from yuki.runtime.work_source import SelfWorkSource, parse_work_source
from yuki.services.execution_sources import recover_execution_source, recover_self_source
from yuki.services.turn_transcript import TurnTranscript


async def self_source(database):
    async with database.immediate_session() as db:
        space = await ensure_space(db, "2001")
        presence = await ensure_presence(db, "8000")
        conversation = await ensure_canonical_conversation(
            db, kind="space", primary_scope_key="bot:8000:group:2001", space_id=space
        )
        await db.execute(
            update(CanonicalSpaceModel).where(CanonicalSpaceModel.id == space).values(enabled=True)
        )
    repository = AutonomyRepository(database)
    binding = await repository.ensure_binding(conversation.conversation_id, 1)
    binding = await repository.transition(binding, master_enabled=True, external_enabled=True)
    result = await repository.accept_host_proposal(
        proposal_id="self-memory",
        binding=binding,
        owner=binding.effective_owner,
        space_id=space,
        presence_id=presence,
        sources=(InitiativeSource(InitiativeSourceKind.MEMORY, "1", "v1"),),
        support_refs=("observation:1",),
    )
    assert result.run is not None
    source = SelfWorkSource(
        principal_kind="self",
        initiative_run_id=result.run.run_id,
        origin="self_initiative",
        conversation_id=conversation.conversation_id,
        generation=1,
        space_id=space,
        presence_id=presence,
        actor_user_id="",
        bot_user_id="8000",
        group_id="2001",
        instruction="核对记忆中的计划",
        delivery_contract="return_to_caller",
    )
    return source, repository, binding


def actor():
    return ToolActor(
        user_id="",
        bot_user_id="8000",
        group_id="2001",
        origin=TurnOrigin.SELF_INITIATIVE,
        instruction="observe",
        execution_id="work",
        conversation_id="conversation",
        presence_id="presence",
        principal_kind="self",
        initiative_run_id="initiative",
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"user_id": "1001"},
        {"person_id": "person"},
        {"event_id": 1},
        {"origin": TurnOrigin.USER_MESSAGE},
        {"initiative_run_id": None},
        {"principal_kind": "person"},
    ],
)
def test_self_actor_cannot_borrow_person_or_message(fields):
    value = actor()
    assert value.source_key == "initiative:initiative"
    with pytest.raises(ValueError):
        replace(value, **fields)


def test_snapshot_and_authority_require_exactly_one_real_principal():
    snap = ConversationTurnSnapshot("conversation", "group", 1, None, 1, initiative_run_id="run")
    assert snap.trigger_event_id is None
    with pytest.raises(ValueError):
        replace(snap, trigger_event_id=9)
    with pytest.raises(ValueError):
        replace(snap, initiative_run_id=None)
    from yuki.domain.conversations import ScopeType
    from yuki.services.agent_tools import ToolRuntime

    source = ToolRuntime(
        inbound=None,
        actor_context=actor(),
        origin=TurnOrigin.SELF_INITIATIVE,
        initiative_run_id="initiative",
        execution_id="work",
        conversation_id="conversation",
        scope_type=ScopeType.GROUP,
        external_target_id="2001",
    )
    source.validate_source()
    # A SELF run keeps its own identity; it may not borrow a person origin or
    # drop/add its initiative run, and a person may not claim SELF origin.
    for fields in (
        {"origin": TurnOrigin.USER_MESSAGE},
        {"initiative_run_id": None},
        {"origin": TurnOrigin.SCHEDULED_AUTOMATION},
        {
            "actor_context": replace(
                actor(),
                principal_kind="person",
                user_id="1001",
                initiative_run_id=None,
                origin=TurnOrigin.USER_MESSAGE,
            )
        },
        {"actor_context": None},
    ):
        with pytest.raises((InvalidTurnContextError, ValueError)):
            replace(source, **fields).validate_source()
    # A person GROUP source needs its group id; an unknown scope is rejected.
    person = replace(
        source, actor_context=None, origin=TurnOrigin.USER_MESSAGE, initiative_run_id=None
    )
    with pytest.raises(InvalidTurnContextError, match="group id"):
        person.validate_source()
    with pytest.raises(RuntimeError):
        replace(person, scope_type=None).validate_source()
    # Declaration-only construction is not execution and is not tightened.
    declaration = ToolRuntime(inbound=None, declaration_only=True)
    assert declaration.declaration_only


async def test_memory_origin_recovers_without_any_chat_event_and_survives_master_off(database):
    source, admissions, binding = await self_source(database)
    before = await recover_self_source(
        database, source.conversation_id, source, request_id="execution"
    )
    assert before.actor_person_id is None and before.event_id is None
    assert before.actor_user_id == "" and before.trigger().run_id == source.initiative_run_id
    async with database.read_session() as db:
        assert not list(await db.scalars(select(ChatEventModel.id)))
    await admissions.transition(binding, master_enabled=False, external_enabled=True)
    assert (
        await recover_execution_source(
            database, source.conversation_id, source, request_id="execution"
        )
        == before
    )
    for changed in ({"actor_user_id": "1001"}, {"group_id": "2002"}, {"trigger_event_id": 1}):
        with pytest.raises(ValueError):
            await recover_self_source(
                database,
                source.conversation_id,
                parse_work_source(json.dumps(source.as_json() | changed)),
                request_id="execution",
            )
    async with database.immediate_session() as db:
        await db.execute(
            update(CanonicalConversationModel)
            .where(CanonicalConversationModel.id == source.conversation_id)
            .values(generation=2)
        )
    with pytest.raises(ValueError, match="self_task_source_changed"):
        await recover_self_source(database, source.conversation_id, source, request_id="execution")


async def test_self_recovery_revalidates_presence_after_initiative_settles(database):
    source, admissions, _ = await self_source(database)
    async with database.immediate_session() as db:
        await db.execute(
            update(PresenceModel)
            .where(PresenceModel.id == source.presence_id)
            .values(status="disabled")
        )
    with pytest.raises(ValueError, match="task_presence_disabled"):
        await recover_self_source(database, source.conversation_id, source, request_id="w")
    await admissions.record_feedback(source.initiative_run_id, sequence=1, outcome="no_reply")
    async with database.immediate_session() as db:
        await db.execute(
            update(PresenceModel)
            .where(PresenceModel.id == source.presence_id)
            .values(status="active")
        )
    recovered = await recover_self_source(database, source.conversation_id, source, request_id="w")
    assert recovered.run_id == source.initiative_run_id
    assert recovered.actor_user_id == "" and recovered.event_id is None


@pytest.mark.parametrize("protocol", ["responses", "chat_completions"])
async def test_self_work_restart_retains_id_budget_prefix_pending_receipt_and_delivery(
    database,
    protocol,
):
    source, _, _ = await self_source(database)
    repo = WorkRepository(database)
    key = f"initiative:{source.initiative_run_id}"
    lease = await repo.acquire(source.conversation_id, 1)
    item = await repo.accept(lease, source_key=key, source=source, goal=source.instruction)
    repeated = await repo.accept(lease, source_key=key, source=source, goal=source.instruction)
    assert repeated["id"] == item["id"]
    with pytest.raises(WorkConflict, match="invalid_self_work_admission"):
        await repo.accept(lease, source_key="other-boundary", source=source, goal="other")
    validate = AsyncMock()
    control = WorkControl(
        repo, lease, key, source, validate, deployment=WorkDeployment(subagents_enabled=True)
    )
    control.current = item
    control.current_message = ChatMessage("user", "initial brief")
    first = WorkSession(control, "fixed-contract")
    transcript = await first.restore(
        TurnTranscript(
            (
                ChatMessage("system", "fixed contract"),
                control.current_message,
            )
        )
    )
    transcript.accept(
        ProviderContinuation(
            provider="deepseek", protocol=protocol, payload={"original": "continuation"}
        )
    )
    call = ToolCall("call-1", ToolFunction("terminal_exec", '{"command":"render"}'))
    await repo.prepare_effect(lease, item["id"], first.call_key(call.id), "tool")
    await repo.record_effect(first.call_key(call.id), "accepted", {"result": '{"run_id":"run"}'})
    await first.save("model", (call,))
    control.current = await repo.checkpoint(lease, item["id"], {}, models=24, tools=3)
    await repo.release(lease)

    next_lease = await WorkRepository(database).acquire(source.conversation_id, 1)
    resumed = WorkControl(
        repo, next_lease, key, source, validate, deployment=WorkDeployment(subagents_enabled=True)
    )
    resumed.current = await repo.get(item["id"])
    resumed.current_message = ChatMessage("user", "MUST NOT replace or append original brief")
    second = WorkSession(resumed, "fixed-contract")
    restored = await second.restore(TurnTranscript((resumed.current_message,)))
    assert second.uses_recovery_transcript
    assert restored.request().messages == transcript.request().messages
    assert restored.request().items[-1].call_id == call.id
    assert restored.request().continuation == transcript.request().continuation
    assert resumed.current["model_requests"] == 24 and resumed.current["tool_calls"] == 3
    invoke = AsyncMock(return_value="unexpected")
    assert await invoke_tool(second, call, invoke) == '{"run_id":"run"}'
    invoke.assert_not_awaited()
    await second.save("delivered")
    third = WorkSession(resumed, "fixed-contract")
    await third.restore(TurnTranscript(()))
    assert third.uses_recovery_transcript
    await repo.cancel(source.conversation_id)
    assert not await repo.valid(next_lease)
    with pytest.raises(WorkConflict):
        await third.save("paired")


async def test_self_owned_sandbox_completion_routes_once_to_original_work(database):
    from yuki.sandbox.task_repository import SandboxTaskRepository

    source, _, _ = await self_source(database)
    repo = WorkRepository(database)
    lease = await repo.acquire(source.conversation_id, 1)
    item = await repo.accept(
        lease, source_key=f"initiative:{source.initiative_run_id}", source=source, goal="render"
    )
    tasks = SandboxTaskRepository(database)
    control = WorkControl(
        repo,
        lease,
        item["source_key"],
        source,
        AsyncMock(),
        deployment=WorkDeployment(subagents_enabled=True),
    )
    control.current = item
    token = current_work_control.set(control)
    try:
        await tasks.prepare(
            "command", {"command": "render"}, source.with_work(item["id"]).as_json()
        )
    finally:
        current_work_control.reset(token)
    run_id = "d890684c-1436-41b8-a44f-273315a99545"
    await tasks.receive(
        {
            "request_id": "command",
            "run_id": run_id,
            "result": {"run_id": run_id, "status": "succeeded", "pending": False},
        }
    )
    await repo.transition(lease, item["id"], item["revision"], "waiting_external")
    await repo.release(lease)
    await repo.route_child_completion("command")
    await repo.route_child_completion("command")
    async with database.read_session() as db:
        records = (await db.execute(select(inputs).where(inputs.c.work_id == item["id"]))).all()
        assert len(records) == 1
    assert (await repo.get(item["id"]))["state"] == "queued"
    await repo.cancel(source.conversation_id)
    await repo.route_child_completion("command")
    assert (await repo.get(item["id"]))["state"] == "cancelled"


async def test_self_child_preserves_run_without_adopting_person(database):
    source, _, _ = await self_source(database)
    repo = WorkRepository(database)
    lease = await repo.acquire(source.conversation_id, 1)
    item = await repo.accept(
        lease,
        source_key=f"initiative:{source.initiative_run_id}",
        source=source,
        goal="inspect",
    )
    children = SubagentRepository(repo)
    child_id = await children.start(
        lease,
        item["id"],
        "spawn-once",
        {
            "goal": "inspect independently",
        },
        admission_enabled=True,
    )
    child = await repo.get(child_id)
    child_source = parse_work_source(child["source_json"])
    recovered = await recover_execution_source(
        database, source.conversation_id, child_source, request_id=child_id
    )
    assert recovered.run_id == source.initiative_run_id
    assert recovered.actor_user_id == "" and recovered.event_id is None
    child_lease = await children.acquire(child_id)
    assert child_lease is not None
    await repo.checkpoint(child_lease, child_id, {}, models=24, tools=2)
    await repo.cancel(source.conversation_id)
    assert not await repo.valid(child_lease)
    with pytest.raises(WorkConflict):
        await children.finish(child_lease)
    assert (await repo.get(child_id))["model_requests"] == 24
    async with database.read_session() as db:
        assert not list(await db.scalars(select(effects.c.effect_key)))


async def test_activate_self_work_rejects_other_initiative_source(database):
    source, _, _ = await self_source(database)
    repo = WorkRepository(database)
    lease = await repo.acquire(source.conversation_id, 1)
    key = f"initiative:{source.initiative_run_id}"
    item = await repo.accept(lease, source_key=key, source=source, goal="inspect")
    await repo.release(lease)
    async with activate_work(
        repo,
        source.conversation_id,
        1,
        key,
        source.model_copy(update={"initiative_run_id": "other"}),
        AsyncMock(),
        work_id=item["id"],
        deployment=WorkDeployment(subagents_enabled=True),
    ) as control:
        assert control.current is None
    assert (await repo.get(item["id"]))["state"] == "running"


async def test_scheduler_resumes_self_without_reading_a_person_event_or_sending_text(database):
    from contextlib import asynccontextmanager

    source, _, _ = await self_source(database)
    repo = WorkRepository(database)
    lease = await repo.acquire(source.conversation_id, 1)
    item = await repo.accept(
        lease,
        initial_state="queued",
        source_key=f"initiative:{source.initiative_run_id}",
        source=source,
        goal="inspect",
    )
    await repo.release(lease)

    @asynccontextmanager
    async def background(_key):
        yield SimpleNamespace(version=1)

    async def generate(**kwargs):
        assert kwargs["trigger"].run_id == source.initiative_run_id
        assert kwargs["turn_snapshot"].trigger_event_id is None
        runtime = kwargs["source_runtime"]
        assert runtime.inbound is None and runtime.actor_context.principal_kind == "self"
        assert runtime.execution_id == item["id"] and runtime.actor_user_id == ""
        await kwargs["before_model_request"]()
        control = current_work_control.get()
        assert control.current["id"] == item["id"]
        result = await control.execute("manage_task", {"action": "finish"}, "finish-silently")
        assert "error" not in json.loads(result)
        assert not control.known_effects
        return SimpleNamespace(text="NO_REPLY", outcome=None)

    chat = SimpleNamespace(
        _active_work={},
        validate_turn_snapshot=AsyncMock(return_value=True),
        generate_self_initiative=AsyncMock(side_effect=generate),
    )
    bot = SimpleNamespace(call_api=AsyncMock())
    app = SimpleNamespace(
        database=database,
        chat=chat,
        conversation_scopes=SimpleNamespace(
            get=AsyncMock(
                return_value=SimpleNamespace(
                    id=source.conversation_id,
                    generation=1,
                    runtime_scope_key="bot:8000:group:2001",
                )
            )
        ),
        presence_router=SimpleNamespace(
            resolve_presence=AsyncMock(
                return_value=SimpleNamespace(
                    connection=SimpleNamespace(bot=bot, snapshot="connection")
                )
            )
        ),
        runtime_config=SimpleNamespace(snapshot=AsyncMock(return_value=SimpleNamespace())),
        turn_coordinator=SimpleNamespace(background_turn=background),
    )
    from tests.support.runtime_execution import make_work_resumer

    from yuki.persistence.event_repository import EventLedgerRepository

    resumer = make_work_resumer(
        repo,
        ledger=EventLedgerRepository(database),
        scopes=app.conversation_scopes,
        turns=app.turn_coordinator,
        router=app.presence_router,
        config=app.runtime_config,
        generate_self=chat.generate_self_initiative,
        generate_wakeup=AsyncMock(side_effect=AssertionError("no message actor")),
    )
    await resumer.resume(item)
    chat.generate_self_initiative.assert_awaited_once()
    app.runtime_config.snapshot.assert_awaited_once_with(group_id=source.space_id)
    bot.call_api.assert_not_awaited()
    assert (await repo.get(item["id"]))["state"] == "completed"


async def test_self_worker_runs_with_one_model_slot_without_synthetic_inbound(database, tmp_path):
    from tests.support.model_profiles import write_fake_profiles

    from yuki.domain.messages import ChatRequest
    from yuki.llm.fake import FakeLLMProvider
    from yuki.model_runtime import (
        ModelClientPool,
        ModelExecutionPriority,
        ModelRouter,
        ModelTask,
        TaskModelExecutor,
        load_model_profile_catalog,
    )
    from yuki.runtime.subagent_scheduler import SubagentScheduler
    from yuki.services.main_agent_backend import MainAgentBackend

    source, _, _ = await self_source(database)
    repo = WorkRepository(database)
    lease = await repo.acquire(source.conversation_id, 1)
    item = await repo.accept(
        lease, source_key=f"initiative:{source.initiative_run_id}", source=source, goal="inspect"
    )
    children = SubagentRepository(repo)
    child_id = await children.start(
        lease,
        item["id"],
        "spawn-once",
        {
            "goal": "inspect independently",
        },
        admission_enabled=True,
    )
    await repo.release(lease)
    memory = SimpleNamespace()
    provider = FakeLLMProvider(lambda _: "checked")
    profiles = load_model_profile_catalog(
        write_fake_profiles(tmp_path / "profiles.toml"), environment={}
    )
    models = TaskModelExecutor(
        router=ModelRouter(profiles),
        pool=ModelClientPool(injected_profiles={"main": provider}),
        max_concurrency=1,
    )
    responded = asyncio.Event()

    async def run(messages, runtime, backend):
        # The real backend carries the frozen worker contract; no wrapper.
        assert isinstance(backend, MainAgentBackend)
        assert backend._plugin_host is None
        assert runtime.execution_id == child_id
        assert runtime.actor_user_id == "" and runtime.origin is TurnOrigin.SELF_INITIATIVE
        inner = backend._runtime
        assert inner.inbound is None and inner.trigger_event_id is None
        assert inner.require_actor().initiative_run_id == source.initiative_run_id
        await runtime.before_model_request()
        assert runtime.work_control.current["model_requests"] == 0
        await runtime.work_control.reserve_request()
        response = await models.execute(
            ModelTask.CHAT_AGENT,
            ChatRequest(messages=messages),
            priority=ModelExecutionPriority.BACKGROUND,
        )
        assert response.content == "checked"
        await runtime.work_control.execute(
            "manage_task", {"action": "finish", "result": "checked"}, "done"
        )
        responded.set()
        return SimpleNamespace(text="checked")

    runner = SimpleNamespace(run=AsyncMock(side_effect=run), main_contract=None)
    chat = SimpleNamespace(
        _agent_runner=runner,
        open_self_memory_session=AsyncMock(return_value=memory),
        open_memory_session=AsyncMock(side_effect=AssertionError("no borrowed human")),
        web_capabilities=lambda _: frozenset(),
    )
    app = SimpleNamespace(
        database=database,
        chat=chat,
        runtime_config=SimpleNamespace(snapshot=AsyncMock(return_value=SimpleNamespace())),
    )
    from tests.support.runtime_execution import make_child_executor

    executor = make_child_executor(
        repo,
        chat=chat,
        config=app.runtime_config,
        runner=runner,
        load_tools=AsyncMock(
            return_value=tuple(
                ChatTool(name, name, {"type": "object"})
                for name in ("manage_task", "send", "start_subtask")
            )
        ),
    )
    scheduler = SubagentScheduler(
        repo, children, executor, admission_enabled=True, external_agents=None, max_concurrency=1
    )
    try:
        await scheduler.start()
        await asyncio.wait_for(responded.wait(), timeout=10)
        await asyncio.gather(*tuple(scheduler.running.values()))
        assert scheduler.last_error is None
        assert len(provider.requests) == 1
    finally:
        await scheduler.close()
        await models.close()
    runner.run.assert_awaited_once()
    chat.open_memory_session.assert_not_called()
    assert (await repo.get(child_id))["state"] == "completed"
    assert (await repo.get(child_id))["model_requests"] == 1
    async with database.read_session() as db:
        notifications = list(
            await db.scalars(
                select(inputs.c.id).where(
                    inputs.c.work_id == item["id"], inputs.c.kind == "subagent"
                )
            )
        )
        assert len(notifications) == 1


async def test_worker_recovery_starts_when_new_chat_and_child_admission_are_off(database):
    from yuki.runtime.subagent_scheduler import SubagentScheduler

    contract = SimpleNamespace(definitions=AsyncMock(return_value=()))
    repo = WorkRepository(database)

    async def prepare(**_):
        await contract.definitions()

    executor = SimpleNamespace(
        prepare=AsyncMock(side_effect=prepare),
        cancel_commands=AsyncMock(),
        run=AsyncMock(),
        definitions=(),
        last_error=None,
    )
    scheduler = SubagentScheduler(
        repo,
        SubagentRepository(repo),
        executor,
        admission_enabled=False,
        external_agents=None,
    )
    try:
        await scheduler.start()
        assert scheduler.task is not None
        assert not scheduler.task.done()
        contract.definitions.assert_awaited_once()
        original = scheduler.task
        await scheduler.start()
        assert scheduler.task is original
    finally:
        await scheduler.close()
