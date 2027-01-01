"""Durable claims for social effects; uncertainty is never a retry instruction."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID, uuid4

from sqlalchemy import case, func, or_, select, tuple_, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.gateway.social import TransportEffectError, TransportReceipt
from yuki.identity.db_models import CanonicalPersonModel, CanonicalSpaceModel
from yuki.identity.person_identity import same_person_id
from yuki.persistence.commit_hints import mark_change, scope_commit
from yuki.persistence.database import Database
from yuki.persistence.models import ChatEventModel
from yuki.persistence.unit_of_work import optional_session
from yuki.runtime.work_moves import DeliveryChoice
from yuki.runtime.work_notifications import mark_works, work_readers
from yuki.social.db_models import SocialEmojiIntentModel, SocialOperationModel
from yuki.social.models import OperationStatus, SocialError, SocialReceipt, SocialTarget
from yuki.social.source_keys import social_call_key, social_source_key

if TYPE_CHECKING:
    from yuki.runtime.effect_outcomes import ResultCapture

_ACTIONS = frozenset(
    {
        "send_message",
        "send_message_sequence",
        "send_file_caption",
        "poke_person",
        "interact",
        "recall_own_message",
    }
)


def sequence_prefix(tool_call_id: str) -> str:
    """The stable child-key prefix of one send_message_sequence parent."""
    return f"seq:{hashlib.sha256(social_call_key(tool_call_id).encode()).hexdigest()[:24]}:"


def model_status(value: object) -> object:
    """One delivery vocabulary for the model: never handed over reads ``not_sent``."""
    if value in {"uncertain", "executing"}:
        return "unknown"
    return "not_sent" if value == "prepared" else value


def delivery_status(states: list[str], *, complete: bool) -> str:
    """The overall result preserves the old partial/unknown contract."""
    if (
        not complete
        or not states
        or any(model_status(state) in {"not_sent", "unknown"} for state in states)
    ):
        return "uncertain"
    return "succeeded" if all(state == "succeeded" for state in states) else "failed"


def ordered_children(parent: Any, by_call: dict[tuple[str, str], Any]) -> list[Any]:
    """Look up only exact physical slots of this plan, never all sends in the turn."""
    prefix = sequence_prefix(parent.tool_call_id)
    parts = []
    for index in range(parent.planned_parts or 0):
        row = by_call.get((parent.source_turn_id, f"{prefix}{index}"))
        if row is not None and (
            row.action != "send_message"
            or row.source_conversation_id != parent.source_conversation_id
            or row.target_kind != parent.target_kind
            or row.target_id != parent.target_id
            or row.parent_operation_id not in (None, parent.id)
        ):
            row = None
        parts.append(row)
    return parts


def delivery_summary(
    parent: Any, by_call: dict[tuple[str, str], Any], *, direct_count: int | None = 1
) -> dict[str, Any]:
    """A content-free presentation. Never infer a total from surviving child rows."""
    split = parent.action == "send_message_sequence"
    rows = ordered_children(parent, by_call) if split else [parent]
    if not split and direct_count != 1:
        caption = by_call.get((f"social-caption:{parent.id}", "caption"))
        if caption is not None and (
            caption.action != "send_file_caption"
            or caption.source_conversation_id != parent.source_conversation_id
            or caption.target_kind != parent.target_kind
            or caption.target_id != parent.target_id
        ):
            caption = None
        if caption is not None or direct_count == 2:
            rows.append(caption)
    states = [row.status if row is not None else "not_sent" for row in rows]
    parts = []
    for row, state in zip(rows, states, strict=True):
        part: dict[str, Any] = {"status": model_status(state)}
        if row is None:
            part["error"] = "missing_receipt"
        else:
            # A reserved slot identifies a child even before an attempt (including pre-0188).
            part["operation_id"] = row.id
            if state != "prepared":
                if row.event_id is not None:
                    part["event_id"] = row.event_id
                if row.error_category is not None:
                    part["error"] = row.error_category
        parts.append(part)
    total = parent.planned_parts if split else direct_count
    return {
        "operation_id": parent.id,
        "total": total,
        "parts": parts,
        "status": model_status(delivery_status(states, complete=bool(total))),
        "stopped": split and parent.status == "failed",
        "error": parent.error_category,
    }


SUMMARY_COLUMNS = (
    SocialOperationModel.id,
    SocialOperationModel.source_turn_id,
    SocialOperationModel.tool_call_id,
    SocialOperationModel.source_conversation_id,
    SocialOperationModel.action,
    SocialOperationModel.parent_operation_id,
    SocialOperationModel.planned_parts,
    SocialOperationModel.target_kind,
    SocialOperationModel.target_id,
    SocialOperationModel.event_id,
    SocialOperationModel.status,
    SocialOperationModel.error_category,
)


async def delivery_facts_many(
    session: AsyncSession, operation_ids: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """Batch read authorized original operations, with no message bodies or platform IDs."""
    original = list(dict.fromkeys(operation_ids))
    if not original:
        return {}
    from yuki.runtime.work_recovery_schema import deliveries

    ids = func.json_each(json.dumps(original)).table_valued("value")
    parents = {
        item.id: item
        for item in await session.execute(
            select(
                *SUMMARY_COLUMNS,
                case(
                    (SocialOperationModel.action != "send_message", 1),
                    (SocialOperationModel.parent_operation_id.is_not(None), 1),
                    (func.json_type(SocialOperationModel.prepared_json, "$.parts") == "array", 1),
                    else_=deliveries.c.message_count,
                ).label("direct_count"),
            )
            .outerjoin(deliveries, deliveries.c.id == SocialOperationModel.id)
            .where(SocialOperationModel.id.in_(select(ids.c.value)))
        )
    }
    keys = [
        (item.source_turn_id, f"{sequence_prefix(item.tool_call_id)}{index}")
        for item in parents.values()
        if item.action == "send_message_sequence"
        for index in range(item.planned_parts or 0)
    ]
    keys.extend(
        (f"social-caption:{item.id}", "caption")
        for item in parents.values()
        if item.direct_count != 1
    )
    children = {}
    if keys:
        selected = func.json_each(json.dumps(keys)).table_valued("value")
        operations = await session.execute(
            select(*SUMMARY_COLUMNS).where(
                tuple_(SocialOperationModel.source_turn_id, SocialOperationModel.tool_call_id).in_(
                    select(
                        func.json_extract(selected.c.value, "$[0]"),
                        func.json_extract(selected.c.value, "$[1]"),
                    )
                )
            )
        )
        children = {(item.source_turn_id, item.tool_call_id): item for item in operations}
    return {
        key: delivery_summary(parents[key], children, direct_count=parents[key].direct_count)
        for key in original
        if key in parents
    }


def describe_parts(parts: list[dict[str, Any]], prepared: dict[str, Any]) -> None:
    """Enrich the existing positions, without inferring a plan from surviving receipts."""
    layouts = prepared.get("parts") or ([prepared["message"]] if "message" in prepared else [])
    for part, layout in zip(parts, layouts, strict=False):
        part["text_planned"] = bool(layout["text"])
        if layout["media"] and prepared.get("artifact") is not None:
            part.update(prepared["artifact"])


def part_views(parts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Planned parts in their original order, for the send result and the receipt query.

    Each part names what it carried and its own receipt; chat text is never copied.
    """
    views = []
    for index, part in enumerate(parts):
        status = model_status(part.get("status"))
        media = "sticker" if part.get("is_sticker") else part.get("attachment_kind")
        kinds = [str(media)] if media else []
        if part.get("text_planned"):
            kinds.append("text")
        view = {
            "index": index,
            "kind": "+".join(kinds) or None,
            "status": status,
            # A part never handed to the platform has no attempt to check.
            "operation_id": part.get("operation_id") if status != "not_sent" else None,
            "event_id": part.get("event_id"),
            "error": part.get("error_category") or part.get("error"),
        }
        views.append({key: value for key, value in view.items() if value is not None})
    return views


def sticker_view(emoji: dict[str, Any]) -> dict[str, Any]:
    """The asynchronous sticker's own outcome, kept apart from the text parts."""
    view = {
        "status": model_status(emoji.get("status")),
        "operation_id": emoji.get("operation_id"),
        "error": emoji.get("error") or emoji.get("error_category"),
    }
    return {key: value for key, value in view.items() if value}


def payload_hash(
    action: str, target: SocialTarget, payload: dict[str, Any], conversation_id: str
) -> str:
    encoded = json.dumps(
        {
            "action": action,
            "target": target.model_dump(mode="json"),
            "payload": payload,
            "source_conversation_id": conversation_id,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True, slots=True)
class SocialSettlement:
    receipt: SocialReceipt
    prepared_json: str | None

    def result(self) -> SocialReceipt:
        """Decode the exact persisted plan after its settlement writer has exited."""
        return self.receipt.model_copy(
            update={
                "prepared": json.loads(self.prepared_json)
                if self.prepared_json is not None
                else None
            }
        )


async def check_new_plan(
    session: AsyncSession, choice: DeliveryChoice | None, before_delivery: Callable[[], None] | None
) -> None:
    """Check only the first acceptance. Existing plans keep their original delivery."""
    if choice is not None:
        await choice.check(session)
    if before_delivery is not None:
        before_delivery()


def _prepared_json(prepared: dict[str, Any] | None, choice: DeliveryChoice | None) -> str | None:
    if prepared is None:
        return None
    if choice is not None:
        # The plan transaction checks this exact version. Null is the original
        # entry, distinct from a send that never used the Work's default route.
        prepared = {**prepared, "work_move_id": choice.move_id}
    return json.dumps(prepared, ensure_ascii=False)


class SocialOperationRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    @staticmethod
    async def _same_target(
        session: AsyncSession, row: SocialOperationModel, target: SocialTarget
    ) -> bool:
        if row.target_kind != target.kind:
            return False
        if row.target_id == str(target.id):
            return True
        if target.kind != "person":
            return False
        return await same_person_id(session, row.target_id, str(target.id))

    async def prepare(  # noqa: C901, PLR0912
        self,
        *,
        source_turn_id: str,
        tool_call_id: str,
        source_conversation_id: str,
        action: str,
        target: SocialTarget,
        payload: dict[str, Any],
        planned_parts: int | None = None,
        before_delivery: Callable[[], None] | None = None,
        work_effect: ResultCapture | None = None,
        choice: DeliveryChoice | None = None,
        prepared: dict[str, Any] | None = None,
    ) -> SocialReceipt:
        if action not in _ACTIONS or not source_turn_id or not tool_call_id:
            raise SocialError("invalid_operation")
        tool_call_id = social_call_key(tool_call_id)
        if planned_parts is not None and (
            action != "send_message_sequence" or type(planned_parts) is not int or planned_parts < 1
        ):
            raise SocialError("invalid_operation")
        source_turn_id = social_source_key(source_turn_id)
        prepared_json = _prepared_json(prepared, choice)
        original_target = target
        while True:
            async with self.database.read_session() as reader:
                existing = await reader.scalar(
                    select(SocialOperationModel).where(
                        SocialOperationModel.source_turn_id == source_turn_id,
                        SocialOperationModel.tool_call_id == tool_call_id,
                    )
                )
                target = original_target
                if existing is not None:
                    if not await self._same_target(reader, existing, original_target):
                        raise SocialError("idempotency_conflict")
                    target = SocialTarget(kind=existing.target_kind, id=UUID(existing.target_id))
                digest = payload_hash(action, target, payload, source_conversation_id)
                if existing is not None:
                    if existing.planned_parts != planned_parts or existing.payload_hash != digest:
                        raise SocialError("idempotency_conflict")
                    if work_effect is None:
                        return self._receipt(existing)
            async with self.database.immediate_session() as session:
                readers = await work_readers(session, work_effect.work_id) if work_effect else []
                target_row = await session.get(
                    CanonicalPersonModel if target.kind == "person" else CanonicalSpaceModel,
                    str(target.id),
                )
                if target_row is None:
                    raise SocialError("target_not_found")
                if existing is None:
                    await check_new_plan(session, choice, before_delivery)
                now = datetime.now(UTC)
                await session.execute(
                    insert(SocialOperationModel)
                    .values(
                        id=str(uuid4()),
                        source_turn_id=source_turn_id,
                        tool_call_id=tool_call_id,
                        source_conversation_id=source_conversation_id,
                        action=action,
                        payload_hash=digest,
                        planned_parts=planned_parts,
                        prepared_json=prepared_json,
                        target_kind=target.kind,
                        target_id=str(target.id),
                        status=OperationStatus.PREPARED.value,
                        created_at=now,
                        updated_at=now,
                    )
                    .on_conflict_do_nothing(index_elements=["source_turn_id", "tool_call_id"])
                )
                row = await session.scalar(
                    select(SocialOperationModel).where(
                        SocialOperationModel.source_turn_id == source_turn_id,
                        SocialOperationModel.tool_call_id == tool_call_id,
                    )
                )
                assert row is not None
                if not await self._same_target(session, row, original_target):
                    raise SocialError("idempotency_conflict")
                if (row.target_kind, row.target_id) != (target.kind, str(target.id)):
                    # A concurrent first preparation chose another now-merged
                    # physical Person. Prepare that original hash after exiting.
                    continue
                if row.planned_parts != planned_parts or row.payload_hash != digest:
                    raise SocialError("idempotency_conflict")
                if work_effect is not None:
                    from yuki.runtime.work_repository import WorkRepository

                    await WorkRepository.bind_domain_receipt(
                        session, work_effect.work_id, work_effect.effect_key, f"social:{row.id}"
                    )
                mark_works(session, readers)
                mark_change(session, "delivery", conversation=source_conversation_id)
                scope_commit(session)
            return self._receipt(row)

    async def prepare_sequence(  # noqa: C901
        self,
        *,
        source_turn_id: str,
        tool_call_id: str,
        source_conversation_id: str,
        target: SocialTarget,
        payload: dict[str, Any],
        parts: tuple[dict[str, Any], ...],
        before_delivery: Callable[[], None] | None = None,
        work_effect: ResultCapture | None = None,
        choice: DeliveryChoice | None = None,
        prepared: dict[str, Any] | None = None,
    ) -> tuple[SocialReceipt, bool]:
        """Freeze the physical plan once; later callers read the same original parts."""
        source_turn_id = social_source_key(source_turn_id)
        tool_call_id = social_call_key(tool_call_id)
        prefix = sequence_prefix(tool_call_id)
        prepared_json = _prepared_json(prepared, choice)
        original_target = target
        while True:
            async with self.database.read_session() as reader:
                row = await reader.scalar(
                    select(SocialOperationModel).where(
                        SocialOperationModel.source_turn_id == source_turn_id,
                        SocialOperationModel.tool_call_id == tool_call_id,
                    )
                )
            target = (
                SocialTarget(kind=row.target_kind, id=UUID(row.target_id))
                if row is not None
                else original_target
            )
            digest = payload_hash("send_message_sequence", target, payload, source_conversation_id)
            part_digests = tuple(
                payload_hash("send_message", target, part, source_conversation_id) for part in parts
            )
            async with self.database.immediate_session() as session:
                readers = await work_readers(session, work_effect.work_id) if work_effect else []
                row = await session.scalar(
                    select(SocialOperationModel).where(
                        SocialOperationModel.source_turn_id == source_turn_id,
                        SocialOperationModel.tool_call_id == tool_call_id,
                    )
                )
                if row is not None:
                    if not await self._same_target(session, row, original_target):
                        raise SocialError("idempotency_conflict")
                    if (row.target_kind, row.target_id) != (target.kind, str(target.id)):
                        continue
                children = list(
                    await session.scalars(
                        select(SocialOperationModel).where(
                            SocialOperationModel.source_turn_id == source_turn_id,
                            SocialOperationModel.tool_call_id.startswith(prefix),
                            SocialOperationModel.action == "send_message",
                        )
                    )
                )
                children_by_key = {item.tool_call_id: item for item in children}
                if row is None:
                    await check_new_plan(session, choice, before_delivery)
                    now = datetime.now(UTC)
                    row = SocialOperationModel(
                        id=str(uuid4()),
                        source_turn_id=source_turn_id,
                        tool_call_id=tool_call_id,
                        source_conversation_id=source_conversation_id,
                        action="send_message_sequence",
                        payload_hash=digest,
                        planned_parts=len(parts),
                        prepared_json=prepared_json,
                        target_kind=target.kind,
                        target_id=str(target.id),
                        status=OperationStatus.PREPARED.value,
                        created_at=now,
                        updated_at=now,
                    )
                    session.add(row)
                    part_ids = tuple(str(uuid4()) for _ in part_digests)
                    for index, digest_part in enumerate(part_digests):
                        session.add(
                            SocialOperationModel(
                                id=part_ids[index],
                                source_turn_id=source_turn_id,
                                tool_call_id=f"{prefix}{index}",
                                parent_operation_id=row.id,
                                source_conversation_id=source_conversation_id,
                                action="send_message",
                                payload_hash=digest_part,
                                target_kind=target.kind,
                                target_id=str(target.id),
                                status=OperationStatus.PREPARED.value,
                                created_at=now,
                                updated_at=now,
                            )
                        )
                    dispatch = True
                else:
                    if (
                        row.source_conversation_id != source_conversation_id
                        or row.target_kind != target.kind
                        or row.target_id != str(target.id)
                        or row.action != "send_message_sequence"
                        or row.payload_hash != digest
                        or row.planned_parts != len(parts)
                    ):
                        raise SocialError("idempotency_conflict")
                    for index, digest_part in enumerate(part_digests):
                        child = children_by_key.get(f"{prefix}{index}")
                        if child is None or child.payload_hash != digest_part:
                            raise SocialError("idempotency_conflict")
                    part_ids = tuple(children_by_key[f"{prefix}{i}"].id for i in range(len(parts)))
                    dispatch = row.status == "prepared" and all(
                        child.status == "prepared" for child in children
                    )
                if work_effect is not None:
                    from yuki.runtime.work_repository import WorkRepository

                    await WorkRepository.bind_domain_receipt(
                        session, work_effect.work_id, work_effect.effect_key, f"social:{row.id}"
                    )
                mark_works(session, readers)
                mark_change(session, "delivery", conversation=source_conversation_id)
                scope_commit(session)
            return self._receipt(row).model_copy(update={"part_ids": part_ids}), dispatch

    async def claim(  # noqa: C901
        self,
        operation_id: str,
        *,
        presence_id: str,
        session: AsyncSession | None = None,
        expected_payload_hash: str | None = None,
        parent_operation_id: str | None = None,
        sequence_part_index: int | None = None,
        resume_local: bool = False,
        dispatch_source: str | None = None,
    ) -> bool:
        """Commit the send boundary before issuing any network action."""
        async with optional_session(self.database, session, write=True) as active:
            operation = SocialOperationModel
            predicates = [
                operation.id == operation_id,
                operation.parent_operation_id == parent_operation_id,
                operation.status == ("executing" if resume_local else "prepared"),
            ]
            if parent_operation_id is not None:
                parent = (
                    await active.execute(
                        select(*SUMMARY_COLUMNS, operation.next_part, operation.presence_id).where(
                            operation.id == parent_operation_id
                        )
                    )
                ).first()
                index = sequence_part_index
                if (
                    parent is None
                    or parent.action != "send_message_sequence"
                    or parent.status != "prepared"
                    or index is None
                    or not 0 <= index < (parent.planned_parts or 0)
                ):
                    return False
                prefix = sequence_prefix(parent.tool_call_id)
                predicates.extend(
                    (
                        operation.source_turn_id == parent.source_turn_id,
                        operation.source_conversation_id == parent.source_conversation_id,
                        operation.tool_call_id == f"{prefix}{index}",
                        operation.action == "send_message",
                        operation.target_kind == parent.target_kind,
                        operation.target_id == parent.target_id,
                    )
                )
                if index == 0:
                    if dispatch_source is None or parent.next_part is not None:
                        return False
                else:
                    if parent.next_part != index or parent.presence_id != presence_id:
                        return False
                    confirmed = await active.scalar(
                        select(operation.id).where(
                            operation.parent_operation_id == parent.id,
                            operation.source_turn_id == parent.source_turn_id,
                            operation.tool_call_id == f"{prefix}{index - 1}",
                            operation.status == "succeeded",
                        )
                    )
                    if confirmed is None:
                        return False
            if resume_local:
                predicates.extend(
                    (
                        SocialOperationModel.presence_id == presence_id,
                        SocialOperationModel.event_id.is_(None),
                        SocialOperationModel.original_event_id.is_(None),
                        SocialOperationModel.platform_reference.is_(None),
                        func.json_extract(
                            SocialOperationModel.prepared_json, "$.route.local_ledger"
                        )
                        == 1,
                    )
                )
            if expected_payload_hash is not None:
                predicates.append(SocialOperationModel.payload_hash == expected_payload_hash)
            result = await active.execute(
                update(SocialOperationModel)
                .where(*predicates)
                .values(
                    status=OperationStatus.EXECUTING.value,
                    presence_id=presence_id,
                    dispatch_source_json=dispatch_source if parent_operation_id is None else None,
                    updated_at=datetime.now(UTC),
                )
            )
            if cast(CursorResult[Any], result).rowcount != 1:
                return False
            if parent_operation_id is not None:
                admission = (
                    {"dispatch_source_json": dispatch_source, "presence_id": presence_id}
                    if sequence_part_index == 0
                    else {"next_part": None}
                )
                await active.execute(
                    update(operation).where(operation.id == parent_operation_id).values(**admission)
                )
            return True

    async def stop_sequence(
        self, operation_id: str, error_category: str, *, index: int | None = None
    ) -> None:
        """Only the still-unclaimed slot can stop its plan."""
        op = SocialOperationModel
        async with self.database.immediate_session() as session:
            match = [
                op.id == operation_id,
                op.action == "send_message_sequence",
                op.status == "prepared",
            ]
            if index == 0:
                match.append(op.dispatch_source_json.is_(None))
                child = op.__table__.alias("first_step")
                match.append(
                    select(child.c.id)
                    .where(
                        child.c.parent_operation_id == operation_id,
                        child.c.source_turn_id == op.source_turn_id,
                        child.c.status == "prepared",
                    )
                    .exists()
                )
            elif index is not None:
                match.append(op.next_part == index)
            conversation = await session.scalar(
                update(op)
                .where(*match)
                .values(
                    status="failed",
                    next_part=None,
                    dispatch_source_json=None,
                    error_category=error_category,
                    updated_at=datetime.now(UTC),
                )
                .returning(op.source_conversation_id)
            )
            if conversation is not None:
                mark_change(session, "delivery", conversation=conversation)

    async def finish(
        self,
        operation_id: str,
        *,
        status: OperationStatus,
        session: AsyncSession,
        platform_reference: str | None = None,
        event_id: int | None = None,
        error_category: str | None = None,
    ) -> SocialSettlement:
        """Normal completion never takes an uncertain operation."""
        return await self._settle(
            operation_id,
            previous=OperationStatus.EXECUTING,
            status=status,
            session=session,
            platform_reference=platform_reference,
            event_id=event_id,
            error_category=error_category,
        )

    async def reconcile(
        self,
        operation_id: str,
        *,
        session: AsyncSession,
        proof: TransportReceipt | TransportEffectError,
        event_id: int | None,
    ) -> SocialSettlement:
        """Only original transport evidence can resolve a previously unknown attempt."""
        if isinstance(proof, TransportReceipt):
            return await self._settle(
                operation_id,
                previous=OperationStatus.UNCERTAIN,
                session=session,
                status=OperationStatus.SUCCEEDED,
                event_id=event_id,
                platform_reference=proof.reference,
            )
        if not isinstance(proof, TransportEffectError) or proof.uncertain:
            raise SocialError("invalid_transition")
        return await self._settle(
            operation_id,
            previous=OperationStatus.UNCERTAIN,
            session=session,
            status=OperationStatus.FAILED,
            error_category=proof.category,
        )

    async def _settle(
        self,
        operation_id: str,
        *,
        previous: OperationStatus,
        status: OperationStatus,
        session: AsyncSession,
        platform_reference: str | None = None,
        event_id: int | None = None,
        error_category: str | None = None,
    ) -> SocialSettlement:
        """Caller commits a confirmed outgoing ledger append in this same transaction."""
        if status not in {
            OperationStatus.SUCCEEDED,
            OperationStatus.FAILED,
            OperationStatus.UNCERTAIN,
        }:
            raise SocialError("invalid_transition")
        if error_category is not None and (
            not error_category
            or len(error_category) > TransportEffectError.MAX_CATEGORY_LENGTH
            or not all(c.isascii() and (c.isalnum() or c == "_") for c in error_category)
        ):
            raise SocialError("invalid_error_category")
        if event_id is not None and (
            type(event_id) is not int or event_id <= 0 or status is not OperationStatus.SUCCEEDED
        ):
            raise SocialError("invalid_event_reference")
        result = await session.execute(
            update(SocialOperationModel)
            .where(
                SocialOperationModel.id == operation_id,
                SocialOperationModel.status == previous.value,
            )
            .values(
                status=status.value,
                dispatch_source_json=SocialOperationModel.dispatch_source_json
                if status is OperationStatus.UNCERTAIN
                else None,
                platform_reference=platform_reference,
                event_id=event_id,
                original_event_id=event_id,
                original_conversation_id=select(ChatEventModel.canonical_conversation_id)
                .where(ChatEventModel.id == event_id)
                .scalar_subquery()
                if event_id is not None
                else None,
                error_category=error_category,
                updated_at=datetime.now(UTC),
            )
            .returning(SocialOperationModel)
        )
        row = result.scalar_one_or_none()
        if row is None:
            raise SocialError("invalid_transition")
        mark_change(session, "delivery", conversation=row.source_conversation_id)
        if row.parent_operation_id is not None and status is not OperationStatus.UNCERTAIN:
            # The child key was checked against the exact position at claim.
            next_part = int(row.tool_call_id.rpartition(":")[2]) + 1
            op = SocialOperationModel
            parent = update(op).where(
                op.id == row.parent_operation_id,
                op.status == "prepared",
                op.dispatch_source_json.is_not(None),
            )
            if status is OperationStatus.SUCCEEDED:
                parent = parent.values(
                    next_part=case((op.planned_parts > next_part, next_part)),
                    dispatch_source_json=case(
                        (op.planned_parts > next_part, op.dispatch_source_json)
                    ),
                )
            else:
                parent = parent.values(
                    status="failed",
                    error_category=error_category,
                    next_part=None,
                    dispatch_source_json=None,
                )
            await session.execute(parent.values(updated_at=datetime.now(UTC)))
        return SocialSettlement(self._receipt(row, include_prepared=False), row.prepared_json)

    async def get(self, operation_id: str) -> SocialReceipt:
        async with self.database.read_session() as session:
            row = await session.get(SocialOperationModel, operation_id)
            if row is None:
                raise SocialError("operation_not_found")
            return self._receipt(row)

    async def find(self, source_turn_id: str, tool_call_id: str) -> SocialReceipt | None:
        source_turn_id = social_source_key(source_turn_id)
        tool_call_id = social_call_key(tool_call_id)
        async with self.database.read_session() as session:
            row = await session.scalar(
                select(SocialOperationModel).where(
                    SocialOperationModel.source_turn_id == source_turn_id,
                    SocialOperationModel.tool_call_id == tool_call_id,
                )
            )
            return self._receipt(row) if row is not None else None

    async def recover_interrupted(self) -> int:
        """Fence abandoned external attempts before discovering ready successors."""
        # Only live illustration dependencies need an interrupted text owner.
        # Prepare their original plan before any UPDATE acquires the writer.
        interrupted = []
        async with self.database.read_session() as reader:
            parents = await reader.scalars(
                select(SocialOperationModel)
                .join(
                    SocialEmojiIntentModel,
                    SocialOperationModel.id
                    == func.json_extract(
                        SocialEmojiIntentModel.source_json, "$.after_operation_id"
                    ),
                )
                .where(
                    SocialEmojiIntentModel.closed.is_(False),
                    SocialOperationModel.dispatch_source_json.is_(None),
                    SocialOperationModel.action == "send_message_sequence",
                    SocialOperationModel.status == "prepared",
                )
                .distinct()
            )
            for parent in parents:
                prefix = sequence_prefix(parent.tool_call_id)
                keys = tuple(f"{prefix}{index}" for index in range(parent.planned_parts or 0))
                statuses = list(
                    await reader.scalars(
                        select(SocialOperationModel.status).where(
                            SocialOperationModel.source_turn_id == parent.source_turn_id,
                            SocialOperationModel.tool_call_id.in_(keys),
                        )
                    )
                )
                if "prepared" in statuses and any(status != "prepared" for status in statuses):
                    interrupted.append((parent.id, parent.source_turn_id, keys))
        async with self.database.immediate_session() as session:
            local_ledger = func.json_extract(
                SocialOperationModel.prepared_json, "$.route.local_ledger"
            )
            result = await session.execute(
                update(SocialOperationModel)
                .where(
                    SocialOperationModel.status == OperationStatus.EXECUTING.value,
                    or_(local_ledger.is_(None), local_ledger != 1),
                )
                .values(
                    status=OperationStatus.UNCERTAIN.value,
                    error_category="process_interrupted",
                    updated_at=datetime.now(UTC),
                )
                .returning(SocialOperationModel.id, SocialOperationModel.source_conversation_id)
            )
            lost = result.all()
            if lost:
                from yuki.runtime.work_recovery_schema import deliveries

                for conversation_id in {row.source_conversation_id for row in lost}:
                    mark_change(session, "delivery", conversation=conversation_id)
                selected = func.json_each(json.dumps([row.id for row in lost])).table_valued(
                    "value"
                )
                await session.execute(
                    update(deliveries)
                    .where(
                        deliveries.c.id.in_(select(selected.c.value)),
                        deliveries.c.state.in_(("reserved", "dispatching")),
                    )
                    .values(state="unknown", updated=datetime.now(UTC).timestamp())
                )
            # Historical local EXECUTING receipts retain their original evidence.
            # A legal caller may settle that same local operation; startup neither
            # guesses publication from platform columns nor declares it failed.
            recovered = len(lost)
            steps = SocialOperationModel.__table__.alias("original_text_step")
            for identity, source_turn_id, keys in interrupted:
                original = select(steps.c.id).where(
                    steps.c.source_turn_id == source_turn_id,
                    steps.c.tool_call_id.in_(keys),
                )
                stopped = await session.execute(
                    update(SocialOperationModel)
                    .where(
                        SocialOperationModel.id == identity,
                        SocialOperationModel.action == "send_message_sequence",
                        SocialOperationModel.status == "prepared",
                        SocialOperationModel.planned_parts == len(keys),
                        original.where(steps.c.status == "prepared").exists(),
                        original.where(steps.c.status != "prepared").exists(),
                    )
                    .values(
                        status="failed",
                        error_category="process_interrupted",
                        updated_at=datetime.now(UTC),
                    )
                )
                recovered += cast(CursorResult[Any], stopped).rowcount
            return recovered

    @staticmethod
    async def delivery_facts(  # noqa: C901, PLR0912
        session: AsyncSession,
        operation_id: str,
        *,
        conversation_id: str,
        tool_call_id: str,
        planned_file_parts: int | None,
        origin: str | None = None,
        caused_by_event_id: int | None = None,
        relay_event_id: int | None = None,
    ) -> dict[str, Any] | None:
        """Complete delivery facts of one original operation in the caller's snapshot.

        The prospective plan is the parent's ``planned_parts`` (a sequence) or the
        caller's reserved file+caption count; a missing plan is never inferred from
        surviving successes. Absent planned parts read as ``not_sent``. A part delivered
        into another Conversation carries ``relay_event_id`` as its cause.
        """
        parent = await session.get(SocialOperationModel, operation_id)
        if parent is None or (
            parent.source_conversation_id != conversation_id
            or parent.tool_call_id != social_call_key(tool_call_id)
        ):
            return None

        def receipt(row: SocialOperationModel | None, *, detailed: bool = False) -> dict[str, Any]:
            if row is None:
                return {"status": "not_sent"}
            if detailed:
                value = SocialOperationRepository._receipt(row, include_prepared=False).model_dump(
                    mode="json"
                )
                value.pop("platform_reference", None)
                if row.status == "succeeded":
                    value["delivered_text_available"] = False
                return value
            return {
                "operation_id": row.id,
                "status": row.status,
                "target": {"kind": row.target_kind, "id": row.target_id},
                "event_id": row.event_id,
                "original_event_id": row.original_event_id,
                "original_conversation_id": row.original_conversation_id,
                "error_category": row.error_category,
            }

        result = receipt(parent)
        prepared = json.loads(parent.prepared_json) if parent.prepared_json is not None else None
        operations = {parent.id: parent}
        complete_plan = True
        if parent.action == "send_message_sequence":
            count = parent.planned_parts
            if count is None or count < 1:
                result["status"] = "uncertain"
                return result
            prefix = sequence_prefix(parent.tool_call_id)
            children = {
                (row.source_turn_id, row.tool_call_id): row
                for row in await session.scalars(
                    select(SocialOperationModel).where(
                        SocialOperationModel.source_turn_id == parent.source_turn_id,
                        SocialOperationModel.tool_call_id.in_(
                            f"{prefix}{index}" for index in range(count)
                        ),
                    )
                )
            }
            operations.update((row.id, row) for row in children.values())
            parts = [
                receipt(child, detailed=origin is not None)
                for child in ordered_children(parent, children)
            ]
            result.update(
                planned_messages=count,
                sent_messages=sum(part["status"] == "succeeded" for part in parts),
                parts=parts,
            )
        else:
            parts = [receipt(parent, detailed=origin is not None)]
            if prepared is not None and "parts" in prepared:
                # Current direct sends freeze their complete one-part transport plan.
                # A Work reservation describes ownership, not another caption send.
                result["parts"] = parts
            elif planned_file_parts is not None:
                result["file"] = parts[0]
                if planned_file_parts > 1:
                    caption = await session.scalar(
                        select(SocialOperationModel).where(
                            SocialOperationModel.source_turn_id == f"social-caption:{parent.id}",
                            SocialOperationModel.tool_call_id == "caption",
                            SocialOperationModel.source_conversation_id == conversation_id,
                            SocialOperationModel.target_kind == parent.target_kind,
                            SocialOperationModel.target_id == parent.target_id,
                            SocialOperationModel.action == "send_file_caption",
                        )
                    )
                    result["caption"] = receipt(caption, detailed=origin is not None)
                    result["caption"]["text_planned"] = True
                    parts.append(result["caption"])
                    if caption is not None:
                        operations[caption.id] = caption
            elif parent.action == "send_message":
                # An unplanned legacy file/caption cannot prove whole-call success.
                complete_plan = False
        if prepared is not None and ("parts" in prepared or "message" in prepared):
            describe_parts(parts, prepared)
            if prepared.get("artifact") is not None:
                result.update(prepared["artifact"])
        event_ids = [part["event_id"] for part in parts if part.get("event_id") is not None]
        selected_events = func.json_each(json.dumps(event_ids)).table_valued("value")
        anchors = (
            {
                event.id: (event, conversation)
                for event, conversation in await session.execute(
                    select(ChatEventModel, CanonicalConversationModel)
                    .outerjoin(
                        CanonicalConversationModel,
                        CanonicalConversationModel.id == ChatEventModel.canonical_conversation_id,
                    )
                    .where(ChatEventModel.id.in_(select(selected_events.c.value)))
                )
            }
            if event_ids
            else {}
        )
        for part in parts:
            if part["status"] != "succeeded" or part.get("event_id") is None:
                continue
            event, conversation = anchors.get(part["event_id"], (None, None))
            operation = operations[part["operation_id"]]
            if (
                event is None
                or event.direction != "outbound"
                or event.author_kind != "yuki"
                or event.author_presence_id != operation.presence_id
                or event.event_kind != "message"
                or event.suppression_status != "keeper"
                or (
                    origin is not None
                    and (
                        event.origin != origin
                        or event.caused_by_event_id
                        != (
                            caused_by_event_id
                            if caused_by_event_id is not None
                            or event.canonical_conversation_id == conversation_id
                            else relay_event_id
                        )
                    )
                )
            ):
                continue
            if conversation is None:
                continue
            if parent.target_kind == "space":
                if conversation.space_id != parent.target_id:
                    continue
            elif conversation.person_id is None or (
                conversation.person_id != parent.target_id
                and not await same_person_id(session, conversation.person_id, parent.target_id)
            ):
                continue
            # This is an original confirmed ledger anchor, never arguments or
            # a prospective media position inferred from sequence status.
            try:
                segments = json.loads(event.segments_json)
            except (ValueError, TypeError):
                continue
            if not isinstance(segments, list):
                continue
            part["delivered_text_available"] = True
            part["delivered_text"] = (
                event.content
                if any(isinstance(item, dict) and item.get("type") == "record" for item in segments)
                else "".join(
                    item.get("data", {}).get("text", "")
                    for item in segments
                    if isinstance(item, dict) and item.get("type") == "text"
                )
            )
            for item in segments:
                if not isinstance(item, dict) or item.get("type") not in {"file", "image"}:
                    continue
                data = item.get("data", {})
                if isinstance(data, dict) and isinstance(data.get("artifact_id"), str):
                    part.update(artifact_id=data["artifact_id"], attachment_kind=item["type"])
        if parent.action == "send_message":
            result.update(parts[0])
        result["status"] = delivery_status([p["status"] for p in parts], complete=complete_plan)
        return result

    @staticmethod
    def _receipt(row: SocialOperationModel, *, include_prepared: bool = True) -> SocialReceipt:
        return SocialReceipt(
            operation_id=row.id,
            action=row.action,
            status=OperationStatus(row.status),
            target=SocialTarget.model_validate({"kind": row.target_kind, "id": row.target_id}),
            presence_id=row.presence_id,
            platform_reference=row.platform_reference,
            event_id=row.event_id,
            original_event_id=row.original_event_id,
            original_conversation_id=row.original_conversation_id,
            error_category=row.error_category,
            payload_hash=row.payload_hash,
            prepared=json.loads(row.prepared_json)
            if include_prepared and row.prepared_json is not None
            else None,
        )
