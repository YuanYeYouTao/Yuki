"""Durable, one-shot signals for an existing Work activation.

Every mutation is made beside the Work mailbox in one SQLite writer transaction.
The publisher supplies an internal event ID; model-authored payloads never confer authority.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import uuid4

from sqlalchemy import (
    ColumnElement,
    FromClause,
    column,
    false,
    func,
    literal,
    or_,
    select,
    true,
    tuple_,
    update,
    values,
)
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.gateway.local_clients import LOCAL_CLIENT_PLATFORMS
from yuki.identity.authority import person_is_superuser, require_counterpart
from yuki.identity.db_models import CanonicalSpaceModel, PresenceModel
from yuki.identity.person_identity import (
    person_enabled_condition,
    same_person_condition,
    same_person_id,
)
from yuki.persistence.commit_hints import mark_run_results, scope_commit
from yuki.persistence.models import ChatEventModel
from yuki.plugin_host.db_models import PluginBackgroundTargetGrantModel
from yuki.plugin_host.notification_entry import (
    PublicationEntry,
    prepare_publication_entry,
    require_publication_entry,
)
from yuki.plugin_host.ownership import PluginOwnershipError
from yuki.runtime.work_notifications import mark_card, work_access_rows
from yuki.runtime.work_query_schema import question_root
from yuki.runtime.work_repository import (
    TERMINAL,
    WorkConflict,
    WorkLease,
    WorkRepository,
    encode_json,
    queue_work,
    wake_unwaited,
)
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_source import (
    AutomationWorkSource,
    MessageWorkSource,
    WorkSource,
    acting_principal,
    parse_work_source,
)
from yuki.runtime.work_wait_schema import waits
from yuki.time.formatting import stored_utc
from yuki_plugin_sdk.errors import PluginPermissionError
from yuki_plugin_sdk.models import NotificationTarget


def _timestamp(raw: str) -> float:
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("invalid_wait_time") from exc
    if value.tzinfo is None:
        raise ValueError("wait_time_requires_timezone")
    return value.timestamp()


def normalize_conditions(conditions: list[dict[str, Any]], now: float) -> list[dict[str, Any]]:
    """Resolve the wait tool's translated conditions; shapes come from its frozen schema."""
    result: list[dict[str, Any]] = []
    for item in conditions:
        kind = item["kind"]
        if kind == "time_due":
            if "at" in item:
                due = _timestamp(item["at"])
            else:
                # JSON numbers parse to inf/nan; a due time must be finite.
                seconds = item["after_seconds"]
                if not math.isfinite(seconds):
                    raise ValueError("invalid_wait_delay")
                due = now + seconds
            result.append({"kind": kind, "due": due, "matched": None})
        elif kind == "conversation":
            result.append({"kind": kind, "matched": None})
        elif kind == "question":
            result.append(
                {"kind": kind, "question_event_id": item["question_event_id"], "matched": None}
            )
        elif kind == "space":
            result.append({**item, "matched": None})
        elif kind == "plugin_event":
            result.append(
                {
                    "kind": kind,
                    "plugin_id": item["plugin_id"],
                    "event_type": item["event_type"],
                    "external_source": item.get("external_source"),
                    "matched": None,
                }
            )
        else:
            result.append({"kind": kind, "run_id": item["run_id"], "matched": None})
    return result


@dataclass(frozen=True, slots=True)
class WorkInputMatch:
    input_id: int
    kind: Literal["reply", "wait"]


@dataclass(frozen=True, slots=True)
class PreparedWaitAction:
    binding: dict[str, Any] | None
    conditions: list[dict[str, Any]]


@dataclass(frozen=True, slots=True)
class PreparedEventWaits:
    bindings: tuple[dict[str, Any], ...]
    conditions: dict[str, list[dict[str, Any]]]


def wait_principal(kind: str | None, person_id: str | None) -> tuple[str, str]:
    kind, person_id = acting_principal(kind, person_id)
    return kind, person_id if kind == "person" else "self"


def wait_conditions(work_id: Any) -> tuple[FromClause, ColumnElement[Any]]:
    """Every condition this Work registered in its own conversation, through the scope index."""
    item = func.json_each(waits.c.conditions_json).table_valued("value")
    scoped = waits.join(
        work,
        (work.c.id == waits.c.work_id)
        & (work.c.conversation_id == waits.c.conversation_id)
        & (work.c.generation == waits.c.generation)
        & (work.c.id == work_id),
    )
    return scoped.join(item, true()), item.c.value


def cites_answer(work_id: Any, event_id: Any) -> ColumnElement[bool]:
    """A wait of this Work already took this event as an asked person's answer."""
    source, condition = wait_conditions(work_id)
    return (
        select(waits.c.id)
        .select_from(source)
        .where(
            func.json_extract(condition, "$.matched.kind") == "answer",
            func.json_extract(condition, "$.matched.event_id") == event_id,
        )
        .exists()
    )


async def _space_access(
    session: AsyncSession, work_id: str, conversation_id: str, person: str
) -> bool:
    """Like the group directory, only the admin's own private request or schedule."""
    from yuki.services.commands.confirmation import own_text

    conversation = await session.get(CanonicalConversationModel, conversation_id)
    if (
        conversation is None
        or conversation.kind != "private"
        or not await person_is_superuser(session, person)
    ):
        return False
    try:
        await require_counterpart(session, conversation, person)
    except ValueError:
        return False
    raw = await session.scalar(
        select(work.c.source_json).where(
            work.c.id == work_id, work.c.conversation_id == conversation_id, question_root()
        )
    )
    if raw is None:
        return False
    source = parse_work_source(raw)
    if isinstance(source, AutomationWorkSource):
        return True
    if not isinstance(source, MessageWorkSource) or source.trigger_event_id is None:
        return False
    event = await session.get(ChatEventModel, source.trigger_event_id)
    return bool(
        event is not None
        and event.author_person_id == person
        and event.direction == "inbound"
        and event.event_kind == "message"
        and event.author_kind == "person"
        and event.suppression_status == "keeper"
        and own_text(event)
    )


class WorkWaitRepository:
    def __init__(self, repository: WorkRepository) -> None:
        self.repository = repository

    async def describe(self, work_id: str) -> dict[str, Any] | None:
        async with self.repository.database.read_session() as session:
            row = (
                (
                    await session.execute(
                        select(waits)
                        .where(waits.c.work_id == work_id)
                        .order_by(waits.c.created.desc())
                        .limit(1)
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            conditions = json.loads(row["conditions_json"])
            for condition in conditions:
                if isinstance(condition.get("matched"), dict):
                    condition["matched"].pop("text", None)
            from yuki.runtime.work_management import management_view

            # A delivered signal on a paused Work is held, not a new state:
            # show it with the original pause reason and resume/cancel actions.
            managed = await management_view(session, work_id)
            return {
                "wait_id": row["id"],
                "status": row["status"],
                "mode": row["mode"],
                "registered_at": row["created"],
                "deadline": row["deadline"],
                "conditions": conditions,
                **({"work": managed} if managed is not None else {}),
            }

    async def _plugin_entries(
        self,
        conversation_id: str,
        plugins: set[str],
        call_key: str,
    ) -> list[PublicationEntry]:
        async with self.repository.database.read_session() as reader:
            # Resolve only new calls. A retry reads the accepted binding below,
            # even when its original permission has since been withdrawn.
            if await reader.scalar(select(waits.c.id).where(waits.c.call_key == call_key)):
                return []
            conversation = await reader.get(CanonicalConversationModel, conversation_id)
            if conversation is None:
                raise WorkConflict("wait_conversation_missing")
            if conversation.space_id is not None:
                target = NotificationTarget(
                    target_type="group",
                    target_id=conversation.space_id,
                    conversation_id=conversation_id,
                )
            elif conversation.person_id is not None:
                target = NotificationTarget(
                    target_type="private",
                    target_id=conversation.person_id,
                    conversation_id=conversation_id,
                )
            else:
                raise ValueError("plugin_wait_target_not_granted")
            try:
                return [
                    await prepare_publication_entry(reader, plugin, target) for plugin in plugins
                ]
            except (PluginPermissionError, PluginOwnershipError) as exc:
                raise ValueError("plugin_wait_target_not_granted") from exc

    async def register(  # noqa: C901, PLR0912
        self,
        lease: WorkLease,
        *,
        work_id: str,
        source: WorkSource,
        call_key: str,
        mode: str,
        conditions: list[dict[str, Any]],
        deadline_at: str | None,
        accepted: dict[str, Any] | None = None,
        followups: Callable[[str, str], frozenset[str] | None] | None = None,
    ) -> dict[str, Any]:
        """Bind a one-shot wait; ``followups(device, instance)`` reads the native owners
        the live connection states it holds."""
        if mode not in {"any", "all"} or not isinstance(call_key, str) or not call_key:
            raise ValueError("invalid_wait_registration")
        now = time.time()
        normalized = normalize_conditions(conditions, now)
        request_json = encode_json(
            {"mode": mode, "conditions": conditions, "deadline_at": deadline_at}
        )
        deadline = _timestamp(deadline_at) if deadline_at is not None else None
        principal_kind, principal_id = wait_principal(source.principal_kind, source.actor_person_id)
        plugins = {c["plugin_id"] for c in normalized if c["kind"] == "plugin_event"}
        entries = (
            await self._plugin_entries(lease.conversation_id, plugins, call_key) if plugins else []
        )
        questions = [c["question_event_id"] for c in normalized if c["kind"] == "question"]
        asked: dict[int, list[str]] = {}
        if questions:
            from yuki.runtime.work_replies import answering_persons, question_owner

            async with self.repository.database.read_session() as reader:
                for event_id in questions:
                    owner = await question_owner(reader, event_id)
                    if owner is None or owner.owner != work_id:
                        raise ValueError("wait_question_unavailable")
                    asked[event_id] = await answering_persons(reader, owner)
        async with self.repository.database.immediate_session() as session:
            await self.repository._assert_lease(session, lease)
            row = (
                await session.execute(
                    work_access_rows()
                    .add_columns(
                        func.json_extract(
                            work.c.checkpoint_json, "$.accepted_control.wait_id"
                        ).label("accepted_wait"),
                        func.coalesce(
                            func.json_extract(work.c.source_json, "$.principal_kind"), "person"
                        ).label("source_kind"),
                        func.json_extract(work.c.source_json, "$.actor_person_id").label(
                            "source_person_id"
                        ),
                    )
                    .where(
                        work.c.id == work_id,
                        work.c.conversation_id == lease.conversation_id,
                        work.c.generation == lease.generation,
                        work.c.state.not_in(("completed", "failed", "cancelled")),
                    )
                )
            ).first()
            if row is None:
                raise WorkConflict("wait_work_source_changed")
            original_kind, original_principal = wait_principal(
                row.source_kind, row.source_person_id
            )
            if principal_kind != original_kind or (
                principal_id != original_principal
                and not (
                    principal_kind == "person"
                    and await same_person_id(session, principal_id, original_principal)
                )
            ):
                raise WorkConflict("wait_work_source_changed")
            conversation = await session.get(CanonicalConversationModel, lease.conversation_id)
            if conversation is None:
                raise WorkConflict("wait_conversation_missing")
            existing = (
                (await session.execute(select(waits).where(waits.c.call_key == call_key)))
                .mappings()
                .first()
            )
            if existing is not None:
                if existing["work_id"] != work_id or existing["request_json"] != request_json:
                    raise WorkConflict("wait_call_conflict")
                if existing["status"] != "active" and not (
                    existing["status"] in {"delivered", "expired"}
                    and existing["id"] == row.accepted_wait
                ):
                    raise WorkConflict("wait_already_resolved")
                return dict(existing)
            try:
                for entry in entries:
                    await require_publication_entry(session, entry)
            except (PluginPermissionError, PluginOwnershipError) as exc:
                raise ValueError("plugin_wait_target_not_granted") from exc
            spaces = [c for c in normalized if c["kind"] == "space"]
            if spaces:
                if not await _space_access(
                    session, work_id, lease.conversation_id, original_principal
                ):
                    raise ValueError("wait_space_unavailable")
                for condition in spaces:
                    space = await session.get(CanonicalSpaceModel, condition["space_id"])
                    if space is None:
                        raise ValueError("wait_space_unavailable")
                    if space.enabled == condition["enabled"]:
                        condition["matched"] = {"kind": "space", "revision": space.revision}
            await self._bind_delegation_runs(session, normalized, work_id, followups)
            # A new explicit wait revises the current decision. The old binding
            # remains cancelled evidence; retrying its original call key above
            # never extends the old deadline or revives a resolved wait.
            await session.execute(
                update(waits)
                .where(waits.c.work_id == work_id, waits.c.status == "active")
                .values(status="cancelled", updated=now)
            )
            watermark = None
            for condition in normalized:
                if condition["kind"] in {"conversation", "plugin_event"}:
                    if watermark is None:
                        watermark = int(
                            await session.scalar(
                                select(func.max(ChatEventModel.id)).where(
                                    ChatEventModel.canonical_conversation_id
                                    == lease.conversation_id,
                                )
                            )
                            or 0
                        )
                    condition["after_event_id"] = watermark
                elif condition["kind"] == "question":
                    # The answer may have entered this very mailbox while the
                    # tool response containing wait was still being paired.
                    reply = await session.scalar(
                        select(inputs.c.event_id).where(
                            inputs.c.work_id == work_id,
                            inputs.c.state == "pending",
                            func.json_extract(inputs.c.payload_json, "$.question_event_id")
                            == condition["question_event_id"],
                        )
                    )
                    if reply is not None:
                        condition["matched"] = {"kind": "question", "event_id": reply, "at": now}
                        continue
                    # Or whoever was asked answered first, in whichever chat that was.
                    question = condition["question_event_id"]
                    reply = await session.scalar(
                        select(func.min(ChatEventModel.id)).where(
                            ChatEventModel.reply_to_event_id == question,
                            ChatEventModel.direction == "inbound",
                            ChatEventModel.suppression_status == "keeper",
                            or_(
                                false(),
                                *(
                                    same_person_condition(ChatEventModel.author_person_id, person)
                                    for person in asked[question]
                                ),
                            ),
                            ~select(inputs.c.id)
                            .where(
                                inputs.c.event_id == ChatEventModel.id,
                                inputs.c.work_id == work_id,
                            )
                            .exists(),
                            ~cites_answer(work_id, ChatEventModel.id),
                        )
                    )
                    if reply is not None:
                        condition["matched"] = {"kind": "answer", "event_id": reply, "at": now}
            # These facts have no input of their own: the wait still has to signal them.
            signal = any(
                (item["matched"] or {}).get("kind") in {"answer", "space"} for item in normalized
            )
            already_met = not signal and (all if mode == "all" else any)(
                item["matched"] is not None for item in normalized
            )
            if mode == "all" and not already_met and questions:
                from yuki.runtime.work_replies import open_partial_questions

                await open_partial_questions(session, work_id, normalized)
            identity = str(uuid4())
            await session.execute(
                insert(waits).values(
                    id=identity,
                    work_id=work_id,
                    conversation_id=lease.conversation_id,
                    generation=lease.generation,
                    principal_kind=principal_kind,
                    principal_id=principal_id,
                    call_key=call_key,
                    request_json=request_json,
                    mode=mode,
                    conditions_json=encode_json(normalized),
                    status="delivered" if already_met else "active",
                    delivered=now if already_met else None,
                    deadline=deadline,
                    created=now,
                    updated=now,
                )
            )
            if accepted is not None:
                # The binding and the accepted control that references it commit together.
                await self.repository.set_accepted_control(
                    session, lease, work_id, {**accepted, "wait_id": identity}
                )
            # Only wake-class facts (requests, terminal, lost executor) that arrived
            # before this wait are signalled again; progress never was an input.
            pending_runs = list(
                await session.scalars(
                    select(func.json_extract(inputs.c.payload_json, "$.external_run_id")).where(
                        inputs.c.work_id == work_id,
                        inputs.c.state == "pending",
                        func.json_extract(inputs.c.payload_json, "$.external_run_id").is_not(None),
                        func.json_extract(inputs.c.payload_json, "$.wake") == 1,
                    )
                )
            )
            binding = {
                "id": identity,
                "work_id": work_id,
                "conversation_id": lease.conversation_id,
                "generation": lease.generation,
                "principal_kind": principal_kind,
                "principal_id": principal_id,
                "mode": mode,
            }
            for pending_run in pending_runs:
                await self.signal_external_action(
                    session,
                    work_id,
                    pending_run,
                    prepared=PreparedWaitAction(binding, normalized),
                )
            if signal:
                await self._advance(session, binding, normalized, now)
            mark_card(
                session,
                row,
                delivery=bool(questions or pending_runs),
                details_only=not (signal or pending_runs),
            )
            scope_commit(session)
            return {
                "id": identity,
                "work_id": work_id,
                "status": "delivered" if already_met else "active",
                "mode": mode,
                "conditions": normalized,
                "deadline": deadline,
            }

    async def prepare_external_action(
        self, reader: AsyncSession, work_id: str
    ) -> PreparedWaitAction:
        row = (
            (await reader.execute(self._due_query().where(waits.c.work_id == work_id)))
            .mappings()
            .first()
        )
        return PreparedWaitAction(
            dict(row) if row is not None else None,
            json.loads(row["conditions_json"]) if row is not None else [],
        )

    async def external_action_current(
        self,
        writer: AsyncSession,
        work_id: str,
        prepared: PreparedWaitAction,
    ) -> bool:
        row = (
            (await writer.execute(self._due_query().where(waits.c.work_id == work_id)))
            .mappings()
            .first()
        )
        return (dict(row) if row is not None else None) == prepared.binding

    async def prepare_event_waits(
        self, reader: AsyncSession, conversation_id: str
    ) -> PreparedEventWaits:
        rows = tuple(
            dict(row)
            for row in (
                await reader.execute(
                    self._due_query()
                    .where(waits.c.conversation_id == conversation_id)
                    .order_by(waits.c.created, waits.c.id)
                )
            ).mappings()
        )
        decoded = {row["id"]: json.loads(row["conditions_json"]) for row in rows}
        for conditions in decoded.values():
            for condition in conditions:
                if isinstance(condition.get("matched"), dict):
                    condition["matched"].pop("text", None)
        return PreparedEventWaits(rows, decoded)

    async def event_waits_current(
        self,
        writer: AsyncSession,
        conversation_id: str,
        prepared: PreparedEventWaits,
    ) -> bool:
        rows = tuple(
            dict(row)
            for row in (
                await writer.execute(
                    self._due_query()
                    .where(waits.c.conversation_id == conversation_id)
                    .order_by(waits.c.created, waits.c.id)
                )
            ).mappings()
        )
        return rows == prepared.bindings

    @classmethod
    async def revoke_plugin_source(
        cls,
        writer: AsyncSession,
        binding: dict[str, Any],
        conditions: list[dict[str, Any]],
        plugins: set[str],
        now: float,
    ) -> None:
        """Withdraw only future matches. A required loss is a signal, never a match."""
        remaining = []
        for condition in conditions:
            if (
                condition["kind"] == "plugin_event"
                and condition["plugin_id"] in plugins
                and condition["matched"] is None
            ):
                condition["unavailable"] = "plugin_grant_revoked"
            else:
                remaining.append(condition)
        if len(remaining) == len(conditions):
            return
        impossible = binding["mode"] == "all" or (not remaining and binding["deadline"] is None)
        active = conditions if impossible else remaining
        # Observe clocks at this commit. Independently owned runs continue to be
        # observed by the normal due driver with their own versioned receipts.
        observed = cls._observe_due(binding, active, None, now)
        if observed is not None and observed[1] != "partial":
            await cls._deliver(writer, binding, active, observed[1], now)
        elif impossible:
            await cls._deliver(writer, binding, active, "plugin_grant_revoked", now)
        else:
            await cls._advance(writer, binding, active, now)

    async def repair_revoked_waits(self) -> None:
        """On startup only: old revoke_target stamped the grant and wait together.

        Neither invalidated status alone nor a disabled grant today proves a
        revocation. Keep ambiguous rows untouched, including a later regrant.
        """
        grant = PluginBackgroundTargetGrantModel
        conv = CanonicalConversationModel
        active = waits.alias()
        candidate = (
            self._due_query("invalidated")
            .add_columns(waits.c.updated)
            .where(
                work.c.state.in_(("waiting_external", "suspended", "queued", "running")),
                waits.c.updated >= waits.c.created,
                ~select(active.c.id)
                .where(active.c.work_id == waits.c.work_id, active.c.status == "active")
                .exists(),
                work.c.conversation_id == waits.c.conversation_id,
                work.c.generation == waits.c.generation,
                conv.generation == waits.c.generation,
                func.json_extract(work.c.checkpoint_json, "$.accepted_control.wait_id")
                == waits.c.id,
                or_(
                    waits.c.principal_kind == "self", person_enabled_condition(waits.c.principal_id)
                ),
            )
        )
        async with self.repository.database.read_session() as reader:
            rows = (await reader.execute(candidate)).mappings().all()
        for binding in rows:
            principal = wait_principal(
                binding["work_source_kind"], binding["work_source_person_id"]
            )
            if principal != (binding["principal_kind"], binding["principal_id"]):
                continue
            conditions = json.loads(binding["conditions_json"])
            plugins = {c["plugin_id"] for c in conditions if c["kind"] == "plugin_event"}
            if not plugins:
                continue
            revoked = (
                select(grant.plugin_id, grant.updated_at)
                .join(conv, conv.id == grant.canonical_conversation_id)
                .where(
                    grant.canonical_conversation_id == binding["conversation_id"],
                    grant.plugin_id.in_(plugins),
                    grant.enabled.is_(False),
                    or_(
                        grant.canonical_target_space_id == conv.space_id,
                        same_person_condition(grant.canonical_target_person_id, conv.person_id),
                    ),
                )
            )
            async with self.repository.database.read_session() as reader:
                lost = (await reader.execute(revoked)).all()
            if not any(
                stored_utc(row.updated_at).timestamp() == binding["updated"] for row in lost
            ):
                continue
            async with self.repository.database.immediate_session() as writer:
                current = (
                    (await writer.execute(candidate.where(waits.c.id == binding["id"])))
                    .mappings()
                    .first()
                )
                if current != binding or (await writer.execute(revoked)).all() != lost:
                    continue
                await writer.execute(
                    update(waits).where(waits.c.id == binding["id"]).values(status="active")
                )
                await self.revoke_plugin_source(
                    writer, dict(binding), conditions, {row.plugin_id for row in lost}, time.time()
                )

    @staticmethod
    async def wake_for_request(session: AsyncSession, work_id: str) -> None:
        """A native question or permission is the input a Work waiting for its user needs.

        Same writer effect as a child's question to its parent: the waiting decision
        is withdrawn and the Work is queued to read the card.
        """
        await session.execute(
            update(waits)
            .where(waits.c.work_id == work_id, waits.c.status == "active")
            .values(status="cancelled", updated=time.time())
        )
        await queue_work(
            session,
            work.c.id == work_id,
            work.c.state == "waiting_user",
            reason="external_agent_requires_action",
            checkpoint_json=func.json_remove(work.c.checkpoint_json, "$.accepted_control"),
        )

    async def signal_external_action(
        self, session: AsyncSession, work_id: str, run_id: str, *, prepared: PreparedWaitAction
    ) -> None:
        """An original callback interrupts completion waits without satisfying their conditions.

        With no active wait (``prepared`` is current in this writer) the callback is a
        fact no wait owns, and the common wake rule decides.
        """
        owner = (
            (await session.execute(select(work.c.state).where(work.c.id == work_id)))
            .mappings()
            .first()
        )
        if owner is None or owner["state"] in {
            "completed",
            "failed",
            "cancelled",
            "suspended",
            "waiting_user",
        }:
            return
        binding = prepared.binding
        conditions = prepared.conditions
        if binding is None:
            await wake_unwaited(session, [work_id], reason="external_agent_requires_action")
        elif any(
            c["kind"] == "owned_run" and c["run_id"] == run_id and c["matched"] is None
            for c in conditions
        ):
            await self._deliver(session, binding, conditions, "requires_action", time.time())

    @staticmethod
    async def _deliver(
        session: AsyncSession,
        binding: dict[str, Any],
        conditions: list[dict[str, Any]],
        reason: str,
        now: float,
        *,
        source_event_id: int | None = None,
    ) -> int | None:
        original: Any
        if "work_generation" in binding:
            original = {
                "generation": binding["work_generation"],
                "state": binding["work_state"],
                "source_kind": binding["work_source_kind"],
                "source_person_id": binding["work_source_person_id"],
            }
            current_generation = binding["current_generation"]
        else:
            original = (
                (
                    await session.execute(
                        select(
                            work.c.generation,
                            work.c.state,
                            func.coalesce(
                                func.json_extract(work.c.source_json, "$.principal_kind"), "person"
                            ).label("source_kind"),
                            func.json_extract(work.c.source_json, "$.actor_person_id").label(
                                "source_person_id"
                            ),
                        ).where(work.c.id == binding["work_id"])
                    )
                )
                .mappings()
                .first()
            )
            current_generation = await session.scalar(
                select(CanonicalConversationModel.generation).where(
                    CanonicalConversationModel.id == binding["conversation_id"],
                )
            )
        if (
            original is None
            or current_generation != binding["generation"]
            or original["generation"] != binding["generation"]
            or original["state"] in {"completed", "failed", "cancelled"}
        ):
            await session.execute(
                update(waits)
                .where(waits.c.id == binding["id"], waits.c.status == "active")
                .values(status="invalidated", updated=now)
            )
            return None
        kind, principal = wait_principal(original["source_kind"], original["source_person_id"])
        if kind != binding["principal_kind"] or principal != binding["principal_id"]:
            await session.execute(
                update(waits)
                .where(waits.c.id == binding["id"], waits.c.status == "active")
                .values(status="invalidated", updated=now)
            )
            return None
        status = "expired" if reason == "deadline" else "delivered"
        changed = (
            await session.execute(
                update(waits)
                .where(waits.c.id == binding["id"], waits.c.status == "active")
                .values(
                    status=status,
                    conditions_json=encode_json(conditions),
                    updated=now,
                    delivered=now,
                )
                .returning(waits.c.id)
            )
        ).first()
        if changed is None:
            return None
        payload = {
            "kind": "work_signal",
            "wait_id": binding["id"],
            "reason": reason,
            "conditions": conditions,
            "at": now,
        }
        event_ids = [
            c["matched"]["event_id"]
            for c in conditions
            if isinstance(c.get("matched"), dict)
            and c["matched"].get("kind") not in {"question", "answer", "direct_request"}
            and isinstance(c["matched"].get("event_id"), int)
        ]
        entry = (
            await session.execute(
                insert(inputs)
                .values(
                    conversation_id=binding["conversation_id"],
                    generation=binding["generation"],
                    source_key=f"wait:{binding['id']}",
                    kind="control",
                    work_id=binding["work_id"],
                    # The delivering message owns its admission; every matched
                    # ref stays in conditions for the Work signal itself.
                    event_id=(
                        source_event_id
                        if source_event_id is not None
                        else max(event_ids)
                        if event_ids
                        else None
                    ),
                    ready=True,
                    payload_json=encode_json(
                        {"text": json.dumps(payload, ensure_ascii=False), "signal": True}
                    ),
                    created=now,
                )
                .on_conflict_do_nothing(index_elements=[inputs.c.source_key])
                .returning(inputs.c.id)
            )
        ).first()
        await queue_work(
            session,
            work.c.id == binding["work_id"],
            work.c.state.in_(("waiting_external", "waiting_user")),
            reason="wait_signal_arrived",
        )
        return int(entry[0]) if entry else None

    @classmethod
    async def _advance(
        cls,
        session: AsyncSession,
        binding: dict[str, Any],
        conditions: list[dict[str, Any]],
        now: float,
        *,
        source_event_id: int | None = None,
    ) -> int | None:
        """Keep the new matches, or signal the wait they complete."""
        done = (any if binding["mode"] == "any" else all)(
            c["matched"] is not None for c in conditions
        )
        if done:
            return await cls._deliver(
                session, binding, conditions, "signal", now, source_event_id=source_event_id
            )
        await session.execute(
            update(waits)
            .where(waits.c.id == binding["id"], waits.c.status == "active")
            .values(conditions_json=encode_json(conditions), updated=now)
        )
        return None

    @classmethod
    async def space_changed(cls, session: AsyncSession, space: CanonicalSpaceModel) -> None:
        """Only on an actual switch, in the same writer as the canonical revision."""
        item = func.json_each(waits.c.conditions_json).table_valued("value")
        matches = (
            select(1)
            .select_from(item)
            .where(
                func.json_extract(item.c.value, "$.space_id") == space.id,
                func.json_extract(item.c.value, "$.enabled") == space.enabled,
                func.json_extract(item.c.value, "$.matched").is_(None),
            )
        )
        rows = await session.execute(
            select(waits).where(waits.c.status == "active", matches.exists())
        )
        for row in rows.mappings().all():
            if not await _space_access(
                session, row["work_id"], row["conversation_id"], row["principal_id"]
            ):
                continue
            conditions = json.loads(row["conditions_json"])
            for condition in conditions:
                if (
                    condition["kind"] == "space"
                    and condition["space_id"] == space.id
                    and condition["enabled"] == space.enabled
                    and condition["matched"] is None
                ):
                    condition["matched"] = {"kind": "space", "revision": space.revision}
            await cls._advance(session, dict(row), conditions, time.time())

    async def answer(
        self, session: AsyncSession, work_id: str, event_id: int, questions: Collection[int]
    ) -> list[int]:
        """Whoever was asked answered these questions. Their message keeps its own turn."""
        row = (
            (await session.execute(self._due_query().where(waits.c.work_id == work_id)))
            .mappings()
            .first()
        )
        conditions = json.loads(row["conditions_json"]) if row is not None else []
        now = time.time()
        answered = [
            c
            for c in conditions
            if c["kind"] == "question"
            and c["matched"] is None
            and c["question_event_id"] in questions
        ]
        for condition in answered:
            condition["matched"] = {"kind": "answer", "event_id": event_id, "at": now}
        if row is not None and answered:
            await self._advance(session, dict(row), conditions, now)
        return [c["question_event_id"] for c in answered]

    async def _match_prepared_event(
        self,
        *,
        event_id: int,
        kind: str,
        conversation_id: str,
        prepared: PreparedEventWaits,
        on_delivery: Callable[[AsyncSession, int], Awaitable[None]] | None,
        prepare_source: Callable[[], Awaitable[bool]] | None,
        direct_request: bool = False,
    ) -> int | None:
        source_prepared = False
        while True:
            matching = any(
                c["kind"] == kind and c["matched"] is None and event_id > c["after_event_id"]
                for conditions in prepared.conditions.values()
                for c in conditions
            )
            if not matching:
                return None
            if prepare_source is not None and not source_prepared:
                if not await prepare_source():
                    return None
                source_prepared = True
            async with self.repository.database.immediate_session() as writer:
                if await self.event_waits_current(writer, conversation_id, prepared):
                    matched = await self.apply_event(
                        writer,
                        event_id=event_id,
                        kind=kind,
                        direct_request=direct_request,
                        prepared=prepared,
                        on_delivery=None if direct_request else on_delivery,
                    )
                    # The observation cannot claim the direct request's ordinary
                    # admission, even when this event woke the observer.
                    return None if direct_request else matched
            async with self.repository.database.read_session() as reader:
                current_conversation = await reader.scalar(
                    select(ChatEventModel.canonical_conversation_id).where(
                        ChatEventModel.id == event_id
                    )
                )
                if current_conversation is None:
                    return None
                conversation_id = current_conversation
                prepared = await self.prepare_event_waits(reader, conversation_id)

    async def apply_event(  # noqa: C901
        self,
        session: AsyncSession,
        *,
        event_id: int,
        kind: str,
        prepared: PreparedEventWaits,
        direct_request: bool = False,
        on_delivery: Callable[[AsyncSession, int], Awaitable[None]] | None = None,
    ) -> int | None:
        event = (
            await session.execute(
                select(
                    ChatEventModel.id,
                    ChatEventModel.canonical_conversation_id,
                    ChatEventModel.suppression_status,
                    ChatEventModel.direction,
                    ChatEventModel.event_kind,
                    ChatEventModel.source_plugin_id,
                    ChatEventModel.external_resume_wait,
                    ChatEventModel.external_event_type,
                    ChatEventModel.external_source,
                ).where(ChatEventModel.id == event_id)
            )
        ).one_or_none()
        if event is None or not event.canonical_conversation_id:
            return None
        if event.suppression_status != "keeper":
            return None
        conversation = await session.get(
            CanonicalConversationModel, event.canonical_conversation_id
        )
        if conversation is None:
            return None
        if kind == "conversation" and (
            event.direction != "inbound" or event.event_kind != "message"
        ):
            return None
        if kind == "plugin_event" and (
            event.direction != "external"
            or event.event_kind != "external_event"
            or not event.source_plugin_id
            or not event.external_resume_wait
        ):
            return None
        rows = [
            row
            for row in prepared.bindings
            if row["conversation_id"] == event.canonical_conversation_id
            and row["generation"] == conversation.generation
            and (kind != "conversation" or row.get("move_id") is None)
        ]
        now = time.time()
        matched_any = False
        delivered_input: int | None = None
        for binding in rows:
            conditions = prepared.conditions[binding["id"]]
            changed = False
            for condition in conditions:
                if (
                    condition["kind"] != kind
                    or condition["matched"] is not None
                    or event.id <= condition["after_event_id"]
                ):
                    continue
                if kind == "plugin_event" and (
                    condition["plugin_id"] != event.source_plugin_id
                    or condition["event_type"] != event.external_event_type
                    or (
                        condition["external_source"] is not None
                        and condition["external_source"] != event.external_source
                    )
                ):
                    continue
                condition["matched"] = {
                    "event_id": event.id,
                    "kind": "direct_request" if direct_request else kind,
                    "at": now,
                }
                changed = True
            if not changed:
                continue
            matched_any = True
            delivered_input = (
                await self._advance(
                    session,
                    dict(binding),
                    conditions,
                    now,
                    source_event_id=event.id
                    if kind == "conversation" and not direct_request
                    else None,
                )
                or delivered_input
            )
        if delivered_input is not None and on_delivery is not None:
            await on_delivery(session, delivered_input)
        return delivered_input if delivered_input is not None else (0 if matched_any else None)

    async def match_input(
        self,
        event_id: int,
        *,
        direct: bool = False,
        on_delivery: Callable[[AsyncSession, int], Awaitable[None]] | None = None,
        prepare_source: Callable[[], Awaitable[bool]] | None = None,
        prepare_reply_media: Callable[[], Awaitable[str]] | None = None,
    ) -> WorkInputMatch | None:
        """An actual quoted send takes priority over broad observation waits."""
        from yuki.runtime.work_replies import (
            prepare_reply,
            publish_reply,
            question_owner,
            was_asked,
        )

        async with self.repository.database.read_session() as observer:
            source = (
                await observer.execute(
                    select(
                        ChatEventModel.canonical_conversation_id,
                        ChatEventModel.reply_to_event_id,
                        ChatEventModel.author_person_id,
                        PresenceModel.platform,
                        CanonicalConversationModel.kind,
                    )
                    .join(
                        CanonicalConversationModel,
                        CanonicalConversationModel.id == ChatEventModel.canonical_conversation_id,
                    )
                    .outerjoin(
                        PresenceModel, PresenceModel.id == ChatEventModel.ingress_presence_id
                    )
                    .where(ChatEventModel.id == event_id)
                )
            ).one_or_none()
            if source is None or source.canonical_conversation_id is None:
                return None
            conversation_id = source.canonical_conversation_id
            question = (
                await question_owner(observer, source.reply_to_event_id)
                if source.reply_to_event_id
                else None
            )
            personal = (
                source.platform in LOCAL_CLIENT_PLATFORMS and source.reply_to_event_id is None
            )
            plan = (
                await prepare_reply(observer, event_id, question=question)
                if question or personal
                else None
            )
            asked = (
                question
                if plan is None
                and question is not None
                and await was_asked(observer, question, source.author_person_id)
                else None
            )
            observed = plan is None and not (
                source.kind == "private" and (personal or source.reply_to_event_id is not None)
            )
            if observed:
                prepared = await self.prepare_event_waits(observer, conversation_id)
        if plan is not None:
            if prepare_source is not None and not await prepare_source():
                return None
            text = await prepare_reply_media() if prepare_reply_media else None
            answer = plan.payload(text)
            # A direct reply can arrive before its question wait is registered.
            if direct and plan.question:
                answer["direct"] = True
            payload = encode_json(answer)
            async with self.repository.database.immediate_session() as writer:
                identity = await publish_reply(
                    self.repository,
                    writer,
                    plan,
                    source_key=f"user-reply:{event_id}:{plan.target}",
                    payload=payload,
                )
                if identity is not None and on_delivery:
                    await on_delivery(writer, identity)
            return WorkInputMatch(identity, "reply") if identity is not None else None
        if asked is not None:
            if prepare_source is not None and not await prepare_source():
                return None
            prepare_source = None
            async with self.repository.database.immediate_session() as writer:
                await self.answer(writer, asked.owner, event_id, {asked.event_id})
        if not observed:
            return None
        matched = await self._match_prepared_event(
            event_id=event_id,
            kind="conversation",
            direct_request=direct,
            conversation_id=conversation_id,
            prepared=prepared,
            on_delivery=on_delivery,
            prepare_source=prepare_source,
        )
        return WorkInputMatch(matched, "wait") if matched is not None else None

    @staticmethod
    def _due_query(status: str = "active", *, work_ids: set[str] | None = None) -> Any:
        predicate = waits.c.status == status
        if work_ids is not None:
            # An IN list plus time ordering can make SQLite walk every active
            # wait. Seek the unique active binding of each notified owner first.
            owners = func.json_each(encode_json(list(work_ids))).table_valued("value")
            active = (
                select(waits.c.id)
                .where(predicate, waits.c.work_id == owners.c.value)
                .correlate(owners)
                .scalar_subquery()
            )
            predicate = waits.c.id.in_(select(active).select_from(owners))
        return (
            select(
                waits.c.id,
                waits.c.work_id,
                waits.c.conversation_id,
                waits.c.generation,
                waits.c.principal_kind,
                waits.c.principal_id,
                waits.c.mode,
                waits.c.conditions_json,
                waits.c.deadline,
                waits.c.created,
                CanonicalConversationModel.generation.label("current_generation"),
                work.c.generation.label("work_generation"),
                work.c.state.label("work_state"),
                func.json_extract(work.c.checkpoint_json, "$.move_id").label("move_id"),
                func.coalesce(
                    func.json_extract(work.c.source_json, "$.principal_kind"), "person"
                ).label("work_source_kind"),
                func.json_extract(work.c.source_json, "$.actor_person_id").label(
                    "work_source_person_id"
                ),
            )
            .select_from(
                waits.outerjoin(
                    CanonicalConversationModel,
                    CanonicalConversationModel.id == waits.c.conversation_id,
                ).outerjoin(work, work.c.id == waits.c.work_id)
            )
            .where(predicate)
        )

    @staticmethod
    def _observe_due(
        binding: Any,
        conditions: list[dict[str, Any]],
        states: dict[tuple[str, str], dict[str, Any]] | None,
        now: float,
    ) -> tuple[list[dict[str, Any]], str] | None:
        if (
            binding["current_generation"] != binding["generation"]
            or binding["work_generation"] != binding["generation"]
            or binding["work_state"] in {None, "completed", "failed", "cancelled"}
        ):
            return [], "invalidated"
        for condition in conditions:
            if isinstance(condition.get("matched"), dict):
                condition["matched"].pop("text", None)
        changed = False
        for condition in conditions:
            if condition["matched"] is not None:
                continue
            if condition["kind"] == "time_due" and condition["due"] <= now:
                condition["matched"] = {
                    "kind": "time_due",
                    "due": condition["due"],
                    "observed_at": now,
                }
                changed = True
            elif condition["kind"] == "owned_run" and states is not None:
                state = WorkWaitRepository._bound_run_state(binding["work_id"], condition, states)
                if state is not None and state["status"] in {
                    "completed",
                    "succeeded",
                    "failed",
                    "cancelled",
                    "detached",
                    "uncertain",
                    "unknown",
                }:
                    condition["matched"] = {
                        "kind": "owned_run",
                        "run_id": condition["run_id"],
                        **state,
                    }
                    # A recorded owner loss is carried by the match (its reason).
                    condition.pop("lost", None)
                    changed = True
        done = (
            any(c["matched"] is not None for c in conditions)
            if binding["mode"] == "any"
            else all(c["matched"] is not None for c in conditions)
        )
        expired = binding["deadline"] is not None and binding["deadline"] <= now
        if done or expired:
            return conditions, "deadline" if expired and not done else "signal"
        return (conditions, "partial") if changed else None

    @staticmethod
    def _bound_run_state(
        owner: str,
        condition: dict[str, Any],
        states: dict[tuple[str, str], dict[str, Any]],
    ) -> dict[str, Any] | None:
        if "native_terminal" in condition:
            return {"status": condition["native_terminal"]}
        if "after_result" in condition:
            # Only a result published after the one this Work read, or the fact that
            # none can come any more; progress, a new turn or silence is neither.
            # A newer result wins over the loss of its owner recorded before this tick.
            following = states[owner, condition["run_id"]]
            if following["revision"] > condition["after_result"]:
                return {"status": following["status"]}
            lost = following["lost"] or condition.get("lost")
            if lost is not None:
                return {"status": "unknown", "reason": lost}
            return None
        current = states.get((owner, condition["run_id"]))
        native_runs = condition.get("native_runs")
        if not native_runs:
            return current
        originals = [states.get((owner, run)) for run in native_runs]
        if all(item and item["status"] != "waiting" for item in originals):
            return next(
                (
                    item
                    for item in originals
                    if item and item["status"] not in {"completed", "succeeded"}
                ),
                originals[-1],
            )
        return current

    @staticmethod
    async def _bind_delegation_runs(
        session: AsyncSession,
        conditions: list[dict[str, Any]],
        work_id: str,
        followups: Callable[[str, str], frozenset[str] | None] | None,
    ) -> None:
        """Register the pending native batch before the same child can be reused.

        An ended record whose current result this Work has already read waits for its
        next result (``after_result``) when the live process of its executor states
        it holds that record's native owner (``followups(device, instance)`` reads the
        connection's ``owners``; given for ``any`` waits only). Otherwise its terminal
        satisfies the wait.
        """
        from yuki.external_agents.db_models import AgentOperationModel
        from yuki.runtime.subagent_schema import children, result_revision
        from yuki.sandbox.db_models import SandboxTaskRunModel

        records = {c["run_id"] for c in conditions if c["kind"] == "owned_run"}
        if not records:
            return
        runs = await session.execute(
            select(AgentOperationModel.work_id, AgentOperationModel.run_id)
            .join(SandboxTaskRunModel, SandboxTaskRunModel.request_id == AgentOperationModel.id)
            .where(
                AgentOperationModel.work_id.in_(records),
                AgentOperationModel.detached_at.is_(None),
                SandboxTaskRunModel.status == "waiting",
            )
        )
        # A completed batch can be reused between registration and first polling.
        native = {
            identity: (state, revision, json.loads(executor))
            for identity, state, revision, executor in await session.execute(
                select(work.c.id, work.c.state, result_revision, children.c.executor_json)
                .join(children, children.c.work_id == work.c.id)
                .where(work.c.id.in_(records), children.c.executor_json.is_not(None))
            )
        }
        batches: dict[str, list[str]] = {}
        for owner, run in runs:
            batches.setdefault(owner, []).append(run)
        for condition in conditions:
            if condition["kind"] != "owned_run":
                continue
            record = condition["run_id"]
            if record in native and native[record][0] in TERMINAL:
                state, revision, executor = native[record]
                if followups is not None and await WorkWaitRepository._follows_read_result(
                    session, work_id, record, state, revision, executor, followups
                ):
                    condition["after_result"] = revision
                else:
                    condition["native_terminal"] = state
            elif record in batches:
                condition["native_runs"] = sorted(batches[record])
            elif record in native:
                # Open with no run out: its turn broke and brings no result.
                condition["native_terminal"] = "unknown"

    @staticmethod
    async def owner_lost(session: AsyncSession, records: set[str], reason: str) -> None:
        """No native owner can send these records' next results any more (writer).

        Written once on the active waits for them, beside ``after_result``; the next
        tick delivers it as ``unknown`` unless a newer result was published first.
        """
        if not records:
            return
        conditions = func.json_each(waits.c.conditions_json).table_valued("value")
        rows = await session.execute(
            select(waits.c.id, waits.c.work_id, waits.c.conditions_json)
            .select_from(waits)
            .join(conditions, true())
            .where(
                waits.c.status == "active",
                func.json_extract(conditions.c.value, "$.kind") == "owned_run",
                func.json_extract(conditions.c.value, "$.after_result").is_not(None),
                func.json_extract(conditions.c.value, "$.matched").is_(None),
                func.json_extract(conditions.c.value, "$.lost").is_(None),
                func.json_extract(conditions.c.value, "$.run_id").in_(records),
            )
            .distinct()
        )
        for identity, owner, encoded in rows.all():
            mark_run_results(session, {owner})
            decoded = json.loads(encoded)
            for condition in decoded:
                if (
                    condition["kind"] == "owned_run"
                    and "after_result" in condition
                    and condition["matched"] is None
                    and condition["run_id"] in records
                ):
                    condition.setdefault("lost", reason)
            await session.execute(
                update(waits)
                .where(waits.c.id == identity, waits.c.status == "active")
                .values(conditions_json=encode_json(decoded), updated=time.time())
            )

    @staticmethod
    async def _follows_read_result(
        session: AsyncSession,
        work_id: str,
        record: str,
        state: str,
        revision: int,
        executor: dict[str, Any],
        followups: Callable[[str, str], frozenset[str] | None],
    ) -> bool:
        """This Work read the record's stored result (its notice at the revision it was
        published at), a follow-up turn can still reopen the record (a cancelled one
        stays cancelled), its executor follows up on a live connection, and either that
        process states it holds the native owner of one of the record's inputs or stored
        facts say why no next result can come (released, session taken over: delivered
        as ``unknown`` with that reason). Otherwise the record's terminal satisfies the
        wait."""
        from yuki.external_agents.db_models import AgentInstanceModel
        from yuki.external_agents.delegation import (
            FOLLOWED,
            holds_owner,
            native_owner,
            relationship_ended,
        )

        if state not in FOLLOWED:
            return False
        read = await session.scalar(
            select(inputs.c.id).where(
                inputs.c.source_key == f"worker-result:{record}:{revision}",
                inputs.c.work_id == work_id,
                inputs.c.state.in_(("staged", "consumed")),
            )
        )
        if read is None:
            return False
        device_id, local_id = (
            await session.execute(
                select(AgentInstanceModel.device_id, AgentInstanceModel.local_id).where(
                    AgentInstanceModel.id == executor["instance_id"]
                )
            )
        ).one()
        held = followups(device_id, local_id)
        if held is None:
            return False
        if await holds_owner(session, record, held):
            return True
        owner = await session.scalar(native_owner(record))
        return owner is not None and await relationship_ended(session, owner) is not None

    @staticmethod
    def _requested_runs(bindings: Any, conditions: dict[str, list[dict[str, Any]]]) -> str:
        pairs = {
            (row["work_id"], run_id)
            for row in bindings
            for c in conditions[row["id"]]
            if c["kind"] == "owned_run" and c["matched"] is None and "after_result" not in c
            for run_id in [c["run_id"], *c.get("native_runs", [])]
        }
        return encode_json([{"owner": owner, "run": run} for owner, run in sorted(pairs)])

    @staticmethod
    async def _next_results(
        session: AsyncSession, bindings: Any, conditions: dict[str, list[dict[str, Any]]]
    ) -> dict[tuple[str, str], dict[str, Any]]:
        """Facts of records waited on past a read result: newest result, or why none."""
        from yuki.external_agents.delegation import next_result

        wanted = sorted(
            {
                (row["work_id"], c["run_id"])
                for row in bindings
                for c in conditions[row["id"]]
                if c["kind"] == "owned_run" and c["matched"] is None and "after_result" in c
            }
        )
        return {key: await next_result(session, key[1]) for key in wanted}

    @staticmethod
    def _owned_runs_query(requested_json: str) -> Any:
        """Registration proved who may wait for these runs; a tick reads their states."""
        from yuki.sandbox.db_models import SandboxTaskRunModel

        records = func.json_each(requested_json).table_valued("value")
        requested = select(
            func.json_extract(records.c.value, "$.owner").label("owner_id"),
            func.json_extract(records.c.value, "$.run").label("run_id"),
        ).cte("requested_runs")
        owned_work = select(
            requested.c.owner_id,
            requested.c.run_id,
            work.c.state,
            literal(None).label("completion_json"),
            literal(False).label("sandbox"),
        ).select_from(requested.join(work, work.c.id == requested.c.run_id))
        owned_sandbox = select(
            requested.c.owner_id,
            requested.c.run_id,
            SandboxTaskRunModel.status,
            SandboxTaskRunModel.completion_json,
            literal(True),
        ).select_from(
            requested.join(SandboxTaskRunModel, SandboxTaskRunModel.run_id == requested.c.run_id)
        )
        return owned_work.union_all(owned_sandbox)

    @staticmethod
    def _run_states(rows: Any) -> dict[tuple[str, str], dict[str, Any]]:
        states = {
            (owner, run): {"status": state} for owner, run, state, _, sandbox in rows if not sandbox
        }
        for owner, run, state, completion, sandbox in rows:
            if not sandbox or (owner, run) in states:
                continue
            if state == "completed" and completion:
                receipt = json.loads(completion)
                states[owner, run] = {
                    "status": receipt.get("operation_status", receipt.get("status", state)),
                    **{
                        name: receipt[name]
                        for name in ("operation_status", "native_status", "native_pending")
                        if name in receipt
                    },
                }
            else:
                states[owner, run] = {"status": state}
        return states

    @staticmethod
    async def _owned_runs_current(session: AsyncSession, query: Any, original: Any) -> bool:
        current = query.subquery()
        if not original:
            return not await session.scalar(select(current).exists().select())
        columns = tuple(current.c)
        if await session.scalar(select(func.count()).select_from(current)) != len(original):
            return False
        # Keep bind counts below SQLite's native budget even for many owned runs.
        for start in range(0, len(original), 32):
            page = original[start : start + 32]
            expected = (
                values(*(column(c.key, c.type) for c in columns))
                .data([tuple(row) for row in page])
                .cte("prepared_wait_runs")
            )
            matched = await session.scalar(
                select(func.count())
                .select_from(
                    current.join(
                        expected,
                        (current.c.owner_id == expected.c.owner_id)
                        & (current.c.run_id == expected.c.run_id)
                        & (current.c.sandbox == expected.c.sandbox),
                    )
                )
                .where(*(c.is_not_distinct_from(expected.c[c.key]) for c in columns))
            )
            if matched != len(page):
                return False
        return True

    PAGE_SIZE = 128

    async def deliver_due(  # noqa: C901, PLR0912
        self, now: float | None = None, *, work_ids: set[str] | None = None
    ) -> int:
        """Prepare conditions and completion bodies, then prove their actual source rows."""
        from copy import deepcopy

        observed_at = time.time() if now is None else now
        prepared: dict[str, dict[str, Any]] = {}
        decoded: dict[str, list[dict[str, Any]]] = {}
        selected_runs: dict[tuple[str, str, bool], Any] = {}
        selected_states: dict[tuple[str, str], dict[str, Any]] = {}
        selected_next: dict[tuple[str, str], dict[str, Any]] = {}
        cursor: tuple[float, str] | None = None
        async with self.repository.database.read_session() as reader:
            while len(prepared) < self.PAGE_SIZE:
                query = (
                    self._due_query(work_ids=work_ids)
                    .order_by(waits.c.created, waits.c.id)
                    .limit(self.PAGE_SIZE)
                )
                if cursor is not None:
                    query = query.where(tuple_(waits.c.created, waits.c.id) > cursor)
                rows = (await reader.execute(query)).mappings().all()
                if not rows:
                    break
                page_conditions = {row["id"]: json.loads(row["conditions_json"]) for row in rows}
                run_query = self._owned_runs_query(self._requested_runs(rows, page_conditions))
                page_runs = (await reader.execute(run_query)).all()
                states = self._run_states(page_runs)
                following = await self._next_results(reader, rows, page_conditions)
                states.update(following)
                by_owner: dict[str, list[Any]] = {}
                for run in page_runs:
                    by_owner.setdefault(run.owner_id, []).append(run)
                for binding in rows:
                    if (
                        self._observe_due(
                            binding, deepcopy(page_conditions[binding["id"]]), states, observed_at
                        )
                        is not None
                    ):
                        prepared[binding["id"]] = dict(binding)
                        decoded[binding["id"]] = page_conditions[binding["id"]]
                        for run in by_owner.get(binding["work_id"], ()):
                            selected_runs[run.owner_id, run.run_id, run.sandbox] = run
                            selected_states[run.owner_id, run.run_id] = states[
                                run.owner_id, run.run_id
                            ]
                        for key, fact in following.items():
                            if key[0] == binding["work_id"]:
                                selected_next[key] = selected_states[key] = fact
                        if len(prepared) == self.PAGE_SIZE:
                            break
                cursor = rows[-1]["created"], rows[-1]["id"]
                if len(rows) < self.PAGE_SIZE:
                    break
            if not prepared:
                return 0
        run_query = self._owned_runs_query(self._requested_runs(prepared.values(), decoded))
        runs = list(selected_runs.values())
        count = 0
        async with self.repository.database.immediate_session() as writer:
            if not await self._owned_runs_current(writer, run_query, runs) or (
                await self._next_results(writer, prepared.values(), decoded) != selected_next
            ):
                return 0  # Time and owned-run signals remain durable for the next poll.
            current = time.time() if now is None else now
            rows = (
                (
                    await writer.execute(
                        self._due_query(work_ids={item["work_id"] for item in prepared.values()})
                        .where(waits.c.id.in_(tuple(prepared)))
                        .order_by(waits.c.created, waits.c.id)
                    )
                )
                .mappings()
                .all()
            )
            for binding in rows:
                before = prepared[binding["id"]]
                if any(
                    binding[key] != before[key]
                    for key in (
                        "work_id",
                        "conversation_id",
                        "generation",
                        "principal_kind",
                        "principal_id",
                        "mode",
                        "conditions_json",
                        "deadline",
                    )
                ):
                    continue
                observation = self._observe_due(
                    binding, decoded[binding["id"]], selected_states, current
                )
                if observation is None:
                    continue
                conditions, reason = observation
                if reason in {"invalidated", "partial"}:
                    changes: dict[str, Any] = {"updated": current}
                    if reason == "invalidated":
                        changes["status"] = "invalidated"
                    else:
                        changes["conditions_json"] = encode_json(conditions)
                    await writer.execute(
                        update(waits)
                        .where(waits.c.id == binding["id"], waits.c.status == "active")
                        .values(**changes)
                    )
                elif await self._deliver(writer, dict(binding), conditions, reason, current):
                    count += 1
        return count
