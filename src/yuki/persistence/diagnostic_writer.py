"""Bounded disposable preparation followed by one short conditional write."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextvars import Context
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import Executable

from yuki.persistence.commit_hints import notify_only
from yuki.persistence.database import Database, write_failure_committed
from yuki.persistence.sqlite_diagnostics import TimingSummary

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Write:
    kind: str
    size: int
    prepare: Callable[[], Awaitable[DiagnosticWrite]]
    enqueued_at: float


@dataclass(frozen=True, slots=True)
class DiagnosticWrite:
    """Prepared SQL only; no session, encoder, live scope or external work."""

    database: Database
    statement: Executable
    failed: Callable[[], None] | None = None
    committed: Callable[[], None] | None = None
    activity_conversation_id: str | None = None

    async def execute(self, session: AsyncSession) -> bool:
        # Standalone diagnostics only affect the activity of their original conversation.
        notify_only(
            session,
            lambda: self.database.commit_hints.publish_activity(self.activity_conversation_id),
        )
        # Cached literal INSERTs retain their first payload after the original
        # reservation ends. Diagnostics must release that private body too.
        result = await session.execute(self.statement, execution_options={"compiled_cache": None})
        return getattr(result, "rowcount", 0) != 0

    async def commit(self) -> bool:
        async with self.database.immediate_session() as session:
            return await self.execute(session)


class DiagnosticWriter:
    """Never carries a session, infers a turn, retries a commit, or owns effects."""

    def __init__(self, *, max_records: int = 256, max_bytes: int = 32 * 1024 * 1024) -> None:
        if max_records < 1 or max_bytes < 1:
            raise ValueError("invalid_diagnostic_capacity")
        self._queue: asyncio.Queue[_Write] = asyncio.Queue(max_records)
        self._max_bytes = max_bytes
        self._bytes = 0
        self._workspace = 0
        self._task: asyncio.Task[None] | None = None
        self._closing = False
        self.dropped = 0
        self.failures = 0
        self.committed = 0
        self._queue_wait = TimingSummary()
        self._commit_call = TimingSummary()
        self._phases = {
            name: TimingSummary()
            for name in (
                "snapshot_call",
                "encode_call_inclusive",
                "encode_execution",
                "diagnostic_write",
            )
        }

    def record_phase(self, phase: str, seconds: float) -> None:
        self._phases[phase].record(seconds)

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            raise RuntimeError("diagnostic_writer_already_started")
        self._closing = False
        self._task = asyncio.create_task(
            self._consume(), name="diagnostic-writer", context=Context()
        )

    def capacity(self) -> int:
        """Synchronous admission check; callers must not await before submit.

        This is the budget for a complete candidate, including its encoder
        workspace. The active item still owns its snapshot through commit.
        """
        if self._task is None or self._task.done() or self._closing or self._queue.full():
            return 0
        return self._max_bytes - self._bytes

    def drop(self, kind: str) -> None:
        self.dropped += 1
        logger.warning(
            "diagnostic_dropped kind=%s coverage_incomplete=true total=%d "
            "payload_bytes=unknown payload_sha256=unknown",
            kind,
            self.dropped,
        )

    def submit(
        self,
        kind: str,
        size: int,
        prepare: Callable[[], Awaitable[DiagnosticWrite]],
        *,
        workspace: int = 0,
    ) -> bool:
        # All snapshots can coexist. Only one prepare/commit runs at a time.
        retained = size - workspace
        workspace = max(workspace, self._workspace)
        if retained < 0:
            raise ValueError("invalid_diagnostic_size")
        if (
            self._task is None
            or self._task.done()
            or self._closing
            or self._queue.full()
            or self._bytes + retained + workspace > self._max_bytes
        ):
            self.drop(kind)
            return False
        self._workspace = workspace
        self._bytes += retained
        self._queue.put_nowait(_Write(kind, retained, prepare, time.monotonic()))
        return True

    def _release(self, item: _Write) -> None:
        self._bytes -= item.size
        if self._queue.empty():
            self._workspace = 0
        self._queue.task_done()

    async def _consume(self) -> None:
        while True:
            item = await self._queue.get()
            try:
                await self._prepare_and_commit(item)
            finally:
                self._release(item)
                # The active item owns its reservation through encoder/commit
                # completion, then the idle consumer retains no payload.
                del item

    async def _prepare_and_commit(self, item: _Write) -> None:
        prepared: DiagnosticWrite | None = None
        accepted = False
        started = time.monotonic()
        self._queue_wait.record(started - item.enqueued_at)
        try:
            prepared = await item.prepare()
            writing = time.monotonic()
            try:
                # Keep the INSERT outcome through transaction exit. A cancellation
                # may arrive during COMMIT and propagate after it is confirmed.
                async with prepared.database.immediate_session() as session:
                    accepted = await prepared.execute(session)
            finally:
                self.record_phase("diagnostic_write", time.monotonic() - writing)
            self._settle(item.kind, prepared, accepted)
        except asyncio.CancelledError as exc:
            if prepared is not None and write_failure_committed(exc):
                self._settle(item.kind, prepared, accepted)
            else:
                self.dropped += 1
                if prepared is not None and prepared.failed:
                    prepared.failed()
            raise
        except Exception as exc:  # noqa: BLE001
            if prepared is not None and prepared.failed:
                prepared.failed()
            self._failed(item.kind, exc)
        finally:
            self._commit_call.record(time.monotonic() - started)

    def _settle(self, kind: str, prepared: DiagnosticWrite, accepted: bool) -> None:
        if accepted:
            self.committed += 1
            if prepared.committed:
                prepared.committed()
        else:
            if prepared.failed:
                prepared.failed()
            self.failures += 1
            logger.warning(
                "diagnostic_discarded kind=%s coverage_incomplete=true "
                "reason=privacy_or_source_changed",
                kind,
            )

    def _failed(self, kind: str, exc: Exception) -> None:
        self.failures += 1
        logger.error(
            "diagnostic_commit_failed kind=%s category=%s coverage_incomplete=true",
            kind,
            type(exc).__name__,
        )
        exc.__traceback__ = None
        exc.__context__ = None
        exc.__cause__ = None

    async def drain(self) -> None:
        await self._queue.join()

    async def close(self, *, drain_seconds: float = 2) -> None:
        self._closing = True
        if self._task is None:
            return
        try:
            await asyncio.wait_for(self.drain(), timeout=drain_seconds)
        except TimeoutError:
            logger.warning(
                "diagnostic_shutdown_incomplete pending=%d bytes=%d",
                self._queue.qsize(),
                self._bytes + self._workspace,
            )
        finally:
            self._task.cancel()
            joined = asyncio.gather(self._task, return_exceptions=True)
            try:
                await asyncio.shield(joined)
            except asyncio.CancelledError:
                while not joined.done():
                    try:
                        await asyncio.shield(joined)
                    except asyncio.CancelledError:
                        continue
                raise
            finally:
                self._task = None
                while not self._queue.empty():
                    item = self._queue.get_nowait()
                    self._release(item)
                    self.dropped += 1

    async def health(self) -> dict[str, Any]:
        return dict(
            pending=self._queue.qsize(),
            bytes=self._bytes + self._workspace,
            dropped=self.dropped,
            failures=self.failures,
            committed=self.committed,
            queue_wait=self._queue_wait.snapshot(),
            commit_call=self._commit_call.snapshot(),
            phase_timings={name: timing.snapshot() for name, timing in self._phases.items()},
        )
