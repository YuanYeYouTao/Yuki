"""Serial durable reflection cycles, fair drain and source-batch retries."""

from __future__ import annotations

import asyncio
import logging
import traceback
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from yuki.config import Settings
from yuki.memory.self_reflection.control import (
    ReflectionControlRepository,
    ReflectionDailyLimit,
)
from yuki.memory.self_reflection.models import SelfReflectionHealth
from yuki.memory.self_reflection.reporting import deliver_report
from yuki.memory.self_reflection.repository import SelfReflectionRepository
from yuki.memory.self_reflection.service import (
    SelfReflectionMutationError,
    SelfReflectionService,
)
from yuki.model_runtime.structured import StructuredTaskError

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from yuki.social.service import SocialService


class SelfReflectionWorker:
    def __init__(
        self,
        *,
        settings: Settings,
        repository: SelfReflectionRepository,
        service: SelfReflectionService,
        social: SocialService,
    ) -> None:
        self._settings, self._repository, self._service = (
            settings,
            repository,
            service,
        )
        self.control = ReflectionControlRepository(repository.database, settings)
        self._unsubscribe: Callable[[], None] | None = None
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._process_lock = asyncio.Lock()
        self.social = social

    @property
    def running(self) -> bool:
        return (
            self._settings.memory_self_reflection_enabled
            and self._task is not None
            and not self._task.done()
        )

    @property
    def _hours(self) -> frozenset[int]:
        return frozenset(
            int(v) for v in self._settings.memory_self_reflection_schedule_hours.split(",")
        )

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop.clear()
        # There is one Bot/worker; old processing claims now belong to this restart.
        await self._repository.recover_stale_runs(started_before=datetime.now(UTC))
        enabled = self._settings.memory_self_reflection_enabled
        if enabled:
            await self._repository.scan_new_events()
        self._unsubscribe = self._settings.on_change(
            (
                "memory_self_reflection_enabled",
                "memory_self_reflection_schedule_hours",
                "memory_self_reflection_timezone",
                "memory_self_reflection_poll_seconds",
            ),
            self._wake.set,
        )
        self._task = asyncio.create_task(
            self._run(scanned=enabled), name="memory-self-reflection-worker"
        )
        logger.info(
            "memory_self_reflection_started max_batches=%d "
            "daily_requests=%d output_tokens=%d timeout=%s",
            self._settings.memory_self_reflection_max_batches_per_run,
            self._settings.memory_self_reflection_max_daily_calls,
            self._settings.memory_self_reflection_max_output_tokens,
            self._settings.memory_self_reflection_timeout_seconds,
        )

    async def close(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        self._stop.set()
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def run_now(self, *, source_event_id: int, conversation_id: str) -> dict[str, Any]:
        if not self._settings.memory_self_reflection_enabled:
            raise RuntimeError("Self Reflection 当前未启用")
        cycle = await self.control.enqueue(
            trigger="manual",
            key=f"event:{conversation_id}:{source_event_id}",
            source_event_id=source_event_id,
            conversation_id=conversation_id,
        )
        self._wake.set()
        return cycle

    async def process_once(self, now: datetime | None = None, *, force: bool = False) -> int:
        async with self._process_lock:
            zone = ZoneInfo(self._settings.memory_self_reflection_timezone)
            local = (now or datetime.now(UTC)).astimezone(zone)
            base = f"{local.date().isoformat()}:{local.hour:02d}"
            if local.hour in self._hours or force:
                await self.control.enqueue(trigger="scheduled", key=base)
            cycle = await self.control.claim()
            count = await self._process_cycle(cycle, local) if cycle else 0
            await self._deliver_reports()
            return count

    async def _process_cycle(self, cycle: dict[str, Any], local: datetime) -> int:
        rows = await self.control.cycle_runs(cycle["id"])
        attempted = len(rows)
        exhausted = False
        while (
            attempted < self._settings.memory_self_reflection_max_batches_per_run
            and self._settings.memory_self_reflection_enabled
            and not self._stop.is_set()
            and cycle["trigger"] != "retry"
            and not any(row["error"] == "preempted" for row in rows)
        ):
            await self._service.wait_for_quiet()
            if not self._settings.memory_self_reflection_enabled:
                break
            await self._repository.scan_new_events()
            batches = await self._repository.claim_due(
                scheduled_slot=f"{local.date().isoformat()}:{cycle['id'][3:15]}:{attempted}",
                event_threshold=self._settings.memory_self_reflection_event_threshold,
                character_threshold=self._settings.memory_self_reflection_character_threshold,
                max_wait_seconds=self._settings.memory_self_reflection_max_wait_seconds,
                max_events=self._settings.memory_self_reflection_max_events,
                max_characters=self._settings.memory_self_reflection_max_characters,
                force=cycle["trigger"] == "manual",
                cycle_id=cycle["id"],
                self_name=self._settings.character_identity.display_name,
                timezone=self._settings.memory_self_reflection_timezone,
            )
            batch = batches[0] if batches else None
            if batch is None:
                break
            attempted += 1
            try:
                results, committed = await self._service.reflect(batch)
                await self._repository.complete(batch, results=results, committed=committed)
            except asyncio.CancelledError:
                await self._repository.recover_interrupted(batch.run_id, "interrupted")
                raise
            except Exception as exc:  # noqa: BLE001
                category = _error_category(exc)
                await self._repository.recover_interrupted(batch.run_id, category)
                logger.warning(
                    "memory_self_reflection_failed run_id=%d error_category=%s",
                    batch.run_id,
                    category,
                )
                if category == "preempted":
                    break
                if isinstance(exc, ReflectionDailyLimit):
                    exhausted = True
                    break
        rows = await self.control.cycle_runs(cycle["id"])
        snapshot = await self.control.snapshot()
        completed = [r for r in rows if r["status"] == "completed"]
        deferred: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        for row in rows:
            if row["status"] == "failed":
                target = (
                    deferred if row["error"] in ("daily_limit_reached", "preempted") else failed
                )
                target.append(row)
        errors = dict(Counter(r["error"] for r in failed))
        report = {
            "attempted_batches": len(rows),
            "completed_batches": len(completed),
            "failed_batches": len(failed),
            "deferred_batches": len(deferred),
            "processed_events": sum(r["events"] for r in completed),
            "processed_characters": sum(r["characters"] for r in completed),
            "proposal_count": sum(r["proposals"] for r in rows),
            "committed_count": sum(r["committed"] for r in rows),
            "errors": errors,
            "failures": [{**r, "checkpoint_advanced": False} for r in failed],
            "deferred": deferred,
            "limit_flags": {
                "daily": exhausted,
                "batches": len(rows) >= self._settings.memory_self_reflection_max_batches_per_run,
                "output": "output_budget_exhausted" in errors,
            },
            "reason": "daily_limit_reached"
            if exhausted
            else "processed"
            if rows
            else "all_due_batches_waiting_retry"
            if snapshot["waiting_retry"]["events"]
            else "all_pending_recent_not_due"
            if snapshot["recent_not_due"]["events"]
            else "no_actionable_backlog",
        }
        await self.control.finish(cycle["id"], report)
        await self._repository.cleanup_receipts()
        return len(completed)

    async def health(self) -> SelfReflectionHealth:
        snap = await self.control.snapshot()
        pending, status, completed_at = await self._repository.health_snapshot()
        return SelfReflectionHealth(
            enabled=self._settings.memory_self_reflection_enabled,
            running=self.running,
            schedule_hours=tuple(sorted(self._hours)),
            timezone=self._settings.memory_self_reflection_timezone,
            pending_conversations=pending,
            calls_today=snap["calls_today"],
            last_run_status=status,
            last_run_completed_at=completed_at,
            backlog=snap,
        )

    async def _deliver_reports(self) -> None:
        for cycle in await self.control.pending_reports():
            try:
                receipt = await deliver_report(self.social, cycle)
                await self.control.delivered(cycle["id"], receipt)
                if receipt.get("status") != "succeeded":
                    logger.warning(
                        "self_reflection_report_not_delivered cycle_id=%s status=%s",
                        cycle["id"],
                        receipt.get("status", "unknown"),
                    )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "self_reflection_report_delivery_failed cycle_id=%s error_category=%s",
                    cycle["id"],
                    type(exc).__name__,
                )

    async def _run(self, *, scanned: bool) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            if not self._settings.memory_self_reflection_enabled:
                await self._wake.wait()
                continue
            try:
                # Establish the first watermark on enable, even outside a scheduled hour.
                if not scanned:
                    await self._repository.scan_new_events()
                    scanned = True
                await self.process_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "memory_self_reflection_cycle_failed error_category=%s error_detail=%s",
                    type(exc).__name__,
                    _error_detail(exc),
                )
            try:
                await asyncio.wait_for(
                    self._wake.wait(), timeout=self._settings.memory_self_reflection_poll_seconds
                )
            except TimeoutError:
                pass


def _error_category(exc: BaseException) -> str:
    if isinstance(exc, SelfReflectionMutationError):
        return f"{exc.stage}:{exc.cause_category}"[:64]
    if isinstance(exc, StructuredTaskError):
        return {
            "schema_validation": "json_schema_validation",
            "unknown_reference": "reference_validation",
        }.get(exc.reason_code, exc.reason_code)[:64]
    return {
        "LLMTimeoutError": "timeout",
        "LLMEmptyResponseError": "empty_response",
        "ReflectionDailyLimit": "daily_limit_reached",
        "BackgroundModelPreempted": "preempted",
        "RuntimeError": "mutation_failure",
    }.get(type(exc).__name__, type(exc).__name__)[:64]


def _error_detail(exc: BaseException) -> str:
    if isinstance(exc, StructuredTaskError):
        return f"attempts={exc.attempts} reason={exc.reason_code}"
    # Do not log exception strings, source lines, locals, or absolute paths: database
    # errors can embed memory contents. Function names and line numbers locate bugs.
    return (
        ",".join(
            f"{frame.name}:{frame.lineno}" for frame in traceback.extract_tb(exc.__traceback__)[-6:]
        )
        or "none"
    )
