"""Execute one child Work with explicit worker capabilities and shared activation."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import ExitStack
from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy import and_, func, or_, select

from yuki.admin.config_service import RuntimeConfigService
from yuki.admin.models import RuntimeConfigSnapshot
from yuki.domain.conversations import ConversationScope, ScopeType
from yuki.domain.messages import (
    ChatMessage,
    ChatTool,
    prompt_json,
)
from yuki.external_agents.db_models import AgentOperationModel
from yuki.identity.authority import person_is_superuser
from yuki.memory.enums import MemoryScopeType
from yuki.memory.runtime.resolver import resolve_memory_access
from yuki.memory.runtime.turn_session import TurnMemorySession
from yuki.persistence.event_repository import EventLedgerRepository
from yuki.runtime.activation_bindings import ActiveWorkBindings
from yuki.runtime.observability import RuntimeTurnCorrelation, bind_runtime_turn
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.subagent_repository import SubagentRepository
from yuki.runtime.work_activation import bind_work_activation
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_repository import WorkConflict, WorkRepository
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_source import PluginInvocationWorkSource, parse_work_source
from yuki.sandbox.client import SandboxClient
from yuki.sandbox.db_models import SandboxTaskRunModel
from yuki.sandbox.task_repository import SandboxTaskRepository
from yuki.services.agent_runner import AgentRunner, AgentToolBackend
from yuki.services.agent_tools import ToolRuntime
from yuki.services.execution_sources import (
    AutomationTaskSource,
    BackgroundTaskSource,
    MessageTaskSource,
    SelfTaskSource,
    recover_execution_source,
)
from yuki.services.invocation_context import InvocationContextFactory
from yuki_plugin_sdk.permissions import PluginPermission

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SubagentExecutionDependencies:
    active_bindings: ActiveWorkBindings
    ledger: EventLedgerRepository
    runtime_config: RuntimeConfigService
    sandbox_tasks: SandboxTaskRepository
    sandbox_client: SandboxClient
    runner: AgentRunner
    load_tools: Callable[[], Awaitable[tuple[ChatTool, ...]]]
    open_memory: Callable[..., Any]
    open_self_memory: Callable[..., Awaitable[Any]]
    static_messages: Callable[[], tuple[ChatMessage, ...]]
    lookup_plugin_host: Callable[[str], Any]
    backend_factory: Callable[[ToolRuntime, Any], AgentToolBackend]
    web_capabilities: Callable[[RuntimeConfigSnapshot], frozenset[str]]
    deployment: WorkDeployment


class SubagentExecution:
    def __init__(
        self,
        repository: WorkRepository,
        children: SubagentRepository,
        services: SubagentExecutionDependencies,
    ) -> None:
        self.repository = repository
        self.children = children
        self.services = services
        self.definitions: tuple[ChatTool, ...] | None = None

    async def prepare(self) -> None:
        if self.definitions is None:
            self.definitions = await self.services.load_tools()

    async def cancel_commands(self) -> None:
        """Reconcile cancellation and explicit close after settlement, outside the writer."""
        task = SandboxTaskRunModel
        close = func.json_extract(task.progress_json, "$.terminal_on_finish") == "close"
        waiting = (
            select(task.run_id, task.request_id, task.source_json, work.c.state)
            .join(work, work.c.id == func.json_extract(task.source_json, "$.work_id"))
            .where(
                task.status == "waiting",
                func.json_extract(task.progress_json, "$.cleanup").is_(None),
                or_(
                    work.c.state.in_(("failed", "cancelled")),
                    and_(work.c.state == "completed", close),
                ),
                ~select(AgentOperationModel.id)
                .where(AgentOperationModel.id == task.request_id)
                .exists(),
            )
        )
        # Each arm uses its own index: known waiting runs and the NULL run IDs
        # whose explicit close still needs an original request lookup.
        async with self.repository.database.read_session() as session:
            commands = (
                await session.execute(
                    waiting.where(task.run_id.is_not(None)).union_all(
                        waiting.where(task.run_id.is_(None), close)
                    )
                )
            ).all()
        failure = None
        for run_id, request_id, source_json, state in commands:
            try:
                if run_id is None:
                    original = await self.services.sandbox_client.recover_command(request_id)
                    if original.get("pending") is not True or not original.get("run_id"):
                        continue
                    run_id = original["run_id"]
                action = "close" if state == "completed" else "cancel"
                await self.services.sandbox_client.execute(
                    "terminal_control",
                    {"run_id": run_id, "action": action},
                    request_id=f"worker-{action}:{run_id}",
                    source=json.loads(source_json),
                )
            except Exception as exc:  # noqa: BLE001
                # A refused control stays pending. Other owners can still
                # settle their commands before we report the scheduler error.
                failure = exc
        if failure is not None:
            raise failure

    async def run(self, identity: str) -> str | None:  # noqa: C901
        with self.services.active_bindings.executions.track():
            lease = await self.children.acquire(identity)
            if lease is None:
                return None
            memory = None
            row = await self.repository.get(identity)
            assert row is not None
            source = parse_work_source(row["source_json"])

            async def validate_lease() -> None:
                if not await self.repository.valid(lease):
                    raise WorkConflict("worker_lease_obsolete")

            async def command(run_id: str) -> dict[str, Any] | None:
                record = await self.services.sandbox_tasks.by_run(run_id)
                if record is None or json.loads(record.source_json).get("work_id") != identity:
                    return None
                return {"run_id": run_id, "pending": record.status != "completed"}

            control = WorkControl(
                self.repository,
                lease,
                row["source_key"],
                source,
                validate_lease,
                command,
                deployment=self.services.deployment,
                current=row,
            )
            bindings = ExitStack()
            error_category: str | None = None

            async def finish(owned: WorkControl) -> None:
                # Only the committed Work row decides what the parent reads.
                await self.children.finish(owned.lease)

            try:
                async with bind_work_activation(
                    control,
                    finish=finish,
                    bindings=self.services.active_bindings,
                    scope_key=f"worker:{identity}",
                ):
                    recovered = await recover_execution_source(
                        self.repository.database,
                        row["conversation_id"],
                        source,
                        request_id=identity,
                        lookup_plugin_host=self.services.lookup_plugin_host,
                    )

                    bindings.enter_context(
                        bind_runtime_turn(
                            RuntimeTurnCorrelation(
                                turn_id=f"worker:{identity}",
                                origin=TurnOrigin(recovered.origin),
                            )
                        )
                    )
                    original = (
                        await self.services.ledger.get_event(recovered.event_id)
                        if recovered.event_id is not None
                        else None
                    )
                    if original is None and isinstance(recovered, MessageTaskSource):
                        raise WorkConflict("worker_source_deleted")
                    child = await self.children.related(row["parent_work_id"], identity)

                    async def validate() -> None:
                        if not await self.repository.valid(lease):
                            raise WorkConflict("worker_lease_obsolete")
                        if (
                            await recover_execution_source(
                                self.repository.database,
                                row["conversation_id"],
                                source,
                                request_id=identity,
                                lookup_plugin_host=self.services.lookup_plugin_host,
                            )
                            != recovered
                        ):
                            raise WorkConflict("worker_authority_changed")

                    control.bind_validation(validate)
                    group_id: str | None
                    if recovered.target_space_id is not None:
                        group_id = recovered.external_target_id
                    else:
                        group_id = original.group_id if original is not None else None
                    # A SELF scene names no person; its actor carries the authority.
                    person_id = (
                        None if source.principal_kind == "self" else recovered.actor_person_id
                    )
                    config = await self.services.runtime_config.snapshot(
                        user_id=person_id, group_id=recovered.target_space_id
                    )
                    inbound = (
                        recovered.inbound(original)
                        if isinstance(recovered, MessageTaskSource) and original is not None
                        else None
                    )

                    if isinstance(recovered, (AutomationTaskSource, BackgroundTaskSource)):
                        memory = TurnMemorySession(
                            decision=resolve_memory_access(origin=TurnOrigin(recovered.origin)),
                        )
                    elif isinstance(recovered, SelfTaskSource):
                        memory = await self.services.open_self_memory(recovered.trigger())
                    else:
                        assert inbound is not None
                        memory = self.services.open_memory(
                            autonomous=recovered.origin == "autonomous_group",
                        )
                    actor = (
                        None
                        if isinstance(recovered, MessageTaskSource)
                        else recovered.actor(identity)
                    )
                    async with self.repository.database.read_session() as session:
                        actor_is_superuser = await person_is_superuser(
                            session, recovered.actor_person_id
                        )
                    delegated = source if isinstance(source, PluginInvocationWorkSource) else None
                    host: Any = None
                    memory_scopes = None
                    if delegated is not None:
                        host = self.services.lookup_plugin_host(delegated.plugin_id)
                        memory_scopes = (
                            (MemoryScopeType.PERSON, MemoryScopeType.PERSON_GROUP)
                            if PluginPermission.MEMORY_PERSON_READ in host._approved_permissions
                            else ()
                        ) + (
                            (MemoryScopeType.GROUP,)
                            if PluginPermission.MEMORY_GROUP_READ in host._approved_permissions
                            else ()
                        )
                    tool_runtime = ToolRuntime(
                        inbound=inbound,
                        actor_context=actor,
                        actor_is_superuser=actor_is_superuser,
                        conversation_key=f"worker:{identity}",
                        trigger_event_id=original.id if original else None,
                        initiative_run_id=(
                            recovered.run_id if isinstance(recovered, SelfTaskSource) else None
                        ),
                        runtime_config=config,
                        origin=TurnOrigin.PLUGIN_SESSION
                        if delegated is not None and inbound is not None
                        else TurnOrigin(recovered.origin),
                        execution_id=identity,
                        sandbox_source=(
                            delegated.execution_source
                            if delegated is not None and delegated.execution_source is not None
                            else source
                        ).with_work(identity),
                        memory_session=memory,
                        conversation_id=recovered.conversation_id,
                        person_id=person_id,
                        space_id=recovered.target_space_id,
                        scope_type=ScopeType.GROUP
                        if recovered.target_space_id
                        else ScopeType.PRIVATE,
                        external_target_id=recovered.external_target_id,
                        read_scope=ConversationScope.group(
                            recovered.bot_user_id,
                            group_id,
                            platform=recovered.platform,
                            presence_id=recovered.presence_id,
                            conversation_id=recovered.conversation_id,
                            thread_id=recovered.thread_id,
                        )
                        if group_id is not None
                        else ConversationScope.private(
                            recovered.bot_user_id,
                            recovered.external_target_id,
                            platform=recovered.platform,
                            presence_id=recovered.presence_id,
                            conversation_id=recovered.conversation_id,
                        ),
                        read_target_id=(recovered.target_space_id or person_id)
                        if delegated is not None
                        else None,
                        target_presence_id=recovered.presence_id,
                        before_model_request=validate,
                        context_plugin_id=delegated.plugin_id if delegated is not None else None,
                        memory_allowed_scopes=memory_scopes,
                        context_read_contract=hashlib.sha256(
                            json.dumps(
                                [
                                    delegated.permission,
                                    delegated.context_profile,
                                    *(
                                        [delegated.allowed_tools]
                                        if "allowed_tools" in delegated.model_fields_set
                                        else []
                                    ),
                                ],
                                separators=(",", ":"),
                            ).encode()
                        ).hexdigest()
                        if delegated is not None
                        else None,
                        activation_context=recovered.activation_context
                        if isinstance(recovered, AutomationTaskSource)
                        else None,
                    )
                    runner = self.services.runner
                    definitions = await self.services.load_tools()
                    backend = self.services.backend_factory(tool_runtime, host)
                    brief = json.loads(child["brief_json"])
                    brief.update(
                        child_id=identity,
                        cwd=f"/workspace/tasks/{identity}",
                        work_id=identity,
                        parent_work_id=row["parent_work_id"],
                    )
                    brief_message = ChatMessage(
                        role="user", content=prompt_json(brief, separators=None)
                    )
                    await runner.run(
                        (
                            *self.services.static_messages(),
                            brief_message,
                        ),
                        replace(
                            InvocationContextFactory.from_tools(
                                tool_runtime,
                                allowed_capabilities=(
                                    frozenset({"web"})
                                    if PluginPermission.WEB_SEARCH in host._approved_permissions
                                    else frozenset()
                                )
                                if delegated is not None
                                else self.services.web_capabilities(config),
                            ),
                            before_model_request=validate,
                            dynamic_context_prepared=True,
                            work_control=control,
                            fixed_tools=definitions,
                        ),
                        backend,
                    )
                    error_category = (
                        control.outcome.failure.code
                        if control.outcome and control.outcome.failure
                        else None
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                error_category = type(exc).__name__
                logger.warning("subagent_run_failed category=%s", type(exc).__name__)
            finally:
                bindings.close()
            return error_category
