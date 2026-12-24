"""Owner-reviewed clean-up of stored facts by plan file (memory layering P3, #682).

A plan holds only fact IDs, Dream fact signatures and the time it was drawn up.
``apply`` invalidates the planned facts only when every one is still active with the same
signature, one short write transaction per fact; ``revert`` restores the planned facts
that are still invalidated as ``administrator_invalidated``. Nothing here selects facts.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from yuki.memory.dream.repository import fact_signature
from yuki.memory.enums import (
    MemoryInvalidationReason,
    MemorySourceType,
    MemoryStatus,
)
from yuki.memory.repository import MemoryFactRepository
from yuki.memory.service import MemoryFactService
from yuki.persistence.database import Database
from yuki.persistence.models import MemoryFactModel

logger = logging.getLogger(__name__)

# Statistics only (task book §11.3); never part of a product decision.
TASK_SCOPED_PATTERN = re.compile(
    r"#\d{2,}|(?<![A-Za-z])PR(?![A-Za-z])|(?i:pull request|issue|worktree|commit)|分支|任务书"
)


class TaskScopedPlanEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    fact_id: int = Field(gt=0)
    signature: str = Field(min_length=64, max_length=64)


class TaskScopedPlan(BaseModel):
    """The reviewable plan: IDs, signatures and when it was drawn up, never text."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    scanned_at: datetime
    facts: tuple[TaskScopedPlanEntry, ...]

    def write(self, path: Path) -> None:
        path.write_text(self.model_dump_json(indent=2) + "\n", encoding="utf-8")

    @classmethod
    def read(cls, path: Path) -> TaskScopedPlan:
        return cls.model_validate_json(path.read_text(encoding="utf-8"))


@dataclass(frozen=True, slots=True)
class TaskScopedApplyResult:
    rejected: tuple[tuple[int, str], ...] = ()
    invalidated: tuple[int, ...] = ()
    skipped: tuple[int, ...] = ()

    def payload(self) -> dict[str, Any]:
        return {
            "rejected": [
                {"fact_id": fact_id, "reason": reason} for fact_id, reason in self.rejected
            ],
            "invalidated": list(self.invalidated),
            "skipped": list(self.skipped),
        }


@dataclass(frozen=True, slots=True)
class TaskScopedRevertResult:
    restored: tuple[int, ...] = ()
    unchanged: tuple[int, ...] = ()

    def payload(self) -> dict[str, Any]:
        return {"restored": list(self.restored), "unchanged": list(self.unchanged)}


class TaskScopedHygiene:
    def __init__(self, database: Database) -> None:
        self._database = database
        self._facts = MemoryFactService(MemoryFactRepository(database))

    async def show(self, plan: TaskScopedPlan, *, content: bool) -> list[dict[str, Any]]:
        async with self._database.read_session() as reader:
            facts = {
                fact.id: fact
                for fact in await self._facts.repository.get_facts(
                    tuple(entry.fact_id for entry in plan.facts), session=reader
                )
            }
        rows: list[dict[str, Any]] = []
        for entry in plan.facts:
            fact = facts.get(entry.fact_id)
            if fact is None:
                rows.append({"fact_id": entry.fact_id, "missing": True})
                continue
            row: dict[str, Any] = {
                "fact_id": fact.id,
                "scope_type": fact.scope_type.value,
                "person_id": fact.canonical_subject_person_id,
                "space_id": fact.canonical_subject_space_id,
                "kind": fact.kind.value,
                "status": fact.status.value,
                "signature_matches": fact_signature(fact) == entry.signature,
            }
            if content:
                row["content"] = fact.content
            rows.append(row)
        return rows

    async def apply(self, plan: TaskScopedPlan) -> TaskScopedApplyResult:
        """Invalidate the whole plan, or nothing when any planned fact has changed."""

        async with self._database.read_session() as reader:
            facts = {
                fact.id: fact
                for fact in await self._facts.repository.get_facts(
                    tuple(entry.fact_id for entry in plan.facts), session=reader
                )
            }
        rejected = tuple(
            (entry.fact_id, reason)
            for entry in plan.facts
            if (reason := _drift(facts.get(entry.fact_id), entry)) is not None
        )
        if rejected:
            logger.warning(
                "memory_task_scoped_apply_rejected planned=%d changed_fact_ids=%s",
                len(plan.facts),
                [fact_id for fact_id, _reason in rejected],
            )
            return TaskScopedApplyResult(rejected=rejected)
        invalidated: list[int] = []
        skipped: list[int] = []
        for entry in plan.facts:
            # One short writer per fact; the signature is the per-fact CAS.
            async with self._facts.write_session((entry.fact_id,)) as writer:
                fact = await self._facts.repository.get_fact(entry.fact_id, session=writer)
                if _drift(fact, entry) is None and await self._facts.invalidate_fact(
                    entry.fact_id,
                    reason=MemoryInvalidationReason.ADMINISTRATOR_INVALIDATED,
                    actor_user_id=None,
                    session=writer,
                ):
                    invalidated.append(entry.fact_id)
                else:
                    skipped.append(entry.fact_id)
        logger.info(
            "memory_task_scoped_applied invalidated=%d skipped_fact_ids=%s",
            len(invalidated),
            skipped,
        )
        return TaskScopedApplyResult(invalidated=tuple(invalidated), skipped=tuple(skipped))

    async def revert(self, plan: TaskScopedPlan) -> TaskScopedRevertResult:
        """Restore planned facts still invalidated as administrator_invalidated only."""

        restored: list[int] = []
        unchanged: list[int] = []
        for entry in plan.facts:
            async with self._facts.write_session((entry.fact_id,)) as writer:
                fact = await self._facts.repository.get_fact(entry.fact_id, session=writer)
                if (
                    fact is not None
                    and fact.status is MemoryStatus.INVALIDATED
                    and fact.invalidated_reason
                    is MemoryInvalidationReason.ADMINISTRATOR_INVALIDATED
                    and await self._facts.restore_fact(
                        entry.fact_id, actor_user_id=None, session=writer
                    )
                    is not None
                ):
                    restored.append(entry.fact_id)
                else:
                    unchanged.append(entry.fact_id)
        for fact_id in restored:
            await self._facts.schedule_embedding(fact_id)
        logger.info(
            "memory_task_scoped_reverted restored=%d unchanged_fact_ids=%s",
            len(restored),
            unchanged,
        )
        return TaskScopedRevertResult(restored=tuple(restored), unchanged=tuple(unchanged))


def _drift(fact: Any, entry: TaskScopedPlanEntry) -> str | None:
    if fact is None:
        return "missing"
    if fact.status is not MemoryStatus.ACTIVE:
        return "not_active"
    if fact_signature(fact) != entry.signature:
        return "signature_changed"
    return None


async def automatic_fact_weekly_stats(
    database: Database, *, since: datetime
) -> list[dict[str, Any]]:
    """Automatic facts created since ``since`` per ISO week, scope and kind; no text."""

    counts: Counter[tuple[str, str, str]] = Counter()
    pattern: Counter[tuple[str, str, str]] = Counter()
    async with database.read_session() as reader:
        rows = await reader.execute(
            select(
                MemoryFactModel.created_at,
                MemoryFactModel.scope_type,
                MemoryFactModel.kind,
                MemoryFactModel.content,
            ).where(
                MemoryFactModel.source_type == MemorySourceType.AUTOMATIC.value,
                MemoryFactModel.created_at >= since,
            )
        )
        for created_at, scope_type, kind, content in rows:
            year, week, _day = created_at.isocalendar()
            key = (f"{year}-W{week:02d}", str(scope_type), str(kind))
            counts[key] += 1
            pattern[key] += bool(TASK_SCOPED_PATTERN.search(content))
    return [
        {
            "week": week,
            "scope_type": scope_type,
            "kind": kind,
            "count": counts[(week, scope_type, kind)],
            "task_scoped_pattern": pattern[(week, scope_type, kind)],
        }
        for week, scope_type, kind in sorted(counts)
    ]
