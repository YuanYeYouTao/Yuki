"""Bounded selection and maintenance for persisted root work."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any

from sqlalchemy import RowMapping, func, or_, select

from yuki.automation.repository import AutomationRepository
from yuki.persistence.sqlite_diagnostics import TimingSummary
from yuki.runtime.execution_receipts import PROCESS_ID
from yuki.runtime.protocol_store import ProtocolStore
from yuki.runtime.work_ready import pending_mail, runnable, runnable_roots
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, scope, work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits

logger = logging.getLogger(__name__)


# Resume one selected Work; returns that run's error category (None on success).
ResumeWork = Callable[[dict[str, Any]], Awaitable[str | None]]

_MAX_IN_FLIGHT = 8


async def _ticks(ready: asyncio.Event) -> AsyncIterator[bool]:
    """Event passes never push back the next periodic maintenance or clock pass."""
    loop = asyncio.get_running_loop()
    deadline = 0.0
    while True:
        ready.clear()
        periodic = loop.time() >= deadline
        yield periodic
        if periodic:
            deadline = loop.time() + 2
        try:
            async with asyncio.timeout_at(deadline):
                await ready.wait()
        except TimeoutError:
            pass


class WorkScheduler:
    def __init__(
        self,
        repository: WorkRepository,
        resume: ResumeWork,
        *,
        chat_admission_enabled: bool | Callable[[], bool],
    ) -> None:
        self.repository = repository
        self._resume = resume
        # One task per conversation scope; it resumes that scope's selected items in order.
        self._in_flight: dict[str, asyncio.Task[None]] = {}
        self._selection_ready = asyncio.Event()
        self._selection_deferred = False
        self._results_ready = asyncio.Event()
        self._result_owners: set[str] = set()
        self._selection_cursor: str | None = None
        # A scope that just skipped its oldest runnable root gives it the
        # next slot. Like the cursor, this only affects order, never eligibility.
        self._oldest_next: set[str] = set()
        self._accepting = True
        self._chat_admission_enabled = chat_admission_enabled
        self._waits = WorkWaitRepository(repository)
        self._worker: asyncio.Task[None] | None = None
        self._selection_worker: asyncio.Task[None] | None = None
        self._wait_worker: asyncio.Task[None] | None = None
        self._last_error: str | None = None
        self._last_wait_error: str | None = None
        self._last_maintenance_error: str | None = None
        self._last_reclaim = 0.0
        self._protocol_backlog = False
        self._phase_timings = {
            name: TimingSummary()
            for name in (
                "repair_inputs",
                "reclaim",
                "protocol_cleanup",
                "settle_schedules",
                "selection",
                "resume",
            )
        }

    @contextmanager
    def _timed(self, phase: str) -> Iterator[None]:
        started = time.perf_counter()
        try:
            yield
        finally:
            seconds = time.perf_counter() - started
            self._phase_timings[phase].record(seconds)
            if seconds >= 1:
                logger.info("work_scheduler_phase phase=%s seconds=%.6f", phase, seconds)

    @property
    def running(self) -> bool:
        return self._worker is not None and not self._worker.done()

    async def start(self) -> None:
        # Existing accepted Work must recover even when optional chat admission is off.
        # SELF always uses durable Work, including the legacy participation proposer.
        if self._worker is None:
            self._accepting = True

            await self._waits.repair_revoked_waits()
            await self.repository.repair_abandoned_inputs(PROCESS_ID)
            self.repository.database.commit_hints.on_work_ready = self._work_ready
            self.repository.database.commit_hints.on_queue_released = self._queue_released
            self._worker = asyncio.create_task(self._loop(), name="runtime-work-scheduler")

    async def close(self) -> None:
        self._accepting = False
        task, self._worker = self._worker, None
        if task is not None:
            self.repository.database.commit_hints.on_work_ready = None
            self.repository.database.commit_hints.on_queue_released = None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        active = tuple(self._in_flight.values())
        for worker in active:
            worker.cancel()
        await asyncio.gather(*active, return_exceptions=True)
        self._in_flight.clear()

    async def health(self) -> dict[str, object]:
        async with self.repository.database.read_session() as session:
            oldest = await session.scalar(
                select(func.min(inputs.c.created)).where(inputs.c.state.in_(("pending", "staged")))
            )
            active = await session.scalar(
                select(func.count())
                .select_from(work)
                .where(work.c.state.not_in(("completed", "failed", "cancelled")))
            )
            active_waits = await session.scalar(
                select(func.count()).select_from(waits).where(waits.c.status == "active")
            )
            oldest_wait = await session.scalar(
                select(func.min(waits.c.created)).where(waits.c.status == "active")
            )
        return {
            "pending_oldest_seconds": max(0, int(time.time() - oldest)) if oldest else 0,
            "active_work_count": active or 0,
            "active_wait_count": active_waits or 0,
            "active_wait_oldest_seconds": max(0, int(time.time() - oldest_wait))
            if oldest_wait
            else 0,
            **self.runtime_status(),
        }

    def runtime_status(self) -> dict[str, object]:
        """Return the scheduler's current in-memory runtime facts."""
        return {
            "enabled": True,
            "chat_admission_enabled": self._chat_admission_enabled()
            if callable(self._chat_admission_enabled)
            else self._chat_admission_enabled,
            "running": self.running,
            "active_scopes": len(self._in_flight),
            "wait_running": self._wait_worker is not None and not self._wait_worker.done(),
            "last_error_category": self._last_error,
            "wait_error_category": self._last_wait_error,
            "maintenance_error_category": self._last_maintenance_error,
            "phase_timings": {
                name: timing.snapshot() for name, timing in self._phase_timings.items()
            },
        }

    async def _loop(self) -> None:
        # Model turns may await many requests. Their duration must not delay the
        # sole Work time driver, including waits owned by automation or children.
        selection = asyncio.create_task(self._selection_loop(), name="runtime-work-selection")
        wait_poll = asyncio.create_task(self._wait_loop(), name="runtime-work-waits")
        self._selection_worker, self._wait_worker = selection, wait_poll
        try:
            done, _ = await asyncio.wait(
                (selection, wait_poll), return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                error = task.exception() if not task.cancelled() else None
                category = (
                    "CancelledError"
                    if task.cancelled()
                    else type(error).__name__
                    if error is not None
                    else "UnexpectedWorkerExit"
                )
                self._last_error = category
                if task is wait_poll:
                    self._last_wait_error = category
                logger.warning(
                    "work_scheduler_loop_stopped loop=%s category=%s", task.get_name(), category
                )
        finally:
            selection.cancel()
            wait_poll.cancel()
            joined = asyncio.gather(selection, wait_poll, return_exceptions=True)
            try:
                try:
                    await asyncio.shield(joined)
                except asyncio.CancelledError:
                    # close can arrive after an unexpected sibling exit has
                    # already cancelled selection. Join its original recovery
                    # without propagating a second cancellation into cleanup.
                    await joined
                    raise
            finally:
                self._selection_worker = self._wait_worker = None

    def _work_ready(self, queued_scopes: set[str], result_owners: set[str]) -> None:
        for conversation_id in queued_scopes:
            self.wake_after_yield(conversation_id)
        if result_owners:
            self._result_owners.update(result_owners)
            self._results_ready.set()

    def _queue_released(self, conversation_id: str) -> None:
        # A scheduler-owned slot already wakes on real changes. Its release
        # alone must not spin on a head that never advanced.
        if conversation_id not in self._in_flight:
            self._selection_ready.set()

    def wake_after_yield(self, conversation_id: str) -> None:
        """Select again after the old lease and its in-flight slot are both free."""
        current = self._in_flight.get(conversation_id)
        if current is None:
            self._selection_ready.set()
        else:
            current.add_done_callback(lambda _: self._selection_ready.set())

    async def _selection_loop(self) -> None:
        async for periodic in _ticks(self._selection_ready):
            try:
                if periodic:
                    await self.dispatch_once()
                else:
                    await self._select_once()
            except Exception as exc:  # noqa: BLE001
                self._last_error = type(exc).__name__
                logger.warning("work_scheduler_failed category=%s", self._last_error)

    async def _wait_loop(self) -> None:
        async for periodic in _ticks(self._results_ready):
            if periodic:
                await self.poll_waits_once()
            else:
                # At most one active binding per owner fits the original page.
                size = min(len(self._result_owners), self._waits.PAGE_SIZE)
                await self.poll_waits_once({self._result_owners.pop() for _ in range(size)})
            if self._result_owners:
                self._results_ready.set()

    async def poll_waits_once(self, owners: set[str] | None = None) -> None:
        try:
            if owners is None:
                await self._waits.deliver_due()
            else:
                await self._waits.deliver_due(work_ids=owners)
            self._last_wait_error = None
        except Exception as exc:  # noqa: BLE001
            self._last_wait_error = type(exc).__name__
            logger.warning("work_wait_poll_failed category=%s", self._last_wait_error)

    async def drain_once(self) -> None:
        """Dispatch one scan and wait for the scopes it started (tests/manual drains)."""
        started = await self.dispatch_once()
        if started:
            await asyncio.wait(started)

    async def _protocol_cleanup(self) -> None:
        # A reclaimed page means more unowned objects may follow: continue on the
        # next tick instead of one page per 600 s window, and stop once a pass
        # reclaims nothing (or fails) so an idle store costs no extra ticks.
        self._protocol_backlog = False
        self._protocol_backlog = await ProtocolStore(self.repository.database).cleanup() > 0

    async def dispatch_once(self) -> list[asyncio.Task[None]]:
        """Maintain, select and dispatch without waiting for any resume to finish."""

        from yuki.runtime.foreground import repair_foreground

        with self._timed("repair_inputs"):
            await self.repository.repair_abandoned_inputs(PROCESS_ID)
            await repair_foreground(self.repository)
        maintenance: list[tuple[str, Callable[[], Awaitable[object]]]] = []
        if time.monotonic() - self._last_reclaim > 600:
            self._last_reclaim = time.monotonic()
            self._last_maintenance_error = None
            maintenance.append(("reclaim", self.repository.reclaim_unreferenced_media))
            maintenance.append(("protocol_cleanup", self._protocol_cleanup))
        elif self._protocol_backlog:
            maintenance.append(("protocol_cleanup", self._protocol_cleanup))
        for phase, maintain in maintenance:
            try:
                with self._timed(phase):
                    await maintain()
            except Exception as exc:  # noqa: BLE001
                self._last_maintenance_error = type(exc).__name__
                logger.warning(
                    "work_maintenance_failed phase=%s category=%s",
                    phase,
                    self._last_maintenance_error,
                )

        try:
            with self._timed("settle_schedules"):
                await AutomationRepository(self.repository.database).settle_work_occurrences()
        except Exception as exc:  # noqa: BLE001
            self._last_maintenance_error = type(exc).__name__
            logger.warning(
                "work_maintenance_failed phase=settle_schedules category=%s",
                self._last_maintenance_error,
            )
        return await self._select_once()

    async def _select_once(self) -> list[asyncio.Task[None]]:
        capacity = _MAX_IN_FLIGHT - len(self._in_flight)
        if not self._accepting or capacity <= 0:
            self._selection_deferred = self._accepting
            return []
        with self._timed("selection"):
            async with self.repository.database.read_session() as session:
                oldest = func.json_each(json.dumps(tuple(self._oldest_next))).table_valued("value")
                query = runnable_roots()
                rows: list[RowMapping] = []
                cursor = self._selection_cursor
                for wrap in (False, True) if cursor is not None else (False,):
                    # Each min seek jumps over a scope's whole ready backlog.
                    # The two ranges retain round-robin order without per-scope IO.
                    minimum = select(
                        func.min(work.c.conversation_id).label("conversation_id")
                    ).where(
                        runnable,
                        work.c.conversation_id.not_in(tuple(self._in_flight)),
                    )
                    if cursor is not None:
                        minimum = minimum.where(
                            work.c.conversation_id <= cursor
                            if wrap
                            else work.c.conversation_id > cursor
                        )
                    scopes = minimum.cte("ready_scopes", recursive=True)
                    scopes = scopes.union_all(
                        select(
                            minimum.where(work.c.conversation_id > scopes.c.conversation_id)
                            .correlate(scopes)
                            .scalar_subquery()
                        ).where(scopes.c.conversation_id.is_not(None))
                    )
                    eligible = (
                        query.with_only_columns(work.c.id)
                        .where(
                            work.c.conversation_id == scopes.c.conversation_id,
                            or_(scope.c.owner.is_(None), scope.c.lease_until <= time.time()),
                        )
                        .correlate(scopes, scope)
                        .limit(1)
                    )
                    head = eligible.scalar_subquery()
                    # Seek only this scope's pending mailbox, never the input
                    # history. Direct messages outrank signals on a priority turn.
                    ready = (
                        pending_mail(eligible, scopes.c.conversation_id)
                        .where(scopes.c.conversation_id.not_in(select(oldest.c.value)))
                        .order_by((inputs.c.kind == "message").desc(), inputs.c.id)
                        .scalar_subquery()
                    )
                    rows.extend(
                        (
                            await session.execute(
                                select(
                                    *query.selected_columns,
                                    (head != work.c.id).label("advanced"),
                                    eligible.offset(1).exists().label("backlog"),
                                )
                                .select_from(
                                    scopes.outerjoin(
                                        scope,
                                        scope.c.conversation_id == scopes.c.conversation_id,
                                    ).join(work, work.c.id == func.coalesce(ready, head))
                                )
                                .limit(capacity + 1 - len(rows))
                            )
                        )
                        .mappings()
                        .all()
                    )
                    if len(rows) > capacity:
                        break
                more_scopes = len(rows) > capacity
                if more_scopes:
                    rows.pop()
                if rows:
                    self._selection_cursor = rows[-1]["conversation_id"]
                if self._oldest_next and len(rows) < capacity:
                    # A busy lease can hide a backlog from this pass. Drop a
                    # preference only when its queue has actually drained.
                    backlog = select(work.c.id).where(
                        runnable, work.c.conversation_id == oldest.c.value
                    )
                    self._oldest_next.intersection_update(
                        await session.scalars(select(oldest.c.value).where(backlog.exists()))
                    )
        return self._dispatch(rows, more_scopes=more_scopes)

    def _dispatch(self, rows: list[RowMapping], *, more_scopes: bool) -> list[asyncio.Task[None]]:
        started: list[asyncio.Task[None]] = []
        for row in rows:
            conversation_id = row["conversation_id"]
            item = dict(row)
            item["backlog"] = more_scopes or item["backlog"]
            if item.pop("advanced"):
                self._oldest_next.add(conversation_id)
            else:
                self._oldest_next.discard(conversation_id)
            task = asyncio.create_task(
                self._run_scope(conversation_id, item), name=f"runtime-work:{conversation_id}"
            )
            self._in_flight[conversation_id] = task
            started.append(task)
        return started

    async def _run_scope(self, conversation_id: str, item: dict[str, Any]) -> None:
        backlog = item.pop("backlog", False)
        try:
            try:
                with self._timed("resume"):
                    category = await self._resume(item)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                category = type(exc).__name__
                logger.warning("work_resume_failed category=%s", category)
            # Health reflects only this run's own outcome.
            self._last_error = category
            if not category and backlog:
                # A lease conflict also returns None. Do not spin on an
                # unchanged head. Only a real handoff advances the queue.
                async with self.repository.database.read_session() as reader:
                    revision = await reader.scalar(
                        select(work.c.revision).where(work.c.id == item["id"])
                    )
                if revision != item["revision"]:
                    self._selection_ready.set()
        finally:
            self._in_flight.pop(conversation_id, None)
            if self._selection_deferred:
                self._selection_deferred = False
                self._selection_ready.set()
