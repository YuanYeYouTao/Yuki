"""Local-only Memory expiration, evidence cleanup and consistency maintenance."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from yuki.config import Settings
from yuki.memory.enums import MemoryInvalidationReason, MemoryStatus
from yuki.memory.metrics import MemoryLifecycleMetrics
from yuki.memory.models import MemoryFact
from yuki.memory.service import MemoryFactService
from yuki.persistence.models import MemoryFactModel

logger = logging.getLogger(__name__)


class MemoryMaintenanceWorker:
    def __init__(
        self,
        *,
        settings: Settings,
        facts: MemoryFactService,
        metrics: MemoryLifecycleMetrics | None = None,
    ) -> None:
        self._settings = settings
        self._facts = facts
        self.metrics = metrics or MemoryLifecycleMetrics()
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._process_lock = asyncio.Lock()
        settings.on_change(
            ("memory_maintenance_enabled", "memory_maintenance_interval_seconds"), self.wake
        )

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if self.running:
            return
        if self._task is not None:
            await asyncio.gather(self._task, return_exceptions=True)
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="memory-maintenance-worker")

    async def close(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    def wake(self) -> None:
        self._wake.set()

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                await asyncio.wait_for(
                    self._wake.wait(),
                    timeout=self._settings.memory_maintenance_interval_seconds,
                )
            except TimeoutError:
                pass
            self._wake.clear()
            if not self._stop.is_set():
                try:
                    await self.process_once()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "memory_maintenance_failed error_category=%s", type(exc).__name__
                    )

    async def process_once(self) -> int:
        async with self._process_lock:
            return await self._process_once_unlocked()

    async def _process_once_unlocked(self) -> int:
        if not self._settings.memory_maintenance_enabled:
            return 0
        now = datetime.now(UTC)
        rows = await self._facts.repository.list_expired_candidates(
            now=now, limit=self._settings.memory_maintenance_batch_limit
        )
        if not rows:
            return 0

        async with self._facts.repository.database.immediate_session() as writer:
            changed = await self._invalidate_candidates(rows, now=now, session=writer)
        self.metrics.record_maintenance_success(now)
        return changed

    async def _invalidate_candidates(
        self,
        rows: tuple[MemoryFact, ...],
        *,
        now: datetime,
        session: AsyncSession,
    ) -> int:
        changed = 0
        current = {
            fact.id: fact
            for fact in await session.scalars(
                select(MemoryFactModel)
                .options(load_only(MemoryFactModel.status, MemoryFactModel.conflict_state))
                .where(
                    MemoryFactModel.id.in_(tuple(row.id for row in rows)),
                    MemoryFactModel.status.in_(
                        (MemoryStatus.ACTIVE.value, MemoryStatus.CONTESTED.value)
                    ),
                    MemoryFactModel.valid_until <= now,
                )
            )
        }
        for candidate in rows:
            fact = current.get(candidate.id)
            if fact is None:
                continue
            if await self._facts.invalidate_fact(
                fact.id,
                reason=MemoryInvalidationReason.EXPIRED,
                actor_user_id=None,
                session=session,
                current=fact,
            ):
                changed += 1
        return changed
