"""Read the canonical ledger with real source grants and returned-source metadata."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.capabilities.invocation import current_invocation
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.conversation.media_index import (
    indexed_media_segments,
    observe_media_slots,
    segment_snapshot,
)
from yuki.domain.messages import interaction_snapshot
from yuki.emoji.library import sticker_index_candidate
from yuki.execution_trace.db_models import ExecutionTraceStateModel
from yuki.gateway.registry import RegistryClosed, require_capability
from yuki.gateway.social import ForwardNode
from yuki.identity.routing import PresenceRouter, RouteSendError
from yuki.persistence.database import Database
from yuki.persistence.event_view import attachment_facts, event_view
from yuki.persistence.models import ChatEventModel, ConversationMediaItemModel
from yuki.persistence.repositories import EventLedgerRepository
from yuki.persistence.repository_helpers import _event_record
from yuki.persistence.repository_records import EventRecord
from yuki.services.history_query import HistoryQuery
from yuki.social.db_models import SocialEmojiIntentModel, SocialOperationModel
from yuki.social.emoji_intents import EmojiIntentRepository
from yuki.social.history_sources import (
    history_delivery_predicates,
    history_source_statement,
    notification_without_recipient,
)
from yuki.social.models import SocialError
from yuki.social.repository import (
    SocialOperationRepository,
    model_status,
    part_views,
    sticker_view,
)
from yuki.time.formatting import local_iso

if TYPE_CHECKING:
    from yuki.social.service import SocialContext

logger = logging.getLogger(__name__)


class HistoryResult(dict[str, Any]):
    """The model payload plus Host-only evidence for the original submit boundary."""

    source_event_ids: tuple[int, ...] = ()
    source_privacy_generation: int = 0


@dataclass(frozen=True, slots=True)
class _Receipt:
    """The social operation a query targets and the original event its receipt names."""

    operation: SocialOperationModel
    # history_source_statement gets both rows again in this session; holding them keeps
    # those gets in the identity map instead of re-reading the database.
    original: ChatEventModel | None
    event_id: int | None
    conversation_id: str | None
    anchor: EventRecord | None
    anchor_status: str


@dataclass(frozen=True, slots=True)
class _Scope:
    """The permitted entries one query reads, with their delivery predicates."""

    session: AsyncSession
    ledger: EventLedgerRepository
    statement: Select[Any]
    conversation_ids: tuple[str, ...]
    predicates: tuple[Any, ...]


@dataclass(frozen=True, slots=True)
class _Window:
    """The events one query mode returns, and the payload keys that mode adds."""

    records: tuple[EventRecord, ...] = ()
    neighbours: tuple[EventRecord, ...] = ()
    center: EventRecord | None = None
    matched_fields: dict[int, tuple[str, ...]] = field(default_factory=dict)
    payload: dict[str, Any] = field(default_factory=dict)


async def read_history(
    database: Database,
    args: dict[str, Any],
    context: SocialContext,
    *,
    router: PresenceRouter,
    runtime: Any = None,
) -> HistoryResult:
    request = HistoryQuery.model_validate(args)
    invocation = current_invocation.get()
    runtime = runtime if runtime is not None else invocation.runtime if invocation else None
    async with database.read_session() as session:
        receipt = await _receipt(session, request, context)
        center_conversation_id = (
            await _center_conversation(session, request.around, receipt)
            if request.around is not None
            else None
        )
        statement = await history_source_statement(
            session,
            context=context,
            target=request.target,
            source=request.source,
            runtime=runtime,
            conversation_id=_scope_conversation(request, context, receipt, center_conversation_id),
        )
        scope = await _scope(session, database, statement)
        if (
            not scope.conversation_ids
            and receipt is None
            and request.source is None
            and request.around is None
        ):
            _refuse_empty_scope(request, runtime)
        if request.around is not None:
            window = await _around(
                scope, request.around, request.context or 0, receipt, center_conversation_id
            )
        elif scope.conversation_ids:
            window = await _page(scope, request)
        else:
            window = _Window()
        result = await _result(scope, window, receipt)
    # The anchor itself, read and authorized above; neighbours are never expanded.
    if window.center is not None and any(
        isinstance(segment, dict) and segment.get("type") == "forward"
        for segment in window.center.segments
    ):
        result["forwards"] = await read_forwards(database, router, window.center)
    return result


async def _receipt(
    session: AsyncSession, request: HistoryQuery, context: SocialContext
) -> _Receipt | None:
    """The operation the target names, readable only from its source conversation."""
    if request.target is None or request.target.operation_id is None:
        return None
    operation = await session.get(SocialOperationModel, str(request.target.operation_id))
    if operation is None or operation.source_conversation_id != context.conversation_id:
        raise SocialError("history_receipt_unavailable")
    original = (
        await session.get(ChatEventModel, operation.event_id)
        if operation.event_id is not None
        else None
    )
    event_id = operation.original_event_id or operation.event_id
    conversation_id = operation.original_conversation_id or (
        original.canonical_conversation_id if original is not None else None
    )
    anchor = (
        _event_record(original)
        if original is not None
        and original.id == event_id
        and original.canonical_conversation_id == conversation_id
        else None
    )
    return _Receipt(
        operation=operation,
        original=original,
        event_id=event_id,
        conversation_id=conversation_id,
        anchor=anchor,
        anchor_status=(
            "available"
            if anchor is not None
            else "missing"
            if event_id is not None and operation.event_id is None
            else "unavailable"
        ),
    )


async def _center_conversation(
    session: AsyncSession, event_id: int, receipt: _Receipt | None
) -> str | None:
    """The conversation of the event an around query centres on; a receipt names its own."""
    if receipt is not None and event_id == receipt.event_id:
        return receipt.conversation_id
    return await session.scalar(
        select(ChatEventModel.canonical_conversation_id).where(ChatEventModel.id == event_id)
    )


def _scope_conversation(
    request: HistoryQuery,
    context: SocialContext,
    receipt: _Receipt | None,
    center_conversation_id: str | None,
) -> str | None:
    """The one conversation a query reads; None widens it to every permitted entry."""
    if request.around is not None:
        return center_conversation_id or ""
    if receipt is not None:
        return receipt.conversation_id or ""
    if request.target is not None or request.filtered:
        return None
    return context.conversation_id


async def _scope(session: AsyncSession, database: Database, statement: Select[Any]) -> _Scope:
    # Only IDs and facts required by the candidate predicates are prepared upfront.
    entries = (
        await session.execute(
            statement.with_only_columns(
                statement.selected_columns.conversation_id,
                statement.selected_columns.platform,
            ).order_by(CanonicalConversationModel.id)
        )
    ).all()
    return _Scope(
        session=session,
        ledger=EventLedgerRepository(database),
        statement=statement,
        conversation_ids=tuple(row.conversation_id for row in entries),
        predicates=history_delivery_predicates(
            tuple(row.conversation_id for row in entries if row.platform == "acp")
        ),
    )


def _refuse_empty_scope(request: HistoryQuery, runtime: Any) -> None:
    """A listing with no permitted entry: a restricted reader or a named target is refused."""
    if getattr(runtime, "read_target_id", None) is not None or notification_without_recipient(
        runtime
    ):
        raise SocialError("history_scope_denied")
    if request.target is not None:
        raise SocialError("history_unavailable")


async def _around(
    scope: _Scope,
    event_id: int,
    count: int,
    receipt: _Receipt | None,
    center_conversation_id: str | None,
) -> _Window:
    """around: one centre event and its neighbours; a receipt's lost anchor stays hidden."""
    if center_conversation_id not in scope.conversation_ids or (
        receipt is not None and receipt.anchor is None and event_id == receipt.event_id
    ):
        return _Window(payload={"around_status": "unavailable"})
    center, earlier, later = await scope.ledger.history_around(
        session=scope.session,
        conversation_id=center_conversation_id,
        predicates=scope.predicates,
        event_id=event_id,
        before=count,
        after=count,
    )
    if center is None:
        return _Window(payload={"around_status": "unavailable"})
    return _Window(records=(*earlier, center, *later), center=center)


async def _page(scope: _Scope, request: HistoryQuery) -> _Window:
    """A listing: one page of matching events, their neighbours and the next cursor."""
    page = await scope.ledger.query_history(
        session=scope.session,
        conversation_id=scope.conversation_ids,
        predicates=scope.predicates,
        order=request.order,
        limit=request.limit or 20,
        cursor=int(request.cursor) if request.cursor is not None else None,
        person_id=str(request.author) if isinstance(request.author, UUID) else None,
        author_kind="yuki" if request.author == "yuki" else None,
        start_at=request.since,
        end_at=request.until,
        has=request.has,
        keyword=request.query,
        context_before=request.context or 0,
        context_after=request.context or 0,
    )
    return _Window(
        records=page.events,
        neighbours=page.context,
        matched_fields=page.matched_fields,
        payload=(
            {"next_cursor": str(page.next_cursor)}
            if page.has_more and page.next_cursor is not None
            else {}
        ),
    )


async def _receipt_record(scope: _Scope, receipt: _Receipt, window: _Window) -> EventRecord | None:
    """The receipt's original event, where this query may read it."""
    if receipt.anchor is None:
        return None
    anchor_id = receipt.anchor.id
    record = next(
        (row for row in (*window.records, *window.neighbours) if row.id == anchor_id), None
    )
    if record is None and receipt.conversation_id in scope.conversation_ids:
        record, _, _ = await scope.ledger.history_around(
            session=scope.session,
            conversation_id=receipt.conversation_id,
            predicates=scope.predicates,
            event_id=anchor_id,
            before=0,
            after=0,
        )
    return record


async def _sticker(session: AsyncSession, operation: SocialOperationModel) -> dict[str, Any] | None:
    """The send's own asynchronous sticker, checked from the original operation."""
    row = await session.scalar(
        select(SocialEmojiIntentModel).where(
            SocialEmojiIntentModel.source_turn_id == operation.source_turn_id,
            SocialEmojiIntentModel.tool_call_id == operation.tool_call_id,
        )
    )
    if row is None:
        return None
    intent = EmojiIntentRepository.record(row)
    return sticker_view(await EmojiIntentRepository.project(session, intent))


async def _sticker_candidates(
    session: AsyncSession, records: tuple[EventRecord, ...], events: dict[int, dict[str, Any]]
) -> None:
    """Read hashes for the already visible page, without fetching any media."""
    stickers = {
        (row.id, item["attachment"]): (row.platform, item)
        for row in records
        if row.direction == "inbound" and row.platform
        for item in events[row.id].get("attachments", ())
        if item.get("sticker")
    }
    if not stickers:
        return
    ids = list({event_id for event_id, _ in stickers})
    event_ids = func.json_each(json.dumps(ids)).table_valued("value")
    media = ConversationMediaItemModel
    rows = await session.execute(
        select(media.source_event_id, media.attachment_index, media.content_sha256).where(
            media.source_event_id.in_(select(event_ids.c.value)),
        )
    )
    for event_id, index, digest in rows:
        if digest and (entry := stickers.get((event_id, index))):
            platform, attachment = entry
            attachment["sticker_index_candidate"] = sticker_index_candidate(platform, digest)


async def _result(scope: _Scope, window: _Window, receipt: _Receipt | None) -> HistoryResult:
    """The model payload with its returned sources, and the Host-only source evidence."""
    shown = (*window.records, *window.neighbours)
    receipt_record = await _receipt_record(scope, receipt, window) if receipt is not None else None
    # The receipt's original event joins the sources only when the window did not show it.
    joined = (
        receipt_record
        if receipt_record is not None and receipt_record.id not in {row.id for row in shown}
        else None
    )
    source_records = (*shown, joined) if joined is not None else shown
    returned_ids = tuple(
        dict.fromkeys(str(row.canonical_conversation_id) for row in source_records)
    )
    sources: dict[str, dict[str, Any]] = {}
    if returned_ids:
        metadata = (
            await scope.session.execute(
                scope.statement.where(CanonicalConversationModel.id.in_(returned_ids))
            )
        ).mappings()
        for row in metadata:
            sources[row["conversation_id"]] = {
                key: value
                for key, value in {
                    "conversation_id": row["conversation_id"],
                    "platform": row["platform"],
                    "scope": "private" if row["conversation_kind"] == "private" else "group",
                    "name": row["conversation_name"],
                    "thread_id": row["thread_id"],
                    "person_id": row["person_id"],
                    "space_id": row["space_id"],
                }.items()
                if value
            }

    several = len(returned_ids) > 1
    events = {row.id: chat_event(row, with_conversation=several) for row in source_records}
    await _sticker_candidates(scope.session, source_records, events)
    result = HistoryResult(events=[events[row.id] for row in window.records], **window.payload)
    if window.neighbours:
        result["context"] = [events[row.id] for row in window.neighbours]
    if window.matched_fields:
        result["matched_fields"] = {
            str(key): list(value) for key, value in window.matched_fields.items()
        }
    if receipt is not None:
        receipt_view: dict[str, Any] = {
            "operation_id": receipt.operation.id,
            "receipt_status": receipt.operation.status,
            "error_category": receipt.operation.error_category,
            "event_id": receipt.event_id,
            "anchor_status": (
                "unavailable"
                if receipt.anchor is not None and receipt_record is None
                else receipt.anchor_status
            ),
        }
        if receipt.operation.action == "send_message_sequence":
            # The parent freezes the plan. Only the physical claims have outcomes.
            facts = await SocialOperationRepository.delivery_facts(
                scope.session,
                receipt.operation.id,
                conversation_id=receipt.operation.source_conversation_id,
                tool_call_id=receipt.operation.tool_call_id,
                planned_file_parts=None,
            )
            assert facts is not None
            receipt_view["receipt_status"] = facts["status"]
            receipt_view["parts"] = part_views(facts.get("parts", []))
        receipt_view["receipt_status"] = model_status(receipt_view["receipt_status"])
        sticker = await _sticker(scope.session, receipt.operation)
        if sticker is not None:
            receipt_view["sticker"] = sticker
        if joined is not None:
            receipt_view["event"] = events[joined.id]
        result["receipt"] = {key: value for key, value in receipt_view.items() if value}
    result["sources"] = [sources[identity] for identity in returned_ids]
    result.source_event_ids = tuple(dict.fromkeys(row.id for row in source_records))
    result.source_privacy_generation = (
        await scope.session.scalar(
            select(ExecutionTraceStateModel.privacy_generation).where(
                ExecutionTraceStateModel.id == 1
            )
        )
        or 0
    )
    return result


_NESTED_FORWARD = frozenset({"forward", "node"})


async def read_forwards(  # noqa: C901
    database: Database, router: PresenceRouter, event: EventRecord
) -> list[dict[str, Any]]:
    """First layer of each outer forward through the original receiving connection.

    Inner forwards stay unread. Inner media become observed slots of this event,
    for ``view_file`` on demand; nothing is downloaded here.
    """
    outer = [
        (position, segment)
        for position, segment in enumerate(event.segments)
        if isinstance(segment, dict) and segment.get("type") == "forward"
    ]
    locators: dict[int, str] = {}
    for position, segment in outer:
        data = segment.get("data")
        locator = data.get("id") if isinstance(data, dict) else None
        if isinstance(locator, str) and locator.strip():
            locators[position] = locator
    read: dict[str, tuple[ForwardNode, ...] | str]
    try:
        if event.ingress_presence_id is None:
            raise RouteSendError("original_presence_unavailable")
        route = await router.resolve_presence(event.ingress_presence_id)
        require_capability(route.connection, "forward_read")
    except RouteSendError:
        read = dict.fromkeys(locators.values(), "forward_presence_unavailable")
    except RegistryClosed:
        read = dict.fromkeys(locators.values(), "forward_unsupported")
    else:
        operations = router.operations(route)

        async def fetch(locator: str) -> tuple[ForwardNode, ...] | str:
            try:
                return await operations.read_forward(route.connection.bot, locator)
            except Exception:
                logger.exception("forward_read_failed event_id=%s", event.id)
                return "forward_read_failed"

        unique = tuple(dict.fromkeys(locators.values()))
        read = dict(zip(unique, await asyncio.gather(*map(fetch, unique)), strict=True))
    observed = [
        (position, node.segments[item])
        for position, locator in locators.items()
        if not isinstance(nodes := read[locator], str)
        for node in nodes
        for _index, item, _kind, _data in indexed_media_segments(node.segments)
    ]
    slots: dict[str, int] = {}
    if observed:
        async with database.immediate_session() as writer:
            row = await writer.get(ChatEventModel, event.id)
            conversation = await writer.get(
                CanonicalConversationModel, event.canonical_conversation_id
            )
            if row is None or row.suppression_status != "keeper" or conversation is None:
                raise SocialError("history_source_changed")
            slots = await observe_media_slots(
                writer,
                event_id=event.id,
                conversation_id=conversation.id,
                generation=conversation.generation,
                segments=event.segments,
                observed=observed,
            )
    groups: list[dict[str, Any]] = []
    for position, _segment in outer:
        locator = locators.get(position)
        nodes = read[locator] if locator is not None else "forward_locator_missing"
        groups.append(
            {"segment": position, "error": nodes}
            if isinstance(nodes, str)
            else {"segment": position, "messages": [forward_node(node, slots) for node in nodes]}
        )
    return groups


def forward_node(node: ForwardNode, slots: dict[str, int]) -> dict[str, Any]:
    """Model view of one inner node; media is listed by its slot on the outer event."""
    value: dict[str, Any] = {
        "author_name": node.author_name,
        "occurred_at": local_iso(node.occurred_at, "Asia/Taipei"),
        "content": node.text,
        "attachments": [
            {
                "attachment": slots[segment_snapshot(node.segments[position])],
                "kind": kind,
                **attachment_facts(data),
            }
            for _index, position, kind, data in indexed_media_segments(node.segments)
        ],
        "nested_forwards": sum(segment.get("type") in _NESTED_FORWARD for segment in node.segments),
    }
    return {key: item for key, item in value.items() if item not in (None, "", [], 0)}


def chat_event(row: EventRecord, *, with_conversation: bool = False) -> dict[str, Any]:
    """Model view of one ledger event: one name per fact, no nulls or empty lists."""
    view = event_view(row)
    value: dict[str, Any] = {
        "event_id": view["id"],
        "author_kind": view["author_kind"],
        "person_id": view["author_person_id"],
        "account_id": view["author_account_id"],
        "author_name": view["sender_group_card"]
        or view["sender_display_name"]
        or view["sender_nickname"],
        "content": view["content"],
        "mentions": view["mentions"],
        "asr": view["asr"],
        "reply_to": view["reply_to_event_id"],
        "quote": view["quote"],
        # Same key as view_file/copy_file's ``attachment`` parameter.
        "attachments": [
            {
                "attachment" if key == "attachment_index" else key: value
                for key, value in item.items()
            }
            for item in view["attachments"]
        ],
        "occurred_at": view["occurred_at"],
    }
    if not row.content:
        value["interaction"] = interaction_snapshot(row.segments)
    if view["observed_at"] != view["occurred_at"]:
        value["observed_at"] = view["observed_at"]
    if view["event_kind"] != "message":
        value.update(
            event_kind=view["event_kind"],
            plugin_id=view["source_plugin_id"],
            external_source=view["external_source"],
            external_event_type=view["external_event_type"],
        )
    if with_conversation:
        value["conversation_id"] = view["conversation_id"]
    return {key: item for key, item in value.items() if item not in (None, "", [])}
