"""Recover verified persisted main work without owning a scheduling loop."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from typing import Any

from sqlalchemy import select

from yuki.admin.config_service import RuntimeConfigService
from yuki.automation.repository import AutomationRepository
from yuki.concurrency import ConcurrencyManager
from yuki.config import Settings
from yuki.conversation.scope import ConversationTurnSnapshot
from yuki.conversation.scope_repository import ConversationScopeRepository
from yuki.domain.conversations import ConversationScope
from yuki.identity.authority import person_is_superuser
from yuki.persistence.database import write_failure_committed, write_failure_phase
from yuki.persistence.event_repository import EventLedgerRepository
from yuki.runtime.activation_bindings import ActiveWorkBindings
from yuki.runtime.activation_outcome import (
    ExitReason,
    WorkActivationHandled,
    WorkRecoveryDeferred,
)
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.trigger import WorkResumeTrigger
from yuki.runtime.work_activation import activate_work, bind_work_activation
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_journal import JournalUnavailable
from yuki.runtime.work_repository import WorkConflict, WorkRepository
from yuki.runtime.work_schema_v1 import journal
from yuki.runtime.work_source import (
    AutomationWorkSource,
    MessageWorkSource,
    PluginBackgroundWorkSource,
    PluginInvocationWorkSource,
    SelfWorkSource,
    WorkSource,
    parse_work_source,
)
from yuki.sandbox.task_repository import SandboxTaskRepository
from yuki.services.agent_tools import ToolRuntime
from yuki.services.execution_sources import (
    AutomationTaskSource,
    MessageTaskSource,
    SelfTaskSource,
    recover_automation_source,
    recover_execution_source,
    recover_self_source,
    recover_source,
)
from yuki.services.reply_hint import reply_hint
from yuki.services.turn_coordinator import ConversationTurnCoordinator, TurnToken


@dataclass(frozen=True, slots=True)
class WorkResumeDependencies:
    settings: Settings
    ledger: EventLedgerRepository
    conversation_scopes: ConversationScopeRepository
    turn_coordinator: ConversationTurnCoordinator
    concurrency: ConcurrencyManager
    runtime_config: RuntimeConfigService
    sandbox_tasks: SandboxTaskRepository
    active_bindings: ActiveWorkBindings
    generate_wakeup: Callable[..., Awaitable[Any]]
    generate_self: Callable[..., Awaitable[Any]]
    resume_plugin: Callable[
        [dict[str, Any], PluginInvocationWorkSource | PluginBackgroundWorkSource],
        Awaitable[None],
    ]
    generate_origin: Callable[..., Awaitable[Any]]
    deployment: WorkDeployment


@dataclass(frozen=True, slots=True)
class _ResumeScene:
    identity: ConversationScope
    key: str
    snapshot: ConversationTurnSnapshot
    token: TurnToken
    validate: Callable[[], Awaitable[None]]


class WorkResumer:
    def __init__(self, repository: WorkRepository, services: WorkResumeDependencies) -> None:
        self.repository = repository
        self.services = services

    async def resume(self, item: dict[str, Any]) -> str | None:  # noqa: C901
        """Run one selected Work; return this run's error category, None on success."""
        if item["state"] not in {"queued", "running"}:
            return None
        source = parse_work_source(item["source_json"])
        try:
            if item["state"] == "running":
                # Scheduler selected an expired/absent owner. The lost process
                # cannot supply its exception; settle the original facts only.
                await self._recover_preparation_failure(
                    item, source, WorkConflict("work_activation_interrupted"), orphan=True
                )
                return None
            match source:
                case PluginInvocationWorkSource() | PluginBackgroundWorkSource():
                    await self.services.resume_plugin(item, source)
                case AutomationWorkSource():
                    await self._resume_automation(item, source)
                case SelfWorkSource():
                    return await self._resume_self(item, source)
                case MessageWorkSource():
                    return await self._resume(item, source)
            return None
        except WorkConflict as exc:
            if write_failure_phase(exc) is not None and write_failure_committed(exc) is not False:
                raise
            return None
        except Exception as exc:  # noqa: BLE001
            category = type(exc).__name__
            if isinstance(exc, WorkActivationHandled):
                return category
            try:
                await self._recover_preparation_failure(item, source, exc)
            except BaseException as cleanup:  # noqa: BLE001
                exc.add_note(f"work preparation recovery deferred: {type(cleanup).__name__}")
                raise exc from exc.__cause__
            return category

    async def _recover_preparation_failure(  # noqa: C901
        self,
        item: dict[str, Any],
        source: WorkSource,
        exc: Exception,
        *,
        orphan: bool = False,
    ) -> None:
        deferred = exc if isinstance(exc, WorkRecoveryDeferred) else None
        lease = await self.repository.acquire(item["conversation_id"], item["generation"])
        if lease is None:
            return

        async def validate() -> None:
            if not await self.repository.valid(lease):
                raise WorkConflict("work_recovery_lease_lost")

        control = WorkControl(
            self.repository,
            lease,
            item["source_key"],
            source,
            validate,
            deployment=self.services.deployment,
            deferred_failure=deferred,
        )
        async with bind_work_activation(control):
            current = await self.repository.get(item["id"])
            if orphan:
                if (
                    current is None
                    or current["state"] != "running"
                    or current["generation"] != item["generation"]
                    or current["revision"] != item["revision"]
                ):
                    return
            failure: BaseException = exc
            if deferred is not None:
                failed = deferred.work
                prior_lease = deferred.lease
                if (
                    failed is None
                    or prior_lease is None
                    or current is None
                    or lease.fence != prior_lease.fence + 1
                    or lease.cancel_epoch != prior_lease.cancel_epoch
                    or current["id"] != failed["id"]
                    or current["generation"] != failed["generation"]
                    or current["revision"] != failed["revision"]
                    or current["state"] != "running"
                ):
                    return
                while isinstance(failure, WorkRecoveryDeferred) and failure.__cause__ is not None:
                    failure = failure.__cause__
            if current and current["state"] in {"queued", "running"}:
                control.adopt(current)
                if orphan or (deferred is not None and isinstance(failure, WorkConflict)):
                    async with self.repository.database.read_session() as reader:
                        phase = await reader.scalar(
                            select(journal.c.phase).where(journal.c.work_id == item["id"])
                        )
                    if phase == "dispatched":
                        failure = JournalUnavailable("work_response_not_persisted")
                    elif await control.has_pending_business_inputs():
                        # New input continues a retained response/paired boundary.
                        control.record_exit(
                            await self.repository.transition(
                                lease, current["id"], current["revision"], "waiting_external"
                            ),
                            ExitReason.INPUT,
                        )
                        return
                    else:
                        await control.recover_interrupted()
                        return
                await control.recover_failure(failure)

    @asynccontextmanager
    async def _scene(
        self,
        item: dict[str, Any],
        source: WorkSource,
        recovered: MessageTaskSource | SelfTaskSource | AutomationTaskSource,
    ) -> AsyncIterator[_ResumeScene | None]:
        identity = (
            ConversationScope.group(
                recovered.bot_user_id,
                recovered.external_target_id,
                platform=recovered.platform,
                presence_id=recovered.presence_id,
                conversation_id=recovered.conversation_id,
                thread_id=recovered.thread_id,
            )
            if recovered.target_space_id
            else ConversationScope.private(
                recovered.bot_user_id,
                recovered.external_target_id,
                platform=recovered.platform,
                presence_id=recovered.presence_id,
                conversation_id=recovered.conversation_id,
            )
        )
        state = await self.services.conversation_scopes.get(identity)
        if state is None or state.generation != recovered.generation:
            raise ValueError("work_generation_changed")
        key = state.runtime_scope_key or identity.key
        async with self.services.turn_coordinator.background_turn(key) as token:
            if token is None:
                yield None
                return
            # Hold the conversation lock across the activation so an ordinary
            # Main waits for it instead of failing on the busy Work lease.
            async with self.services.concurrency.conversation(key):
                snapshot = ConversationTurnSnapshot(
                    state.id,
                    key,
                    recovered.generation,
                    recovered.event_id,
                    token.version,
                    identity.key,
                    initiative_run_id=recovered.run_id
                    if isinstance(recovered, SelfTaskSource)
                    else None,
                    automation_run_id=recovered.automation_run_id
                    if isinstance(recovered, AutomationTaskSource)
                    else None,
                )

                async def validate() -> None:
                    fresh_source = await recover_execution_source(
                        self.repository.database,
                        item["conversation_id"],
                        source,
                        request_id=item["id"],
                    )
                    if fresh_source != recovered:
                        raise ValueError("work_source_changed")

                yield _ResumeScene(identity, key, snapshot, token, validate)

    def _child_resolver(self, identity: str) -> Callable[[str], Awaitable[dict[str, Any] | None]]:
        async def child(run_id: str) -> dict[str, Any] | None:
            task = await self.services.sandbox_tasks.by_run(run_id)
            if task is None or json.loads(task.source_json).get("work_id") != identity:
                return None
            return {"run_id": run_id, "pending": task.status != "completed"}

        return child

    async def _resume_automation(self, item: dict[str, Any], source: AutomationWorkSource) -> None:
        recovered = await recover_automation_source(
            self.repository.database,
            item["conversation_id"],
            source,
            request_id=item["id"],
        )
        async with self._scene(item, source, recovered) as scene:
            if scene is None:
                return
            async with activate_work(
                self.repository,
                recovered.conversation_id,
                recovered.generation,
                item["source_key"],
                source,
                scene.validate,
                self._child_resolver(item["id"]),
                work_id=item["id"],
                deployment=self.services.deployment,
                bindings=self.services.active_bindings,
                scope_key=scene.key,
            ) as control:
                if control.current is None or control.current["id"] != item["id"]:
                    raise WorkConflict("work_schedule_target_changed")
                runtime = await self.services.runtime_config.snapshot(
                    user_id=recovered.actor_person_id,
                    group_id=recovered.target_space_id,
                )

                await self.services.generate_origin(
                    content="继续原 Work。",
                    identity=scene.identity,
                    runtime=runtime,
                    turn_token=scene.token,
                    turn_snapshot=scene.snapshot,
                    before_model_request=scene.validate,
                    source_runtime=ToolRuntime(
                        inbound=None,
                        actor_context=recovered.actor(item["id"]),
                        actor_is_superuser=recovered.actor_is_superuser,
                        conversation_key=scene.key,
                        execution_id=item["id"],
                        origin=TurnOrigin.SCHEDULED_AUTOMATION,
                        conversation_id=recovered.conversation_id,
                        scope_type=scene.identity.scope_type,
                        external_target_id=recovered.external_target_id,
                        person_id=recovered.actor_person_id,
                        space_id=recovered.target_space_id,
                        sandbox_source=source.with_work(item["id"]),
                        activation_context=recovered.activation_context,
                    ),
                )

        await AutomationRepository(self.repository.database).settle_work_occurrences()

    async def _resume_self(self, item: dict[str, Any], source: SelfWorkSource) -> str | None:
        """Resume the original SELF Work through the same Main Agent entry point."""
        recovered = await recover_self_source(
            self.repository.database, item["conversation_id"], source, request_id=item["id"]
        )
        async with self._scene(item, source, recovered) as scene:
            if scene is None:
                return None
            key, snapshot = scene.key, scene.snapshot
            token, validate = scene.token, scene.validate
            child = self._child_resolver(item["id"])

            async with activate_work(
                self.repository,
                recovered.conversation_id,
                recovered.generation,
                item["source_key"],
                source,
                validate,
                child,
                work_id=item["id"],
                deployment=self.services.deployment,
                bindings=self.services.active_bindings,
                scope_key=key,
            ) as control:
                if control.current is None or control.current["id"] != item["id"]:
                    raise WorkConflict("work_schedule_target_changed")
                runtime = await self.services.runtime_config.snapshot(
                    group_id=recovered.target_space_id
                )
                actor = recovered.actor(item["id"])
                result = await self.services.generate_self(
                    trigger=recovered.trigger(),
                    runtime=runtime,
                    turn_token=token,
                    turn_snapshot=snapshot,
                    before_model_request=validate,
                    source_runtime=ToolRuntime(
                        inbound=None,
                        actor_context=actor,
                        actor_is_superuser=False,
                        conversation_key=key,
                        execution_id=item["id"],
                        origin=TurnOrigin.SELF_INITIATIVE,
                        initiative_run_id=recovered.run_id,
                        conversation_id=recovered.conversation_id,
                        scope_type=scene.identity.scope_type,
                        external_target_id=recovered.external_target_id,
                        space_id=recovered.target_space_id,
                        sandbox_source=source.with_work(item["id"]),
                    ),
                )
                return (
                    result.outcome.failure.code
                    if result.outcome and result.outcome.failure
                    else None
                )

    async def _resume(self, item: dict[str, Any], source: MessageWorkSource) -> str | None:
        recovered = await recover_source(
            self.repository.database, item["conversation_id"], source, request_id=item["id"]
        )
        original = await self.services.ledger.get_event(recovered.event_id)
        if original is None:
            raise ValueError("work_source_deleted")
        async with self._scene(item, source, recovered) as scene:
            if scene is None:
                return None
            identity, key, snapshot = scene.identity, scene.key, scene.snapshot
            token, validate = scene.token, scene.validate

            child = self._child_resolver(item["id"])

            async with activate_work(
                self.repository,
                recovered.conversation_id,
                recovered.generation,
                item["source_key"],
                source,
                validate,
                child,
                work_id=item["id"],
                deployment=self.services.deployment,
                bindings=self.services.active_bindings,
                scope_key=key,
            ) as control:
                if control.current is None or control.current["id"] != item["id"]:
                    raise WorkConflict("work_schedule_target_changed")
                runtime = await self.services.runtime_config.snapshot(
                    user_id=recovered.actor_person_id, group_id=recovered.target_space_id
                )

                async with self.repository.database.read_session() as authority_session:
                    actor_is_superuser = await person_is_superuser(
                        authority_session,
                        recovered.actor_person_id,
                    )
                inbound = recovered.inbound(original, legacy_conversation_key=key)
                result = await self.services.generate_wakeup(
                    event=original,
                    trigger=WorkResumeTrigger(
                        original.id, original.scope_type.value, recovered.external_target_id
                    ),
                    identity=identity,
                    runtime=runtime,
                    turn_token=token,
                    turn_snapshot=snapshot,
                    gateway=None,
                    person_id=recovered.target_person_id,
                    space_id=recovered.target_space_id,
                    presence_id=recovered.presence_id,
                    conversation_id=recovered.conversation_id,
                    before_model_request=validate,
                    source_runtime=ToolRuntime(
                        inbound=inbound,
                        actor_is_superuser=actor_is_superuser,
                        conversation_key=key,
                        execution_id=item["id"],
                        origin=TurnOrigin(recovered.origin),
                        conversation_id=recovered.conversation_id,
                        person_id=recovered.actor_person_id,
                        space_id=recovered.target_space_id,
                        sandbox_source=source.with_work(item["id"]),
                        activation_context=partial(reply_hint, work=True),
                    ),
                )
                category = (
                    result.outcome.failure.code
                    if result.outcome and result.outcome.failure
                    else None
                )
                return category
