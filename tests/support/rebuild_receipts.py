"""Count a rebuild run's item receipts that are still waiting for their final page."""

from __future__ import annotations

from sqlalchemy import func, select

from yuki.memory.rebuild.receipt_finalization import READY_STATUSES
from yuki.persistence.database import Database
from yuki.persistence.models import MemoryRebuildItemModel, MemoryRebuildRunModel


async def remaining_item_receipt_count(database: Database, public_id: str) -> int:
    async with database.read_session() as session:
        return int(
            await session.scalar(
                select(func.count())
                .select_from(MemoryRebuildItemModel)
                .join(
                    MemoryRebuildRunModel,
                    MemoryRebuildRunModel.id == MemoryRebuildItemModel.run_id,
                )
                .where(
                    MemoryRebuildRunModel.public_id == public_id,
                    MemoryRebuildItemModel.status.in_(READY_STATUSES),
                )
            )
            or 0
        )
