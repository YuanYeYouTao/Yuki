"""Persistent main-conversation turns triggered by plugin external events."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import AsyncExitStack, nullcontext
from typing import Any, cast

from sqlalchemy import select

from yuki.admin.config_service import RuntimeConfigService
from yuki.conversation.scope import ConversationTurnSnapshot
from yuki.conversation.scope_models import ConversationCoverageError
from yuki.conversation.scope_repository import ConversationScopeRepository
from yuki.domain.conversations import ConversationScope
from yuki.identity.db_models import PresenceModel
from yuki.persistence.event_repository import EventLedgerRepository
from yuki.plugin_host.db_models import PluginBackgroundTurnJobModel
from yuki.plugin_host.notification_repository import (
    BackgroundTurnFenceError,
    BackgroundTurnJobRecord,
    PluginNotificationRepository,
    _turn_record,
    queued_work_error_category,
)
from yuki.plugin_host.ownership import PluginOwnershipError
from yuki.runtime.observability import (
    RuntimeTurnCorrelation,
    bind_runtime_turn,
    new_runtime_turn_id,
)
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.trigger import ExternalEventTurnTrigger
from yuki.runtime.work_activation import activate_work
from yuki.runtime.work_repository import WorkConflict, WorkRepository
from yuki.runtime.work_source import PluginBackgroundWorkSource, parse_work_source
from yuki.services.chat import ChatService
from yuki.services.turn_coordinator import (
    ConversationTurnCoordinator,
    TurnInterruptedError,
    TurnSupersededError,
)

logger = logging.getLogger(__name__)


class PluginBackgroundTurnWorker:
    """Wake the normal Main Agent from a durable plugin event job."""

    def __init__(
        self,
        *,
        repository: PluginNotificationRepository,
        ledger: EventLedgerRepository,
        runtime_config: RuntimeConfigService,
        chat: ChatService,
        turns: ConversationTurnCoordinator,
        conversation_scopes: ConversationScopeRepository,
    ) -> None:
        self._repository = repository
        self._ledger = ledger
        self._runtime_config = runtime_config
        self._chat = chat
        self._turns = turns
        self._conversation_scopes = conversation_scopes
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._last_error: str | None = None

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(
                self._run(),
                name="plugin-background-turns",
            )

    async def close(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._task is not None:
            task, self._task = self._task, None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def wake(self) -> None:
        self._wake.set()

    async def health(self) -> dict[str, object]:
        return {
            "running": self._task is not None and not self._task.done(),
            "last_error_category": self._last_error,
        }

    async def _run(self) -> None:
        last_reconcile = float("-inf")
        while not self._stop.is_set():
            self._wake.clear()
            job = None
            try:
                if time.monotonic() - last_reconcile >= 60:
                    await self._repository.reconcile_terminal_turns()
                    last_reconcile = time.monotonic()
                job = await self._repository.claim_turn()
                if job is not None:
                    await self._execute(job)
                    self._last_error = None
                    continue
                self._last_error = None
            except Exception as exc:  # noqa: BLE001
                # Claims and pre-generation admission can fail too. A retained
                # task exception must not silently abandon the durable queue.
                self._last_error = type(exc).__name__
                logger.error(
                    "plugin_background_worker_iteration_failed exception_category=%s",
                    self._last_error,
                )
                if job is not None:
                    try:
                        await self._repository.fail_turn(
                            job.id, attempt=job.attempts, error_category=self._last_error
                        )
                    except Exception as persist_error:  # noqa: BLE001
                        logger.error(
                            "plugin_background_worker_recovery_failed exception_category=%s",
                            type(persist_error).__name__,
                        )
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=1.0)
            except TimeoutError:
                pass

    async def _execute(self, job: BackgroundTurnJobRecord) -> None:
        """Bind one fresh runtime turn correlation per background job attempt."""

        correlation = RuntimeTurnCorrelation(
            turn_id=new_runtime_turn_id(),
            origin=TurnOrigin.PLUGIN_BACKGROUND,
        )
        with bind_runtime_turn(correlation):
            try:
                await self._execute_admitted(job)
            finally:
                delivery_counts = await self._repository.turn_delivery_counts(job)
                logger.info(
                    "plugin_turn_delivery job_id=%d event_id=%d outbox_states=%s",
                    job.id,
                    job.source_event_id,
                    delivery_counts,
                )

    async def _execute_admitted(
        self,
        job: BackgroundTurnJobRecord,
        *,
        work_item: dict[str, Any] | None = None,
    ) -> None:
        """Execute from persisted Conversation + current Presence. No raw QQ fallback."""

        async with AsyncExitStack() as attempt:
            await self._execute_reserved(job, attempt, work_item=work_item)

    async def resume_work(self, item: dict[str, Any], source: PluginBackgroundWorkSource) -> None:
        """Continue a derived Work through its original external event and grant."""
        async with self._repository._database.read_session() as reader:
            stored = await reader.scalar(
                select(PluginBackgroundTurnJobModel).where(
                    PluginBackgroundTurnJobModel.source_event_id == source.trigger_event_id,
                    PluginBackgroundTurnJobModel.plugin_id == source.plugin_id,
                    PluginBackgroundTurnJobModel.canonical_conversation_id
                    == item["conversation_id"],
                )
            )
            if stored is None:
                raise WorkConflict("plugin_turn_work_source_mismatch")
            job = _turn_record(stored, generation=item["generation"])
        await self._execute_admitted(job, work_item=item)

    async def _execute_reserved(  # noqa: C901, PLR0912
        self,
        job: BackgroundTurnJobRecord,
        attempt: AsyncExitStack,
        *,
        work_item: dict[str, Any] | None = None,
    ) -> None:

        try:
            context = await self._repository.load_background_context(
                job, work_id=work_item["id"] if work_item is not None else None
            )
        except BackgroundTurnFenceError:
            if work_item is not None:
                raise
            return
        except PluginOwnershipError as exc:
            if work_item is not None:
                raise
            await self._repository.fail_turn(
                job.id,
                attempt=job.attempts,
                error_category=queued_work_error_category(exc, job),
            )
            return
        if context.generation != job.generation:
            try:
                await self._repository.validate_turn_attempt(
                    job.id,
                    attempt=job.attempts,
                    generation=job.generation,
                )
            except BackgroundTurnFenceError:
                return
        event = await self._ledger.get_event(job.source_event_id)
        if (
            event is None
            or event.event_kind != "external_event"
            or event.source_plugin_id != job.plugin_id
            or event.canonical_conversation_id != context.conversation_id
        ):
            if work_item is not None:
                raise WorkConflict("plugin_turn_work_source_mismatch")
            await self._repository.fail_turn(
                job.id,
                attempt=job.attempts,
                error_category="source_event_invalid",
            )
            return

        async with self._repository._database.read_session() as reader:
            presence = await reader.get(PresenceModel, context.provenance_presence_id)
        if presence is None:
            raise WorkConflict("plugin_turn_presence_missing")
        assert event.group_id is not None or event.private_peer_user_id is not None
        transport = (
            ConversationScope.group(
                event.bot_user_id,
                event.group_id,
                platform=presence.platform,
                presence_id=presence.id,
                conversation_id=context.conversation_id,
            )
            if event.group_id is not None
            else ConversationScope.private(
                event.bot_user_id,
                cast(str, event.private_peer_user_id),
                platform=presence.platform,
                presence_id=presence.id,
                conversation_id=context.conversation_id,
            )
        )
        conversation_key = context.primary_alias
        token = await attempt.enter_async_context(self._turns.background_turn(conversation_key))
        if token is None:
            if work_item is not None:
                return
            try:
                await self._repository.validate_turn_attempt(
                    job.id,
                    attempt=job.attempts,
                    generation=job.generation,
                )
            except BackgroundTurnFenceError:
                return
            await self._repository.defer_turn(
                job.id,
                attempt=job.attempts,
                error_category="conversation_busy",
                delay_seconds=3,
                preserve_budget=True,
            )
            return
        # The conversation lock orders this turn with ordinary Mains: their input
        # waits for the lock instead of losing the Work lease this turn holds.
        await attempt.enter_async_context(self._chat._concurrency.conversation(conversation_key))
        runtime = await self._runtime_config.snapshot(
            user_id=context.person_id,
            group_id=context.space_id,
        )
        self._turns.configure_policy(
            interrupt_autonomous_on_new_message=(
                runtime.conversation_policy().interrupt_autonomous_on_new_message
            ),
        )
        # A Work keeps the person it was admitted for; only a new one takes the recipient.
        bound = (
            work_item
            if work_item is not None or job.work_id is None
            else await WorkRepository(self._repository._database).get(job.work_id)
        )
        actor_person_id = (
            context.person_id
            if bound is None
            else parse_work_source(bound["source_json"]).actor_person_id
        )
        turn_snapshot = ConversationTurnSnapshot(
            conversation_id=context.conversation_id,
            scope_key=conversation_key,
            generation=job.generation,
            trigger_event_id=event.id,
            coordinator_version=token.version,
            transport_scope_key=transport.key,
        )

        async def validate() -> None:
            if work_item is None:
                await self._repository.validate_turn_attempt(
                    job.id, attempt=job.attempts, generation=job.generation
                )
            else:
                fresh = await self._repository.load_background_context(job, work_id=work_item["id"])
                if fresh != context or not await self._chat.validate_turn_snapshot(turn_snapshot):
                    raise WorkConflict("plugin_turn_work_source_mismatch")

        if work_item is not None:
            await validate()
            control = await attempt.enter_async_context(
                activate_work(
                    WorkRepository(self._repository._database),
                    work_item["conversation_id"],
                    work_item["generation"],
                    work_item["source_key"],
                    parse_work_source(work_item["source_json"]),
                    validate,
                    work_id=work_item["id"],
                    deployment=self._chat.work_deployment,
                    bindings=self._chat.runtime.bindings,
                    scope_key=conversation_key,
                )
            )
            if control.current is None or control.current["id"] != work_item["id"]:
                raise WorkConflict("work_schedule_target_changed")
        try:
            # A newer message may cut the first run. The Work it left behind resumes like
            # any other: the message then waits at most for one request.
            stage = nullcontext() if bound is not None else self._turns.track(token, "generation")
            async with stage:
                result = await self._chat.generate_main_agent_wakeup(
                    event=event,
                    trigger=ExternalEventTurnTrigger(
                        plugin_id=job.plugin_id,
                        source_event_id=event.id,
                        target_type=job.target_type,
                        target_id=event.group_id or event.private_peer_user_id or "",
                        agent_intent=work_item["goal"]
                        if work_item is not None
                        else job.agent_intent,
                    ),
                    identity=transport,
                    runtime=runtime,
                    turn_token=token,
                    turn_snapshot=turn_snapshot,
                    gateway=None,
                    person_id=context.person_id,
                    space_id=context.space_id,
                    presence_id=presence.id,
                    conversation_id=context.conversation_id,
                    actor_person_id=actor_person_id,
                    before_model_request=validate,
                    plugin_turn=None
                    if work_item is not None
                    else {
                        "job_id": job.id,
                        "attempt": job.attempts,
                        "work_id": job.work_id,
                    },
                )
            if work_item is not None:
                return
            if result.work_state in {"queued", "running"}:
                await self._repository.defer_turn(
                    job.id,
                    attempt=job.attempts,
                    error_category="runtime_work_pending",
                    delay_seconds=2,
                    preserve_budget=True,
                )
                return
            if result.work_state in {"suspended", "waiting_external", "waiting_user"}:
                # The original Work keeps ownership. Release the Job lease; the
                # Work JOIN keeps it parked until a resume or signal queues it.
                await self._repository.park_turn(
                    job.id, attempt=job.attempts, error_category="runtime_work_parked"
                )
                return
            if result.work_state in {"failed", "cancelled"}:
                await self._repository.abandon_turn(
                    job.id, attempt=job.attempts, error_category="runtime_work_blocked"
                )
                return
            completed = await self._repository.finish_turn(
                job.id,
                attempt=job.attempts,
                generation=job.generation,
                tool_calls_used=result.tool_calls_used,
                model_requests=result.model_requests,
            )
            if not completed:
                return
            logger.info(
                "plugin_background_turn_completed plugin_id=%s event_id=%d model_requests=%d "
                "messages_sent=%d",
                job.plugin_id,
                event.id,
                result.model_requests,
                result.messages_sent,
            )
        except (
            TurnInterruptedError,
            TurnSupersededError,
        ):
            if work_item is not None:
                raise
            try:
                await self._repository.validate_turn_attempt(
                    job.id,
                    attempt=job.attempts,
                    generation=job.generation,
                )
            except BackgroundTurnFenceError:
                return
            # The original job fence is still valid. A changed history/turn is
            # a scheduling boundary, not evidence that the user cancelled work.
            await self._repository.defer_turn(
                job.id,
                attempt=job.attempts,
                error_category="conversation_boundary_changed",
                delay_seconds=5,
                preserve_budget=True,
            )
        except BackgroundTurnFenceError:
            if work_item is not None:
                raise
            return
        except ConversationCoverageError as exc:
            if work_item is not None:
                raise
            try:
                await self._repository.validate_turn_attempt(
                    job.id,
                    attempt=job.attempts,
                    generation=job.generation,
                )
            except BackgroundTurnFenceError:
                return
            await self._repository.fail_turn(
                job.id,
                attempt=job.attempts,
                error_category=type(exc).__name__,
            )
        except asyncio.CancelledError:
            if work_item is not None:
                raise
            await self._repository.defer_turn(
                job.id,
                attempt=job.attempts,
                error_category="worker_stopped",
                delay_seconds=5,
                preserve_budget=True,
            )
            raise
        except Exception as exc:
            if work_item is not None:
                raise
            logger.exception(
                "plugin_background_turn_failed plugin_id=%s event_id=%d error_category=%s",
                job.plugin_id,
                job.source_event_id,
                type(exc).__name__,
            )
            await self._repository.fail_turn(
                job.id,
                attempt=job.attempts,
                error_category=type(exc).__name__,
            )
