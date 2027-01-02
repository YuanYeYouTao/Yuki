"""Resolve replies and explicit handoffs from the original event and Work."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Collection
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from sqlalchemy import Select, and_, func, literal_column, or_, select, update
from sqlalchemy.orm import aliased

from yuki.conversation.canonical_db_models import CanonicalConversationModel as Conversation
from yuki.conversation.ordinary_admission import (
    OrdinaryAdmissionRepository,
    identity_allowed_condition,
)
from yuki.domain.audio import transcript_context
from yuki.domain.messages import mention_snapshots
from yuki.identity.person_identity import same_person_condition, same_person_id
from yuki.persistence.models import ChatEventModel as Event
from yuki.runtime.foreground import is_closed, is_withdrawn, resolve_event
from yuki.runtime.work_moves import current_move
from yuki.runtime.work_query_schema import OPEN_WORK, question_root, user_request_root
from yuki.runtime.work_recovery_schema import deliveries
from yuki.runtime.work_reply_receipts import part_of
from yuki.runtime.work_repository import WorkConflict, encode_json, move_work, queue_work
from yuki.runtime.work_schema_v1 import effects, inputs, prompt_cancellations, work
from yuki.runtime.work_source import takes_messages
from yuki.runtime.work_wait_schema import waits
from yuki.social.db_models import SocialOperationModel as Social

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from yuki.runtime.work_control import WorkControl
    from yuki.runtime.work_repository import WorkRepository
    from yuki.services.context_boundary import Publication


@dataclass(frozen=True, slots=True)
class Question:
    owner: str
    conversation: str
    event_id: int
    receipt: str


async def question_owner(reader: AsyncSession, event_id: int) -> Question | None:
    """A part is evidence of its own success even if another part failed."""
    receipts = (
        await reader.execute(
            select(Social, Event.canonical_conversation_id)
            .join(Event, Event.id == Social.event_id)
            .where(
                Social.event_id == event_id,
                Social.status == "succeeded",
                Event.direction == "outbound",
                Event.author_kind == "yuki",
                Event.suppression_status == "keeper",
            )
        )
    ).all()
    if not receipts:
        return None
    refs = {receipt.id for receipt, _ in receipts}
    for receipt, _ in receipts:
        if not receipt.tool_call_id.startswith("seq:"):
            continue
        parents = await reader.scalars(
            select(Social).where(
                Social.source_turn_id == receipt.source_turn_id,
                Social.action == "send_message_sequence",
                Social.target_kind == receipt.target_kind,
                Social.target_id == receipt.target_id,
                Social.source_conversation_id == receipt.source_conversation_id,
            )
        )
        for parent in parents:
            if part_of(parent, receipt):
                refs.add(parent.id)
    ref = func.json_extract(
        effects.c.receipt_json, literal_column("'$.invocation.original_domain_ref'")
    )
    links = (
        select(effects.c.work_id)
        .where(ref.in_([f"social:{i}" for i in refs]))
        .union(select(deliveries.c.work_id).where(deliveries.c.id.in_(refs)))
    )
    owners = list(await reader.scalars(links))
    if len(owners) != 1:
        return None
    receipt, conversation = receipts[0]
    return Question(owners[0], conversation, event_id, receipt.id)


async def asked_persons(reader: AsyncSession, question: Question) -> list[str]:
    """Whom it was put to: the private chat's person, those it mentions, else the Work's own."""
    actor = func.json_extract(work.c.source_json, "$.actor_person_id")
    segments, counterpart, own = (
        await reader.execute(
            select(Event.segments_json, Conversation.person_id, actor)
            .join(Conversation, Conversation.id == Event.canonical_conversation_id)
            .join(work, work.c.id == question.owner)
            .where(Event.id == question.event_id)
        )
    ).one()
    if counterpart is not None:
        return [counterpart]
    mentioned = [m["person_id"] for m in mention_snapshots(json.loads(segments)) if m["person_id"]]
    return mentioned or ([own] if own else [])


async def answering_persons(reader: AsyncSession, question: Question) -> list[str]:
    """Those asked whose reply is only evidence: the Work's own person instructs it at home."""
    home, own = (
        await reader.execute(
            select(
                work.c.conversation_id,
                func.json_extract(work.c.source_json, "$.actor_person_id"),
            ).where(work.c.id == question.owner)
        )
    ).one()
    move = await current_move(reader, question.owner)
    entries = {home, move["conversation_id"] if move else None}
    return [
        person
        for person in await asked_persons(reader, question)
        if question.conversation not in entries
        or own is None
        or not await same_person_id(reader, person, own)
    ]


async def was_asked(reader: AsyncSession, question: Question, person: str | None) -> bool:
    if person is None:
        return False
    for asked in await asked_persons(reader, question):
        if await same_person_id(reader, person, asked):
            return True
    return False


async def asked_answers(reader: AsyncSession, event_ids: Collection[int]) -> dict[int, Event]:
    """Answers a wait cites, while their own chat still holds them."""
    rows = await reader.scalars(
        select(Event)
        .join(Conversation, Conversation.id == Event.canonical_conversation_id)
        .where(
            Event.id.in_(event_ids),
            Event.suppression_status == "keeper",
            Event.id > Conversation.starts_after_event_id,
            ~select(prompt_cancellations.c.event_id)
            .where(prompt_cancellations.c.event_id == Event.id)
            .exists(),
        )
    )
    return {row.id: row for row in rows}


@dataclass(frozen=True, slots=True)
class ReplyPlan:
    target: str
    conversation: str
    generation: int
    event_id: int
    source_conversation: str
    source_generation: int
    person: str
    body: str
    move_id: str | None
    question: Question | None
    wait_id: str | None
    wait_conditions: str | None
    mode: str | None
    state: str
    transcript: str | None

    def payload(self, text: str | None = None) -> dict[str, Any]:
        return {
            "origin": "work_reply",
            "source_conversation_id": self.source_conversation,
            "source_generation": self.source_generation,
            "source_text": self.body,
            "text": text or self.body,
            "move_id": self.move_id,
            "wait_id": self.wait_id,
            "question_event_id": self.question.event_id if self.question else None,
        }


def _accepts_quote(
    conditions_json: str | None, state: str, event_id: int, question_id: int
) -> bool:
    if conditions_json is None:
        # A reply can arrive between the successful send and registration.
        return state in {"running", "waiting_user"}
    conditions = json.loads(conditions_json)
    asks = [c for c in conditions if c["kind"] == "question"]
    if asks:
        return any(c["question_event_id"] == question_id and c["matched"] is None for c in asks)
    # An older outbound message is not a subscription to this Work.
    return any(
        c["kind"] == "conversation" and c["matched"] is None and event_id > c["after_event_id"]
        for c in conditions
    )


def _reply_target(
    query: Select[Any],
    inbound: Conversation,
    target: str | None,
    question: Question | None,
    local: WorkControl | None,
    event_id: int,
) -> Select[Any]:
    if local is not None:
        # A whole instruction stays in this exact execution scope. In particular,
        # a private move or a child's authority cannot make a group input local.
        from yuki.runtime.work_queries import WorkQueries

        allowed = WorkQueries._query(local.lease, local.source, local=True)
        query = query.where(
            work.c.id == target,
            work.c.id.in_(allowed.with_only_columns(work.c.id).where(work.c.id == target)),
            work.c.conversation_id == inbound.id,
            func.json_extract(work.c.checkpoint_json, "$.move_id").is_(None),
            func.json_extract(work.c.checkpoint_json, "$.archived").is_(None),
            work.c.state.not_in(("completed", "cancelled")),
        )
    elif target is not None:
        query = query.where(
            work.c.id == target,
            Conversation.kind == "private",
            work.c.state.not_in(("completed", "cancelled", "failed")),
        )
    elif question:
        # Follow the indexed quote link and input event before checking the
        # payload. A Work can have arbitrarily many unrelated mailbox entries.
        replies = select(Event.id).where(Event.reply_to_event_id == question.event_id)
        related = select(inputs.c.id).where(inputs.c.event_id.in_(replies))
        query = query.where(
            work.c.id == question.owner,
            work.c.state.in_(("running", "waiting_user", "waiting_external", "suspended")),
            ~select(inputs.c.id)
            .where(
                inputs.c.id.in_(related),
                inputs.c.work_id == question.owner,
                func.json_extract(inputs.c.payload_json, "$.question_event_id")
                == question.event_id,
            )
            .exists(),
        )
    else:
        # Limit the eligible local waiters, not the first two waiting_user rows.
        # An explicit question never accepts an unquoted message.
        conditions = func.json_each(waits.c.conditions_json).table_valued("value")
        kind = func.json_extract(conditions.c.value, "$.kind")
        question_wait = select(1).select_from(conditions).where(kind == "question")
        accepts = (
            select(1)
            .select_from(conditions)
            .where(
                kind == "conversation",
                func.json_extract(conditions.c.value, "$.matched").is_(None),
                func.json_extract(conditions.c.value, "$.after_event_id") < event_id,
            )
        )
        query = query.where(
            OPEN_WORK,
            work.c.state == "waiting_user",
            work.c.conversation_id == inbound.id,
            work.c.generation == inbound.generation,
            func.json_extract(work.c.checkpoint_json, "$.move_id").is_(None),
            or_(waits.c.id.is_(None), ~question_wait.exists() & accepts.exists()),
        )
    return query


async def prepare_reply(
    session: AsyncSession,
    event_id: int,
    *,
    question: Question | None = None,
    target: str | None = None,
    local: WorkControl | None = None,
) -> ReplyPlan | None:
    """Read the actual source. An unquoted personal client reply needs a unique waiter."""
    event = await session.get(Event, event_id)
    if event is None or not event.canonical_conversation_id or not event.author_person_id:
        return None
    if target is None and question is None and event.reply_to_event_id is not None:
        return None
    inbound = await session.get(Conversation, event.canonical_conversation_id)
    if inbound is None or (local is None and target is not None and inbound.kind != "private"):
        return None
    actor = event.author_person_id
    query = (
        select(
            work.c.id,
            work.c.conversation_id,
            work.c.generation,
            work.c.state,
            func.json_extract(work.c.checkpoint_json, "$.move_id").label("move_id"),
            waits.c.id.label("wait_id"),
            waits.c.conditions_json,
            waits.c.mode,
        )
        .join(Conversation, Conversation.id == work.c.conversation_id)
        .outerjoin(waits, (waits.c.work_id == work.c.id) & (waits.c.status == "active"))
        .where(
            work.c.generation == Conversation.generation,
            question_root()
            if question
            else and_(
                user_request_root(),
                func.json_type(work.c.source_json, "$.trigger_event_id") == "integer",
            ),
            same_person_condition(
                func.json_extract(work.c.source_json, "$.actor_person_id"), actor
            ),
        )
    )
    query = _reply_target(query, inbound, target, question, local, event_id)
    rows = (await session.execute(query.limit(2))).all()
    if len(rows) != 1:
        return None
    row = rows[0]
    if row.move_id:
        move = await current_move(session, row.id)
        if (
            not move
            or move["conversation_id"] != inbound.id
            or move["generation"] != inbound.generation
            or inbound.kind != "private"
            or event.id <= move["after_event_id"]
            or (question and question.event_id <= move["after_event_id"])
        ):
            return None
    elif row.conversation_id != inbound.id:
        return None
    if question and (
        question.conversation != event.canonical_conversation_id
        or question.event_id != event.reply_to_event_id
        or not _accepts_quote(row.conditions_json, row.state, event.id, question.event_id)
    ):
        return None
    return ReplyPlan(
        row.id,
        row.conversation_id,
        row.generation,
        event.id,
        inbound.id,
        inbound.generation,
        actor,
        event.content,
        row.move_id,
        question,
        row.wait_id,
        row.conditions_json,
        row.mode,
        row.state,
        event.audio_transcript if local is not None else None,
    )


async def _current(writer: AsyncSession, plan: ReplyPlan) -> bool:
    # Recheck only the selected records, never scan a conversation in a writer.
    event = (
        select(Event.id)
        .join(Conversation, Conversation.id == Event.canonical_conversation_id)
        .where(
            Event.id == plan.event_id,
            Event.canonical_conversation_id == plan.source_conversation,
            Conversation.generation == plan.source_generation,
            Event.id > Conversation.starts_after_event_id,
            Event.direction == "inbound",
            Event.event_kind == "message",
            Event.author_kind == "person",
            Event.author_person_id == plan.person,
            Event.content == plan.body,
            Event.suppression_status == "keeper",
            identity_allowed_condition(),
            ~select(prompt_cancellations.c.event_id)
            .where(prompt_cancellations.c.event_id == plan.event_id)
            .exists(),
        )
    )
    # Automatic replies can still be transcribed after the wait was matched.
    # A whole handoff, in contrast, has already read the speaker's evidence.
    if plan.transcript is not None:
        event = event.where(Event.audio_transcript == plan.transcript)
    if plan.question:
        outbound = aliased(Event)
        event = event.where(
            Event.reply_to_event_id == plan.question.event_id,
            select(Social.id)
            .join(outbound, outbound.id == Social.event_id)
            .where(
                outbound.canonical_conversation_id == plan.source_conversation,
                outbound.direction == "outbound",
                outbound.author_kind == "yuki",
                outbound.suppression_status == "keeper",
                Social.id == plan.question.receipt,
                Social.event_id == plan.question.event_id,
                Social.status == "succeeded",
            )
            .exists(),
        )
    owner = (
        select(work.c.id)
        .select_from(work)
        .join(Conversation, Conversation.id == work.c.conversation_id)
        .outerjoin(waits, (waits.c.work_id == work.c.id) & (waits.c.status == "active"))
        .where(
            work.c.id == plan.target,
            work.c.generation == plan.generation,
            work.c.state == plan.state,
            work.c.conversation_id == plan.conversation,
            Conversation.generation == plan.generation,
            func.json_extract(work.c.checkpoint_json, "$.move_id") == plan.move_id,
            same_person_condition(
                func.json_extract(work.c.source_json, "$.actor_person_id"), plan.person
            ),
            waits.c.id == plan.wait_id,
            waits.c.conditions_json == plan.wait_conditions,
        )
    )
    if plan.move_id:
        owner = owner.join(
            Event, Event.id == func.json_extract(work.c.source_json, "$.trigger_event_id")
        ).where(
            Event.canonical_conversation_id == plan.conversation,
            Event.suppression_status == "keeper",
            identity_allowed_condition(),
        )
    return await writer.scalar(owner.where(event.correlate(None).exists())) is not None


async def _refresh_reply(writer: AsyncSession, plan: ReplyPlan) -> ReplyPlan | None:
    # A local waiter may cease being unique. A quote can meet its newly
    # registered wait or a timer can advance the same binding during ASR.
    current = await prepare_reply(writer, plan.event_id, question=plan.question)
    if current is None:
        return None
    if plan.question and (plan.wait_id is None or plan.wait_id == current.wait_id):
        plan = replace(
            plan,
            wait_id=current.wait_id,
            wait_conditions=current.wait_conditions,
            mode=current.mode,
            state=current.state,
        )
    return current if current == plan else None


async def open_partial_questions(
    writer: AsyncSession, owner: str, conditions: list[dict[str, Any]]
) -> None:
    """The answer is matched, but the direct request has not been handled."""
    answered = [
        c["matched"]["event_id"]
        for c in conditions
        if c["matched"] is not None and c["matched"]["kind"] == "question"
    ]
    if answered:
        await writer.execute(
            update(inputs)
            .where(
                inputs.c.work_id == owner,
                inputs.c.event_id.in_(answered),
                inputs.c.state == "pending",
                inputs.c.disposition.is_(None),
                func.json_extract(inputs.c.payload_json, "$.direct") == 1,
            )
            .values(disposition="open")
        )


def _transferred_questions(owner: str, event_ids: Collection[int]) -> Select[Any]:
    # Probe the selected events, then the unique foreground claim. A model
    # can intentionally split an input more than once; those transfers carry
    # a tool receipt and do not have this foreground owner.
    selected = select(inputs.c.id).where(inputs.c.event_id.in_(event_ids))
    return select(inputs.c.event_id).where(
        inputs.c.id.in_(selected),
        inputs.c.work_id == owner,
        inputs.c.disposition == "transferred",
        func.json_extract(inputs.c.payload_json, "$.question_event_id").is_not(None),
        select(work.c.id)
        .where(work.c.source_key == func.printf("foreground:%d", inputs.c.id))
        .exists(),
    )


async def transferred_question_ids(
    repository: WorkRepository, owner: str, event_ids: set[int]
) -> set[int]:
    if not event_ids:
        return set()
    async with repository.database.read_session() as reader:
        return set(await reader.scalars(_transferred_questions(owner, event_ids)))


async def transferred_answers(
    reader: AsyncSession, repository: WorkRepository, owner: str, event_ids: list[int]
) -> dict[int, str]:
    """An all-of signal can reference an answer whose direct turn was transferred."""
    rows = (
        await reader.execute(
            _transferred_questions(owner, event_ids)
            .add_columns(inputs.c.id, inputs.c.payload_json)
            .where(
                ~select(prompt_cancellations.c.event_id)
                .where(prompt_cancellations.c.event_id == inputs.c.event_id)
                .exists(),
            )
        )
    ).all()
    current = await OrdinaryAdmissionRepository(repository.database).current_admissions(
        None, None, tuple(row.event_id for row in rows), session=reader
    )
    # Reuse the prepared text (including voice), never an obsolete wait snapshot.
    allowed = {a.input_id for a in current if a.work_id == owner}
    return {r.event_id: json.loads(r.payload_json)["text"] for r in rows if r.id in allowed}


async def _wake(writer: AsyncSession, plan: ReplyPlan, *, explicit: bool) -> None:
    if plan.wait_id:
        now = time.time()
        conditions = json.loads(plan.wait_conditions or "[]")
        for condition in conditions:
            if condition["matched"] is not None:
                continue
            if (
                condition["kind"] == "conversation" and plan.event_id > condition["after_event_id"]
            ) or (plan.question and condition.get("question_event_id") == plan.question.event_id):
                condition["matched"] = {
                    "event_id": plan.event_id,
                    "kind": "question" if plan.question else "conversation",
                    "at": now,
                }
        partial = (
            not explicit and plan.mode == "all" and any(c["matched"] is None for c in conditions)
        )
        if not partial and not explicit and len(conditions) > 1:
            from yuki.runtime.work_wait import WorkWaitRepository

            binding = (
                (await writer.execute(select(waits).where(waits.c.id == plan.wait_id)))
                .mappings()
                .one()
            )
            await WorkWaitRepository._deliver(writer, dict(binding), conditions, "signal", now)
            return
        await writer.execute(
            update(waits)
            .where(waits.c.id == plan.wait_id)
            .values(
                status="active" if partial else "cancelled" if explicit else "delivered",
                delivered=None if partial or explicit else now,
                conditions_json=encode_json(conditions),
                updated=now,
            )
        )
        if partial:
            await open_partial_questions(writer, plan.target, conditions)
            return
    if plan.state in {"waiting_user", "waiting_external"} or (
        explicit and plan.state == "suspended"
    ):
        await queue_work(
            writer,
            work.c.id == plan.target,
            reason="input_prepared",
            checkpoint_json=func.json_remove(work.c.checkpoint_json, "$.accepted_control"),
        )


async def publish_reply(
    repository: WorkRepository,
    writer: AsyncSession,
    plan: ReplyPlan,
    *,
    source_key: str,
    payload: str,
    explicit: bool = False,
) -> int | None:
    current = plan if explicit else await _refresh_reply(writer, plan)
    if current is None or not await _current(writer, current):
        return None
    if current.wait_id != plan.wait_id:
        # Reuse the prepared voice/text, only attach the newly registered wait.
        attach = select(func.json_set(payload, "$.wait_id", current.wait_id))
        payload = (await writer.execute(attach)).scalar_one()
    identity = await repository.enqueue(
        plan.conversation,
        plan.generation,
        source_key,
        kind="message",
        event_id=plan.event_id,
        work_id=plan.target,
        # A unique waiting App/ACP Main can host an unquoted request. It
        # becomes a business supplement only when that Main actually adopts it.
        foreground=plan.question is None and not explicit,
        prepared_payload=payload,
        session=writer,
    )
    await _wake(writer, current, explicit=explicit)
    return identity


async def restore_unread_wait(
    writer: AsyncSession, owner: str, input_id: int, event_id: int
) -> None:
    """Undo only the unclaimed wake of a single chat wait in this withdrawal writer."""
    wait_id = await writer.scalar(
        select(func.json_extract(inputs.c.payload_json, "$.wait_id"))
        .join(work, work.c.id == inputs.c.work_id)
        .where(
            inputs.c.id == input_id,
            inputs.c.work_id == owner,
            inputs.c.event_id == event_id,
            inputs.c.state == "pending",
            inputs.c.disposition == "open",
            work.c.state == "queued",
            work.c.reason == "input_prepared",
        )
    )
    if not wait_id:
        return
    other = select(inputs.c.id).where(
        inputs.c.work_id == owner,
        inputs.c.conversation_id == waits.c.conversation_id,
        inputs.c.id != input_id,
        inputs.c.state.in_(("pending", "staged")),
    )
    restored = await writer.scalar(
        update(waits)
        .where(
            waits.c.id == wait_id,
            waits.c.work_id == owner,
            waits.c.status == "delivered",
            func.json_array_length(waits.c.conditions_json) == 1,
            func.json_extract(waits.c.conditions_json, "$[0].kind") == "conversation",
            func.json_extract(waits.c.conditions_json, "$[0].matched.event_id") == event_id,
            ~other.exists(),
        )
        .values(
            status="active",
            delivered=None,
            updated=time.time(),
            conditions_json=func.json_set(waits.c.conditions_json, "$[0].matched", None),
        )
        .returning(waits.c.id)
    )
    if restored:
        await writer.execute(move_work(work.c.id == owner, state="waiting_user", reason=None))


async def _previous_transfer(
    reader: AsyncSession, control: WorkControl, target: str, event_id: int
) -> dict[str, Any]:
    """An old event cannot issue another instruction. Return its scoped receipt only."""
    from yuki.runtime.work_queries import WorkQueries

    visible = WorkQueries._scoped(
        select(work.c.id), control.lease, control.source, local=True
    ).where(work.c.id == target)
    row = (
        await reader.execute(
            select(inputs.c.id, inputs.c.state, work.c.state.label("work_state"), work.c.reason)
            .join(work, work.c.id == inputs.c.work_id)
            .join(Event, Event.id == inputs.c.event_id)
            .where(
                inputs.c.source_key == f"resume:{target}:{event_id}",
                inputs.c.event_id == event_id,
                inputs.c.work_id.in_(visible),
                Event.suppression_status == "keeper",
                same_person_condition(Event.author_person_id, control.source.actor_person_id),
            )
        )
    ).first()
    if row is None:
        raise ValueError("resume_work_not_authorized")
    return {
        "status": "already_transferred",
        "id": target,
        "event_id": event_id,
        "input_id": row.id,
        "input_state": row.state,
        "work_state": row.work_state,
        "reason": row.reason,
    }


async def _prior_input(
    reader: AsyncSession,
    control: WorkControl,
    key: str,
    target: str,
    event_id: int,
    text: str | None,
) -> dict[str, Any] | None:
    prior = (
        (await reader.execute(select(inputs).where(inputs.c.source_key == key))).mappings().first()
    )
    if prior is None:
        return None
    if (
        prior["work_id"] != target
        or prior["event_id"] != event_id
        or (text is not None and json.loads(prior["payload_json"])["text"] != text)
    ):
        raise WorkConflict("work_input_conflict")
    if text is None and prior["state"] != "pending":
        return await _previous_transfer(reader, control, target, event_id)
    return _acknowledge(control, target, event_id, prior["id"], text)


def _input_origin(control: WorkControl, text: str | None) -> int | None:
    trigger = control.foreground_event_id if control.current else control.source.trigger_event_id
    if (
        text is not None
        and control.session
        and control.session.pending_fragment_event_id is not None
    ):
        trigger = control.session.pending_fragment_event_id
    if (
        not takes_messages(control.source)
        or not control.source.actor_person_id
        or control.lease.work_id
        or (text is not None and not text.strip())
    ):
        raise ValueError("resume_work_not_authorized")
    return trigger


async def forward_input(
    control: WorkControl,
    target: str,
    event_id: int,
    text: str | None,
    call_key: str,
    *,
    change_route: Publication | None = None,
) -> dict[str, Any]:
    """Send the selected instruction, independently of any preceding tool calls."""
    trigger = _input_origin(control, text)
    repo = control.repository
    parent = control.current["id"] if control.current else None
    interrupted = text is None and event_id in control.interrupted_events
    if parent == target:
        raise ValueError("work_already_active_use_update")
    # Fragments of a single message may describe several independent goals.
    # A whole event has only one input per destination, even across retries.
    key = (
        f"resume:{target}:{event_id}"
        if text is None
        else (
            "forward:"
            + hashlib.sha256(f"{parent or control.source_key}:{call_key}".encode()).hexdigest()
        )
    )
    async with repo.database.read_session() as reader:
        old = not interrupted and event_id != trigger and event_id not in control.presented_events
        if old and (parent is None or not await is_closed(reader, parent, event_id)):
            if text is None:
                return await _previous_transfer(reader, control, target, event_id)
            raise ValueError("resume_work_not_authorized")
        if interrupted and not await OrdinaryAdmissionRepository(repo.database).current_admissions(
            control.lease.conversation_id, control.lease.generation, (event_id,), session=reader
        ):
            raise ValueError("resume_work_not_authorized")
        prior = await _prior_input(reader, control, key, target, event_id, text)
        if prior:
            return prior
        plan = await _own_instruction(reader, control, target, event_id, whole=text is None)
    if plan is None:
        if change_route:
            raise ValueError("resume_work_not_authorized")
        answered = await _hand_answer(control, target, event_id)
        if answered is None:
            raise ValueError("resume_work_not_authorized")
        return answered
    result = await _transfer(
        control,
        plan,
        text,
        key,
        call_key,
        from_trigger=event_id == trigger or interrupted,
        change_route=change_route,
    )
    receipt = _acknowledge(control, target, event_id, result, text)
    if change_route:
        receipt["model_route"] = "current"
    return receipt


async def _own_instruction(
    reader: AsyncSession, control: WorkControl, target: str, event_id: int, *, whole: bool
) -> ReplyPlan | None:
    """The speaker of this very turn instructs their own Work."""
    plan = await prepare_reply(reader, event_id, target=target, local=control if whole else None)
    actor = control.source.actor_person_id
    if (
        plan is None
        or actor is None
        or plan.source_conversation != control.lease.conversation_id
        or plan.source_generation != control.lease.generation
        or not await same_person_id(reader, actor, plan.person)
    ):
        return None
    return plan


async def _hand_answer(control: WorkControl, target: str, event_id: int) -> dict[str, Any] | None:
    """Whom this Work asked said it, whatever they quoted: its open question gets the answer."""
    from yuki.runtime.work_wait import WorkWaitRepository, wait_conditions

    repo = control.repository
    source, condition = wait_conditions(target)
    asked = func.json_extract(condition, "$.question_event_id")
    cited = func.json_extract(condition, "$.matched.event_id") == event_id
    async with repo.database.read_session() as reader:
        author = await reader.scalar(select(Event.author_person_id).where(Event.id == event_id))
        rows = (
            await reader.execute(
                select(asked, cited)
                .select_from(source)
                .where(
                    func.json_extract(condition, "$.kind") == "question",
                    or_(
                        cited & (func.json_extract(condition, "$.matched.kind") == "answer"),
                        (waits.c.status == "active")
                        & func.json_extract(condition, "$.matched").is_(None),
                    ),
                )
            )
        ).all()
        answered = [question for question, already in rows if already]
        waiting = [
            question
            for question, already in rows
            if not already
            and question < event_id
            and (owner := await question_owner(reader, question)) is not None
            and await was_asked(reader, owner, author)
        ]
    if not answered and waiting:
        async with repo.database.immediate_session() as writer:
            await repo._assert_lease(writer, control.lease)
            # A withdrawal between the read and the claim must leave the question open.
            if not await asked_answers(writer, (event_id,)):
                return None
            answered = await WorkWaitRepository(repo).answer(writer, target, event_id, waiting)
    if not answered:
        return None
    return {"id": target, "status": "delivered", "event_id": event_id, "answered": answered}


def _acknowledge(
    control: WorkControl, target: str, event_id: int, result: int, text: str | None
) -> dict[str, Any]:
    if text is None and control.current is None:
        control.handoff_work_id = target
    control.observed_revisions.pop(target, None)
    return {"id": target, "status": "queued", "input_id": result, "event_id": event_id}


async def _transfer(
    control: WorkControl,
    plan: ReplyPlan,
    text: str | None,
    key: str,
    call_key: str,
    *,
    from_trigger: bool,
    change_route: Publication | None,
) -> int:
    repo = control.repository
    parent = control.current["id"] if control.current else None
    event_id, target = plan.event_id, plan.target
    payload = encode_json(plan.payload(text)) if text is not None else None
    body = plan.body
    if plan.transcript:
        speech = transcript_context(plan.transcript, include_replies=False)
        body = f"{body}\n{speech}".strip()
    async with repo.database.immediate_session() as writer:
        await repo._assert_lease(writer, control.lease)
        if parent and await is_withdrawn(writer, parent, event_id):
            raise ValueError("work_input_withdrawn")
        if payload is None:
            if not await _current(writer, plan):
                raise ValueError("version_conflict")
            if change_route:
                await change_route(writer)
            result = await repo.enqueue(
                plan.conversation,
                plan.generation,
                key,
                kind="message",
                event_id=event_id,
                work_id=target,
                session=writer,
                resume=(control.lease, {"text": body}),
                resume_revision=control.observed_revisions.get(target),
            )
        else:
            published = await publish_reply(
                repo, writer, plan, source_key=key, payload=payload, explicit=True
            )
            if published is None:
                raise ValueError("resume_work_not_authorized")
            result = published
        if parent and not from_trigger:
            # Only an open interjection can be reassigned wholesale. One
            # message can still explicitly dispatch several private fragments.
            resolved = await resolve_event(
                writer, parent, event_id, "transferred", effect_key=call_key
            )
            if not resolved and (text is None or not await _split_source(writer, parent, event_id)):
                raise ValueError("resume_work_not_authorized")
    return result


async def _split_source(writer: AsyncSession, parent: str, event_id: int) -> bool:
    """A split may continue from the same interjection, never from a business input."""
    return bool(
        await writer.scalar(
            select(inputs.c.id).where(
                inputs.c.work_id == parent,
                inputs.c.event_id == event_id,
                inputs.c.disposition == "transferred",
            )
        )
    )
