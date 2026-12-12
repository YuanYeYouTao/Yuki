"""A direct input can visit an active Main without becoming its business input.

The original mailbox row keeps its temporary handler and delivery progress.
Only a direct source starts open. The existing operation writer records what
actually happened to it. A terminal handler and an open row together are the
scheduler's claim, including a preparation interrupted before publication.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import and_, case, func, select, update
from sqlalchemy.sql import ColumnElement

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.conversation.ordinary_admission import (
    OrdinaryAdmissionConflict,
    OrdinaryAdmissionRepository,
    identity_allowed_condition,
)
from yuki.conversation.ordinary_admission_db_models import OrdinaryTurnAdmissionModel
from yuki.identity.authority import person_is_superuser
from yuki.persistence.database import write_failure_committed
from yuki.persistence.models import ChatEventModel
from yuki.persistence.repository_helpers import _event_record
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.work_schema_v1 import effects, inputs, prompt_cancellations, work
from yuki.runtime.work_source import MessageWorkSource

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from yuki.runtime.work_repository import WorkRepository


class InputArrived(Exception):
    """A new admission won the writer before this dispatch."""

    def __init__(self, *, separate_turn: bool) -> None:
        self.separate_turn = separate_turn


async def pending_events(session: AsyncSession, work_id: str) -> list[int]:
    """Only events already presented to this Main can be selected by a call."""
    return list(
        await session.scalars(
            select(inputs.c.event_id)
            .where(
                inputs.c.work_id == work_id,
                inputs.c.disposition == "open",
                inputs.c.state.in_(("staged", "consumed")),
                inputs.c.event_id.is_not(None),
            )
            .order_by(inputs.c.id)
        )
    )


async def is_withdrawn(session: AsyncSession, work_id: str, event_id: int) -> bool:
    return bool(
        await session.scalar(
            select(inputs.c.id).where(
                inputs.c.work_id == work_id,
                inputs.c.event_id == event_id,
                inputs.c.disposition == "withdrawn",
            )
        )
    )


async def resolve_event(
    session: AsyncSession,
    work_id: str,
    event_id: int,
    disposition: str,
    *,
    effect_key: str | None = None,
) -> bool:
    """Resolve only the same open request in its actual operation's writer."""
    change = (
        update(inputs)
        .where(
            inputs.c.work_id == work_id,
            inputs.c.event_id == event_id,
            inputs.c.disposition == "open",
        )
        .values(disposition=disposition, effect_key=effect_key)
    )
    if disposition in {"withdrawn", "transferred"}:
        change = change.values(
            state=case(
                (inputs.c.state.in_(("pending", "staged")), "cancelled"), else_=inputs.c.state
            )
        )
    return await session.scalar(change.returning(inputs.c.id)) is not None


async def bind_answer(
    writer: AsyncSession,
    work_id: str,
    key: str,
    arguments: dict[str, Any],
    presented: tuple[int, ...],
) -> None:
    """Do not infer the recipient of an explicitly targeted cross-chat send."""
    if arguments.get("target"):
        return
    reply_to = arguments.get("reply_to")
    # Withdrawal competes with the send in this writer. A later activation
    # does not inherit the original pending response's input selection.
    addressed = tuple(event for event in presented if reply_to is None or event == reply_to)
    if addressed and await writer.scalar(
        select(inputs.c.id).where(
            inputs.c.work_id == work_id,
            inputs.c.disposition == "withdrawn",
            inputs.c.event_id.in_(addressed),
        )
    ):
        raise InputArrived(separate_turn=True)
    candidates = await pending_events(writer, work_id)
    if reply_to is None and len(candidates) == 1:
        reply_to = candidates[0]
    if reply_to in candidates:
        await resolve_event(writer, work_id, reply_to, "sending", effect_key=key)
    elif addressed and (reply_to is not None or not candidates):
        # This answer belongs to the Work as business material. Retain the
        # adoption's own effect key, and associate this send with the exact
        # request in the same transaction as its dispatch marker.
        adopted = list(
            await writer.scalars(
                select(inputs.c.event_id)
                .where(
                    inputs.c.work_id == work_id,
                    inputs.c.disposition == "adopted",
                    inputs.c.event_id.in_(addressed),
                )
                .limit(2)
            )
        )
        if len(adopted) == 1:
            await writer.execute(
                update(effects)
                .where(effects.c.work_id == work_id, effects.c.effect_key == key)
                .values(
                    receipt_json=func.json_set(
                        effects.c.receipt_json, "$.invocation.adopted_event_id", adopted[0]
                    )
                )
            )


async def record_answer(
    writer: AsyncSession, work_id: str, key: str, outcome: dict[str, Any]
) -> None:
    """A late receipt can resolve a send even when its original handler has stopped."""
    if outcome.get("delivered_message") or outcome.get("delivered_artifacts"):
        disposition = "answered"
    elif (
        outcome.get("uncertain")
        or outcome.get("pending")
        or outcome.get("status") in {"unknown", "partial"}
    ):
        return
    else:
        disposition = "open"
    await settle_answer(writer, work_id, key, disposition)


async def settle_answer(writer: AsyncSession, work_id: str, key: str, disposition: str) -> None:
    """The first delivered part settles its input, even if a later part fails."""
    await writer.execute(
        update(inputs)
        .where(
            inputs.c.work_id == work_id,
            inputs.c.disposition == "sending",
            inputs.c.effect_key == key,
        )
        .values(disposition=disposition)
    )


async def check_dispatch(writer: AsyncSession, request: str, pending: Any) -> None:
    admission = OrdinaryTurnAdmissionModel
    separate = select(admission.event_id).where(admission.interrupted_request == request)
    ordinary, mailbox = (await writer.execute(select(separate.exists(), pending.exists()))).one()
    if ordinary or mailbox:
        raise InputArrived(separate_turn=ordinary)


def _unhandled() -> ColumnElement[bool]:
    return and_(
        inputs.c.disposition == "open",
        inputs.c.work_id == work.c.id,
        work.c.state.not_in(("running", "queued")),
        work.c.reason.is_distinct_from("work_input_preparing"),
        work.c.reason.is_distinct_from("hard_boundary"),
    )


async def repair_foreground(repository: WorkRepository) -> None:
    """Use the existing scheduler and lease. The claim and queued root commit together."""
    async with repository.database.read_session() as reader:
        rows = (
            (
                await reader.execute(
                    select(inputs)
                    .join(work, inputs.c.work_id == work.c.id)
                    .where(_unhandled())
                    .order_by(inputs.c.id)
                    .limit(128)
                )
            )
            .mappings()
            .all()
        )
    for row in rows:
        try:
            await _continue(repository, row)
        except OrdinaryAdmissionConflict as exc:
            if write_failure_committed(exc) is not False:
                raise
            # Current authorization moved between preparation and publication.
            # Only a fresh read can distinguish that from a withdrawal.


async def _continue(repository: WorkRepository, row: Any) -> None:
    admissions = OrdinaryAdmissionRepository(repository.database)
    scope, generation, event_id = row["conversation_id"], row["generation"], row["event_id"]
    event, conversation = ChatEventModel, CanonicalConversationModel
    async with repository.database.read_session() as reader:
        original = await reader.scalar(
            select(event)
            .join(conversation, conversation.id == event.canonical_conversation_id)
            .where(
                event.id == event_id,
                event.canonical_conversation_id == scope,
                event.suppression_status == "keeper",
                conversation.generation == generation,
                event.id > conversation.starts_after_event_id,
                identity_allowed_condition(),
            )
        )
        if original is not None:
            prepared = admissions.prepare(_event_record(original), generation, 0)
            source = MessageWorkSource(
                origin=TurnOrigin.USER_MESSAGE,
                principal_kind="person",
                direct=True,
                actor_person_id=original.author_person_id,
                actor_user_id=original.sender_user_id,
                actor_is_superuser=await person_is_superuser(reader, original.author_person_id),
                trigger_event_id=event_id,
                bot_user_id=original.bot_user_id,
                generation=generation,
                conversation_id=scope,
                presence_id=original.ingress_presence_id,
            )
    if original is None:
        async with repository.database.immediate_session() as writer:
            await writer.execute(
                update(inputs)
                .where(inputs.c.id == row["id"], inputs.c.disposition == "open")
                .values(disposition="withdrawn", state="cancelled")
            )
        return
    encoded = source.encode()
    lease = await repository.acquire(scope, generation)
    if lease is None:
        return
    try:
        async with repository.database.immediate_session() as writer:
            if not await writer.scalar(
                select(inputs.c.id).where(_unhandled(), inputs.c.id == row["id"])
            ):
                return
            prior = await writer.get(OrdinaryTurnAdmissionModel, event_id)
            if (prior is None and row["ready"]) or await writer.scalar(
                select(prompt_cancellations.c.event_id).where(
                    prompt_cancellations.c.event_id == event_id
                )
            ):
                await resolve_event(writer, row["work_id"], event_id, "withdrawn")
                return
            if prior is None:
                if not await admissions.commit(prepared, session=writer):
                    return
            elif prior.input_id != row["id"]:
                # The still-live ingress already took the ordinary fallback.
                await resolve_event(writer, row["work_id"], event_id, "transferred")
                return
            elif not await admissions.current_admissions(
                scope, generation, (event_id,), session=writer
            ):
                await resolve_event(writer, row["work_id"], event_id, "withdrawn")
                return
            await repository.accept_in_session(
                writer,
                lease,
                source_key=f"foreground:{row['id']}",
                source=source,
                prepared_source_json=encoded,
                goal=f"处理尚未答复的直接请求 event:{event_id}",
                initial_state="queued",
                checkpoint={"foreground_input_id": row["id"]},
            )
            await resolve_event(writer, row["work_id"], event_id, "transferred")
    finally:
        await repository.release(lease)
