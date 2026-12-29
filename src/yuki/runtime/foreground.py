"""A direct input can visit an active Main without becoming its business input.

The original mailbox row keeps its temporary handler and delivery progress.
Only a direct source starts open. A round that Main ends herself closes what it
showed, in the writer that settles the Work. An open row whose handler no longer
runs is therefore a request nobody saw, or whose round broke: the scheduler wakes
a waiting handler for the first and starts a root otherwise, including after a
preparation interrupted before publication.
"""

from __future__ import annotations

import json
from collections.abc import Collection
from typing import TYPE_CHECKING, Any

from sqlalchemy import Update, and_, case, func, or_, select, true, update
from sqlalchemy.sql import ColumnElement

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.conversation.ordinary_admission import (
    OrdinaryAdmissionConflict,
    OrdinaryAdmissionRepository,
    identity_allowed_condition,
)
from yuki.conversation.ordinary_admission_db_models import OrdinaryTurnAdmissionModel
from yuki.identity.authority import person_is_superuser
from yuki.persistence.commit_hints import mark_change
from yuki.persistence.database import write_failure_committed
from yuki.persistence.models import ChatEventModel
from yuki.persistence.repository_helpers import _event_record
from yuki.runtime.work_schema_v1 import effects, inputs, prompt_cancellations, work
from yuki.runtime.work_source import MessageWorkSource
from yuki.runtime.work_wait_schema import waits
from yuki.time.formatting import view_moment

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from yuki.runtime.work_control import WorkControl
    from yuki.runtime.work_repository import WorkRepository

# The same recent window as a Work's own receipts; get_tasks pages the rest.
HANDOVER_WINDOW = 32
# Enough to recognise a command; long writes are cut so a handover stays bounded.
HANDOVER_ARGUMENT_CHARACTERS = 400


class InputArrived(Exception):
    """An admission or withdrawal won the writer before this dispatch."""

    def __init__(self, *, withdrawn: bool = False) -> None:
        self.withdrawn = withdrawn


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


async def _is(session: AsyncSession, work_id: str, event_id: int, disposition: str) -> bool:
    return bool(
        await session.scalar(
            select(inputs.c.id).where(
                inputs.c.work_id == work_id,
                inputs.c.event_id == event_id,
                inputs.c.disposition == disposition,
            )
        )
    )


async def is_withdrawn(session: AsyncSession, work_id: str, event_id: int) -> bool:
    return await _is(session, work_id, event_id, "withdrawn")


async def is_closed(session: AsyncSession, work_id: str, event_id: int) -> bool:
    return await _is(session, work_id, event_id, "closed")


async def _change_disposition(writer: AsyncSession, change: Update) -> bool:
    # Only a changed original input can invalidate a single-message receipt.
    entries = set(await writer.scalars(change.returning(inputs.c.conversation_id)))
    for entry in entries:
        mark_change(writer, "delivery", conversation=entry)
    return bool(entries)


async def close_seen(session: AsyncSession, work_id: str, event_ids: Collection[int]) -> None:
    """Main ended a round that showed these requests: they are hers, answered or not.

    An answer the platform refused keeps its ``effect_key``. She decided it, the
    person never received it, so that request stays open.
    """
    if event_ids:
        await _change_disposition(
            session,
            update(inputs)
            .where(
                inputs.c.work_id == work_id,
                inputs.c.event_id.in_(event_ids),
                inputs.c.disposition == "open",
                inputs.c.state == "consumed",
                inputs.c.effect_key.is_(None),
            )
            .values(disposition="closed"),
        )


async def resolve_event(
    session: AsyncSession,
    work_id: str,
    event_id: int,
    disposition: str,
    *,
    effect_key: str | None = None,
) -> bool:
    """Resolve only the same request in its actual operation's writer.

    A closed request can still be answered, handed over or withdrawn later.
    """
    change = (
        update(inputs)
        .where(
            inputs.c.work_id == work_id,
            inputs.c.event_id == event_id,
            inputs.c.disposition.in_(("open", "closed")),
        )
        .values(disposition=disposition, effect_key=effect_key)
    )
    if disposition in {"withdrawn", "transferred"}:
        change = change.values(
            state=case(
                (inputs.c.state.in_(("pending", "staged")), "cancelled"), else_=inputs.c.state
            )
        )
    return await _change_disposition(session, change)


async def bind_answer(
    writer: AsyncSession,
    work_id: str,
    key: str,
    arguments: dict[str, Any],
    presented: tuple[int, ...],
) -> None:
    """Attribute local sends before Social validates the raw tool arguments."""
    reply_to = arguments.get("reply_to")
    if reply_to is None:
        if arguments.get("target"):
            return
        addressed = presented
    elif type(reply_to) in (int, float) and 1 <= reply_to < 2**63:
        # The quoted input survives a rebase. Social still requires the
        # actual route, even an explicit target, to contain that event.
        addressed = (reply_to,)
    else:
        # This is not a SQLite event key. Leave validation to the tool.
        return
    if addressed and await writer.scalar(
        select(inputs.c.id).where(
            inputs.c.work_id == work_id,
            inputs.c.disposition == "withdrawn",
            inputs.c.event_id.in_(addressed),
        )
    ):
        raise InputArrived(withdrawn=True)
    # A bare send remains the Work's delivery, even with only one open aside.
    if reply_to is None:
        return
    disposition = await writer.scalar(
        select(inputs.c.disposition).where(
            inputs.c.work_id == work_id,
            inputs.c.event_id == reply_to,
            inputs.c.state.in_(("staged", "consumed")),
        )
    )
    if disposition not in ("open", "closed", "sending", "answered"):
        return
    if disposition in ("open", "closed"):
        await resolve_event(writer, work_id, int(reply_to), "sending", effect_key=key)
    # The input tracks its current answer. Retain each attempt on its own
    # effect too: a refusal can reopen the input and a retry replaces its key.
    await writer.execute(
        update(effects)
        .where(effects.c.work_id == work_id, effects.c.effect_key == key)
        .values(
            receipt_json=func.json_set(
                effects.c.receipt_json, "$.invocation.answered_event_id", int(reply_to)
            )
        )
    )


async def attribute_dispatch(
    writer: AsyncSession,
    work_id: str,
    key: str,
    arguments: str,
    presented: tuple[int, ...],
) -> None:
    """Record the shown, still open asides at the start of this effect.

    This is not an answer and resolves nothing. Whoever later handles one of
    these asides can find this execution and check its original receipt.
    """
    shown = sorted(set(presented).intersection(await pending_events(writer, work_id)))
    if not shown:
        return
    await writer.execute(
        update(effects)
        .where(effects.c.work_id == work_id, effects.c.effect_key == key)
        .values(
            receipt_json=func.json_set(
                effects.c.receipt_json,
                "$.invocation.open_event_ids",
                func.json(json.dumps(shown)),
                "$.invocation.arguments",
                arguments[:HANDOVER_ARGUMENT_CHARACTERS],
                "$.invocation.arguments_complete",
                func.json(json.dumps(len(arguments) <= HANDOVER_ARGUMENT_CHARACTERS)),
            )
        )
    )


async def handover(control: WorkControl) -> dict[str, Any] | None:
    """Effects the previous handler started while this request was shown and open."""
    from yuki.runtime.effect_outcomes import historical_evidence
    from yuki.runtime.work_queries import WorkQueries

    assert control.current is not None
    input_id = json.loads(control.current["checkpoint_json"]).get("foreground_input_id")
    if input_id is None:
        return None
    async with control.repository.database.read_session() as reader:
        origin = (
            await reader.execute(
                select(inputs.c.work_id, inputs.c.event_id, inputs.c.created).where(
                    inputs.c.id == input_id
                )
            )
        ).first()
        if origin is None:
            return None
        # Show only what this Work could already read with get_tasks(id=…).
        if not await reader.scalar(
            WorkQueries._query(control.lease, control.source, local=True)
            .with_only_columns(work.c.id)
            .where(work.c.id == origin.work_id)
        ):
            return None
        listed = func.json_each(effects.c.receipt_json, "$.invocation.open_event_ids").table_valued(
            "value"
        )
        rows = (
            (
                await reader.execute(
                    select(effects)
                    .select_from(effects.join(listed, true()))
                    .where(
                        effects.c.work_id == origin.work_id,
                        # Every such effect started after the request arrived.
                        effects.c.updated >= origin.created,
                        listed.c.value == origin.event_id,
                    )
                    .order_by(effects.c.created.desc(), effects.c.effect_key.desc())
                    .limit(HANDOVER_WINDOW + 1)
                )
            )
            .mappings()
            .all()
        )
    if not rows:
        return None
    executions = []
    for row in reversed(rows[:HANDOVER_WINDOW]):
        receipt = json.loads(row["receipt_json"])
        invocation = receipt["invocation"]
        executions.append(
            {
                **historical_evidence(receipt, state=row["state"], kind=row["kind"]),
                "arguments": invocation["arguments"],
                **({} if invocation["arguments_complete"] else {"arguments_complete": False}),
                "effect_key": row["effect_key"],
                "created": view_moment(row["created"]),
                "updated": view_moment(row["updated"]),
            }
        )
    return {
        "event_id": origin.event_id,
        "work_id": origin.work_id,
        "executions": executions,
        **({"earlier_omitted": True} if len(rows) > HANDOVER_WINDOW else {}),
        "instruction": (
            "这条请求转来前已展示给 work_id 的工作。executions 是它在该请求尚未归属时"
            "发起的发送和写操作，不一定为此请求。先按回执核对请求是否已经做到："
            "已做到的不要重做，按需答复；未决或结果未知时用 run_id 读取原执行，"
            "或用 get_tasks(id=work_id) 查回执，再决定。"
        ),
    }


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
    from yuki.runtime.work_reply_receipts import temporary_reply

    # A separate confirmed reply can answer the same input. Its rejection
    # cannot reopen a request still awaiting the first operation's receipt.
    target = inputs.c.effect_key == key
    if disposition == "answered":
        target = and_(effects.c.effect_key == key, temporary_reply())
    await _change_disposition(
        writer,
        update(inputs)
        .where(
            inputs.c.work_id == work_id,
            inputs.c.disposition == "sending",
            target,
        )
        .values(disposition=disposition),
    )


async def check_dispatch(writer: AsyncSession, request: str, pending: Any) -> None:
    admission = OrdinaryTurnAdmissionModel
    separate = select(admission.event_id).where(admission.interrupted_request == request)
    # A committed interruption still invalidates this dispatch after its
    # caller has left. Only a live lock waiter should request a new turn.
    if await writer.scalar(select(or_(separate.exists(), pending.exists()))):
        raise InputArrived


def held_answer() -> ColumnElement[bool]:
    """This input answered one condition of an all-of wait that still needs the others."""
    conditions = func.json_each(waits.c.conditions_json).table_valued("value")
    return (
        select(waits.c.id)
        .select_from(waits.join(conditions, true()))
        .where(
            waits.c.work_id == inputs.c.work_id,
            waits.c.status == "active",
            waits.c.mode == "all",
            func.json_extract(conditions.c.value, "$.matched.kind") == "question",
            func.json_extract(conditions.c.value, "$.matched.event_id") == inputs.c.event_id,
        )
        .correlate(inputs)
        .exists()
    )


def _unread() -> ColumnElement[bool]:
    """Never shown, and its Work still waits: that Main reads it once.

    After a broken round the request gets its own root, whose recovery is
    bounded, instead of waking this wait again.
    """
    return and_(
        inputs.c.state == "pending",
        work.c.state.in_(("waiting_external", "waiting_user")),
        ~held_answer(),
    )


def _unhandled() -> ColumnElement[bool]:
    """Requests no Main has handled, whose Work is not going to run by itself.

    One still being prepared wakes its waiting Work when it is published.
    """
    return and_(
        inputs.c.disposition == "open",
        inputs.c.work_id == work.c.id,
        work.c.state.not_in(("running", "queued")),
        or_(inputs.c.ready, ~_unread()),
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


def _speaking_entry(row: Any) -> tuple[str, int]:
    """A moved Work's mailbox can differ from the actual speaking entry."""
    payload = json.loads(row["payload_json"])
    if payload.get("origin") == "work_reply":
        return payload["source_conversation_id"], payload["source_generation"]
    return row["conversation_id"], row["generation"]


async def _continue(repository: WorkRepository, row: Any) -> None:
    from yuki.runtime.work_repository import move_work

    admissions = OrdinaryAdmissionRepository(repository.database)
    scope, generation = _speaking_entry(row)
    event_id = row["event_id"]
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
            source = MessageWorkSource.of(
                original,
                generation=generation,
                is_superuser=await person_is_superuser(reader, original.author_person_id),
            )
    if original is None:
        async with repository.database.immediate_session() as writer:
            await _change_disposition(
                writer,
                update(inputs)
                .where(inputs.c.id == row["id"], inputs.c.disposition == "open")
                .values(disposition="withdrawn", state="cancelled"),
            )
        return
    encoded = source.encode()
    lease = await repository.acquire(scope, generation)
    if lease is None:
        return
    try:
        async with repository.database.immediate_session() as writer:
            current = (
                await writer.execute(
                    select(inputs.c.ready, _unread().label("unread")).where(
                        _unhandled(), inputs.c.id == row["id"]
                    )
                )
            ).first()
            if current is None:
                return
            prior = await writer.get(OrdinaryTurnAdmissionModel, event_id)
            if (prior is None and current.ready) or await writer.scalar(
                select(prompt_cancellations.c.event_id).where(
                    prompt_cancellations.c.event_id == event_id
                )
            ):
                await resolve_event(writer, row["work_id"], event_id, "withdrawn")
                return
            if prior is None and not await admissions.commit(prepared, session=writer):
                return
            if prior is not None and prior.input_id != row["id"]:
                # The still-live ingress already took the ordinary fallback.
                await resolve_event(writer, row["work_id"], event_id, "transferred")
                return
            if prior is not None and not await admissions.current_admissions(
                scope, generation, (event_id,), session=writer
            ):
                await resolve_event(writer, row["work_id"], event_id, "withdrawn")
                return
            if current.unread:
                # Preparation won the writer before wait settlement. Match the
                # opposite ordering in prepare_input without touching the wait.
                await repository._assert_lease(writer, lease)
                await writer.execute(
                    move_work(work.c.id == row["work_id"], state="queued", reason="input_prepared")
                )
                return
            await repository.accept_in_session(
                writer,
                lease,
                source_key=f"foreground:{row['id']}",
                source=source,
                prepared_source_json=encoded,
                goal=None,
                initial_state="queued",
                checkpoint={"foreground_input_id": row["id"]},
            )
            await resolve_event(writer, row["work_id"], event_id, "transferred")
    finally:
        await repository.release(lease)
