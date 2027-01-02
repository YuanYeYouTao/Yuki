"""Durable work state. ``move_work`` builds the statements that change ``Work.state``.

``commit_state`` settles an activation under its lease; the other state writers
(management, wakes, native executor settlement) hold no activation lease.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from functools import cache
from typing import Any, Literal
from uuid import uuid4

from sqlalchemy import (
    ColumnElement,
    String,
    TextClause,
    Update,
    and_,
    case,
    cast,
    column,
    delete,
    false,
    func,
    literal,
    literal_column,
    or_,
    select,
    table,
    true,
    update,
)
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.admin.models import WorkStorageRuntimeConfig
from yuki.conversation.canonical_db_models import (
    CanonicalConversationModel,
)
from yuki.domain.messages import ChatImage
from yuki.identity.person_identity import person_root_id
from yuki.persistence import commit_hints
from yuki.persistence.commit_hints import notify_only
from yuki.persistence.database import Database, write_failure_committed
from yuki.persistence.unit_of_work import optional_session
from yuki.runtime.effect_schema import UNRESOLVED_EFFECT, lifecycle_role_clause
from yuki.runtime.subagent_schema import children, media, media_refs
from yuki.runtime.work_notifications import (
    admission_people,
    changed_cards,
    mark_card,
    mark_effect,
    mark_input,
    mark_works,
    work_access_rows,
    work_readers,
)
from yuki.runtime.work_query_schema import OPEN_WORK, source_scope_column, user_request_root
from yuki.runtime.work_ready import eligible_mail
from yuki.runtime.work_recovery_schema import recovery
from yuki.runtime.work_schema_v1 import (
    WORK_STATES,
    effects,
    inputs,
    journal,
    scope,
    work,
)
from yuki.runtime.work_source import AutomationWorkSource, SelfWorkSource, WorkSource
from yuki.runtime.work_wait_schema import waits
from yuki.time.formatting import view_moment

TERMINAL = frozenset({"completed", "failed", "cancelled"})
LOST_RESPONSE_RESUMED = (
    "收到明确的恢复要求。上一次模型请求中断，没有拿到回复，也没有重发。从已有材料接着完成原目标。"
)

# Owner rows referencing runtime_work (RESTRICT). A lightweight column view keeps
# core Work storage free of plugin ORM imports while honoring reference order.
_OWNER_JOBS = table(
    "plugin_background_turn_jobs",
    column("work_id"),
    column("status"),
    column("last_error_category"),
    column("lease_until"),
)


class WorkCapacityError(ValueError):
    """A model window or physical evidence resource cannot admit this operation."""


class WorkConflict(RuntimeError):
    """An obsolete activation or revision cannot change durable work."""

    @property
    def code(self) -> str:
        """Only stable internal reason slugs may enter recovery records or logs."""
        reason = str(self)
        return (
            reason if re.fullmatch(r"[a-z][a-z0-9_]{1,79}", reason) else "work_conflict_unspecified"
        )


@dataclass(frozen=True, slots=True)
class WorkLease:
    conversation_id: str
    generation: int
    cancel_epoch: int
    fence: int
    owner: str
    work_id: str | None = None
    # Scheduling hint only. Prior mail already participated in root selection.
    initial_mail: str = field(default="[]", compare=False, repr=False)


def encode_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def move_work(*conditions: ColumnElement[bool] | TextClause, state: str, **values: Any) -> Update:
    """The statement that changes ``Work.state``.

    A move always advances ``revision``, the version that management and clients
    compare, and ``updated``. Each writer keeps its own conditions (lease, CAS, the
    states it may leave) and the other columns it sets.
    """
    return (
        update(work)
        .where(*conditions)
        .values(state=state, revision=work.c.revision + 1, updated=time.time(), **values)
    )


async def queue_work(
    session: AsyncSession, *conditions: ColumnElement[bool] | TextClause, **values: Any
) -> None:
    """Queue under the caller's conditions. Workers retain their own scheduler."""
    rows = await session.execute(
        move_work(*conditions, state="queued", **values).returning(
            work.c.conversation_id, work.c.id.in_(select(children.c.work_id))
        )
    )
    for conversation_id, worker in rows:
        if not worker:
            commit_hints.mark_queued(session, conversation_id)


async def deliver_notices(
    session: AsyncSession, notices: Sequence[dict[str, Any]], *, run_result: bool = False
) -> None:
    """Store auxiliary notices (results, completions, progress: not business input).

    Only a completion treats an unread child result as one (``_business_input_clause``).
    Each Work that receives a newly stored notice goes to ``wake_unwaited``; a notice
    already stored under the same source key wakes nothing.
    """
    if not notices:
        return
    now = time.time()
    delivered = set(
        await session.scalars(
            insert(inputs)
            .on_conflict_do_nothing(index_elements=[inputs.c.source_key])
            .returning(inputs.c.work_id),
            [{**notice, "ready": True, "created": now} for notice in notices],
        )
    )
    await wake_unwaited(session, delivered)
    if run_result and delivered:
        commit_hints.mark_run_results(session, delivered)


async def continue_lost_response(session: AsyncSession, identity: str) -> None:
    """Make an explicit resume the new instruction that a lost response waits for.

    A Work whose last request has no stored response goes on only for a new instruction
    (``WorkJournal._load``), so nothing is bought again by itself. The caller queues the
    Work in this writer; any other journal goes on from what it stored and gets nothing.
    """
    await session.execute(
        insert(inputs).from_select(
            [
                "conversation_id",
                "generation",
                "source_key",
                "work_id",
                "kind",
                "payload_json",
                "ready",
                "created",
            ],
            select(
                work.c.conversation_id,
                work.c.generation,
                literal("lost-response-resume:") + work.c.id + ":" + cast(work.c.revision, String),
                work.c.id,
                literal("message"),
                literal(encode_json({"text": LOST_RESPONSE_RESUMED})),
                literal(True),
                literal(time.time()),
            )
            .join(journal, journal.c.work_id == work.c.id)
            .where(work.c.id == identity, journal.c.phase == "dispatched"),
        )
    )


async def wake_unwaited(
    session: AsyncSession, work_ids: Collection[str], *, reason: str | None = None
) -> None:
    """The one wake rule for a fact that is not business input and that no wait owns.

    A ``waiting_external`` Work without an active wait is queued, taking ``reason``
    when one is given. An active wait keeps its own conditions; other states keep
    their owners.
    """
    if not work_ids:
        return
    await queue_work(
        session,
        work.c.id.in_(work_ids),
        work.c.state == "waiting_external",
        ~select(waits.c.id)
        .where(waits.c.work_id == work.c.id, waits.c.status == "active")
        .exists(),
        **({} if reason is None else {"reason": reason}),
    )


def waiting_for_another_run(owner: Any, child: Any, card: Any) -> ColumnElement[bool]:
    """An explicit wait on other runs keeps this request in the original mailbox."""
    item = func.json_each(waits.c.conditions_json).table_valued("value")
    registered = func.json_extract(item.c.value, "$.run_id")
    # The tool accepts both an entire delegation and a specific native run.
    # An unowned request has no native run; only the record can match it.
    requested = func.json_extract(card, "$.run_id")
    batch = func.json_each(item.c.value, "$.native_runs").table_valued("value")
    dependent = and_(
        func.json_extract(item.c.value, "$.matched").is_(None),
        func.json_extract(item.c.value, "$.native_terminal").is_(None),
        or_(registered == child, registered == func.coalesce(requested, child)),
        or_(
            requested.is_(None),
            func.json_type(item.c.value, "$.native_runs").is_(None),
            requested.in_(select(batch.c.value).correlate(item)),
        ),
    )
    return (
        select(waits.c.id)
        .select_from(waits.join(item, true()))
        .where(
            waits.c.work_id == owner,
            waits.c.status == "active",
            func.json_extract(item.c.value, "$.kind") == "owned_run",
        )
        .group_by(waits.c.id)
        .having(func.max(dependent) == 0)
        .correlate(inputs)
        .exists()
    )


class WorkRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    @staticmethod
    def _lease_table(lease: WorkLease) -> Any:
        return children if lease.work_id else scope

    @staticmethod
    def _fence(lease: WorkLease) -> Any:
        if lease.work_id:
            from yuki.conversation.canonical_db_models import CanonicalConversationModel

            return and_(
                children.c.work_id == lease.work_id,
                children.c.cancel_epoch == lease.cancel_epoch,
                children.c.fence == lease.fence,
                children.c.owner == lease.owner,
                children.c.lease_until > (func.julianday("now") - 2440587.5) * 86400,
                children.c.archived_at.is_(None),
                select(CanonicalConversationModel.id)
                .where(
                    CanonicalConversationModel.id == lease.conversation_id,
                    CanonicalConversationModel.generation == lease.generation,
                )
                .exists(),
            )
        return and_(
            scope.c.conversation_id == lease.conversation_id,
            scope.c.generation == lease.generation,
            scope.c.cancel_epoch == lease.cancel_epoch,
            scope.c.fence == lease.fence,
            scope.c.owner == lease.owner,
            scope.c.lease_until > (func.julianday("now") - 2440587.5) * 86400,
        )

    async def acquire(
        self, conversation_id: str, generation: int, *, seconds: float = 60
    ) -> WorkLease | None:
        if not 1 <= seconds <= 300:
            raise ValueError("invalid_work_lease_duration")
        owner = str(uuid4())
        from yuki.conversation.canonical_db_models import CanonicalConversationModel

        # A busy scope or obsolete generation has no state to change. Inspect
        # them without joining the SQLite writer queue; this is only a rejection
        # fast path, never permission to acquire a lease.
        async with self.database.read_session() as reader:
            observed = (
                await reader.execute(
                    select(
                        CanonicalConversationModel.generation,
                        scope.c.generation.label("scope_generation"),
                        eligible_mail(conversation_id)
                        .with_only_columns(func.json_group_array(inputs.c.id))
                        .scalar_subquery()
                        .label("initial_mail"),
                        (scope.c.lease_until > (func.julianday("now") - 2440587.5) * 86400).label(
                            "occupied"
                        ),
                    )
                    .outerjoin(scope, scope.c.conversation_id == CanonicalConversationModel.id)
                    .where(CanonicalConversationModel.id == conversation_id)
                )
            ).first()
        if (
            observed is None
            or observed.generation != generation
            or (observed.scope_generation is not None and observed.scope_generation != generation)
            or observed.occupied
        ):
            return None

        async with self.database.immediate_session() as session:
            notify_only(session, self.database.commit_hints.internal_commit)
            now = (func.julianday("now") - 2440587.5) * 86400
            candidate = insert(scope).from_select(
                ("conversation_id", "generation", "owner", "lease_until", "fence"),
                select(
                    CanonicalConversationModel.id,
                    CanonicalConversationModel.generation,
                    literal(owner),
                    now + seconds,
                    literal(1),
                ).where(
                    CanonicalConversationModel.id == conversation_id,
                    CanonicalConversationModel.generation == generation,
                ),
            )
            row = (
                (
                    await session.execute(
                        candidate.on_conflict_do_update(
                            index_elements=[scope.c.conversation_id],
                            set_={
                                "owner": owner,
                                "lease_until": now + seconds,
                                "fence": scope.c.fence + 1,
                            },
                            where=and_(
                                scope.c.generation == generation,
                                scope.c.lease_until <= now,
                            ),
                        ).returning(scope)
                    )
                )
                .mappings()
                .first()
            )
            return (
                WorkLease(
                    conversation_id,
                    generation,
                    row["cancel_epoch"],
                    row["fence"],
                    owner,
                    initial_mail=observed.initial_mail,
                )
                if row
                else None
            )

    async def renew(self, lease: WorkLease, *, seconds: float = 60) -> bool:
        if not 1 <= seconds <= 300:
            raise ValueError("invalid_work_lease_duration")
        if not await self.valid(lease):
            return False
        async with self.database.immediate_session() as session:
            notify_only(session, self.database.commit_hints.internal_commit)
            return (
                await session.execute(
                    update(self._lease_table(lease))
                    .where(self._fence(lease))
                    .values(lease_until=(func.julianday("now") - 2440587.5) * 86400 + seconds)
                    .returning(self._lease_table(lease).c.fence)
                )
            ).first() is not None

    async def lease_expiry(self, lease: WorkLease) -> float | None:
        """Read the confirmed deadline for this owner without acquiring a writer."""
        async with self.database.read_session() as session:
            value = await session.scalar(
                select(self._lease_table(lease).c.lease_until).where(self._fence(lease))
            )
        return float(value) if value is not None else None

    async def release(self, lease: WorkLease) -> None:
        # Expiry/cancellation/replacement already removed this activation's
        # authority. Its cleanup must not wait on a writer for a zero-row UPDATE.
        # A live lease still uses the full fence at SQL execution after waiting.
        if not await self.valid(lease):
            return
        async with self.database.immediate_session() as session:
            notify_only(session, self.database.commit_hints.internal_commit)
            release = (
                update(self._lease_table(lease))
                .where(self._fence(lease))
                .values(owner=None, lease_until=0)
            )
            released = self.database.commit_hints.on_queue_released
            if lease.work_id is not None or released is None:
                await session.execute(release)
                return
            # A foreground lease may have hidden newly queued mail from the
            # selector. Check this scope's queue in the fenced release itself.
            queued = select(work.c.id).where(
                work.c.conversation_id == lease.conversation_id,
                work.c.state == "queued",
                work.c.id.not_in(select(children.c.work_id)),
            )
            if await session.scalar(release.returning(queued.exists())):
                notify_only(session, lambda: released(lease.conversation_id))

    async def valid(self, lease: WorkLease) -> bool:
        async with self.database.read_session() as session:
            return (
                await session.execute(
                    select(self._lease_table(lease).c.fence).where(self._fence(lease))
                )
            ).first() is not None

    async def _assert_lease_readonly(self, session: AsyncSession, lease: WorkLease) -> None:
        """Check the original lease in a read snapshot, without authorizing a write.

        The caller owns the snapshot. Actual mutations must still use
        ``_assert_lease`` in their writer transaction, including SQL-time expiry.
        """
        row = (
            await session.execute(
                select(self._lease_table(lease).c.fence).where(self._fence(lease))
            )
        ).first()
        if row is None:
            raise WorkConflict("work_activation_obsolete")

    async def _assert_lease(self, session: Any, lease: WorkLease) -> None:
        # The caller already owns the IMMEDIATE writer. Keep the actual fence
        # and SQL-time expiry check without issuing a no-op locking UPDATE.
        await self._assert_lease_readonly(session, lease)

    async def accept(
        self,
        lease: WorkLease,
        *,
        source_key: str,
        source: WorkSource,
        goal: str,
        parent_work_id: str | None = None,
        identity: str | None = None,
        handoff_from: str | None = None,
        initial_state: str = "running",
    ) -> dict[str, Any]:
        source_json = source.encode()
        async with self.database.immediate_session() as session:
            people = await admission_people(session, lease.conversation_id, source.actor_person_id)
            for related in (parent_work_id, handoff_from):
                if related is not None:
                    for card in await work_readers(session, related, parents=True):
                        mark_card(session, card, details_only=True)
            admitted = await self.accept_in_session(
                session,
                lease,
                source_key=source_key,
                source=source,
                prepared_source_json=source_json,
                goal=goal,
                parent_work_id=parent_work_id,
                identity=identity,
                handoff_from=handoff_from,
                initial_state=initial_state,
            )
            commit_hints.mark_work_change(
                session,
                admitted["id"],
                people=people,
                conversations={lease.conversation_id},
            )
            commit_hints.scope_commit(session)
            return admitted

    async def accept_in_session(  # noqa: C901, PLR0912
        self,
        session: AsyncSession,
        lease: WorkLease,
        *,
        source_key: str,
        source: WorkSource,
        prepared_source_json: str,
        goal: str | None,
        parent_work_id: str | None = None,
        identity: str | None = None,
        handoff_from: str | None = None,
        initial_state: str = "running",
        reason: str | None = None,
        checkpoint: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Admit in a writer transaction owned by the caller.

        Only an owner that must commit its own durable link together with the
        first admission uses this directly; the lease is asserted here.
        ``checkpoint`` records facts of the admission itself, such as how it
        was admitted; later checkpoint writes only set their own paths. A record
        a native executor runs is admitted ``waiting_external`` on it.
        """
        # None admits an automatic execution without asserting a user goal.
        # An explicit empty title is still invalid. Keep the stored string contract.
        if not source_key or (goal is not None and not goal.strip()):
            raise ValueError("invalid_work_goal")
        if initial_state not in {"running", "queued", "waiting_external"}:
            raise ValueError("invalid_work_initial_state")
        source_json, now = prepared_source_json, time.time()
        await self._assert_lease(session, lease)
        if parent_work_id is not None:
            parent = (
                (
                    await session.execute(
                        select(work).where(
                            work.c.id == parent_work_id,
                            work.c.conversation_id == lease.conversation_id,
                            work.c.generation == lease.generation,
                            work.c.state.not_in(TERMINAL),
                        )
                    )
                )
                .mappings()
                .first()
            )
            if parent is None or (lease.work_id is not None and lease.work_id != parent_work_id):
                raise WorkConflict("work_parent_source_invalid")
        elif source.origin == "self_initiative" or (
            source.origin == "scheduled_automation" and source.principal_kind == "self"
        ):
            if source.origin == "scheduled_automation":
                from yuki.persistence.models import AutomationModel, AutomationRunModel

                run = (
                    await session.get(AutomationRunModel, source.automation_run_id)
                    if isinstance(source, AutomationWorkSource)
                    else None
                )
                owner = await session.get(AutomationModel, run.automation_id) if run else None
                if (
                    not isinstance(source, AutomationWorkSource)
                    or run is None
                    or owner is None
                    or owner.creator_kind != "self"
                    or run.status != "running"
                    or source.automation_id != owner.id
                    or source.conversation_id != lease.conversation_id
                    or source.generation != lease.generation
                    or source.actor_user_id
                    or source.trigger_event_id is not None
                ):
                    raise WorkConflict("invalid_self_automation_work_admission")
            else:
                from yuki.conversation.autonomy_db_models import InitiativeRunModel

                # SelfWorkSource itself carries no account or trigger event.
                initiative_run = await session.get(InitiativeRunModel, source.initiative_run_id)
                if (
                    not isinstance(source, SelfWorkSource)
                    or initiative_run is None
                    or initiative_run.state not in {"accepted", "running"}
                    or source_key != f"initiative:{initiative_run.id}"
                    or initiative_run.conversation_id != lease.conversation_id
                    or initiative_run.generation != lease.generation
                    or source.conversation_id != initiative_run.conversation_id
                    or source.generation != initiative_run.generation
                    or source.presence_id != initiative_run.presence_id
                    or source.space_id != initiative_run.space_id
                ):
                    raise WorkConflict("invalid_self_work_admission")
        request_created = await session.scalar(
            insert(work)
            .values(
                id=identity or str(uuid4()),
                conversation_id=lease.conversation_id,
                generation=lease.generation,
                source_key=source_key,
                source_json=source_json,
                goal=goal or "",
                parent_work_id=parent_work_id,
                checkpoint_json=json.dumps(checkpoint or {}, ensure_ascii=False),
                state="queued" if handoff_from else initial_state,
                reason=reason,
                created=now,
                updated=now,
            )
            .on_conflict_do_nothing(index_elements=[work.c.source_key])
            .returning(user_request_root())
        )
        if request_created and source.trigger_event_id is not None:
            # Also covers handoff and foreground admission in an outer writer.
            commit_hints.mark_change(session, "delivery", conversation=lease.conversation_id)
        row = (
            (await session.execute(select(work).where(work.c.source_key == source_key)))
            .mappings()
            .one()
        )
        if (
            row["conversation_id"] != lease.conversation_id
            or row["generation"] != lease.generation
            or row["source_json"] != source_json
            or row["parent_work_id"] != parent_work_id
        ):
            raise WorkConflict("work_source_conflict")
        if row["state"] in TERMINAL and parent_work_id is None:
            raise WorkConflict("work_already_terminal")
        if handoff_from is not None:
            previous = (
                (await session.execute(select(work).where(work.c.id == handoff_from)))
                .mappings()
                .one()
            )
            if (
                previous["id"] == row["id"]
                or previous["conversation_id"] != lease.conversation_id
                or previous["generation"] != lease.generation
                or previous["state"] in TERMINAL
                or lease.work_id
            ):
                raise WorkConflict("work_handoff_source_invalid")
            await session.execute(
                update(work)
                .where(work.c.id == handoff_from)
                .values(
                    checkpoint_json=func.json_set(
                        work.c.checkpoint_json, "$.handoff_work_id", row["id"]
                    ),
                    updated=now,
                )
            )
        return dict(row)

    async def by_source(self, source_key: str) -> dict[str, Any] | None:
        async with self.database.read_session() as session:
            row = (
                (await session.execute(select(work).where(work.c.source_key == source_key)))
                .mappings()
                .first()
            )
            return dict(row) if row else None

    async def get(self, identity: str) -> dict[str, Any] | None:
        async with self.database.read_session() as session:
            row = (
                (await session.execute(select(work).where(work.c.id == identity)))
                .mappings()
                .first()
            )
            return dict(row) if row else None

    async def active(
        self,
        conversation_id: str,
        generation: int,
        *,
        work_id: str | None = None,
        source_key: str | None = None,
        trigger_event_id: int | None = None,
        session: AsyncSession | None = None,
    ) -> list[dict[str, Any]]:
        # The original event ID and source key are global. A conversation predicate
        # here makes SQLite walk the entire open-scope index instead of both keys.
        match = work.c.conversation_id == conversation_id
        if work_id is not None:
            match = work.c.id == work_id
        elif source_key is not None:
            match = work.c.source_key == source_key
            if (
                trigger_event_id is not None
                and source_key == f"event:{conversation_id}:{trigger_event_id}"
            ):
                trigger = func.json_extract(
                    work.c.source_json, literal_column("'$.trigger_event_id'")
                )
                match = or_(match, trigger == trigger_event_id)
        statement = select(work).where(
            match,
            work.c.generation == generation,
            OPEN_WORK,
            ~select(children.c.work_id).where(children.c.work_id == work.c.id).exists(),
        )
        if work_id is None and source_key is None:
            statement = statement.order_by(work.c.created)
        async with optional_session(self.database, session, write=False) as reader:
            rows = (await reader.execute(statement)).mappings()
            return [dict(row) for row in rows if row["conversation_id"] == conversation_id]

    async def transition(
        self,
        lease: WorkLease,
        identity: str,
        revision: int,
        state: str,
        *,
        reason: str | None = None,
        goal: str | None = None,
        exit_reason: str | None = None,
    ) -> dict[str, Any]:
        if state not in WORK_STATES or (goal is not None and not goal.strip()):
            raise ValueError("invalid_work_transition")
        if reason is not None and not isinstance(reason, str):
            raise ValueError("invalid_work_reason")
        async with self.database.immediate_session() as session:
            await self._assert_lease(session, lease)
            readers = await work_readers(session, identity, parents=True)
            result = await self.commit_state(
                session,
                lease,
                identity,
                state,
                revision=revision,
                reason=reason,
                goal=goal,
                exit_reason=exit_reason,
            )
            mark_works(session, readers, delivery=True)
            # Stopping owned executions may also affect other grants and screens.
            if result["state"] not in {"failed", "cancelled"}:
                commit_hints.scope_commit(session)
            return result

    @staticmethod
    @cache
    def _business_input_clause(*, completing: bool = False) -> ColumnElement[bool]:
        # Only the expression tree is shared. All mailbox, child and wait facts
        # are still read from the calling transaction.
        # Child instructions and questions are business input. Progress and
        # completion notices remain auxiliary, including receipts saved before upgrade.
        child_text = func.json_extract(inputs.c.payload_json, "$.text")
        child_fact = case((func.json_valid(child_text), child_text), else_="{}")
        child_kind = func.json_extract(child_fact, "$.kind")
        child = work.alias("returned_child")
        # A completion was decided before a result it has not seen (#924). Only an
        # ending the child itself returned carries its ``text``; the stop evidence of
        # ``manage_work`` does not. A record another Work resumed reports there (#709).
        returned = and_(
            func.json_extract(child_fact, "$.state").in_(TERMINAL),
            func.json_extract(child_fact, "$.text").is_not(None),
            select(child.c.id)
            .where(
                child.c.id == func.json_extract(child_fact, "$.child_id"),
                child.c.parent_work_id == inputs.c.work_id,
            )
            .exists(),
        )
        from yuki.runtime.foreground import held_answer

        # An exact answer is already in the mailbox but an all-of wait can
        # still be waiting on the corresponding execution's result.
        return and_(
            or_(
                and_(
                    inputs.c.kind == "message",
                    ~held_answer(),
                    inputs.c.disposition.is_(None),
                ),
                and_(
                    inputs.c.kind == "subagent",
                    or_(
                        func.json_extract(inputs.c.payload_json, "$.child_id") == inputs.c.work_id,
                        child_kind == "subagent_question",
                        # A delegation's request or lost executor needs the parent's
                        # decision exactly like a child's question (taskbook §4.6).
                        and_(
                            child_kind == "external_agent_card",
                            or_(
                                func.json_extract(child_fact, "$.pending").is_(None),
                                ~waiting_for_another_run(
                                    inputs.c.work_id,
                                    func.json_extract(inputs.c.payload_json, "$.child_id"),
                                    child_fact,
                                ),
                            ),
                        ),
                        returned if completing else false(),
                    ),
                ),
            ),
            func.coalesce(func.json_extract(inputs.c.payload_json, "$.signal"), 0) == 0,
        )

    async def has_pending_business_inputs(
        self,
        lease: WorkLease,
        work_id: str,
        *,
        input_ids: tuple[int, ...] | None = None,
        include_foreground: bool = False,
        completing: bool = False,
        dispatched_input_ids: tuple[int, ...] | None = (),
    ) -> bool:
        async with self.database.read_session() as session:
            await self._assert_lease_readonly(session, lease)
            query = select(inputs.c.id).where(
                inputs.c.work_id == work_id,
                inputs.c.conversation_id == lease.conversation_id,
                inputs.c.generation == lease.generation,
                inputs.c.state.in_(("pending", "staged")),
                or_(self._business_input_clause(), inputs.c.disposition == "open")
                if include_foreground
                else self._business_input_clause(completing=completing),
            )
            if dispatched_input_ids is None:
                # A legacy dispatch without input evidence needs a new arrival.
                query = query.where(inputs.c.state == "pending")
            elif dispatched_input_ids:
                query = query.where(
                    or_(inputs.c.state == "pending", inputs.c.id.not_in(dispatched_input_ids))
                )
            if input_ids is not None:
                query = query.where(inputs.c.id.in_(input_ids))
            return await session.scalar(query.limit(1)) is not None

    @staticmethod
    def _owned_execution_clause(identity: str, *, completing: bool = False) -> Any:
        from yuki.runtime.subagent_repository import local_worker_pending
        from yuki.runtime.work_tree import descendants
        from yuki.sandbox.db_models import SandboxTaskRunModel

        owned = descendants(identity, include_self=True)
        return or_(
            select(SandboxTaskRunModel.request_id)
            .where(
                func.json_extract(SandboxTaskRunModel.source_json, "$.work_id").in_(owned),
                SandboxTaskRunModel.status == "waiting",
                SandboxTaskRunModel.run_id.is_not(None),
                func.coalesce(
                    func.json_extract(SandboxTaskRunModel.progress_json, "$.ownership"), "owned"
                )
                != "observe",
                # A retained or close-on-completion terminal is still owned
                # for handoff and explicit waits, but its exit cannot gate finish.
                func.coalesce(
                    func.json_extract(SandboxTaskRunModel.progress_json, "$.terminal_on_finish"),
                    "wait",
                ).not_in(("keep", "close"))
                if completing
                else true(),
            )
            .exists(),
            select(children.c.work_id)
            .join(work, work.c.id == children.c.work_id)
            .where(
                children.c.work_id.in_(owned),
                children.c.work_id != identity,
                local_worker_pending(subtree=owned)
                if completing
                else and_(
                    children.c.owner.is_not(None),
                    children.c.lease_until > (func.julianday("now") - 2440587.5) * 86400,
                    work.c.state == "running",
                ),
            )
            .exists(),
            # A worker's ending commits before its result reaches this mailbox.
            select(children.c.work_id)
            .join(work, work.c.id == children.c.work_id)
            .where(
                work.c.parent_work_id == identity,
                work.c.state.in_(TERMINAL),
                children.c.notified_revision < work.c.revision,
                children.c.archived_at.is_(None),
            )
            .exists()
            if completing
            else false(),
        )

    @staticmethod
    async def resettle_deferred(session: AsyncSession, identity: str) -> None:
        """An owned execution of ``identity``'s lineage ended: settle deferred completions.

        A completion deferred by ``_owned_execution_clause`` is decided only by the
        execution facts, never by whether an ending also sent its owner a notice. The
        lineage is the Work and its ancestors (indexed by primary key), whatever its depth.
        """
        from yuki.runtime.work_tree import ancestors

        await queue_work(
            session,
            work.c.id.in_(ancestors(identity, include_self=True)),
            work.c.state == "waiting_external",
            work.c.reason == "work_owned_execution_pending",
        )

    async def has_owned_execution(self, lease: WorkLease, identity: str) -> bool:
        async with self.database.read_session() as session:
            await self._assert_lease_readonly(session, lease)
            return bool(await session.scalar(select(self._owned_execution_clause(identity))))

    async def commit_state(  # noqa: C901, PLR0912
        self,
        session: AsyncSession,
        lease: WorkLease,
        identity: str,
        state: str,
        *,
        revision: int | None,
        reason: str | None = None,
        goal: str | None = None,
        exit_reason: str | None = None,
        recovery_detail: dict[str, Any] | None = None,
        include_staged: bool = True,
        resume_batch: bool = False,
    ) -> dict[str, Any]:
        """The activation's state writer, shared by normal settlement and failure recovery.

        Callers own the transaction and lease assertion. Only newly authorized
        input, a child's result the model has not seen and genuinely active owned
        execution can defer completion. Writers without this activation's lease build
        their own ``move_work`` without these settlement rules: management
        (``manage_work``), facts that wake a Work (``wake_unwaited``, wait delivery,
        input preparation, ``resettle_deferred``) and native executor settlement of
        delegation records.
        """
        values: dict[str, Any] = {"state": state, "reason": reason}
        decision = (
            json.loads(
                await session.scalar(
                    select(func.json_extract(work.c.checkpoint_json, "$.accepted_control")).where(
                        work.c.id == identity
                    )
                )
                or "{}"
            )
            if state != "running" and not resume_batch
            else {}
        )
        if decision.get("seen"):
            from yuki.runtime.foreground import close_seen

            await close_seen(session, identity, decision["seen"])
        if state == "suspended" and decision.get("action") == "pause":
            from yuki.runtime.work_management import pause_workers

            await pause_workers(session, identity, include_self=False)
            values["reason"] = "operator_paused"
        if goal is not None:
            values["goal"] = goal
        business_arrived = False
        draining = False
        if state in {"completed", "failed", "waiting_user", "waiting_external"}:
            mailbox = (
                await session.execute(
                    select(inputs.c.ready)
                    .where(
                        inputs.c.work_id == identity,
                        inputs.c.state.in_(("pending", "staged"))
                        if include_staged
                        else inputs.c.state == "pending",
                        true()
                        if reason == "work_input_preparing"
                        else self._business_input_clause(completing=state == "completed"),
                    )
                    .order_by(inputs.c.id)
                    .limit(1)
                )
            ).first()
            if mailbox is None and reason == "work_input_preparing":
                values.update(state="queued", reason="input_preparation_cleared")
                if exit_reason is not None:
                    exit_reason = "waiting_input"
            if mailbox is not None:
                business_arrived = True
                # Admitted input keeps a live owner. A failure is retained in
                # recovery facts but cannot strand input on a terminal Work.
                ready = bool(mailbox[0])
                values.update(
                    state="queued" if ready else "waiting_external",
                    reason="work_input_arrived" if ready else "work_input_preparing",
                )
                if exit_reason is not None:
                    exit_reason = "waiting_input" if ready else "waiting_external"
        if values["state"] == "completed":
            if await session.scalar(
                select(self._owned_execution_clause(identity, completing=True))
            ):
                draining = True
                values.update(
                    state="waiting_external",
                    reason="work_owned_execution_pending",
                )
                if exit_reason is not None:
                    exit_reason = "waiting_external"
        if (
            values["state"] in {"waiting_external", "waiting_user"}
            and not business_arrived
            and goal is None
        ):
            matched_signal = await session.scalar(
                select(inputs.c.id)
                .join(waits, inputs.c.source_key == "wait:" + waits.c.id)
                .join(work, work.c.id == waits.c.work_id)
                .where(
                    work.c.id == identity,
                    # A message-only wait of a root task is accepted as need_input.
                    waits.c.id
                    == func.json_extract(work.c.checkpoint_json, "$.accepted_control.wait_id"),
                    waits.c.status.in_(("delivered", "expired")),
                    inputs.c.work_id == identity,
                    inputs.c.state.in_(("pending", "staged")),
                    inputs.c.ready.is_(True),
                )
            )
            if matched_signal is not None:
                # Delivery can race the activation's earlier read. The original
                # one-shot signal, not every auxiliary notice, owns this wakeup.
                values.update(state="queued", reason="work_wait_delivered")
                if exit_reason is not None:
                    exit_reason = "waiting_input"
        if (
            values["state"] != "running"
            and not draining
            and not resume_batch
            # Preparation can finish just before settlement. In either order
            # the next activation reads the input before revising an active wait.
            and "work_input_preparing" not in (reason, values["reason"])
        ):
            # A wait remains the accepted decision while its original binding is
            # active. Settlement of this activation must not erase that decision
            # and let an unrelated activation finish the continuing goal.
            accepted = "$.accepted_control"
            checkpoint: Any = func.json_remove(work.c.checkpoint_json, accepted)
            if values["state"] == "completed":
                checkpoint = case(
                    (
                        func.json_type(work.c.checkpoint_json, f"{accepted}.result") == "text",
                        func.json_set(
                            checkpoint,
                            "$.sync_result",
                            func.json_extract(work.c.checkpoint_json, f"{accepted}.result"),
                        ),
                    ),
                    else_=checkpoint,
                )
            if values["state"] in {"failed", "waiting_user"}:
                checkpoint = case(
                    (
                        func.json_type(work.c.checkpoint_json, f"{accepted}.reason") == "text",
                        func.json_set(
                            checkpoint,
                            "$.reason",
                            func.json_extract(work.c.checkpoint_json, f"{accepted}.reason"),
                        ),
                    ),
                    else_=checkpoint,
                )
            if (
                values["state"] in {"waiting_external", "waiting_user"}
                and not business_arrived
                and goal is None
            ):
                checkpoint = case(
                    (
                        select(waits.c.id)
                        .where(
                            waits.c.id
                            == func.json_extract(work.c.checkpoint_json, f"{accepted}.wait_id"),
                            waits.c.work_id == work.c.id,
                            waits.c.status == "active",
                        )
                        .correlate(work)
                        .exists(),
                        work.c.checkpoint_json,
                    ),
                    else_=checkpoint,
                )
            values["checkpoint_json"] = checkpoint
        conditions = [
            work.c.id == identity,
            work.c.conversation_id == lease.conversation_id,
            work.c.generation == lease.generation,
            work.c.state.not_in(TERMINAL),
        ]
        if revision is not None:
            conditions.append(work.c.revision == revision)
        row = (
            (await session.execute(move_work(*conditions, **values).returning(work)))
            .mappings()
            .first()
        )
        if row is None:
            raise WorkConflict("work_revision_conflict")
        if row["state"] == "queued" and lease.work_id is None:
            commit_hints.mark_queued(session, lease.conversation_id)
        if row["state"] in {"failed", "cancelled"} and not business_arrived:
            from yuki.runtime.work_management import stop_owned_execution

            # Yuki's own failure is nobody's decision to stop what runs elsewhere.
            decided = row["state"] == "cancelled" or decision.get("action") == "fail"
            await stop_owned_execution(session, identity, reason, handed_out=decided)
        if recovery_detail is not None:
            detail = {**recovery_detail, "work_id": identity}
            if exit_reason is not None:
                detail["exit_reason"] = exit_reason
        elif exit_reason is not None:
            detail = dict(
                work_id=identity,
                activation_id=lease.owner,
                exit_reason=exit_reason,
                stage="activation",
                updated=time.time(),
                not_before=0,
            )
            if exit_reason in {"completed", "waiting_input", "waiting_external"}:
                detail.update(attempts=0, failure_json="{}")
        else:
            detail = None
        if detail is not None:
            await session.execute(
                insert(recovery)
                .values(**detail)
                .on_conflict_do_update(index_elements=[recovery.c.work_id], set_=detail)
            )
        if row["state"] in TERMINAL or goal is not None:
            await session.execute(
                update(waits)
                .where(waits.c.work_id == identity, waits.c.status == "active")
                .values(status="cancelled", updated=time.time())
            )
        if row["parent_work_id"] is not None and row["state"] != "running":
            # This activation no longer executes, whatever state it keeps: an
            # ancestor's completion deferred on it is decided again.
            await self.resettle_deferred(session, row["parent_work_id"])
        if row["state"] in TERMINAL and row["parent_work_id"] is not None:
            # Worker notifications already belong to their original scheduler.
            # Plain business children use the same persistent parent inbox.
            worker = await session.scalar(
                select(children.c.work_id).where(children.c.work_id == identity)
            )
            if worker is None:
                result = await session.scalar(
                    select(func.json_extract(work.c.checkpoint_json, "$.sync_result")).where(
                        work.c.id == identity
                    )
                )
                await deliver_notices(
                    session,
                    [
                        {
                            "conversation_id": row["conversation_id"],
                            "generation": row["generation"],
                            "source_key": f"work-result:{identity}:{row['revision']}",
                            "work_id": row["parent_work_id"],
                            "kind": "completion",
                            "payload_json": encode_json(
                                {
                                    "text": encode_json(
                                        {
                                            "work_id": identity,
                                            "state": row["state"],
                                            "reason": row["reason"],
                                            "result": result,
                                        }
                                    )
                                }
                            ),
                        }
                    ],
                    run_result=True,
                )
        return dict(row)

    async def accept_control(
        self, lease: WorkLease, identity: str, control: dict[str, Any] | None
    ) -> dict[str, Any]:
        """Persist, or retire, the one host-owned accepted lifecycle decision."""
        async with self.database.immediate_session() as session:
            await self._assert_lease(session, lease)
            readers = await work_readers(session, identity)
            result = await self.set_accepted_control(session, lease, identity, control)
            mark_works(session, readers)
            commit_hints.scope_commit(session)
            return result

    async def set_accepted_control(
        self,
        session: AsyncSession,
        lease: WorkLease,
        identity: str,
        control: dict[str, Any] | None,
    ) -> dict[str, Any]:
        path = "$.accepted_control"
        checkpoint = (
            func.json_set(work.c.checkpoint_json, path, func.json(encode_json(control)))
            if control is not None
            else func.json_remove(work.c.checkpoint_json, path)
        )
        row = (
            (
                await session.execute(
                    update(work)
                    .where(
                        work.c.id == identity,
                        work.c.conversation_id == lease.conversation_id,
                        work.c.generation == lease.generation,
                        work.c.state.not_in(TERMINAL),
                    )
                    .values(checkpoint_json=checkpoint, updated=time.time())
                    .returning(work)
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise WorkConflict("work_checkpoint_obsolete")
        return dict(row)

    async def checkpoint(
        self,
        lease: WorkLease,
        identity: str,
        payload: dict[str, Any] | None,
        *,
        models: int = 0,
        tools: int = 0,
        messages: int = 0,
    ) -> None:
        if min(models, tools, messages) < 0:
            raise ValueError("invalid_work_usage")
        serialized = encode_json(payload) if payload is not None else None
        replacement: Any = serialized
        if serialized is not None:
            for retained in ("context_note", "accepted_control"):
                path = f"$.{retained}"
                replacement = case(
                    (
                        func.json_type(work.c.checkpoint_json, path) == "object",
                        func.json_set(
                            replacement, path, func.json_extract(work.c.checkpoint_json, path)
                        ),
                    ),
                    else_=replacement,
                )
        async with self.database.immediate_session() as session:
            await self._assert_lease(session, lease)
            root, readers = await changed_cards(
                session,
                self.database.commit_hints,
                identity,
                budget=bool(models or tools),
                compare_move=payload is not None,
            )
            if models or tools:
                from yuki.runtime.work_budget import charge_root

                await charge_root(session, root, models=models, tools=tools)
            row = (
                await session.execute(
                    update(work)
                    .where(
                        work.c.id == identity,
                        work.c.conversation_id == lease.conversation_id,
                        work.c.generation == lease.generation,
                        work.c.state.not_in(TERMINAL),
                    )
                    .values(
                        checkpoint_json=func.json_remove(
                            replacement if serialized is not None else work.c.checkpoint_json,
                            "$.communication",
                        ),
                        updated=time.time(),
                        model_requests=work.c.model_requests + models,
                        tool_calls=work.c.tool_calls + tools,
                        sent_messages=work.c.sent_messages + messages,
                    )
                    .returning(work.c.id)
                )
            ).first()
            if row is None:
                raise WorkConflict("work_checkpoint_obsolete")
            for card in readers:
                # An omitted checkpoint retains the current move. A replacement may clear it.
                mark_card(
                    session,
                    card,
                    details_only=card.id != identity
                    or payload is None
                    or payload.get("move_id") == card.move_id,
                )
            commit_hints.scope_commit(session)

    async def patch_context_note(
        self,
        session: AsyncSession,
        lease: WorkLease,
        identity: str,
        note: dict[str, Any],
        encoded: str,
    ) -> dict[str, Any]:
        """CAS an optional note without altering task state, waiting or budget."""
        from yuki.execution_trace.db_models import ExecutionTraceStateModel
        from yuki.tool_results.artifacts import ToolArtifactRepository

        expected_revision = note["revision"] - 1
        handles = tuple(note["artifact_handles"])
        privacy = int(
            await session.scalar(
                select(ExecutionTraceStateModel.privacy_generation).where(
                    ExecutionTraceStateModel.id == 1
                )
            )
            or 0
        )
        if privacy != note["privacy_generation"]:
            raise WorkConflict("work_context_note_source_changed")
        if not await session.scalar(
            select(CanonicalConversationModel.id).where(
                CanonicalConversationModel.id == lease.conversation_id,
                CanonicalConversationModel.generation == lease.generation,
                CanonicalConversationModel.prompt_source_revision == note["source_revision"],
            )
        ):
            raise WorkConflict("work_context_note_source_changed")
        # Keep the write time outside the payload checked on same-call replay.
        saved_at = time.time()
        row = (
            (
                await session.execute(
                    update(work)
                    .where(
                        work.c.id == identity,
                        work.c.conversation_id == lease.conversation_id,
                        work.c.generation == lease.generation,
                        work.c.state.not_in(TERMINAL),
                        func.coalesce(
                            func.json_extract(work.c.checkpoint_json, "$.context_note.revision"),
                            0,
                        )
                        == expected_revision,
                    )
                    .values(
                        checkpoint_json=func.json_set(
                            work.c.checkpoint_json,
                            "$.context_note",
                            func.json(encoded),
                            "$.context_note.saved_at",
                            saved_at,
                        ),
                        updated=saved_at,
                    )
                    .returning(work)
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise WorkConflict("work_context_note_obsolete")
        await ToolArtifactRepository.add_refs(session, "work_note", identity, handles)
        from yuki.tool_results.schema import artifact_refs

        await session.execute(
            delete(artifact_refs).where(
                artifact_refs.c.owner_kind == "work_note",
                artifact_refs.c.owner_id == identity,
                artifact_refs.c.handle_id.not_in(handles),
            )
        )
        return dict(row)

    async def enqueue(  # noqa: C901
        self,
        conversation_id: str,
        generation: int,
        source_key: str,
        *,
        kind: str,
        event_id: int | None = None,
        work_id: str | None = None,
        ready: bool = True,
        foreground: bool = False,
        resume: tuple[WorkLease, dict[str, Any]] | None = None,
        resume_revision: int | None = None,
        payload: dict[str, Any] | None = None,
        prepared_payload: str | None = None,
        session: AsyncSession | None = None,
    ) -> int:
        """``resume_revision``: the revision the resumer read; moved since, nothing is written."""
        from yuki.runtime.execution_receipts import PROCESS_ID

        if not source_key or kind not in {"message", "completion", "control"}:
            raise ValueError("invalid_work_input")
        serialized = (
            prepared_payload
            if prepared_payload is not None
            else encode_json(resume[1] if resume else payload if payload is not None else {})
        )

        def matches(row: Any) -> bool:
            return (
                (payload is None and prepared_payload is None) or row["payload_json"] == serialized
            ) and all(
                row[key] == value
                for key, value in {
                    "conversation_id": conversation_id,
                    "generation": generation,
                    "kind": kind,
                    "event_id": event_id,
                    "work_id": work_id,
                }.items()
            )

        # Explicit resume also changes the Work state and retains its writer/CAS.
        if resume is None and session is None:
            async with self.database.read_session() as reader:
                existing_row = (
                    (await reader.execute(select(inputs).where(inputs.c.source_key == source_key)))
                    .mappings()
                    .first()
                )
                if existing_row is not None:
                    if not matches(existing_row):
                        raise WorkConflict("work_input_conflict")
                    return int(existing_row["id"])
        standalone = session is None
        transaction = (
            self.database.immediate_session()
            if session is None
            else optional_session(self.database, session, write=True)
        )
        async with transaction as session:
            await mark_input(
                session,
                work_id,
                conversation_id,
                standalone=standalone,
                foreground=foreground,
                resume=resume is not None,
            )
            if resume is not None:
                owned, _payload = resume
                await self._assert_lease(session, owned)
                if (
                    owned.work_id
                    or owned.conversation_id != conversation_id
                    or owned.generation != generation
                ):
                    raise WorkConflict("work_resume_scope_mismatch")
                if resume_revision is not None and resume_revision != await session.scalar(
                    select(work.c.revision).where(work.c.id == work_id)
                ):
                    raise ValueError("version_conflict")
            await session.execute(
                insert(inputs)
                .values(
                    conversation_id=conversation_id,
                    generation=generation,
                    source_key=source_key,
                    kind=kind,
                    event_id=event_id,
                    work_id=work_id,
                    ready=ready,
                    payload_json=serialized,
                    prepare_owner=None if ready else PROCESS_ID,
                    disposition="open" if foreground else None,
                    created=time.time(),
                )
                .on_conflict_do_nothing(index_elements=[inputs.c.source_key])
            )
            row = (
                (await session.execute(select(inputs).where(inputs.c.source_key == source_key)))
                .mappings()
                .one()
            )
            if not matches(row):
                raise WorkConflict("work_input_conflict")
            if resume is not None and row["payload_json"] != serialized:
                raise WorkConflict("work_input_conflict")
            if resume is not None and row["state"] == "pending":
                updated = await session.scalar(
                    move_work(
                        work.c.id == work_id,
                        work.c.conversation_id == conversation_id,
                        work.c.generation == generation,
                        work.c.state.not_in(("completed", "cancelled")),
                        func.json_extract(work.c.checkpoint_json, "$.archived").is_(None),
                        state="queued",
                        reason="explicit_resume",
                        checkpoint_json=func.json_remove(
                            work.c.checkpoint_json, "$.accepted_control"
                        ),
                    ).returning(work.c.id)
                )
                if updated is None:
                    raise WorkConflict("work_resume_obsolete")
                await session.execute(
                    update(waits)
                    .where(waits.c.work_id == work_id, waits.c.status == "active")
                    .values(status="cancelled", updated=time.time())
                )
            return int(row["id"])

    async def prepare_input(
        self,
        identity: int,
        payload: dict[str, Any],
        *,
        images: tuple[ChatImage, ...] = (),
        before_publish: Callable[[AsyncSession, int], Awaitable[None]] | None = None,
    ) -> bool:
        from yuki.runtime.work_media import externalize

        # A retry acknowledges the original durable input, never replaces it.
        if before_publish is None:
            async with self.database.read_session() as reader:
                if await reader.scalar(
                    select(inputs.c.ready).where(
                        inputs.c.id == identity,
                        inputs.c.state.in_(("pending", "staged", "consumed")),
                        inputs.c.ready.is_(True),
                    )
                ):
                    return True
        blobs: dict[str, bytes] = {}
        prepared = externalize({**payload, "images": [asdict(image) for image in images]}, blobs)
        serialized = encode_json(prepared)
        live_owner = (
            select(work.c.id)
            .join(
                CanonicalConversationModel,
                CanonicalConversationModel.id == work.c.conversation_id,
            )
            .where(
                work.c.id == inputs.c.work_id,
                work.c.generation == inputs.c.generation,
                work.c.conversation_id == inputs.c.conversation_id,
                work.c.state.not_in(TERMINAL),
                CanonicalConversationModel.generation == inputs.c.generation,
            )
            .exists()
        )
        async with self.database.immediate_session() as session:
            changed = (
                await session.execute(
                    update(inputs)
                    .where(
                        inputs.c.id == identity,
                        inputs.c.state == "pending",
                        inputs.c.ready.is_(False),
                        or_(inputs.c.work_id.is_(None), live_owner),
                    )
                    .values(payload_json=serialized, ready=True)
                    .returning(inputs.c.work_id)
                )
            ).first()
            if changed is None:
                # Still pending and unready here means its owner is no longer live
                # (it settled first, or the generation moved): nothing can publish
                # it, and the caller routes the message elsewhere. Settle it in
                # this writer instead of leaving it for repair to retry forever.
                await session.execute(
                    update(inputs)
                    .where(
                        inputs.c.id == identity,
                        inputs.c.state == "pending",
                        inputs.c.ready.is_(False),
                    )
                    .values(state="cancelled", payload_json="{}")
                )
                # A wakeup may already carry a ready control signal, or a retry
                # may arrive after the original input was staged/consumed.
                # Acknowledge that durable input without replacing its payload.
                ready = bool(
                    await session.scalar(
                        select(inputs.c.ready).where(
                            inputs.c.id == identity,
                            inputs.c.state.in_(("pending", "staged", "consumed")),
                            inputs.c.ready.is_(True),
                        )
                    )
                )
                if ready and before_publish is not None:
                    await before_publish(session, identity)
                return ready
            work_id = changed.work_id
            if before_publish is not None:
                await before_publish(session, identity)
            if blobs:
                if work_id is None:
                    raise WorkConflict("work_input_media_owner_missing")
                await session.execute(
                    insert(media).on_conflict_do_nothing(index_elements=[media.c.sha256]),
                    [{"sha256": digest, "content": data} for digest, data in blobs.items()],
                )
                await session.execute(
                    insert(media_refs).on_conflict_do_nothing(
                        index_elements=[media_refs.c.work_id, media_refs.c.sha256]
                    ),
                    [{"work_id": work_id, "sha256": digest} for digest in blobs],
                )
            await queue_work(
                session,
                work.c.id.in_(
                    select(inputs.c.work_id).where(
                        inputs.c.id == identity, inputs.c.ready.is_(True)
                    )
                ),
                work.c.state.in_(("waiting_external", "waiting_user")),
                reason="input_prepared",
            )
        return True

    async def input_images(self, item: dict[str, Any]) -> tuple[ChatImage, ...]:
        """Hydrate media owned by the original input, independent of its activation."""
        from yuki.runtime.work_media import hydrate, references

        payload = json.loads(item["payload_json"])
        encoded = payload.get("images", [])
        refs = references(encoded)
        if not refs:
            return tuple(ChatImage(**image) for image in encoded)
        async with self.database.read_session() as session:
            blobs = {
                row.sha256: bytes(row.content)
                for row in await session.execute(
                    select(media)
                    .join(media_refs, media_refs.c.sha256 == media.c.sha256)
                    .where(
                        media.c.sha256.in_(refs),
                        media_refs.c.work_id == item["work_id"],
                    )
                )
            }
        try:
            return tuple(ChatImage(**image) for image in hydrate(encoded, blobs))
        except (KeyError, ValueError) as exc:
            raise WorkConflict("work_input_media_missing") from exc

    async def pending(
        self, lease: WorkLease, *, limit: int = 8, work_id: str | None = None
    ) -> list[dict[str, Any]]:
        if lease.work_id and work_id not in {None, lease.work_id}:
            raise WorkConflict("worker_mail_not_owned")
        target = work_id or lease.work_id
        async with self.database.read_session() as session:
            rows = (
                (
                    await session.execute(
                        select(inputs)
                        .where(
                            inputs.c.conversation_id == lease.conversation_id,
                            inputs.c.generation == lease.generation,
                            inputs.c.state == "pending",
                            inputs.c.work_id == target
                            if target
                            else or_(
                                inputs.c.work_id.is_(None),
                                inputs.c.work_id.not_in(select(children.c.work_id)),
                            ),
                        )
                        .order_by(inputs.c.id)
                        .limit(min(32, max(1, limit)))
                    )
                )
                .mappings()
                .all()
            )
            return [dict(row) for row in rows]

    async def stage(self, lease: WorkLease, ids: list[int], attempt_id: str) -> None:
        if not ids or len(set(ids)) != len(ids) or len(ids) > 32:
            raise ValueError("invalid_work_input_batch")
        async with self.database.immediate_session() as session:
            await self._assert_lease(session, lease)
            rows = (
                await session.execute(
                    update(inputs)
                    .where(
                        inputs.c.id.in_(ids),
                        inputs.c.conversation_id == lease.conversation_id,
                        inputs.c.generation == lease.generation,
                        inputs.c.state == "pending",
                    )
                    .values(state="staged", attempt_id=attempt_id)
                    .returning(inputs.c.id)
                )
            ).all()
            if len(rows) != len(ids):
                raise WorkConflict("work_input_already_staged")
            # Mailbox transport state is private. The request reports disposition.
            notify_only(session, self.database.commit_hints.internal_commit)

    async def consume(
        self, lease: WorkLease, attempt_id: str, *, writer: AsyncSession | None = None
    ) -> None:
        async with optional_session(self.database, writer, write=True) as session:
            await self._assert_lease(session, lease)
            await session.execute(
                update(inputs)
                .where(
                    inputs.c.conversation_id == lease.conversation_id,
                    inputs.c.generation == lease.generation,
                    inputs.c.attempt_id == attempt_id,
                    inputs.c.state == "staged",
                )
                .values(state="consumed")
            )
            notify_only(session, self.database.commit_hints.internal_commit)

    async def cancel(
        self,
        conversation_id: str,
        *,
        generation: int | None = None,
        session: AsyncSession | None = None,
    ) -> None:
        """Hard boundary only; ordinary arrivals never revoke activation leases."""
        if session is None:
            async with self.database.immediate_session() as owned:
                await self.cancel(conversation_id, generation=generation, session=owned)
            return
        await self.cancel_in_session(session, conversation_id, generation=generation)

    @staticmethod
    async def cancel_in_session(
        session: AsyncSession,
        conversation_id: str,
        *,
        generation: int | None = None,
    ) -> None:
        values: dict[str, Any] = {
            "cancel_epoch": scope.c.cancel_epoch + 1,
            "fence": scope.c.fence + 1,
            "owner": None,
            "lease_until": 0,
        }
        if generation is not None:
            values["generation"] = generation
        # A direct turn can already have an accepted send before any Work
        # acquires this conversation. Its first hard cancellation is still real.
        boundary = insert(scope).from_select(
            ("conversation_id", "generation", "cancel_epoch", "fence"),
            select(
                CanonicalConversationModel.id,
                literal(generation)
                if generation is not None
                else CanonicalConversationModel.generation,
                literal(1),
                literal(1),
            ).where(CanonicalConversationModel.id == conversation_id),
        )
        await session.execute(
            boundary.on_conflict_do_update(index_elements=[scope.c.conversation_id], set_=values)
        )
        # Only the open Work this boundary cancels, read from the open-Work index;
        # finished Work and their workers keep their rows.
        cancelled = select(work.c.id).where(work.c.conversation_id == conversation_id, OPEN_WORK)
        await session.execute(
            update(children)
            .where(children.c.work_id.in_(cancelled))
            .values(owner=None, lease_until=0, cancel_epoch=children.c.cancel_epoch + 1)
        )
        await session.execute(
            move_work(
                work.c.id.in_(cancelled),
                state="cancelled",
                reason="hard_boundary",
                checkpoint_json=func.json_remove(work.c.checkpoint_json, "$.accepted_control"),
            )
        )
        await session.execute(
            update(inputs)
            .where(
                inputs.c.conversation_id == conversation_id,
                inputs.c.state.in_(("pending", "staged")),
            )
            .values(state="cancelled")
        )

    @staticmethod
    async def purge_scope(session: AsyncSession, conversation_id: str) -> None:
        """Remove a whole Conversation, including its foreground and lease."""
        identities = tuple(
            await session.scalars(
                select(work.c.id).where(work.c.conversation_id == conversation_id)
            )
        )
        await WorkRepository.purge_private_material(
            session,
            projection_ids=(conversation_id,),
            work_ids=identities,
            retired_scopes=(conversation_id,),
            input_ids=(),
        )

    @staticmethod
    async def purge_private_material(
        session: AsyncSession,
        *,
        projection_ids: tuple[str, ...],
        work_ids: tuple[str, ...],
        retired_scopes: tuple[str, ...],
        input_ids: tuple[int, ...],
    ) -> None:
        """Discard shared projections separately from their actual Work owners."""
        from yuki.conversation.observation_models import ContextObservationModel
        from yuki.runtime.protocol_erasure import release_private_refs
        from yuki.runtime.protocol_schema import refs as protocol_refs
        from yuki.tool_results.schema import artifact_refs

        identities = select(func.json_each(json.dumps(work_ids)).table_valued("value").c.value)
        observation_ids = select(ContextObservationModel.id).where(
            ContextObservationModel.conversation_id.in_(projection_ids)
        )
        await session.execute(
            delete(artifact_refs).where(
                (
                    artifact_refs.c.owner_kind.in_(("observation", "summary"))
                    & artifact_refs.c.owner_id.in_(observation_ids)
                )
                | (
                    (artifact_refs.c.owner_kind == "work_note")
                    & artifact_refs.c.owner_id.in_(identities)
                )
            )
        )
        await session.execute(
            delete(ContextObservationModel).where(
                ContextObservationModel.conversation_id.in_(projection_ids)
            )
        )
        await release_private_refs(session, protocol_refs.c.work_id.in_(identities))
        from yuki.persistence.models import ToolArtifactModel

        await session.execute(
            update(ToolArtifactModel)
            .where(ToolArtifactModel.work_id.in_(identities))
            .values(deleting=True)
        )
        await session.execute(delete(journal).where(journal.c.work_id.in_(identities)))
        await session.execute(delete(waits).where(waits.c.work_id.in_(identities)))
        await session.execute(delete(effects).where(effects.c.work_id.in_(identities)))
        await session.execute(
            delete(inputs).where(
                or_(
                    inputs.c.work_id.in_(identities),
                    inputs.c.conversation_id.in_(retired_scopes),
                    inputs.c.id.in_(
                        select(func.json_each(json.dumps(input_ids)).table_valued("value").c.value)
                    ),
                )
            )
        )
        await session.execute(delete(children).where(children.c.work_id.in_(identities)))
        # Owner tables that reference runtime_work with RESTRICT are retired in
        # this same privacy transaction first: a live Job is cancelled (never
        # left pending with a null link that would look like a new Job), then
        # dereferenced, so the Work rows can be removed.
        owner_jobs = _OWNER_JOBS
        await session.execute(
            update(owner_jobs)
            .where(
                owner_jobs.c.work_id.in_(identities),
                owner_jobs.c.status.in_(("pending", "processing")),
            )
            .values(status="cancelled", last_error_category="privacy_purged", lease_until=None)
        )
        await session.execute(
            update(owner_jobs).where(owner_jobs.c.work_id.in_(identities)).values(work_id=None)
        )
        await session.execute(
            update(work).where(work.c.id.in_(identities)).values(parent_work_id=None)
        )
        # Deleting the Work cascades its media references; only blobs they held can
        # become unreferenced here.
        held = list(
            await session.scalars(
                select(media_refs.c.sha256).where(media_refs.c.work_id.in_(identities)).distinct()
            )
        )
        await session.execute(delete(work).where(work.c.id.in_(identities)))
        await session.execute(
            delete(media).where(
                media.c.sha256.in_(
                    select(func.json_each(json.dumps(held)).table_valued("value").c.value)
                ),
                media.c.sha256.not_in(select(media_refs.c.sha256)),
            )
        )
        await session.execute(delete(scope).where(scope.c.conversation_id.in_(retired_scopes)))

    async def confirm_child_completion(self, request_id: str) -> bool:
        """Confirm the original model's receipt and retire only its duplicate wakeup."""
        from yuki.sandbox.db_models import SandboxTaskContinuationModel, SandboxTaskRunModel

        # Empty/repeated confirmations need no writer. This indexed candidate
        # read only avoids work; the transaction below rechecks every authority.
        matching_input = (
            select(inputs.c.id)
            .where(
                inputs.c.source_key == f"completion:{request_id}",
                inputs.c.kind == "completion",
                inputs.c.state == "pending",
            )
            .exists()
        )
        async with self.database.read_session() as reader:
            candidate = (
                await reader.execute(
                    select(
                        SandboxTaskRunModel.request_id,
                        SandboxTaskRunModel.run_id,
                        SandboxTaskRunModel.source_json,
                        SandboxTaskRunModel.completion_json,
                        SandboxTaskRunModel.source_conversation_id,
                    )
                    .join(
                        SandboxTaskContinuationModel,
                        SandboxTaskContinuationModel.request_id == SandboxTaskRunModel.request_id,
                    )
                    .where(
                        SandboxTaskRunModel.request_id == request_id,
                        SandboxTaskRunModel.status == "completed",
                        SandboxTaskRunModel.run_id.is_not(None),
                        or_(
                            SandboxTaskContinuationModel.state == "ready",
                            and_(
                                SandboxTaskContinuationModel.state == "observed",
                                or_(
                                    SandboxTaskContinuationModel.reason
                                    == "forwarded_to_parent_work",
                                    and_(
                                        SandboxTaskContinuationModel.reason
                                        == "original_turn_observed",
                                        matching_input,
                                    ),
                                ),
                            ),
                        ),
                    )
                )
            ).first()
        if candidate is None:
            return False
        source = json.loads(candidate.source_json)
        completion = json.loads(candidate.completion_json or "{}")
        if (
            not isinstance(source, dict)
            or not isinstance(completion, dict)
            or completion.get("run_id") != candidate.run_id
            or completion.get("pending") is not False
            or completion.get("status") not in {"succeeded", "failed", "cancelled"}
        ):
            return False
        async with self.database.immediate_session() as session:
            task = await session.get(SandboxTaskRunModel, request_id)
            receipt = await session.get(SandboxTaskContinuationModel, request_id)
            if (
                task is None
                or receipt is None
                or task.status != "completed"
                or not task.run_id
                or receipt.state not in {"ready", "observed"}
                or (
                    receipt.state == "observed"
                    and receipt.reason not in {"forwarded_to_parent_work", "original_turn_observed"}
                )
            ):
                return False
            if (
                task.run_id != candidate.run_id
                or task.source_json != candidate.source_json
                or task.completion_json != candidate.completion_json
                or task.source_conversation_id != candidate.source_conversation_id
            ):
                return False
            parent_id = source.get("work_id")
            parent = None
            if parent_id:
                parent = (
                    (await session.execute(select(work).where(work.c.id == parent_id)))
                    .mappings()
                    .first()
                )
                if (
                    parent is None
                    or source.get("conversation_id") != task.source_conversation_id
                    or task.source_conversation_id != parent["conversation_id"]
                    or type(source.get("generation")) is not int
                    or source["generation"] != parent["generation"]
                ):
                    return False
            changed = receipt.state != "observed" or receipt.reason != "original_turn_observed"
            if changed:
                receipt.state, receipt.reason = "observed", "original_turn_observed"
                receipt.updated_at = datetime.now(UTC)
            if parent is not None:
                # A fast command may have been forwarded before the original
                # response consumed its tool result. Keep unseen/staged inputs
                # and every other source; only this confirmed wakeup is redundant.
                cancelled = await session.execute(
                    update(inputs)
                    .where(
                        inputs.c.source_key == f"completion:{request_id}",
                        inputs.c.work_id == parent["id"],
                        inputs.c.conversation_id == parent["conversation_id"],
                        inputs.c.generation == parent["generation"],
                        inputs.c.kind == "completion",
                        inputs.c.state == "pending",
                    )
                    .values(state="cancelled")
                    .returning(inputs.c.id)
                )
                changed = cancelled.scalar_one_or_none() is not None or changed
            return changed

    async def route_child_completion(self, request_id: str) -> None:
        """Atomically hand a child receipt to its parent, or retire an unparented receipt."""
        from datetime import UTC, datetime

        from yuki.sandbox.db_models import SandboxTaskContinuationModel, SandboxTaskRunModel

        async with self.database.read_session() as reader:
            prepared = (
                await reader.execute(
                    select(
                        SandboxTaskRunModel.run_id,
                        SandboxTaskRunModel.source_json,
                        SandboxTaskRunModel.completion_json,
                        SandboxTaskRunModel.source_conversation_id,
                    ).where(SandboxTaskRunModel.request_id == request_id)
                )
            ).first()
        if prepared is None:
            return
        source = json.loads(prepared.source_json)
        completion = json.loads(prepared.completion_json or "{}")
        payload_json = encode_json(
            {
                "text": json.dumps(
                    {
                        "kind": "external_agent_completion"
                        if completion.get("kind") == "external_agent"
                        else "sandbox_completion",
                        "request_id": request_id,
                        "run_id": prepared.run_id,
                        "status": completion.get("operation_status", completion.get("status")),
                        **{
                            name: completion[name]
                            for name in (
                                "operation_status",
                                "native_status",
                                "native_pending",
                                "operation_id",
                                "instance_id",
                                "session_id",
                                "execution_id",
                            )
                            if name in completion
                        },
                        "pending": False,
                        "exit_code": completion.get("exit_code"),
                        "detail": (
                            "通过原工具查询原 run_id 或 request_id 的回执与产物，不能重跑原操作。"
                        ),
                    },
                    ensure_ascii=False,
                )
            }
        )
        async with self.database.immediate_session() as session:
            task = await session.get(SandboxTaskRunModel, request_id)
            receipt = await session.get(SandboxTaskContinuationModel, request_id)
            if task is None or receipt is None or receipt.state != "ready":
                return
            if (
                task.run_id != prepared.run_id
                or task.source_json != prepared.source_json
                or task.completion_json != prepared.completion_json
                or task.source_conversation_id != prepared.source_conversation_id
            ):
                return
            if not source.get("work_id"):
                receipt.state, receipt.reason = "blocked", "legacy_continuation_retired"
                receipt.updated_at = datetime.now(UTC)
                return
            parent = (
                (await session.execute(select(work).where(work.c.id == source.get("work_id"))))
                .mappings()
                .first()
            )
            if parent is None or parent["state"] in TERMINAL:
                receipt.state, receipt.reason = "blocked", "work_terminal_or_deleted"
                return
            from yuki.runtime.subagent_schema import children

            if (
                await session.scalar(
                    select(children.c.executor_json).where(children.c.work_id == parent["id"])
                )
                is not None
            ):
                # A delegation or observation record owns this run: its settlement is
                # the record's own (no Yuki loop reads a completion input there).
                receipt.state, receipt.reason = "observed", "settled_by_native_executor_record"
                receipt.updated_at = datetime.now(UTC)
                return
            if (
                task.source_conversation_id != parent["conversation_id"]
                or source.get("generation") != parent["generation"]
            ):
                raise WorkConflict("work_child_source_mismatch")
            await deliver_notices(
                session,
                [
                    {
                        "conversation_id": parent["conversation_id"],
                        "generation": parent["generation"],
                        "source_key": f"completion:{request_id}",
                        "work_id": parent["id"],
                        "kind": "completion",
                        "payload_json": payload_json,
                    }
                ],
            )
            receipt.state, receipt.reason = "observed", "forwarded_to_parent_work"
            receipt.updated_at = datetime.now(UTC)

    async def completed_children(
        self,
        lease: WorkLease,
        work_id: str,
        run_ids: list[str],
        *,
        request_ids: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Read only terminal host receipts belonging to this fenced parent."""
        from yuki.runtime.effect_outcomes import execution_finished
        from yuki.sandbox.db_models import SandboxTaskRunModel

        request_ids = request_ids or []
        if not run_ids and not request_ids:
            return []
        identities = []
        if run_ids:
            identities.append(SandboxTaskRunModel.run_id.in_(run_ids[:32]))
        if request_ids:
            identities.append(SandboxTaskRunModel.request_id.in_(request_ids[:32]))
        source_fields = ("work_id", "conversation_id", "generation")
        completion_fields = (
            "run_id",
            "status",
            "operation_status",
            "native_status",
            "native_pending",
            "executed",
            "pending",
            "uncertain",
            "exit_code",
            "error",
            "artifact_id",
            "artifacts",
        )
        async with self.database.read_session() as session:
            if (
                await session.scalar(
                    select(self._lease_table(lease).c.fence).where(self._fence(lease))
                )
                is None
            ):
                raise WorkConflict("work_activation_obsolete")
            rows = await session.execute(
                select(
                    SandboxTaskRunModel.request_id,
                    SandboxTaskRunModel.run_id,
                    func.json_extract(
                        SandboxTaskRunModel.progress_json, "$.terminal_on_finish"
                    ).label("terminal_on_finish"),
                    func.json_extract(
                        SandboxTaskRunModel.source_json,
                        *(f"$.{field}" for field in source_fields),
                    ).label("source"),
                    func.json_extract(
                        SandboxTaskRunModel.completion_json,
                        *(f"$.{field}" for field in completion_fields),
                    ).label("completion"),
                )
                .where(
                    SandboxTaskRunModel.source_conversation_id == lease.conversation_id,
                    or_(*identities),
                    SandboxTaskRunModel.completion_json.is_not(None),
                )
                .order_by(SandboxTaskRunModel.request_id)
                .limit(64)
            )
            results = []
            for row in rows:
                source = dict(zip(source_fields, json.loads(row.source), strict=True))
                if (
                    source.get("work_id") != work_id
                    or source.get("conversation_id") != lease.conversation_id
                    or type(source.get("generation")) is not int
                    or source["generation"] != lease.generation
                ):
                    continue
                value = {
                    key: value
                    for key, value in zip(
                        completion_fields, json.loads(row.completion), strict=True
                    )
                    if value is not None
                }
                if (
                    not isinstance(row.run_id, str)
                    or value.get("run_id") != row.run_id
                    or not execution_finished(value)
                ):
                    continue
                results.append(
                    {
                        "run_id": row.run_id,
                        "request_id": row.request_id,
                        "pending": False,
                        **(
                            {"terminal_on_finish": row.terminal_on_finish}
                            if row.terminal_on_finish in ("keep", "close")
                            else {}
                        ),
                        **{
                            key: value[key]
                            for key in (
                                "status",
                                "operation_status",
                                "native_status",
                                "native_pending",
                                "executed",
                                "exit_code",
                                "error",
                                "artifact_id",
                                "artifacts",
                            )
                            if key in value
                        },
                        **(
                            {"status": "detached"}
                            if value.get("operation_status") == "detached"
                            else {}
                        ),
                    }
                )
            return results

    async def repair_abandoned_inputs(self, process_id: str) -> None:  # noqa: C901
        from yuki.conversation.ordinary_admission import (
            OrdinaryAdmissionConflict,
            OrdinaryAdmissionDuplicate,
            OrdinaryAdmissionRepository,
            PreparedOrdinaryAdmission,
            identity_allowed_condition,
        )
        from yuki.persistence.models import ChatEventModel
        from yuki.persistence.repository_helpers import _event_record

        async with self.database.read_session() as reader:
            rows = (
                (
                    await reader.execute(
                        select(inputs)
                        .where(
                            inputs.c.state == "pending",
                            inputs.c.ready.is_(False),
                            inputs.c.prepare_owner != process_id,
                        )
                        .order_by(inputs.c.id)
                        .limit(128)
                    )
                )
                .mappings()
                .all()
            )
            prepared: list[tuple[int, dict[str, Any] | None, PreparedOrdinaryAdmission | None]] = []
            for row in rows:
                admission = None
                payload = json.loads(row["payload_json"])
                if row["kind"] == "message" and row["event_id"] is not None:
                    event = await reader.scalar(
                        select(ChatEventModel)
                        .join(
                            CanonicalConversationModel,
                            CanonicalConversationModel.id
                            == ChatEventModel.canonical_conversation_id,
                        )
                        .where(
                            ChatEventModel.id == row["event_id"],
                            ChatEventModel.canonical_conversation_id == row["conversation_id"],
                            ChatEventModel.suppression_status == "keeper",
                            CanonicalConversationModel.generation == row["generation"],
                            ChatEventModel.id > CanonicalConversationModel.starts_after_event_id,
                            identity_allowed_condition(),
                        )
                    )
                    if event is None:
                        prepared.append((row["id"], None, None))
                        continue
                    event_record = _event_record(event)
                    try:
                        admission = OrdinaryAdmissionRepository.prepare(
                            event_record, row["generation"], 0
                        )
                    except OrdinaryAdmissionConflict:
                        prepared.append((row["id"], None, None))
                        continue
                    payload = {
                        "text": "[输入准备因重启中断；附件尚未读取，按 event_id 查询原消息]\n"
                        + event.content
                    }
                elif row["kind"] == "message" and not payload:
                    prepared.append((row["id"], None, None))
                    continue
                prepared.append((row["id"], payload, admission))
        admissions = OrdinaryAdmissionRepository(self.database)
        for identity, payload, admission in prepared:
            if payload is None:
                await self.discard_input(identity)
                continue
            try:
                await self.prepare_input(
                    identity,
                    payload,
                    before_publish=admissions.publisher(admission) if admission else None,
                )
            except OrdinaryAdmissionDuplicate as exc:
                if write_failure_committed(exc) is not False:
                    raise
                # The original publisher may have won; never alter a ready receipt.
                await self.discard_input(identity)
            except OrdinaryAdmissionConflict as exc:
                if write_failure_committed(exc) is not False:
                    raise
                # A derived source may have changed while preparing. Re-read next
                # maintenance pass; true source withdrawal is checked by that reader.
                continue

    async def reclaim_unreferenced_media(self) -> None:
        """Collect unreferenced transient media without deleting execution receipts."""
        from yuki.runtime.subagent_schema import media, media_refs

        async with self.database.read_session() as reader:
            orphaned = list(
                await reader.scalars(
                    select(media.c.sha256)
                    .where(
                        ~select(media_refs.c.sha256)
                        .where(media_refs.c.sha256 == media.c.sha256)
                        .exists()
                    )
                    .limit(64)
                )
            )
        if not orphaned:
            return
        async with self.database.immediate_session() as writer:
            await writer.execute(
                delete(media).where(
                    media.c.sha256.in_(orphaned),
                    media.c.sha256.not_in(select(media_refs.c.sha256)),
                )
            )

    async def discard_input(self, identity: int) -> None:
        async with self.database.immediate_session() as session:
            changed = (
                await session.execute(
                    update(inputs)
                    .where(
                        inputs.c.id == identity,
                        inputs.c.state == "pending",
                        inputs.c.ready.is_(False),
                    )
                    .values(
                        state="cancelled",
                        payload_json="{}",
                        disposition=case(
                            (inputs.c.disposition == "open", "withdrawn"),
                            else_=inputs.c.disposition,
                        ),
                    )
                    .returning(inputs.c.work_id, inputs.c.conversation_id, inputs.c.disposition)
                )
            ).first()
            if changed is not None and changed.disposition == "withdrawn":
                commit_hints.mark_change(session, "delivery", conversation=changed.conversation_id)
            if changed is None or changed.work_id is None:
                return
            await queue_work(
                session,
                work.c.id == changed.work_id,
                work.c.state == "waiting_external",
                work.c.reason == "work_input_preparing",
                reason="input_preparation_cleared",
            )

    async def prepare_effect(
        self,
        lease: WorkLease,
        identity: str,
        key: str,
        kind: str,
        *,
        outcome: dict[str, Any] | None = None,
        invocation: dict[str, Any] | None = None,
    ) -> bool:
        """False means an intent already exists, not that it is safe to send again."""
        now = time.time()
        receipt = encode_json(
            {
                **({"outcome": outcome} if outcome is not None else {}),
                **({"invocation": invocation} if invocation is not None else {}),
            }
        )
        async with self.database.immediate_session() as session:
            await self._assert_lease(session, lease)
            personal = bool(self.database.commit_hints.subscribers)
            query = work_access_rows() if personal else select(work.c.id)
            row = (
                await session.execute(
                    query.where(
                        work.c.id == identity,
                        work.c.conversation_id == lease.conversation_id,
                        work.c.generation == lease.generation,
                        work.c.state.not_in(TERMINAL),
                    )
                )
            ).first()
            if row is None:
                raise WorkConflict("work_effect_obsolete")
            inserted = (
                await session.execute(
                    insert(effects)
                    .values(
                        effect_key=key,
                        work_id=identity,
                        kind=kind,
                        state="prepared",
                        receipt_json=receipt,
                        created=now,
                        updated=now,
                    )
                    .on_conflict_do_nothing(index_elements=[effects.c.effect_key])
                    .returning(effects.c.effect_key)
                )
            ).first()
            if inserted is not None:
                if personal:
                    mark_effect(session, [row], identity, kind, inserted=True, updated=now)
                    commit_hints.scope_commit(session)
                else:
                    notify_only(session, self.database.commit_hints.publish_personal)
            return inserted is not None

    async def undispatched_intent(self, identity: str, key: str) -> bool:
        return await self.invocation_state(identity, key) == "undispatched"

    async def invocation_state(
        self, identity: str, key: str, expected: dict[str, Any] | None = None
    ) -> Literal["missing", "undispatched", "recorded"]:
        """Read the original intent and its conflict fingerprint on one snapshot."""
        async with self.database.read_session() as reader:
            row = (
                await reader.execute(
                    select(effects.c.work_id, effects.c.state, effects.c.receipt_json).where(
                        effects.c.effect_key == key
                    )
                )
            ).first()
        if row is None:
            return "missing"
        if row.work_id != identity:
            if expected is not None:
                raise WorkConflict("invocation_owner_conflict")
            return "missing"
        previous = json.loads(row.receipt_json).get("invocation")
        if previous is None:
            return "recorded"  # Never assign metadata to historical receipts.
        if expected is not None:
            mutable = {"dispatch_started", "budget_admitted", "revision", "original_domain_ref"}
            if any(previous.get(k) != v for k, v in expected.items() if k not in mutable):
                raise WorkConflict("invocation_content_conflict")
        if (
            row.state == "prepared"
            and previous.get("version") == 1
            and previous.get("dispatch_started") is False
        ):
            return "undispatched"
        return "recorded"

    def _interrupting_input_clause(self, tool: str, outcome: dict[str, Any]) -> ColumnElement[bool]:
        # A wait should see a pending direct request, but an existing completion
        # must not prevent registering the wait that consumes it.
        foreground = inputs.c.disposition == "open"
        if tool == "wait":
            return foreground
        # A temporary aside does not invalidate a read. New business inputs
        # and the separate ordinary turn boundary still take precedence.
        business = self._business_input_clause()
        if tool == "send" or outcome.get("side_effecting") is not False:
            return or_(foreground, business)
        return business

    async def admit_dispatch(
        self,
        lease: WorkLease,
        identity: str,
        key: str,
        *,
        charge: bool = True,
        response_key: str | None = None,
        answer: dict[str, Any] | None = None,
        presented: tuple[int, ...] = (),
        arguments: str | None = None,
    ) -> bool:
        """T2: one dispatch marker and all root/run usage commit together.

        ``charge=False`` is for lifecycle controls and local artifact readback.
        They still publish the same dispatch marker and original receipt.
        ``arguments`` is given for business calls; one that an open aside would
        interrupt also records which shown asides were open when it started.
        """
        async with self.database.read_session() as reader:
            original = (
                (
                    await reader.execute(
                        select(effects).where(
                            effects.c.effect_key == key, effects.c.work_id == identity
                        )
                    )
                )
                .mappings()
                .first()
            )
        if original is None:
            raise WorkConflict("invocation_intent_missing")
        receipt = json.loads(original["receipt_json"])
        invocation = receipt.get("invocation")
        if not isinstance(invocation, dict) or invocation.get("version") != 1:
            raise WorkConflict("invocation_metadata_missing")
        if invocation.get("dispatch_started") or original["state"] != "prepared":
            return False
        receipt["invocation"] = {
            **invocation,
            "dispatch_started": True,
            "budget_admitted": charge,
            "revision": invocation["revision"] + 1,
        }
        serialized = encode_json(receipt)
        from yuki.runtime.work_budget import charge_root

        async with self.database.immediate_session() as writer:
            await self._assert_lease(writer, lease)
            from yuki.runtime.foreground import attribute_dispatch, bind_answer, check_dispatch

            if response_key is not None:
                pending = select(inputs.c.id).where(
                    inputs.c.conversation_id == lease.conversation_id,
                    inputs.c.work_id == identity,
                    inputs.c.state == "pending",
                    self._interrupting_input_clause(
                        invocation["tool_id"], receipt.get("outcome", {})
                    ),
                )
                await check_dispatch(writer, response_key, pending)
            root, readers = await changed_cards(
                writer,
                self.database.commit_hints,
                identity,
                budget=charge,
                receipt=answer is not None and answer.get("reply_to") is not None,
            )
            effect_updated = time.time()
            changed = await writer.scalar(
                update(effects)
                .where(
                    effects.c.effect_key == key,
                    effects.c.work_id == identity,
                    effects.c.state == "prepared",
                    effects.c.receipt_json == original["receipt_json"],
                )
                .values(receipt_json=serialized, updated=effect_updated)
                .returning(effects.c.effect_key)
            )
            if changed is None:
                return False
            if (
                presented
                and arguments is not None
                and (
                    invocation["tool_id"] == "send"
                    or receipt.get("outcome", {}).get("side_effecting") is not False
                )
            ):
                await attribute_dispatch(writer, identity, key, arguments, presented)
            if answer is not None:
                await bind_answer(writer, identity, key, answer, presented)
            mark_effect(
                writer, readers, identity, original["kind"], inserted=False, updated=effect_updated
            )
            commit_hints.scope_commit(writer)
            if not charge:
                return True
            await charge_root(writer, root, models=0, tools=1)
            updated = await writer.scalar(
                update(work)
                .where(
                    work.c.id == identity,
                    work.c.conversation_id == lease.conversation_id,
                    work.c.generation == lease.generation,
                    work.c.state.not_in(TERMINAL),
                )
                .values(tool_calls=work.c.tool_calls + 1, updated=time.time())
                .returning(work.c.id)
            )
            if updated is None:
                raise WorkConflict("work_effect_obsolete")
        return True

    @staticmethod
    async def bind_domain_receipt(
        writer: AsyncSession, identity: str, key: str, reference: str
    ) -> None:
        """Bind the original domain intent before dispatch, in its prepare transaction."""
        if not reference or len(reference) > 256:
            raise WorkConflict("effect_domain_reference_invalid")
        prior = func.json_extract(effects.c.receipt_json, "$.invocation.original_domain_ref")
        changed = await writer.scalar(
            update(effects)
            .where(
                effects.c.effect_key == key,
                effects.c.work_id == identity,
                effects.c.work_id.in_(
                    select(work.c.id).where(
                        work.c.id == identity,
                        work.c.state.not_in(TERMINAL),
                        work.c.generation
                        == select(CanonicalConversationModel.generation)
                        .where(CanonicalConversationModel.id == work.c.conversation_id)
                        .scalar_subquery(),
                    )
                ),
                func.json_extract(effects.c.receipt_json, "$.invocation.version") == 1,
                func.json_extract(effects.c.receipt_json, "$.invocation.dispatch_started") == 1,
                # Erasure may retire this exact pending call after dispatch
                # preparation began. Do not bind new arguments from it after
                # that point. Existing physical receipts still settle by ID.
                or_(
                    prior == reference,
                    and_(
                        prior.is_(None),
                        ~select(journal.c.work_id)
                        .where(
                            journal.c.work_id == identity,
                            func.json_extract(journal.c.payload_json, "$.format")
                            == "source_changed",
                        )
                        .exists(),
                    ),
                ),
            )
            .values(
                receipt_json=func.json_set(
                    effects.c.receipt_json,
                    "$.invocation.original_domain_ref",
                    reference,
                    "$.invocation.revision",
                    func.json_extract(effects.c.receipt_json, "$.invocation.revision") + 1,
                ),
                updated=time.time(),
            )
            .returning(effects.c.effect_key)
        )
        if changed is None:
            raise WorkConflict("effect_domain_reference_conflict")

    @staticmethod
    def _effect_scope(identity: str) -> Any:
        from yuki.runtime.work_tree import descendants

        return effects.c.work_id.in_(descendants(identity, include_self=True))

    async def effect_evidence(
        self,
        lease: WorkLease,
        identity: str,
        *,
        only_unresolved: bool = False,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """Exact durable facts; callers must not use a presentation page as completeness."""
        async with self.database.read_session() as reader:
            await self._assert_lease_readonly(reader, lease)
            return await self._read_effect_evidence(
                reader, identity, only_unresolved=only_unresolved, limit=limit
            )

    async def effect_window(
        self, lease: WorkLease, identity: str, *, limit: int
    ) -> tuple[list[dict[str, Any]], set[str]]:
        """Read recent and unresolved facts at the same point in a child's settlement."""
        async with self.database.read_session() as reader:
            await self._assert_lease_readonly(reader, lease)
            recent = await self._read_effect_evidence(reader, identity, limit=limit)
            unresolved = await self._read_effect_evidence(reader, identity, only_unresolved=True)
        window = {item["effect_key"]: item for item in recent}
        pending = {item["effect_key"]: item for item in unresolved}
        window.update(pending)
        return list(window.values()), set(pending)

    async def _read_effect_evidence(
        self,
        reader: AsyncSession,
        identity: str,
        *,
        only_unresolved: bool = False,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        from yuki.runtime.effect_outcomes import historical_evidence

        scope = [self._effect_scope(identity)]
        if only_unresolved:
            scope.append(UNRESOLVED_EFFECT)
        facts = select(
            effects.c.effect_key,
            effects.c.work_id,
            effects.c.state,
            effects.c.kind,
            effects.c.receipt_json,
            effects.c.created,
            effects.c.updated,
        )
        newest = (effects.c.updated.desc(), effects.c.effect_key.desc())
        result: list[dict[str, Any]] = []
        cursor = ""
        while True:
            if limit is not None:
                # Rank keys on the covering index; read only the ranked receipts.
                ranked = (
                    select(effects.c.effect_key)
                    .where(*scope)
                    .order_by(*newest)
                    .limit(limit)
                    .correlate(None)
                )
                query = facts.where(effects.c.effect_key.in_(ranked)).order_by(*newest)
            else:
                query = (
                    facts.where(*scope, effects.c.effect_key > cursor)
                    .order_by(effects.c.effect_key)
                    .limit(128)
                )
            rows = (await reader.execute(query)).mappings().all()
            if not rows:
                break
            for row in rows:
                outcome = historical_evidence(
                    json.loads(row["receipt_json"]), state=row["state"], kind=row["kind"]
                )
                # The row's own times: when the call was registered and last changed.
                outcome.update(
                    effect_key=row["effect_key"],
                    work_id=row["work_id"],
                    created=view_moment(row["created"]),
                    updated=view_moment(row["updated"]),
                )
                result.append(outcome)
            cursor = rows[-1]["effect_key"]
            if limit is not None:
                break
        return result

    async def resolve_terminal_receipt(
        self, run_id: str | None, *, request_id: str | None = None
    ) -> None:
        """Settle a command that can outlive its Work from the Host's original receipt."""
        from yuki.capabilities.results import normalize_legacy_result
        from yuki.runtime.effect_outcomes import execution_evidence, execution_finished
        from yuki.sandbox.db_models import SandboxTaskRunModel as task

        registered = and_(
            task.run_id == run_id if run_id is not None else task.request_id == request_id,
            task.status == "completed",
            func.json_extract(task.progress_json, "$.terminal_on_finish").in_(("keep", "close")),
            func.json_extract(task.source_json, "$.work_id") == work.c.id,
            task.source_conversation_id == work.c.conversation_id,
            func.json_extract(task.source_json, "$.conversation_id") == work.c.conversation_id,
            func.json_extract(task.source_json, "$.generation") == work.c.generation,
        )
        async with self.database.read_session() as reader:
            row = (
                await reader.execute(
                    select(
                        work.c.id,
                        task.run_id,
                        task.request_id,
                        task.source_json,
                        task.completion_json,
                    ).where(registered)
                )
            ).first()
        if row is None or row.run_id is None:
            return
        result = json.loads(row.completion_json)
        if result.get("run_id") != row.run_id or not execution_finished(result):
            return
        receipt = normalize_legacy_result(
            {"ok": True, "data": result}, provider_id="core", tool_name="read_command"
        )
        await self._resolve_run_effects(
            row.id,
            row.run_id,
            execution_evidence(receipt, tool="read_command", side_effecting=False),
            request_id=row.request_id,
            owned=and_(
                registered,
                task.request_id == row.request_id,
                task.run_id == row.run_id,
                task.source_json == row.source_json,
                task.completion_json == row.completion_json,
            ),
        )

    async def resolve_run_effects(
        self,
        lease: WorkLease,
        identity: str,
        run_id: str,
        outcome: dict[str, Any],
        *,
        effect_key: str | None = None,
        request_id: str | None = None,
    ) -> None:
        """Use an owned run receipt; preserve every original invocation and its mutating role."""
        from yuki.runtime.effect_outcomes import execution_finished

        if not execution_finished(outcome) or outcome.get("run_id") != run_id:
            return
        if effect_key is not None and (
            request_id is None or outcome.get("request_id") != request_id
        ):
            return
        if lease.work_id is not None and identity != lease.work_id:
            raise WorkConflict("work_effect_obsolete")
        owned = and_(
            work.c.id == identity,
            work.c.conversation_id == lease.conversation_id,
            work.c.generation == lease.generation,
        )
        await self._resolve_run_effects(
            identity,
            run_id,
            outcome,
            owned=owned,
            lease=lease,
            effect_key=effect_key,
            request_id=request_id,
        )

    async def _resolve_run_effects(  # noqa: C901, PLR0912
        self,
        identity: str,
        run_id: str,
        outcome: dict[str, Any],
        *,
        owned: ColumnElement[bool],
        lease: WorkLease | None = None,
        effect_key: str | None = None,
        request_id: str | None = None,
    ) -> None:
        from yuki.capabilities.executions import is_execution
        from yuki.runtime.effect_outcomes import recorded_tool

        # A terminal child's late receipt is still an issued execution fact.
        # Resolving it neither revives that Work nor grants another dispatch.
        target = (
            and_(effects.c.effect_key == effect_key, effects.c.state == "accepted")
            if effect_key is not None
            else func.json_extract(effects.c.receipt_json, literal_column("'$.outcome.run_id'"))
            == run_id
        )
        prepared: list[tuple[str, str, str]] = []
        cursor = ""
        async with self.database.read_session() as reader:
            if lease is not None:
                await self._assert_lease_readonly(reader, lease)
                if await reader.scalar(select(work.c.id).where(owned)) is None:
                    raise WorkConflict("work_effect_obsolete")
            while True:
                page = select(effects.c.effect_key, effects.c.receipt_json).where(
                    effects.c.work_id == identity,
                    lifecycle_role_clause(),
                    effects.c.effect_key > cursor,
                )
                matched = page.where(target)
                # A lost admission reply can leave the launch keyed only by
                # request while later controls already know the run. Select
                # both disjoint sets via their work_run_id / work_uncertain
                # indexes and settle them in the same receipt pass.
                if lease is None:
                    receipt_json = effects.c.receipt_json
                    unbound = page.where(
                        func.json_extract(receipt_json, literal_column("'$.outcome.uncertain'"))
                        == 1,
                        func.json_extract(receipt_json, "$.outcome.run_id").is_(None),
                        func.json_extract(receipt_json, "$.outcome.request_id") == request_id,
                        func.json_extract(receipt_json, "$.outcome.tool") == "run_command",
                        effects.c.state == "accepted",
                    )
                rows = (
                    (
                        await reader.execute(
                            (matched.union_all(unbound) if lease is None else matched)
                            .order_by(effects.c.effect_key)
                            .limit(128)
                        )
                    )
                    .mappings()
                    .all()
                )
                if not rows:
                    break
                for row in rows:
                    receipt = json.loads(row["receipt_json"])
                    previous = receipt.get("outcome", {})
                    name = recorded_tool(previous.get("tool", ""))
                    original_action = receipt.get("invocation", {}).get("action")
                    execution = is_execution(
                        name, {"action": previous.get("action", original_action)}
                    ) or name in {"environment_packages", "run_python"}
                    if effect_key is not None and (
                        previous.get("request_id") != request_id
                        or previous.get("run_id") not in (None, run_id)
                        or not execution
                    ):
                        continue
                    if not execution and name not in {
                        "terminal_write",
                        "control_command",
                        "cancel_code_run",
                    }:
                        continue
                    merged = {**previous, **outcome}
                    merged["side_effecting"] = True
                    merged["tool"] = previous.get("tool", outcome.get("tool"))
                    if "request_id" in previous:
                        merged["request_id"] = previous["request_id"]
                    # A readonly poll's False describes the poll, never whether
                    # the original execution committed. Preserve unknown too.
                    merged["mutation_committed"] = previous.get("mutation_committed")
                    if merged == previous:
                        continue
                    receipt["outcome"] = merged
                    encoded = encode_json(receipt)
                    if encoded != row["receipt_json"]:
                        prepared.append((row["effect_key"], row["receipt_json"], encoded))
                cursor = rows[-1]["effect_key"]
        if not prepared:
            return
        # Receipts are independent facts; a partial page commit keeps the
        # unresolved originals without granting any dispatch authority.
        for offset in range(0, len(prepared), 128):
            async with self.database.immediate_session() as writer:
                if lease is not None:
                    await self._assert_lease(writer, lease)
                for key, previous_json, next_json in prepared[offset : offset + 128]:
                    await writer.execute(
                        update(effects)
                        .where(
                            effects.c.effect_key == key,
                            effects.c.work_id == identity,
                            effects.c.receipt_json == previous_json,
                            select(work.c.id).where(owned).exists(),
                        )
                        .values(receipt_json=next_json, updated=time.time())
                    )

    async def record_effect(  # noqa: C901, PLR0912
        self,
        key: str,
        state: str,
        receipt: dict[str, Any],
        *,
        prepared_protocol: tuple[dict[str, Any], ...] = (),
        protocol_policy: WorkStorageRuntimeConfig | None = None,
        media_source: tuple[str, int, int] | None = None,
    ) -> None:
        # A late receipt must survive cancellation. It records an already-issued
        # effect, never authorizes another one, so no current lease is required.
        if state not in {"accepted", "failed", "unknown"}:
            raise ValueError("invalid_work_effect_state")
        while True:
            async with self.database.read_session() as reader:
                existing = (
                    (await reader.execute(select(effects).where(effects.c.effect_key == key)))
                    .mappings()
                    .first()
                )
            if existing is None:
                raise WorkConflict("work_effect_receipt_conflict")
            previous = json.loads(existing["receipt_json"])
            candidate = dict(receipt)
            # The ordinary outcome path cannot replace Host-owned identity.
            # Decode and serialize before opening the writer.
            if "invocation" in previous:
                if "invocation" in candidate and candidate["invocation"] != previous["invocation"]:
                    raise WorkConflict("work_effect_metadata_conflict")
                candidate["invocation"] = previous["invocation"]
            existing_outcome = previous.get("outcome", {})
            if "outcome" not in candidate:
                if "result" in candidate:
                    from yuki.capabilities.results import normalize_legacy_result
                    from yuki.runtime.effect_outcomes import execution_evidence

                    original = normalize_legacy_result(
                        candidate["result"],
                        provider_id="legacy",
                        tool_name=existing_outcome.get("tool", "legacy_tool"),
                    )
                    candidate["outcome"] = execution_evidence(
                        original,
                        tool=original.tool_name,
                        side_effecting=existing_outcome.get(
                            "side_effecting", original.mutation_committed is not False
                        ),
                    )
                if existing_outcome:
                    candidate["outcome"] = {
                        **existing_outcome,
                        **candidate.get("outcome", {}),
                        "uncertain": (
                            state == "unknown" and existing_outcome.get("side_effecting", True)
                        )
                        or candidate.get("outcome", {}).get("uncertain", False),
                    }
            if existing["state"] == "accepted":
                if state == "unknown":
                    return  # Bookkeeping failure cannot undo known acceptance.
                # Compare one canonical meaning: a migrated outcome and a late
                # legacy-shaped rewrite of the same receipt are not a conflict.
                # The UPDATE CAS below still compares the original stored bytes.
                from yuki.runtime.effect_outcomes import historical_evidence

                def canonical(value: dict[str, Any]) -> dict[str, Any]:
                    outcome = historical_evidence(value, state="accepted")
                    return {
                        **{k: v for k, v in value.items() if k != "outcome"},
                        "outcome": {
                            k: outcome.get(k)
                            for k in ("ok", "pending", "uncertain", "executed", "status", "run_id")
                        },
                    }

                before, after = canonical(previous), canonical(candidate)
                if state != "accepted" or any(after.get(k) != v for k, v in before.items()):
                    raise WorkConflict("work_effect_receipt_conflict")
                if after == before:
                    return
            elif existing["state"] not in {"prepared", "unknown"}:
                if existing["state"] == state and candidate == previous:
                    return
                raise WorkConflict("work_effect_receipt_conflict")
            metadata = candidate.get("invocation")
            if isinstance(metadata, dict) and metadata.get("version") == 1:
                candidate["invocation"] = {**metadata, "revision": metadata["revision"] + 1}
            serialized = encode_json(candidate)
            async with self.database.immediate_session() as writer:
                history_source = candidate.get("outcome", {})
                if media_source is not None or history_source.get("source_event_ids"):
                    from yuki.execution_trace.db_models import ExecutionTraceStateModel

                    privacy = (
                        await writer.scalar(
                            select(ExecutionTraceStateModel.privacy_generation).where(
                                ExecutionTraceStateModel.id == 1
                            )
                        )
                        or 0
                    )
                    if history_source.get("source_event_ids") and privacy != history_source.get(
                        "source_privacy_generation"
                    ):
                        raise WorkConflict("work_effect_history_source_changed")
                if media_source is not None:
                    conversation_id, generation, privacy_generation = media_source
                    source = await writer.get(CanonicalConversationModel, conversation_id)
                    if (
                        source is None
                        or source.generation != generation
                        or privacy != privacy_generation
                    ):
                        raise WorkConflict("work_effect_media_source_changed")
                send = candidate.get("invocation", {}).get("tool_id") == "send"
                _, readers = await changed_cards(
                    writer,
                    self.database.commit_hints,
                    existing["work_id"],
                    budget=False,
                    receipt=send,
                )
                effect_updated = time.time()
                changed = await writer.scalar(
                    update(effects)
                    .where(
                        effects.c.effect_key == key,
                        effects.c.state == existing["state"],
                        effects.c.receipt_json == existing["receipt_json"],
                    )
                    .values(state=state, receipt_json=serialized, updated=effect_updated)
                    .returning(effects.c.effect_key)
                )
                if changed is not None:
                    mark_effect(
                        writer,
                        readers,
                        existing["work_id"],
                        existing["kind"],
                        inserted=False,
                        updated=effect_updated,
                    )
                    commit_hints.scope_commit(writer)
                if changed is not None and send:
                    from yuki.runtime.foreground import record_answer

                    await record_answer(writer, existing["work_id"], key, history_source)
                if changed is not None and prepared_protocol:
                    from yuki.runtime.protocol_store import ProtocolStore

                    await ProtocolStore(self.database, policy=protocol_policy).publish_refs(
                        writer, existing["work_id"], prepared_protocol
                    )
            if changed is not None:
                # The Manager can finish after its submission response but
                # before this step commits. Whichever commits last reconciles.
                if history_source.get("tool") in ("run_command", "control_command") and (
                    history_source.get("pending") or history_source.get("uncertain")
                ):
                    await self.resolve_terminal_receipt(
                        history_source.get("run_id"), request_id=history_source.get("request_id")
                    )
                return


async def suspended_works(reader: AsyncSession, *, page: int = 256) -> list[dict[str, Any]]:
    """Every suspended Work's safe facts, paged on ``(state, updated)`` (watchdog)."""
    found: list[dict[str, Any]] = []
    after: tuple[float, str] | None = None
    while True:
        query = (
            select(work.c.id, work.c.reason, work.c.updated, work.c.parent_work_id)
            .where(work.c.state == "suspended")
            .order_by(work.c.updated, work.c.id)
            .limit(page)
        )
        if after is not None:
            query = query.where(
                or_(
                    work.c.updated > after[0],
                    and_(work.c.updated == after[0], work.c.id > after[1]),
                )
            )
        rows = [dict(row) for row in (await reader.execute(query)).mappings()]
        found.extend(rows)
        if len(rows) < page:
            return found
        after = (rows[-1]["updated"], rows[-1]["id"])


async def runtime_failed_works(reader: AsyncSession, *, page: int = 256) -> list[dict[str, Any]]:
    """Root Works a runtime exception left failed, paged on ``(state, updated)`` (watchdog).

    Only ``recover_failure`` without an accepted decision writes the Work's reason as
    the failure code it records for that exit, in the same transaction. A model's own
    ``fail`` writes reason ``"failed"``, a decided fail that met an auxiliary error
    writes none, and a management ``fail`` leaves recovery untouched. Workers report to
    their parent; delegation records never run the loop and have no recovery row.

    ``started_by`` is the current Person whose own message opened the Work, so only they
    can say "continue" to it. SELF, plugin, scheduled and autonomous Works have none.
    """
    code = func.json_extract(recovery.c.failure_json, "$.code")
    found: list[dict[str, Any]] = []
    after: tuple[float, str] | None = None
    while True:
        query = (
            select(
                work.c.id,
                work.c.state,
                work.c.revision,
                work.c.conversation_id,
                work.c.generation,
                work.c.updated,
                work.c.model_requests,
                func.json_extract(work.c.source_json, "$.origin").label("origin"),
                func.json_extract(work.c.source_json, "$.owner").label("owner"),
                func.json_extract(work.c.source_json, "$.initiative_run_id").label(
                    "initiative_run_id"
                ),
                recovery.c.stage,
                code.label("code"),
                case(
                    (
                        user_request_root(),
                        person_root_id(source_scope_column("actor_person_id")),
                    )
                ).label("started_by"),
            )
            .join(recovery, recovery.c.work_id == work.c.id)
            .where(
                work.c.state == "failed",
                work.c.parent_work_id.is_(None),
                recovery.c.exit_reason == "failed",
                work.c.reason == code,
            )
            .order_by(work.c.updated, work.c.id)
            .limit(page)
        )
        if after is not None:
            query = query.where(
                or_(
                    work.c.updated > after[0],
                    and_(work.c.updated == after[0], work.c.id > after[1]),
                )
            )
        rows = [dict(row) for row in (await reader.execute(query)).mappings()]
        found.extend(rows)
        if len(rows) < page:
            return found
        after = (rows[-1]["updated"], rows[-1]["id"])
