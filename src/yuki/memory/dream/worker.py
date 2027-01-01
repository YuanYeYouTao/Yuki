"""Exclusive background scheduler and resumable runner for Memory Dream."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.config import Settings
from yuki.memory.dream.db_models import (
    MemoryDreamClusterModel,
    MemoryDreamClusterPreviewModel,
    MemoryDreamOperationModel,
)
from yuki.memory.dream.models import (
    DreamClusterPreview,
    DreamClusterStatus,
    DreamHealth,
    DreamRun,
    DreamRunPage,
)
from yuki.memory.dream.repository import DreamRepository
from yuki.memory.dream.service import (
    DreamBudgetExhausted,
    DreamQualityError,
    DreamService,
    DreamSnapshotChanged,
)
from yuki.memory.resident_selection import ResidentSelection
from yuki.model_runtime.structured import StructuredTaskError
from yuki.persistence.commit_hints import after_commit

logger = logging.getLogger(__name__)


class DreamWorker:
    def __init__(
        self,
        *,
        settings: Settings,
        repository: DreamRepository,
        service: DreamService,
        resident: ResidentSelection,
    ) -> None:
        self._settings = settings
        self._repository = repository
        self._service = service
        self._resident = resident
        self._unsubscribe: Callable[[], None] | None = None
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._process_lock = asyncio.Lock()

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stop.clear()
        await self._repository.reset_processing_after_restart()
        self._unsubscribe = self._settings.on_change(
            (
                "memory_dream_enabled",
                "memory_dream_schedule_hour",
                "memory_dream_timezone",
                "memory_dream_poll_seconds",
            ),
            self._wake.set,
        )
        self._task = asyncio.create_task(self._run(), name="memory-dream-worker")
        logger.info(
            "memory_dream_started hour=%d timezone=%s ",
            self._settings.memory_dream_schedule_hour,
            self._settings.memory_dream_timezone,
        )

    async def close(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        self._stop.set()
        self._wake.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def plan_full(self, *, actor_user_id: str) -> DreamRun:
        if not self._settings.memory_dream_enabled:
            raise RuntimeError("Memory Dream 当前未启用")
        return await self._service.plan_full(actor_user_id=actor_user_id)

    async def start_run(
        self, public_id: str, *, retry: bool = False, session: AsyncSession | None = None
    ) -> DreamRun:
        if not self._settings.memory_dream_enabled:
            raise RuntimeError("Memory Dream 当前未启用")
        if not await self._repository.start_run(public_id, retry=retry, session=session):
            if retry:
                raise RuntimeError(
                    "没有可补跑的失败或预算延后组，或已有独占任务运行。"
                    "快照已变化的组由后续增量整理按当前有效来源重新规划。"
                )
            raise RuntimeError(
                "没有可启动的计划或可继续的任务，或已有独占任务运行。"
                "补跑失败或因预算延后的组请用 memory dream retry。"
            )
        if session is None:
            self._wake.set()
        else:
            after_commit(session, self, self._wake.set)
        run = await self._repository.get_run(public_id, session=session)
        assert run is not None
        return run

    async def list_runs(self) -> tuple[DreamRun, ...]:
        return await self._repository.list_runs()

    async def status(self, public_id: str) -> DreamRun | None:
        return await self._repository.get_run(public_id)

    async def show(self, public_id: str, *, page: int = 1) -> DreamRunPage:
        if page <= 0:
            raise ValueError("Dream 页码必须大于零")
        return await self._repository.run_page(public_id, page=page)

    async def preview(self, public_id: str, *, cluster_id: int) -> DreamClusterPreview:
        if self._process_lock.locked():
            raise RuntimeError("Dream 正在运行，暂不能生成预览")
        async with self._process_lock:
            return await self._service.preview_cluster(public_id, cluster_id)

    async def cancel(self, public_id: str) -> bool:
        return await self._repository.cancel(public_id)

    async def resume(self, public_id: str) -> DreamRun:
        return await self.start_run(public_id)

    async def retry(self, public_id: str, *, session: AsyncSession | None = None) -> DreamRun:
        return await self.start_run(public_id, retry=True, session=session)

    async def rollback_operation(self, public_id: str) -> bool:
        if self._process_lock.locked():
            raise RuntimeError("Dream 正在运行，暂不能回滚")
        async with self._process_lock:
            return await self._service.rollback_operation(public_id)

    async def rollback_run(self, public_id: str) -> int:
        if self._process_lock.locked():
            raise RuntimeError("Dream 正在运行，暂不能回滚")
        async with self._process_lock:
            return await self._service.rollback_run(public_id)

    async def health(self) -> DreamHealth:
        snapshot = await self._repository.health(enabled=self._settings.memory_dream_enabled)
        task_error = (
            self._task.exception()
            if self._task is not None and self._task.done() and not self._task.cancelled()
            else None
        )
        pending = await self._resident.pending()
        return snapshot.model_copy(
            update={
                "resident_pending_owners": pending.count,
                "resident_oldest_pending_at": pending.oldest_pending_at,
                **(
                    {
                        "running": False,
                        "last_error_category": type(task_error).__name__,
                        "last_failure_id": None,
                    }
                    if task_error is not None
                    else {}
                ),
            }
        )

    async def _run(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            if not self._settings.memory_dream_enabled:
                await self._wake.wait()
                continue
            async with self._process_lock:
                try:
                    await self._schedule_if_due()
                    await self._drain_active()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("memory_dream_loop_failed error_category=%s", type(exc).__name__)
            try:
                await asyncio.wait_for(
                    self._wake.wait(),
                    timeout=self._settings.memory_dream_poll_seconds,
                )
            except TimeoutError:
                pass

    async def _schedule_if_due(self) -> None:
        """Run the latest scheduled hour already reached, also when it was slept through."""
        hour = self._settings.memory_dream_schedule_hour
        zone = ZoneInfo(self._settings.memory_dream_timezone)
        reached = datetime.now(UTC).astimezone(zone) - timedelta(hours=hour)
        slot = f"{reached.date().isoformat()}:{hour:02d}"
        if await self._repository.slot_unavailable(slot):
            return
        await self._service.plan_incremental(scheduled_slot=slot)

    async def _drain_active(self) -> None:
        public_id = None
        while not self._stop.is_set() and self._settings.memory_dream_enabled:
            run = await self._repository.active_run()
            if run is None or (public_id is not None and run.public_id != public_id):
                return
            public_id = run.public_id
            cluster = await self._repository.claim_next_cluster(run.public_id)
            if cluster is None:
                if await self._service.plan_leftover_episodes(
                    run
                ) or await self._service.plan_organize(run):
                    continue
                # A retry reopens only this plan’s groups, not the global owner queue.
                if run.published_at is None:
                    await self._select_resident(run.public_id)
                await self._repository.finalize_run(run.public_id)
                return
            try:
                _calls, operations, valid = await self._service.process_cluster(
                    run,
                    cluster,
                )
            except DreamSnapshotChanged:
                await self._repository.stale_previews(cluster.id)
                operations, valid = 0, False
            except Exception as exc:  # noqa: BLE001 - a group left open blocks every later night
                await self._finish_cluster_failure(
                    cluster.id,
                    status=(
                        DreamClusterStatus.SKIPPED
                        if isinstance(exc, DreamBudgetExhausted)
                        else DreamClusterStatus.FAILED
                    ),
                    error_category=(
                        "budget_deferred"
                        if isinstance(exc, DreamBudgetExhausted)
                        else exc.code
                        if isinstance(exc, DreamQualityError)
                        else f"StructuredTaskError:{exc.reason_code}"
                        if isinstance(exc, StructuredTaskError)
                        else type(exc).__name__
                    ),
                )
                logger.warning(
                    "memory_dream_cluster_error run_id=%s cluster_id=%d error_category=%s",
                    run.public_id,
                    cluster.id,
                    type(exc).__name__,
                )
                continue
            # A commit acknowledgement failure here has different certainty
            # from process_cluster's rolled-back snapshot failure.
            await self._repository.finish_cluster(
                cluster.id,
                status=(DreamClusterStatus.COMPLETED if valid else DreamClusterStatus.STALE),
                operation_count=operations,
                error_category=(None if valid else "snapshot_changed"),
            )

    async def _select_resident(self, run_public_id: str) -> None:
        """Post-batch core-set selection; it never changes this run's outcome."""

        try:
            await self._resident.run(run_public_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "memory_resident_selection_aborted run_id=%s error_category=%s",
                run_public_id,
                type(exc).__name__,
            )

    async def _finish_cluster_failure(
        self, cluster_id: int, *, status: DreamClusterStatus, error_category: str
    ) -> None:
        async with self._repository.database.read_session() as reader:
            current = await reader.get(MemoryDreamClusterModel, cluster_id)
            if current is None or current.status != DreamClusterStatus.PROCESSING.value:
                return
            committed = int(
                await reader.scalar(
                    select(func.count())
                    .select_from(MemoryDreamOperationModel)
                    .where(
                        MemoryDreamOperationModel.cluster_id == cluster_id,
                        MemoryDreamOperationModel.status == "committed",
                    )
                )
                or 0
            )
            applied = await reader.scalar(
                select(MemoryDreamClusterPreviewModel.id)
                .where(
                    MemoryDreamClusterPreviewModel.cluster_id == cluster_id,
                    MemoryDreamClusterPreviewModel.status == "applied",
                )
                .limit(1)
            )
        await self._repository.finish_cluster(
            cluster_id,
            status=DreamClusterStatus.COMPLETED if committed or applied is not None else status,
            operation_count=committed,
            error_category=(
                "recovered_committed_operation"
                if committed or applied is not None
                else error_category
            ),
        )
