"""Time scanning activates the ordinary Main Agent for each unique occurrence."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from yuki.admin.config_service import RuntimeConfigService
from yuki.automation.context import AutomationBindError, bind_automation_conversation
from yuki.automation.control_context import resolve_execution_identity
from yuki.automation.models import AutomationRecord, RunStatus
from yuki.automation.repository import AutomationRepository
from yuki.automation.run_delivery import read_run_deliveries
from yuki.automation.task_spec import TaskSpec
from yuki.concurrency import ConcurrencyManager
from yuki.config import Settings
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.conversation.scope import ConversationTurnSnapshot
from yuki.conversation.scope_repository import ConversationScopeRepository
from yuki.domain.conversations import ConversationScope
from yuki.identity.db_models import IdentityBindingModel, PresenceModel
from yuki.llm.base import LLMError
from yuki.runtime.activation_bindings import ActiveWorkBindings
from yuki.runtime.activation_outcome import recorded_model_requests
from yuki.runtime.lease_heartbeat import supervise_lease
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.work_activation import bind_work_activation
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_source import AutomationWorkSource
from yuki.services.agent_tools import ToolRuntime
from yuki.services.execution_sources import recover_automation_source
from yuki.services.turn_coordinator import ConversationTurnCoordinator
from yuki.time.service import TimeContextService

logger = logging.getLogger(__name__)


def _first_request_refused(control: WorkControl, error: LLMError) -> bool:
    """One Main request can have multiple physical attempts across fallback profiles."""
    physical = error.diagnostics.get("physical_request_count")
    return (
        control.current is None
        and control.session is not None
        and control.session.sequence == 1
        and not control.tools_started
        and type(physical) is int
        and physical > 0
        and physical == error.diagnostics.get("not_accepted_request_count")
    )


class AutomationWorker:
    def __init__(
        self,
        *,
        settings: Settings,
        repository: AutomationRepository,
        time_service: TimeContextService,
        generate: Callable[..., Awaitable[Any]],
        runtime_config: RuntimeConfigService,
        conversation_scopes: ConversationScopeRepository,
        turns: ConversationTurnCoordinator,
        concurrency: ConcurrencyManager,
        work_repository: WorkRepository,
        bindings: ActiveWorkBindings,
        deployment: WorkDeployment,
    ) -> None:
        self._settings = settings
        self._repository = repository
        self._time = time_service
        self._generate = generate
        self._config = runtime_config
        self._scopes = conversation_scopes
        self._turns = turns
        self._concurrency = concurrency
        self._works = work_repository
        self._bindings = bindings
        self._deployment = deployment
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        settings.on_change(
            ("automation_enabled", "automation_poll_seconds", "automation_lease_seconds"),
            self._wake.set,
        )
        self._task: asyncio.Task[None] | None = None
        self._running: set[asyncio.Task[None]] = set()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if self.running:
            return
        # A previous process's non-Work occurrence has no recoverable Main journal.
        # Record its unknown result once; never repurchase that model/tool execution.
        await self._repository.settle_interrupted_occurrences()
        await self._repository.settle_work_occurrences()
        self._stop.clear()
        self._task = asyncio.create_task(self._loop(), name="automation-worker")

    async def close(self) -> None:
        self._stop.set()
        if self._task is not None:
            task, self._task = self._task, None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        for task in self._running:
            task.cancel()
        if self._running:
            await asyncio.gather(*self._running, return_exceptions=True)

    async def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            lease = self._settings.automation_lease_seconds
            try:
                async for row in self._repository.claim_due(
                    worker_id=uuid.uuid4().hex,
                    now=self._time.clock.now(),
                    lease_seconds=lease,
                    enabled=lambda: self._settings.automation_enabled and not self._wake.is_set(),
                    clock=self._time.clock.now,
                ):
                    task = asyncio.create_task(
                        self._process_guarded(row, lease), name=f"automation-{row.id}"
                    )
                    self._running.add(task)
                    task.add_done_callback(self._running.discard)
            except Exception:
                logger.exception("automation_poll_failed")
            try:
                await asyncio.wait_for(
                    self._wake.wait(), timeout=self._settings.automation_poll_seconds
                )
            except TimeoutError:
                continue

    async def _process_guarded(
        self, automation: AutomationRecord, lease: int | None = None
    ) -> None:
        # Keep heartbeat timing consistent with the lease already acquired by this occurrence.
        if lease is None:
            lease = self._settings.automation_lease_seconds
        worker_id = automation.claimed_by
        assert worker_id is not None
        assert automation.next_run_at is not None

        async def renew() -> bool:
            return await self._repository.renew_claim(
                automation.id,
                worker_id,
                lease_seconds=lease,
                clock=self._time.clock.now,
            )

        try:
            async with supervise_lease(
                renew,
                lambda: self._repository.claim_expiry(automation.id, worker_id),
                seconds=lease,
                interval=max(1, lease / 3),
                clock=lambda: self._time.clock.now().timestamp(),
            ):
                await self._process(automation)
        except BaseException as exc:
            await self._repository.settle_work_occurrences()
            await self._repository.settle_interrupted_occurrences(
                occurrence=(automation.id, automation.next_run_at),
                error_category=type(exc).__name__,
                llm_calls=recorded_model_requests(exc),
            )
            if not isinstance(exc, Exception):
                raise
            logger.exception("automation_process_failed automation_id=%d", automation.id)
        finally:
            await self._repository.release_claim(automation.id, worker_id=worker_id)

    async def _process(self, automation: AutomationRecord) -> None:  # noqa: C901, PLR0912
        try:
            async with self._repository._database.read_session() as session:
                key, conversation_id = await bind_automation_conversation(session, automation)

                conversation = await session.get(CanonicalConversationModel, conversation_id)
                presence = await session.get(PresenceModel, automation.canonical_presence_id)
                if conversation is None or presence is None:
                    raise ValueError("automation_scene_unavailable")
                actor_user_id = peer = ""
                if automation.creator_kind == "self" and conversation.space_id is None:
                    # A SELF schedule made in a private Conversation (#541): its counterpart.
                    counterpart = await session.get(
                        IdentityBindingModel, conversation.identity_binding_id
                    )
                    peer = counterpart.external_account_id if counterpart is not None else ""
                if automation.creator_kind != "self":
                    assert automation.canonical_creator_person_id is not None
                    actor_user_id, _ = await resolve_execution_identity(
                        session,
                        owner_id=automation.canonical_creator_person_id,
                        conversation_id=conversation_id,
                        presence_id=presence.id,
                    )
                    actor_user_id = peer = automation.creator_user_id or actor_user_id
            group_id = (
                automation.authority_snapshot["current_group_id"] if conversation.space_id else None
            )
            identity = (
                ConversationScope.group(
                    automation.bot_user_id,
                    group_id,
                    platform=presence.platform,
                    presence_id=presence.id,
                    conversation_id=conversation.id,
                    thread_id=conversation.thread_id,
                )
                if group_id
                else ConversationScope.private(
                    automation.bot_user_id,
                    peer,
                    platform=presence.platform,
                    presence_id=presence.id,
                    conversation_id=conversation.id,
                )
            )
            state = await self._scopes.get(identity)
            if state is None or state.id != conversation_id:
                raise ValueError("automation_conversation_changed")
        except (AutomationBindError, PermissionError, ValueError) as exc:
            assert automation.next_run_at is not None
            run = await self._repository.create_run(
                automation.id,
                scheduled_for=automation.next_run_at,
                actual_started_at=self._time.clock.now(),
                worker_id=automation.claimed_by,
                version_id=automation.version_id,
            )
            if run is not None:
                category = exc.category if isinstance(exc, AutomationBindError) else str(exc)
                await self._repository.finish_run(
                    run.id,
                    status=RunStatus.BLOCKED,
                    llm_calls=0,
                    tool_calls=0,
                    messages_sent=0,
                    error_category=category,
                    summary={"error": category},
                    finished_at=self._time.clock.now(),
                    worker_id=automation.claimed_by,
                )
            return
        async with self._turns.background_turn(
            key, origin=TurnOrigin.SCHEDULED_AUTOMATION
        ) as token:
            if token is None:
                return
            # The conversation lock orders this occurrence with ordinary Mains:
            # their input waits for the lock instead of losing the Work lease.
            async with self._concurrency.conversation(key):
                lease = await self._works.acquire(state.id, state.generation)
                if lease is None:
                    return
                activation = None
                try:
                    assert automation.next_run_at is not None
                    run = await self._repository.create_run(
                        automation.id,
                        scheduled_for=automation.next_run_at,
                        actual_started_at=self._time.clock.now(),
                        worker_id=automation.claimed_by,
                        version_id=automation.version_id,
                    )
                    if run is None:
                        return
                    original = await self._repository.get_for_run(run.id)
                    if original is None:
                        raise ValueError("missing_original_run_version")
                    instruction = TaskSpec.model_validate(original.script).instruction()
                    execution_id = f"automation:{run.id}:{original.script_hash}"
                    source = AutomationWorkSource(
                        owner="automation",
                        origin=TurnOrigin.SCHEDULED_AUTOMATION.value,
                        automation_id=automation.id,
                        automation_run_id=run.id,
                        script_hash=original.script_hash,
                        parent_execution_id=execution_id,
                        conversation_id=state.id,
                        generation=state.generation,
                        principal_kind=original.creator_kind,
                        # SELF's own schedule acts for the private counterpart, or nobody.
                        actor_person_id=original.canonical_creator_person_id
                        or conversation.person_id,
                        actor_user_id=actor_user_id,
                        presence_id=original.canonical_presence_id,
                        space_id=conversation.space_id,
                        bot_user_id=original.bot_user_id,
                        current_group_id=group_id,
                        instruction=instruction,
                    )
                    recovered = await recover_automation_source(
                        self._repository._database,
                        state.id,
                        source,
                        request_id=execution_id,
                    )

                    async def validate() -> None:
                        fresh = await recover_automation_source(
                            self._repository._database,
                            state.id,
                            source,
                            request_id=execution_id,
                        )
                        if fresh != recovered:
                            raise ValueError("automation_source_changed")

                    snapshot = ConversationTurnSnapshot(
                        state.id,
                        key,
                        state.generation,
                        None,
                        token.version,
                        identity.key,
                        automation_run_id=run.id,
                    )
                    runtime = await self._config.snapshot(
                        user_id=recovered.creator_person_id,
                        group_id=recovered.target_space_id,
                    )
                    control = WorkControl(
                        self._works,
                        lease,
                        execution_id,
                        source,
                        validate,
                        deployment=self._deployment,
                    )
                    activation = bind_work_activation(
                        control, bindings=self._bindings, scope_key=key
                    )
                    async with activation:
                        await validate()
                        result = await self._generate(
                            content=instruction,
                            identity=identity,
                            runtime=runtime,
                            turn_token=token,
                            turn_snapshot=snapshot,
                            before_model_request=validate,
                            source_runtime=ToolRuntime(
                                inbound=None,
                                actor_context=recovered.actor(execution_id),
                                actor_is_superuser=recovered.actor_is_superuser,
                                conversation_key=key,
                                execution_id=execution_id,
                                origin=TurnOrigin.SCHEDULED_AUTOMATION,
                                scope_type=identity.scope_type,
                                conversation_id=state.id,
                                person_id=recovered.creator_person_id,
                                space_id=recovered.target_space_id,
                                external_target_id=recovered.external_target_id,
                                sandbox_source=source,
                                activation_context=recovered.activation_context,
                            ),
                        )
                    if control.current is not None:
                        await self._repository.settle_work_occurrences()
                    else:
                        failure = result.outcome.failure if result.outcome is not None else None
                        await self._repository.finish_run(
                            run.id,
                            status=RunStatus.FAILED if failure else RunStatus.SUCCEEDED,
                            llm_calls=result.model_requests,
                            tool_calls=result.tool_calls_used,
                            messages_sent=result.messages_sent,
                            error_category=failure.code if failure else None,
                            summary={
                                "result": result.text,
                                "messages_sent_semantics": "social_successful_parts",
                            },
                            finished_at=self._time.clock.now(),
                        )
                except LLMError as exc:
                    if (
                        activation is None
                        or run is None
                        or not _first_request_refused(control, exc)
                    ):
                        raise
                    # Confirm the absence of effects by the original occurrence and
                    # Social owners. A later provider failure cannot erase a send.
                    summary = {
                        "provider_outcome": "not_accepted",
                        "messages_sent_semantics": "social_successful_parts",
                    }
                    (observed,) = await read_run_deliveries(
                        self._repository._database,
                        (run.model_copy(update={"result_summary": summary}),),
                    )
                    if observed.delivery["evidence"] != "no_send_recorded":
                        raise
                    summary["delivery_evidence"] = observed.delivery["evidence"]
                    await self._repository.finish_run(
                        run.id,
                        status=RunStatus.FAILED,
                        llm_calls=control.requests_started,
                        tool_calls=0,
                        messages_sent=0,
                        error_category=type(exc).__name__,
                        summary=summary,
                        finished_at=self._time.clock.now(),
                    )
                finally:
                    if activation is None:
                        await self._works.release(lease)
