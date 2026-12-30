"""Content-free durable cycles and physical provider request budgets."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import Select, func, literal, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.orm import load_only

from yuki.config import Settings
from yuki.memory.self_reflection.db_models import InitiativeReflectionWindowModel
from yuki.memory.self_reflection.initiative import initiative_backlog
from yuki.persistence.database import Database
from yuki.persistence.models import (
    ChatEventModel,
    MemorySelfReflectionRuntimeModel,
)
from yuki.persistence.models import (
    MemorySelfReflectionCycleModel as Cycle,
)
from yuki.persistence.models import (
    MemorySelfReflectionRequestModel as Request,
)
from yuki.persistence.models import (
    MemorySelfReflectionRunModel as Run,
)
from yuki.persistence.models import (
    MemorySelfReflectionStateModel as State,
)
from yuki.time.formatting import stored_utc

BATCHES_PER_PAGE = 5


def progress_page(cycle: dict[str, Any], page: int) -> list[tuple[str, dict[str, Any]]]:
    """Keep existing failure pagination. Older deferred counts carry no traceable IDs."""
    start = (page - 1) * BATCHES_PER_PAGE
    entries: list[tuple[str, dict[str, Any]]] = []
    for label, group in (("失败", "failures"), ("延后", "deferred")):
        rows = cycle.get(group, [])
        end = start + BATCHES_PER_PAGE - len(entries)
        entries.extend((label, row) for row in rows[start:end])
        start = max(0, start - len(rows))
    return entries


def _daily_requests(local: datetime) -> Select[tuple[int]]:
    """Reproject historical requests onto today's local day without rewriting receipts."""
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    day = timedelta(days=1)
    start = midnight.astimezone(UTC)
    end = (midnight + day).astimezone(UTC)
    # The indexed date used the zone at dispatch. Python UTC offsets are strictly
    # less than a day, so it bounds the candidates even after a date-line change.
    return select(func.count(Request.id)).where(
        Request.local_date.between(
            (start - day).date().isoformat(), (end + day).date().isoformat()
        ),
        Request.created_at >= start,
        Request.created_at < end,
    )


class ReflectionDailyLimit(RuntimeError):
    pass


class ReflectionControlRepository:
    def __init__(self, database: Database, settings: Settings) -> None:
        self.database, self.settings = database, settings

    async def reserve_request(self, run_id: int, attempt_kind: str = "initial") -> int:
        async with self.database.immediate_session() as session:
            now = datetime.now(UTC)
            local = now.astimezone(ZoneInfo(self.settings.memory_self_reflection_timezone))
            # INSERT..SELECT makes the daily limit atomic, including repairs and transport retries.
            count = _daily_requests(local).scalar_subquery()
            stmt = (
                insert(Request)
                .from_select(
                    ["run_id", "local_date", "created_at", "status", "attempt_kind"],
                    select(
                        literal(run_id),
                        literal(local.date().isoformat()),
                        literal(now),
                        literal("reserved"),
                        literal(attempt_kind),
                    ).where(count < self.settings.memory_self_reflection_max_daily_calls),
                )
                .returning(Request.id)
            )
            request_id = await session.scalar(stmt)
            if request_id is None:
                raise ReflectionDailyLimit("daily_limit_reached")
            return int(request_id)

    async def finish_request(self, request_id: int, status: str, tokens: int | None) -> None:
        async with self.database.immediate_session() as session:
            await session.execute(
                update(Request)
                .where(Request.id == request_id)
                .values(status=status, output_tokens=tokens)
            )

    async def snapshot(self) -> dict[str, Any]:
        now = datetime.now(UTC)
        local = now.astimezone(ZoneInfo(self.settings.memory_self_reflection_timezone))
        groups = {
            name: {"events": 0, "conversations": 0}
            for name in (
                "actionable",
                "waiting_retry",
                "isolated",
                "recent_not_due",
                "processing",
            )
        }

        initiative_tools = await initiative_backlog(self.database)
        async with self.database.read_session() as session:
            states = (await session.scalars(select(State).where(State.pending_events > 0))).all()
            runs = (
                await session.scalars(
                    select(Run)
                    .options(
                        load_only(
                            Run.conversation_key_hash,
                            Run.last_event_id,
                            Run.status,
                            Run.retry_state,
                            Run.next_attempt_at,
                            Run.processed_events,
                        )
                    )
                    .where(
                        Run.status != "completed",
                        Run.conversation_key_hash.in_(
                            select(State.conversation_key_hash).where(State.pending_events > 0)
                        ),
                    )
                )
            ).all()
            calls = int(await session.scalar(_daily_requests(local)) or 0)
            ingress = int(
                await session.scalar(
                    select(MemorySelfReflectionRuntimeModel.ingress_events_total).where(
                        MemorySelfReflectionRuntimeModel.id == 1
                    )
                )
                or 0
            )
            processed = int(
                await session.scalar(
                    select(func.sum(Run.processed_events)).where(Run.status == "completed")
                )
                or 0
            )
            request_metrics = (
                await session.execute(
                    select(
                        Request.attempt_kind,
                        Request.status,
                        func.count(Request.id),
                        func.sum(Request.output_tokens),
                    ).group_by(Request.attempt_kind, Request.status)
                )
            ).all()
            baseline = await session.scalar(
                select(Cycle)
                .options(load_only(Cycle.created_at, Cycle.report_json))
                .where(Cycle.completed_at >= now - timedelta(hours=24))
                .order_by(Cycle.created_at.asc())
                .limit(1)
            )
            delivery_metrics = (
                await session.execute(
                    select(Cycle.delivery_state, func.count(Cycle.id))
                    .where(Cycle.trigger == "manual")
                    .group_by(Cycle.delivery_state)
                )
            ).all()
        oldest = 0.0
        scopes: list[dict[str, Any]] = []
        runs_by_scope: dict[str, list[Run]] = {}
        for run in runs:
            runs_by_scope.setdefault(run.conversation_key_hash, []).append(run)
        for state in states:
            own = [
                r
                for r in runs_by_scope.get(state.conversation_key_hash, ())
                if r.last_event_id > state.last_event_id
            ]
            counts = {name: 0 for name in groups}
            for r in own:
                category = (
                    "processing"
                    if r.status == "processing"
                    else "isolated"
                    if r.retry_state == "isolated"
                    else "waiting_retry"
                    if r.next_attempt_at and stored_utc(r.next_attempt_at) > now
                    else None
                )
                if category:
                    counts[category] += r.processed_events
            free = max(0, state.pending_events - sum(counts.values()))
            age = (
                max(0.0, (now - stored_utc(state.pending_since)).total_seconds())
                if state.pending_since
                else 0.0
            )
            due = (
                state.pending_events >= self.settings.memory_self_reflection_event_threshold
                or state.pending_characters
                >= self.settings.memory_self_reflection_character_threshold
                or age >= self.settings.memory_self_reflection_max_wait_seconds
            )
            kind = "actionable" if due else "recent_not_due"
            counts[kind] += free
            for name, events in counts.items():
                groups[name]["events"] += events
                groups[name]["conversations"] += int(events > 0)
            if counts["actionable"]:
                oldest = max(oldest, age)
                scopes.append(
                    {
                        "owner_id": state.canonical_space_id or state.canonical_person_id,
                        "events": counts["actionable"],
                    }
                )
        rate_window = 0.0
        ingress_rate = drain_rate = None
        if baseline is not None:
            rate_window = max(0.0, (now - stored_utc(baseline.created_at)).total_seconds())
            before = json.loads(baseline.report_json).get("before", {})
            if rate_window >= 60:
                ingress_rate = (
                    max(0, ingress - before.get("ingress_events_total", ingress))
                    * 3600
                    / rate_window
                )
                drain_rate = (
                    max(0, processed - before.get("processed_events_total", processed))
                    * 3600
                    / rate_window
                )
        return {
            "initiative_tools": initiative_tools,
            "rate_window_seconds": rate_window,
            "ingress_events_per_hour": ingress_rate,
            "drain_events_per_hour": drain_rate,
            **groups,
            "ingress_events_total": ingress,
            "processed_events_total": processed,
            "provider_requests": [
                {"attempt_kind": r[0], "status": r[1], "count": r[2], "output_tokens": r[3]}
                for r in request_metrics
            ],
            "report_deliveries": {r[0]: r[1] for r in delivery_metrics},
            "calls_today": calls,
            "daily_limit": self.settings.memory_self_reflection_max_daily_calls,
            "oldest_actionable_age_seconds": oldest,
            "top_scopes": sorted(scopes, key=lambda x: int(x["events"]), reverse=True)[:5],
        }

    async def enqueue(
        self,
        *,
        trigger: str,
        key: str,
        source_event_id: int | None = None,
        conversation_id: str | None = None,
    ) -> dict[str, Any]:
        source_identity: str | None = None
        async with self.database.read_session() as session:
            if trigger == "manual":
                event = await session.get(ChatEventModel, source_event_id)
                if event is None or event.canonical_conversation_id != conversation_id:
                    raise ValueError("manual reflection requires its original internal event")
                source_identity = event.canonical_event_id
            existing = await session.scalar(select(Cycle).where(Cycle.source_key == key))
            if existing is not None:
                return self.record(existing)
        before = await self.snapshot()
        public_id = "sr_" + uuid.uuid4().hex
        report_json = json.dumps(
            {
                "before": before,
                "bounds": {
                    "batches": self.settings.memory_self_reflection_max_batches_per_run,
                    "events": self.settings.memory_self_reflection_max_events,
                    "characters": self.settings.memory_self_reflection_max_characters,
                },
            }
        )
        async with self.database.immediate_session() as session:
            if (
                trigger == "manual"
                and await session.scalar(
                    select(ChatEventModel.id).where(
                        ChatEventModel.id == source_event_id,
                        ChatEventModel.canonical_conversation_id == conversation_id,
                        ChatEventModel.canonical_event_id == source_identity,
                    )
                )
                is None
            ):
                raise ValueError("manual reflection requires its original internal event")
            await session.execute(
                insert(Cycle)
                .values(
                    id=public_id,
                    source_key=key,
                    trigger=trigger,
                    source_event_id=source_event_id,
                    conversation_id=conversation_id,
                    status="queued",
                    created_at=datetime.now(UTC),
                    report_json=report_json,
                    delivery_state="pending" if trigger == "manual" else "not_required",
                )
                .on_conflict_do_nothing(index_elements=["source_key"])
            )
            row = await session.scalar(select(Cycle).where(Cycle.source_key == key))
            assert row is not None
        return self.record(row)

    @staticmethod
    def record(row: Cycle) -> dict[str, Any]:
        return {
            "id": row.id,
            "trigger": row.trigger,
            "status": row.status,
            "source_event_id": row.source_event_id,
            "conversation_id": row.conversation_id,
            "created_at": stored_utc(row.created_at).isoformat(),
            "started_at": stored_utc(row.started_at).isoformat() if row.started_at else None,
            "completed_at": stored_utc(row.completed_at).isoformat() if row.completed_at else None,
            "delivery_state": row.delivery_state,
            **json.loads(row.report_json),
        }

    async def get(self, run_id: str | None = None, *, page: int = 1) -> dict[str, Any] | None:
        async with self.database.read_session() as session:
            query = (
                select(Cycle).where(Cycle.id == run_id)
                if run_id
                else select(Cycle)
                .where(Cycle.trigger == "manual")
                .order_by(Cycle.created_at.desc())
                .limit(1)
            )
            row = await session.scalar(query)
            if row is None:
                return None
            report = self.record(row)
            # A retry moves the original run to another cycle. Keep the signed-off
            # report intact, and resolve only the IDs visible on the requested page.
            ids = [item["id"] for _, item in progress_page(report, page)]
            if not ids:
                return report
            current = await session.execute(
                select(
                    Run.id,
                    Run.cycle_id,
                    Run.status,
                    Run.attempt_count,
                    Run.started_at,
                    Run.completed_at,
                    Run.error_category,
                    Run.retry_state,
                    Run.next_attempt_at,
                    Run.trigger_reason,
                ).where(Run.id.in_(ids))
            )
            now = datetime.now(UTC)
            report["checked_at"] = now.isoformat()
            report["schedule_hours"] = self.settings.memory_self_reflection_schedule_hours
            report["timezone"] = self.settings.memory_self_reflection_timezone
            report["enabled"] = self.settings.memory_self_reflection_enabled
            report["current_runs"] = {
                str(run.id): {
                    "cycle_id": run.cycle_id,
                    "status": run.status,
                    "attempt_count": run.attempt_count,
                    "trigger_reason": run.trigger_reason,
                    "started_at": stored_utc(run.started_at).isoformat(),
                    "completed_at": stored_utc(run.completed_at).isoformat()
                    if run.completed_at
                    else None,
                    **(
                        {
                            "error": run.error_category,
                            "retry_state": run.retry_state,
                            "next_attempt_at": stored_utc(run.next_attempt_at).isoformat()
                            if run.next_attempt_at
                            else None,
                        }
                        if run.status == "failed"
                        else {}
                    ),
                }
                for run in current
            }
            return report

    async def claim(self) -> dict[str, Any] | None:
        async with self.database.immediate_session() as session:
            # One serial worker; running survives process restarts and keeps its ID/budget.
            row = await session.scalar(
                select(Cycle)
                .where(Cycle.status.in_(("running", "queued")))
                .order_by(Cycle.created_at)
                .limit(1)
            )
            if row is None:
                return None
            row.status = "running"
            row.started_at = row.started_at or datetime.now(UTC)
        return self.record(row)

    async def finish(self, cycle_id: str, report: dict[str, Any]) -> dict[str, Any]:
        after = await self.snapshot()
        async with self.database.read_session() as reader:
            original = await reader.get(Cycle, cycle_id)
            assert original is not None
            report_json = json.dumps({**json.loads(original.report_json), **report, "after": after})
            original_json = original.report_json
            started_at = stored_utc(original.started_at or original.created_at)
        async with self.database.immediate_session() as writer:
            now = datetime.now(UTC)
            row = await writer.scalar(
                update(Cycle)
                .where(
                    Cycle.id == cycle_id,
                    Cycle.report_json == original_json,
                    Cycle.started_at == original.started_at,
                    Cycle.created_at == original.created_at,
                )
                .values(
                    status="partial_failed" if report.get("failed_batches") else "completed",
                    completed_at=now,
                    report_json=func.json_set(
                        literal(report_json),
                        "$.duration_seconds",
                        (now - started_at).total_seconds(),
                    ),
                )
                .returning(Cycle)
            )
            if row is None:
                raise ValueError("reflection_cycle_changed")
        return self.record(row)

    async def cycle_runs(self, cycle_id: str) -> list[dict[str, Any]]:
        async with self.database.read_session() as session:
            rows = (
                await session.scalars(
                    select(Run)
                    .options(
                        load_only(
                            Run.id,
                            Run.conversation_key_hash,
                            Run.status,
                            Run.processed_events,
                            Run.processed_characters,
                            Run.proposal_count,
                            Run.committed_count,
                            Run.error_category,
                            Run.first_event_id,
                            Run.last_event_id,
                            Run.retry_state,
                            Run.next_attempt_at,
                        )
                    )
                    .where(Run.cycle_id == cycle_id)
                )
            ).all()
            windows = {
                row.reflection_run_id: row
                for row in await session.scalars(
                    select(InitiativeReflectionWindowModel).where(
                        InitiativeReflectionWindowModel.reflection_run_id.in_([r.id for r in rows])
                    )
                )
            }
            return [
                {
                    "id": r.id,
                    "owner": r.conversation_key_hash,
                    "status": r.status,
                    "events": r.processed_events,
                    "characters": r.processed_characters,
                    "proposals": r.proposal_count,
                    "committed": r.committed_count,
                    "error": r.error_category,
                    "source_kind": "initiative_tools" if r.id in windows else "chat",
                    "first_event_id": None if r.id in windows else r.first_event_id,
                    "last_event_id": None if r.id in windows else r.last_event_id,
                    "initiative_run_id": windows[r.id].initiative_run_id
                    if r.id in windows
                    else None,
                    "first_receipt_id": windows[r.id].first_receipt_id if r.id in windows else None,
                    "last_receipt_id": windows[r.id].last_receipt_id if r.id in windows else None,
                    "retry_state": r.retry_state,
                    "next_attempt_at": stored_utc(r.next_attempt_at).isoformat()
                    if r.next_attempt_at
                    else None,
                }
                for r in rows
            ]

    async def pending_reports(self) -> list[dict[str, Any]]:
        async with self.database.read_session() as session:
            rows = (
                await session.scalars(
                    select(Cycle)
                    .where(
                        Cycle.trigger == "manual",
                        Cycle.status.in_(("completed", "partial_failed", "failed")),
                        Cycle.delivery_state == "pending",
                    )
                    .order_by(Cycle.created_at)
                    .limit(5)
                )
            ).all()
            return [self.record(r) for r in rows]

    async def delivered(self, cycle_id: str, receipt: dict[str, Any]) -> None:
        state = receipt.get("status", "uncertain")
        receipt_json = json.dumps(receipt)
        async with self.database.immediate_session() as session:
            await session.execute(
                update(Cycle)
                .where(Cycle.id == cycle_id)
                .values(
                    delivery_state="delivered"
                    if state == "succeeded"
                    else "unknown"
                    if state in ("uncertain", "executing")
                    else "failed",
                    delivery_receipt_json=receipt_json,
                )
            )

    async def resume_batch(self, run_id: int) -> bool:
        async with self.database.immediate_session() as session:
            row = await session.get(Run, run_id)
            if row is None or row.status != "failed":
                return False
            row.retry_state = "waiting"
            row.next_attempt_at = datetime.now(UTC)
            return True
