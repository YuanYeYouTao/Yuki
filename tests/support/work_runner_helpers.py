"""Runner fixtures with original journal and effect receipts."""

import json
from types import SimpleNamespace

from tests.conftest import build_harness, make_settings

# P10: explicit Invocation fixture contract; existing assertions are retained.
from tests.support.agent_backend import StubAgentBackend
from tests.support.social_identity_cases import social_env
from tests.support.work_sources import message_source

from yuki.domain.messages import ChatMessage, ChatTool, ToolCall, ToolFunction
from yuki.llm.fake import FakeLLMProvider
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.subagent_tools import subagent_tools
from yuki.runtime.work_control import WorkControl, WorkDeployment, work_control_tools
from yuki.runtime.work_repository import WorkRepository
from yuki.services.agent_runner import AgentRuntime


def tool(name, args=None, identity=None):
    return ToolCall(identity or name, ToolFunction(name, json.dumps(args or {})))


async def case(database, tmp_path, responses, *, send_status="succeeded"):
    env = await social_env(database, tmp_path)
    repository = WorkRepository(database)
    lease = await repository.acquire(env.context.conversation_id, 1)
    assert lease

    async def validate():
        assert await repository.valid(lease)

    source = message_source(actor_person_id=env.person, principal_kind="person")
    control = WorkControl(
        repository, lease, "report-runner", source, validate, deployment=WorkDeployment()
    )
    control.current = await repository.accept(
        lease,
        source_key="report-runner",
        source=source,
        goal="调查并修复",
    )
    scripted = iter(responses)
    provider = FakeLLMProvider(lambda _: next(scripted))
    harness = build_harness(database, make_settings(database.url), provider)
    chat = harness.processor._chat
    # Control arguments are validated against the deployment's frozen contract.
    await chat.runtime.runner.main_contract.definitions()
    observed = []
    fixed_tools = (
        *work_control_tools(),
        *subagent_tools(),
        ChatTool("send", "send", {"type": "object"}),
        ChatTool("read_fixture", "read", {"type": "object"}),
        ChatTool("write_fixture", "write", {"type": "object"}),
    )

    class Backend(StubAgentBackend):
        def parallel_safe(self, call, runtime):
            return call.function.name == "read_fixture"

        def is_side_effecting(self, name, arguments, runtime):
            return name != "read_fixture"

        async def execute_call(self, invocation):
            name = invocation.call.function.name
            arguments = invocation.call.function.arguments
            observed.append(name)
            if name == "send":
                target = json.loads(arguments).get("target", {"kind": "space", "id": env.space})
                return json.dumps(
                    {
                        "ok": send_status == "succeeded",
                        "data": {
                            "status": send_status,
                            "target": target,
                        },
                    }
                )
            return json.dumps({"ok": True, "data": {"exit_code": 0}})

        def finalize(self, text, runtime):
            return text

    runtime = AgentRuntime(
        origin=TurnOrigin.USER_MESSAGE,
        actor_user_id="10001",
        actor_is_superuser=False,
        conversation_key="report-runner",
        current_group_id=None,
        bot_user_id="80001",
        gateway=None,
        runtime_config=await chat._runtime_config.snapshot(),
        allowed_capabilities=frozenset(),
        work_control=control,
        fixed_tools=fixed_tools,
    )
    return SimpleNamespace(
        env=env,
        repository=repository,
        control=control,
        provider=provider,
        runner=chat.runtime.runner,
        runtime=runtime,
        backend=Backend(),
        observed=observed,
        chat=chat,
    )


async def limit_root_requests(test_case, models):
    """Give the original root Work an explicit total, the only request limit left."""
    from yuki.runtime.work_budget import limit

    async with test_case.repository.database.immediate_session() as writer:
        await limit(writer, test_case.control.current["id"], models=models, tools=None)


async def run(test_case):
    return await test_case.runner.run(
        (ChatMessage("user", "请修复并报告"),), test_case.runtime, test_case.backend
    )


async def derive_business_child(repository, lease, parent_work_id, key, goal):
    """A historical business child Work (no worker brief) under ``parent_work_id``.

    The model-facing derive action is retired; existing databases still hold
    such children, so settlement and purge tests keep creating them directly.
    """
    from sqlalchemy import select

    from yuki.runtime.work_schema_v1 import work
    from yuki.runtime.work_source import parse_work_source

    async with repository.database.read_session() as reader:
        parent_source = (
            await reader.execute(
                select(work.c.source_json).where(
                    work.c.id == parent_work_id,
                    work.c.conversation_id == lease.conversation_id,
                    work.c.generation == lease.generation,
                )
            )
        ).scalar_one()
    source = parse_work_source(parent_source)
    async with repository.database.immediate_session() as session:
        await repository._assert_lease(session, lease)
        return await repository.accept_in_session(
            session,
            lease,
            source_key=key,
            source=source,
            prepared_source_json=source.encode(),
            goal=goal,
            parent_work_id=parent_work_id,
            initial_state="queued",
        )
