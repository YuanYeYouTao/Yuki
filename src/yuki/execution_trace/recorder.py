"""Bounded diagnostic writes outside all model/tool execution transactions."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

from sqlalchemy import delete, exists, func, insert, literal, select
from sqlalchemy.sql import Executable

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.execution_trace.db_models import ExecutionTraceEntryModel, ExecutionTraceStateModel
from yuki.execution_trace.payload import (
    CODEC_WORKSPACE_BYTES,
    EncodedPayload,
    HTTPResponseSnapshot,
    PayloadCapacityError,
    encode_payload,
    freeze_payload,
)
from yuki.execution_trace.phases import current_metrics, model_detail
from yuki.identity.db_models import CanonicalPersonModel, CanonicalSpaceModel, PresenceModel
from yuki.persistence.database import Database
from yuki.persistence.diagnostic_writer import DiagnosticWrite, DiagnosticWriter
from yuki.persistence.models import ChatEventModel
from yuki.runtime.activation_outcome import classify_failure
from yuki.runtime.observability import current_runtime_turn_correlation
from yuki.runtime.work_activation import current_work_control
from yuki.social.db_models import SocialOperationModel

logger = logging.getLogger(__name__)


def _trace_source_guards(conversation_id: str | None, source_event_id: int | None) -> list[Any]:
    """The original source proof belongs to the conditional INSERT itself."""
    guards: list[Any] = []
    if conversation_id is not None:
        token = str(conversation_id).strip()
        guards.append(
            exists(
                select(CanonicalConversationModel.id).where(CanonicalConversationModel.id == token)
            )
        )
        guards.extend(
            ~exists(select(model.id).where(model.id == token))
            for model in (PresenceModel, CanonicalPersonModel, CanonicalSpaceModel)
        )
    if source_event_id is not None:
        guards.append(
            exists(
                select(ChatEventModel.id).where(
                    ChatEventModel.id == source_event_id,
                    ChatEventModel.canonical_conversation_id == conversation_id,
                )
            )
        )
    return guards


def _encode_payload_timed(payload: object, limit: int) -> tuple[EncodedPayload, float]:
    started = time.perf_counter()
    encoded = encode_payload(payload, limit)
    return encoded, time.perf_counter() - started


def _log_slow_preparation(
    kind: str,
    turn_id: str,
    total: float,
    encode_call: float,
    encode_execution: float,
) -> None:
    if total >= 1.0:
        logger.warning(
            "execution_trace_slow_prepare kind=%s turn_id=%s prepare_seconds=%.6f "
            "encode_call_inclusive_seconds=%.6f encode_execution_seconds=%.6f",
            kind,
            turn_id,
            total,
            encode_call,
            encode_execution,
        )


@dataclass(slots=True)
class TraceCoverage:
    privacy_generation: int | None
    failures: int = 0


@dataclass(frozen=True, slots=True)
class TraceScope:
    recorder: TraceRecorder
    coverage: TraceCoverage
    turn_id: str
    operation_id: str
    parent_operation_id: str | None
    conversation_id: str | None
    execution_id: str | None
    origin: str | None
    source_event_id: int | None


@dataclass(frozen=True, slots=True)
class LiveTraceSpan:
    """Process-local observation of a span that has actually entered its context."""

    turn_id: str
    operation_id: str
    conversation_id: str | None
    family: str
    origin: str | None
    started_at: datetime


current_trace: ContextVar[TraceScope | None] = ContextVar(
    "execution_diagnostic_scope", default=None
)


class TraceRecorder:
    def __init__(
        self,
        database: Database,
        *,
        retention_days: int = 14,
        max_payload_bytes: int = 16 * 1024 * 1024,
        writer: DiagnosticWriter | None = None,
    ) -> None:
        if not 1 <= retention_days <= 365 or not 1024 <= max_payload_bytes <= 64 * 1024 * 1024:
            raise ValueError("invalid trace retention or payload limit")
        self.database = database
        self.retention_days = retention_days
        self.max_payload_bytes = max_payload_bytes
        self.writer = writer
        self.record_failures = 0
        self._live_spans: dict[str, dict[str, LiveTraceSpan]] = {}

    def set_limits(self, retention_days: int, max_payload_bytes: int) -> None:
        self.retention_days = retention_days
        self.max_payload_bytes = max_payload_bytes

    def live_spans(self, conversation_id: str) -> tuple[LiveTraceSpan, ...]:
        """A read-only, restart-ephemeral view; never used for recovery or effects."""
        return tuple(self._live_spans.get(conversation_id, {}).values())

    def end_live_span(self, conversation: str, operation: str) -> None:
        spans = self._live_spans[conversation]
        del spans[operation]
        if not spans:
            del self._live_spans[conversation]
        self.database.commit_hints.publish_activity(conversation)

    async def coverage(self) -> TraceCoverage:
        try:
            async with self.database.read_session() as session:
                generation = await session.scalar(
                    select(ExecutionTraceStateModel.privacy_generation).where(
                        ExecutionTraceStateModel.id == 1
                    )
                )
            return TraceCoverage(generation or 0)
        except Exception as exc:  # noqa: BLE001
            self.record_failures += 1
            logger.error(
                "execution_trace_write_failed kind=privacy_guard "
                "category=%s coverage_incomplete=true",
                type(exc).__name__,
            )
            return TraceCoverage(None, 1)

    async def append(  # noqa: C901, PLR0912
        self,
        scope: TraceScope,
        kind: str,
        payload: object,
        *,
        delivery: tuple[str, int] | None = None,
    ) -> None:
        try:
            original_privacy_generation = scope.coverage.privacy_generation
            if original_privacy_generation is None:
                return
            now = datetime.now(UTC)
            control = current_work_control.get()
            conversation_id = scope.conversation_id
            source_event_id = scope.source_event_id
            work_id = None
            activation_id = None
            generation = None
            if control is not None:
                conversation_id = conversation_id or control.lease.conversation_id
                activation_id = control.lease.owner
                generation = control.lease.generation
                work_id = str(control.current["id"]) if control.current else None
                candidate = control.source.trigger_event_id
                if candidate is not None and candidate > 0:
                    source_event_id = candidate
            # No await between admission, bounded independent copy and submit.
            # The consumer never reads the producer's scope/control/ContextVars.
            capacity = self.writer.capacity() if self.writer else 32 * 1024 * 1024
            if capacity == 0:
                if self.writer:
                    self.writer.drop(kind)
                scope.coverage.failures += 1
                self.record_failures += 1
                return
            snapshot_started = time.perf_counter()
            try:
                with model_detail("trace_snapshot"):
                    snapshot, reserved = freeze_payload(payload, capacity)
            except PayloadCapacityError:
                if self.writer:
                    self.writer.drop(kind)
                scope.coverage.failures += 1
                self.record_failures += 1
                return
            finally:
                if self.writer:
                    self.writer.record_phase(
                        "snapshot_call", time.perf_counter() - snapshot_started
                    )
            values = tuple(
                dict(
                    conversation_id=conversation_id,
                    turn_id=scope.turn_id,
                    operation_id=scope.operation_id,
                    parent_operation_id=scope.parent_operation_id,
                    work_id=work_id,
                    activation_id=activation_id,
                    execution_id=scope.execution_id,
                    source_event_id=source_event_id,
                    delivered_event_id=delivery[1] if delivery else None,
                    generation=generation,
                    origin=scope.origin,
                    kind=kind,
                    created_at=now,
                    expires_at=now + timedelta(days=self.retention_days),
                ).items()
            )
            coverage = scope.coverage
            if self.writer:
                if not self.writer.submit(
                    kind,
                    reserved,
                    lambda: self._prepare_write(
                        coverage, original_privacy_generation, values, snapshot, delivery
                    ),
                    workspace=CODEC_WORKSPACE_BYTES,
                ):
                    coverage.failures += 1
                    self.record_failures += 1
                return
            prepared = await self._prepare_write(
                coverage, original_privacy_generation, values, snapshot, delivery
            )
            if not await prepared.commit():
                self._missing(coverage)
                logger.warning(
                    "diagnostic_discarded kind=%s coverage_incomplete=true "
                    "reason=privacy_or_source_changed",
                    kind,
                )
        except asyncio.CancelledError:
            self._missing(scope.coverage)
            raise
        except Exception as exc:  # noqa: BLE001
            scope.coverage.failures += 1
            self.record_failures += 1
            logger.error(
                "execution_trace_write_failed kind=%s category=%s coverage_incomplete=true",
                kind,
                type(exc).__name__,
            )

    async def _prepare_write(
        self,
        coverage: TraceCoverage,
        original_privacy_generation: int,
        frozen: tuple[tuple[str, Any], ...],
        payload: object,
        delivery: tuple[str, int] | None,
    ) -> DiagnosticWrite:
        values = dict(frozen)
        started = time.perf_counter()
        encode_call = encode_execution = 0.0
        prepared_seconds: float | None = None
        try:
            encoding_started = time.perf_counter()
            # Shield the actual worker. On shutdown, join it before releasing
            # the item's reservation; cancellation alone cannot stop a thread.
            worker = asyncio.create_task(
                asyncio.to_thread(_encode_payload_timed, payload, self.max_payload_bytes)
            )
            try:
                encoded, encode_execution = await asyncio.shield(worker)
            except asyncio.CancelledError:
                while not worker.done():
                    try:
                        await asyncio.shield(worker)
                    except asyncio.CancelledError:
                        continue
                    except Exception:  # noqa: BLE001
                        break
                if worker.done() and not worker.cancelled():
                    worker.exception()
                raise
            encode_call = time.perf_counter() - encoding_started
            if self.writer:
                self.writer.record_phase("encode_call_inclusive", encode_call)
                self.writer.record_phase("encode_execution", encode_execution)
            values.update(
                payload_status=encoded.status,
                payload_gzip=encoded.compressed,
                payload_sha256=encoded.sha256,
                payload_bytes=encoded.size,
            )
            statement = self._statement(
                original_privacy_generation, tuple(values.items()), delivery=delivery
            )
            prepared_seconds = time.perf_counter() - started
            return DiagnosticWrite(
                self.database,
                statement,
                lambda: self._missing(coverage),
                activity_conversation_id=values["conversation_id"],
            )
        except (Exception, asyncio.CancelledError):
            if self.writer is not None:
                coverage.failures += 1
                self.record_failures += 1
            raise
        finally:
            _log_slow_preparation(
                values["kind"],
                values["turn_id"],
                prepared_seconds if prepared_seconds is not None else time.perf_counter() - started,
                encode_call,
                encode_execution,
            )

    def _statement(
        self,
        original_privacy_generation: int,
        frozen: tuple[tuple[str, Any], ...],
        *,
        delivery: tuple[str, int] | None = None,
    ) -> Executable:
        values = dict(frozen)
        table = ExecutionTraceEntryModel.__table__
        privacy_generation = (
            select(ExecutionTraceStateModel.privacy_generation)
            .where(ExecutionTraceStateModel.id == 1)
            .scalar_subquery()
        )
        guarded_values = select(
            *(literal(value, type_=table.c[key].type) for key, value in values.items())
        ).where(func.coalesce(privacy_generation, 0) == original_privacy_generation)
        guarded_values = guarded_values.where(
            *_trace_source_guards(values["conversation_id"], values["source_event_id"])
        )
        if delivery is not None:
            guarded_values = guarded_values.where(
                exists(
                    select(SocialOperationModel.id).where(
                        SocialOperationModel.id == delivery[0],
                        SocialOperationModel.status == "succeeded",
                        SocialOperationModel.event_id == delivery[1],
                        SocialOperationModel.source_conversation_id == values["conversation_id"],
                    )
                ),
                exists(
                    select(ChatEventModel.id).where(
                        ChatEventModel.id == delivery[1],
                        ChatEventModel.direction == "outbound",
                        ChatEventModel.author_kind == "yuki",
                        ChatEventModel.suppression_status == "keeper",
                        ChatEventModel.canonical_conversation_id.is_not(None),
                    )
                ),
            )
        return insert(ExecutionTraceEntryModel).from_select(list(values), guarded_values)

    def _missing(self, coverage: TraceCoverage) -> None:
        coverage.failures += 1
        self.record_failures += 1

    async def cleanup_expired(self, *, now: datetime | None = None) -> int:
        cutoff = now or datetime.now(UTC)
        deleted = 0
        while True:
            async with self.database.read_session() as reader:
                ids = tuple(
                    await reader.scalars(
                        select(ExecutionTraceEntryModel.id)
                        .where(ExecutionTraceEntryModel.expires_at <= cutoff)
                        .order_by(ExecutionTraceEntryModel.expires_at, ExecutionTraceEntryModel.id)
                        .limit(500)
                    )
                )
            if not ids:
                return deleted
            async with self.database.immediate_session() as session:
                result = await session.execute(
                    delete(ExecutionTraceEntryModel).where(
                        ExecutionTraceEntryModel.id.in_(ids),
                        ExecutionTraceEntryModel.expires_at <= cutoff,
                    )
                )
                batch = int(getattr(result, "rowcount", 0) or 0)
            deleted += batch
            if len(ids) < 500:
                return deleted
            # Drain this fixed expiry window, releasing the writer between batches.
            await asyncio.sleep(0)


async def record_trace(kind: str, payload: object) -> None:
    scope = current_trace.get()
    if scope is not None:
        await scope.recorder.append(scope, kind, payload)


async def record_confirmed_delivery(
    operation_id: str,
    event_id: int,
    *,
    transport_seconds: float | None = None,
    image_encode_seconds: float | None = None,
    call_api_seconds: float | None = None,
) -> None:
    """Post-commit diagnostic link; never controls or retries the actual send."""
    scope = current_trace.get()
    if scope is not None:
        payload: dict[str, object] = {"social_operation_id": operation_id, "event_id": event_id}
        if transport_seconds is not None:
            payload["transport_seconds"] = transport_seconds
        if image_encode_seconds is not None:
            payload["image_encode_seconds"] = image_encode_seconds
        if call_api_seconds is not None:
            payload["call_api_seconds"] = call_api_seconds
        await scope.recorder.append(
            scope,
            "social_delivery",
            payload,
            delivery=(operation_id, event_id),
        )


@dataclass(slots=True)
class TraceSpan:
    family: str
    result: object = None


@asynccontextmanager
async def trace_span(
    family: str,
    payload: object,
    *,
    recorder: TraceRecorder | None = None,
    conversation_id: str | None = None,
    execution_id: str | None = None,
    origin: str | None = None,
    source_event_id: int | None = None,
    record_start: bool = True,
) -> AsyncIterator[TraceSpan]:
    parent = current_trace.get()
    recorder = recorder or (parent.recorder if parent else None)
    span = TraceSpan(family)
    if recorder is None:
        yield span
        return
    correlation = current_runtime_turn_correlation()
    scope = TraceScope(
        recorder=recorder,
        coverage=parent.coverage if parent else await recorder.coverage(),
        turn_id=parent.turn_id if parent else (correlation.turn_id if correlation else uuid4().hex),
        operation_id=uuid4().hex,
        parent_operation_id=parent.operation_id if parent else None,
        conversation_id=conversation_id or (parent.conversation_id if parent else None),
        execution_id=execution_id or (parent.execution_id if parent else None),
        origin=origin or (parent.origin if parent else None),
        source_event_id=source_event_id or (parent.source_event_id if parent else None),
    )
    metric_token = current_metrics.set({}) if parent is None else None
    token = current_trace.set(scope)
    conversation = scope.conversation_id
    if conversation is not None and family in {"chat_processing", "turn"}:
        spans = recorder._live_spans.setdefault(conversation, {})
        spans[scope.operation_id] = LiveTraceSpan(
            turn_id=scope.turn_id,
            operation_id=scope.operation_id,
            conversation_id=scope.conversation_id,
            family=family,
            origin=scope.origin,
            started_at=datetime.now(UTC),
        )
        recorder.database.commit_hints.publish_activity(conversation)
    else:
        spans = None
    failures_before = scope.coverage.failures
    try:
        if record_start:
            await record_trace(f"{family}_start", payload)
        try:
            yield span
        except (Exception, asyncio.CancelledError) as exc:
            # Keep the cancellation itself and only a typed cause, never message text.
            cause = exc.args[0] if isinstance(exc, asyncio.CancelledError) and exc.args else None
            cancelled_by = (
                {"cancelled_by": type(cause).__name__} if isinstance(cause, Exception) else {}
            )
            await record_trace(
                f"{family}_error",
                {
                    "error_category": type(exc).__name__,
                    **cancelled_by,
                    "failure": asdict(classify_failure(exc)),
                    "record_failures": scope.coverage.failures - failures_before,
                    **({"result": span.result} if span.result is not None else {}),
                },
            )
            raise
        else:
            metrics = current_metrics.get()
            if parent is None and metrics:
                await record_trace("phase_metrics", {"phase_version": 1, **metrics})
            if span.result is not None:
                await record_trace(
                    f"{family}_end",
                    {
                        "result": span.result,
                        "record_failures": scope.coverage.failures - failures_before,
                    },
                )
    finally:
        if spans is not None and conversation is not None:
            recorder.end_live_span(conversation, scope.operation_id)
        current_trace.reset(token)
        if metric_token is not None:
            current_metrics.reset(metric_token)


async def record_http_response(response: Any) -> None:
    # Bytes are immutable and independently bounded before JSON parsing. The
    # consumer never retains a response/client/session or transport credentials.
    await record_trace(
        "provider_response", HTTPResponseSnapshot(response.status_code, response.content)
    )
