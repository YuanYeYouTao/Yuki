"""Explicit execution dependencies for runtime behavior fixtures."""

from unittest.mock import AsyncMock

from yuki.concurrency import ConcurrencyManager
from yuki.config import Settings
from yuki.persistence.event_repository import EventLedgerRepository
from yuki.runtime.activation_bindings import ActiveWorkBindings
from yuki.runtime.subagent_repository import SubagentRepository
from yuki.runtime.work_control import WorkDeployment
from yuki.sandbox.task_repository import SandboxTaskRepository
from yuki.services.main_agent_backend import MainAgentBackend
from yuki.services.prompt_composer import PromptComposer
from yuki.services.subagent_execution import SubagentExecution, SubagentExecutionDependencies
from yuki.services.work_resume import WorkResumeDependencies, WorkResumer


def make_work_resumer(
    repository,
    *,
    ledger,
    scopes,
    turns,
    router,
    config,
    generate_self,
    generate_wakeup,
    bindings=None,
    sandbox_tasks=None,
    settings=None,
    generate_origin=None,
    concurrency=None,
    deployment=None,
    resume_plugin=None,
):
    return WorkResumer(
        repository,
        WorkResumeDependencies(
            settings=settings or Settings(_env_file=None),
            generate_origin=generate_origin
            or AsyncMock(side_effect=AssertionError("unexpected automation recovery")),
            ledger=ledger,
            conversation_scopes=scopes,
            turn_coordinator=turns,
            concurrency=concurrency or ConcurrencyManager(),
            runtime_config=config,
            sandbox_tasks=sandbox_tasks or SandboxTaskRepository(repository.database),
            active_bindings=bindings or ActiveWorkBindings(),
            generate_self=generate_self,
            generate_wakeup=generate_wakeup,
            resume_plugin=resume_plugin
            or AsyncMock(side_effect=AssertionError("unexpected plugin recovery")),
            deployment=deployment or WorkDeployment(),
        ),
    )


def make_child_executor(
    repository,
    *,
    chat,
    config,
    runner,
    load_tools,
    ledger=None,
    sandbox_tasks=None,
    sandbox_client=None,
    router=None,
    lookup_plugin_host=None,
    deployment=None,
):
    return SubagentExecution(
        repository,
        SubagentRepository(repository),
        SubagentExecutionDependencies(
            active_bindings=chat.runtime.bindings
            if hasattr(chat, "runtime")
            else ActiveWorkBindings(),
            ledger=ledger or EventLedgerRepository(repository.database),
            runtime_config=config,
            sandbox_tasks=sandbox_tasks or SandboxTaskRepository(repository.database),
            sandbox_client=sandbox_client or AsyncMock(),
            runner=runner,
            load_tools=load_tools,
            open_memory=chat.open_memory_session,
            open_self_memory=chat.open_self_memory_session,
            static_messages=chat._prompt_composer.static_messages
            if hasattr(chat, "_prompt_composer")
            else PromptComposer(Settings(_env_file=None)).static_messages,
            lookup_plugin_host=lookup_plugin_host or (lambda _: None),
            backend_factory=lambda runtime, host: MainAgentBackend(chat, runtime, plugin_host=host),
            web_capabilities=chat.web_capabilities,
            deployment=deployment
            or (chat.work_deployment if hasattr(chat, "work_deployment") else WorkDeployment()),
        ),
    )
