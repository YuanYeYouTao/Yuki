"""Capacity replacement preserves original input and paired execution facts."""

import json
from dataclasses import replace

from tests.conftest import build_harness, make_settings

# P10: fixed typed backend fixture, original assertions retained.
from tests.support.social_identity_cases import social_env
from tests.support.work_session import WorkSession
from tests.support.work_sources import message_source

from yuki.domain.messages import (
    ChatMessage,
)
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_source import parse_work_source
from yuki.services.agent_runner import AgentRunner, AgentRuntime
from yuki.services.main_agent_contract import MainAgentContract
from yuki.services.turn_transcript import TurnTranscript
from yuki.workspace.short_state import ShortState
from yuki.workspace.store import WorkspaceStore


async def _session(database, tmp_path, *, worker=False):
    env = await social_env(database, tmp_path)
    repository = WorkRepository(database)
    lease = await repository.acquire(env.context.conversation_id, 1)

    async def validate():
        assert await repository.valid(lease)

    control = WorkControl(
        repository,
        lease,
        "capacity-test",
        message_source(trigger_event_id=1),
        validate,
        deployment=WorkDeployment(subagents_enabled=True),
    )
    control.current = await repository.accept(
        lease, source_key="capacity-test", source=control.source, goal="prepare an artifact"
    )
    if worker:
        from yuki.runtime.subagent_repository import SubagentRepository

        children = SubagentRepository(repository)
        identity = await children.start(
            lease,
            control.current["id"],
            "capacity-child",
            {"goal": "prepare an artifact"},
            admission_enabled=True,
        )
        await repository.release(lease)
        child_lease = await children.acquire(identity)
        assert child_lease is not None

        async def validate_child():
            assert await repository.valid(child_lease)

        current = await repository.get(identity)
        control = WorkControl(
            repository,
            child_lease,
            current["source_key"],
            parse_work_source(current["source_json"]),
            validate_child,
            deployment=WorkDeployment(subagents_enabled=True),
        )
        control.current = current
    task = ChatMessage("user", "Prepare the artifact and preserve the original instructions.")
    initial = (ChatMessage("system", "fixed contract"), task)
    session = WorkSession(control, "capacity-contract")
    control.session = session
    await session.restore(TurnTranscript(initial))
    return control, session, initial


def assert_recovered_owner(entries, original, control):
    """Only the activation's first owner update may follow the paid prefix."""
    assert entries[:-1] == original
    update = entries[-1]
    assert update.role == "user"
    state = json.loads(
        update.content.strip().removeprefix("<runtime_context>").removesuffix("</runtime_context>")
    )
    assert state.pop("current_time")
    assert state == {
        "state_scope": "current_activation",
        "state": control.current["state"],
        "work_id": control.current["id"],
        "goal": control.current["goal"],
    }


def _grow(transcript):
    # Old, replaceable history must sit outside the retained recent raw suffix.
    for _ in range(20):
        transcript.append(ChatMessage("assistant", "Completed investigation. " * 500))
    for _ in range(16):
        transcript.append(ChatMessage("assistant", "Recent completed check."))


async def _runtime(
    database,
    control,
    initial,
    provider,
    *,
    contract_workspace=None,
    profile_output_tokens=None,
    **settings,
):
    harness = build_harness(database, make_settings(database.url, **settings), provider)
    chat = harness.processor._chat
    if profile_output_tokens is not None:
        prepare = chat._models.capacity_request
        execute = chat._models.execute

        def profile_request(task, request):
            selected = prepare(task, request)
            return replace(
                selected,
                max_output_tokens=(
                    profile_output_tokens
                    if selected.max_output_tokens is None
                    else selected.max_output_tokens
                ),
            )

        chat._models.capacity_request = profile_request

        async def profile_execute(task, request, **options):
            return await execute(task, profile_request(task, request), **options)

        chat._models.execute = profile_execute
    contract = None
    if contract_workspace is not None:
        contract = MainAgentContract(chat, ShortState(WorkspaceStore(contract_workspace)))
    runner = AgentRunner(
        chat._models,
        harness.concurrency,
        main_contract=contract,
    )
    runtime = AgentRuntime(
        origin=TurnOrigin.USER_MESSAGE,
        actor_user_id="10001",
        actor_is_superuser=False,
        conversation_key="capacity-test",
        current_group_id=None,
        bot_user_id="80001",
        gateway=None,
        runtime_config=await chat._runtime_config.snapshot(),
        allowed_capabilities=frozenset(),
        work_control=control,
    )
    return runner, runtime
