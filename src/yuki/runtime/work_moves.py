"""A personal delivery choice does not replace an execution's original source."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.client_api.errors import ClientError
from yuki.conversation.canonical_db_models import CanonicalConversationModel as Conversation
from yuki.identity.db_models import IdentityBindingModel
from yuki.identity.person_identity import same_person_condition, same_person_id
from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_query_schema import user_request_root
from yuki.runtime.work_schema_v1 import moves as moves
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_source import parse_work_source


async def current_move(session: AsyncSession, root_id: str) -> dict[str, Any] | None:
    row = (
        (
            await session.execute(
                select(moves)
                .join(work, work.c.id == moves.c.work_id)
                .where(
                    work.c.id == root_id,
                    moves.c.id == func.json_extract(work.c.checkpoint_json, "$.move_id"),
                )
            )
        )
        .mappings()
        .one_or_none()
    )
    return dict(row) if row else None


def move_view(row: Any) -> dict[str, Any]:
    return {k: row[k] for k in ("id", "work_id", "conversation_id", "generation", "previous_id")}


async def move_tool_result(session: AsyncSession, row: Any) -> dict[str, Any]:
    """The previous location is closed to new plans. Read its actual parts after commit."""
    from yuki.runtime.work_reply_receipts import accepted_deliveries

    return {
        **move_view(row),
        "delivery_scope": (
            "移动只改变后续默认投递。下列仅含上个位置可核实的默认发送，不随任务改投。"
            "按各段回执说明去向，只有 succeeded 已确认送达。可用 get_tasks(id) 复查。"
        ),
        "accepted_deliveries": await accepted_deliveries(
            session, row["work_id"], row["previous_id"]
        ),
    }


def _personal(actor: str) -> Any:
    return (
        select(Conversation)
        .join(IdentityBindingModel, IdentityBindingModel.id == Conversation.identity_binding_id)
        .where(
            Conversation.kind == "private",
            same_person_condition(Conversation.person_id, actor),
            same_person_condition(IdentityBindingModel.person_id, actor),
            IdentityBindingModel.status == "active",
        )
    )


async def personal_destinations(session: AsyncSession, actor: str) -> list[dict[str, str]]:
    rows = await session.execute(
        _personal(actor).add_columns(IdentityBindingModel.platform).order_by(Conversation.id)
    )
    return [{"conversation_id": c.id, "platform": platform} for c, platform in rows]


@dataclass(frozen=True)
class MovePlan:
    work_id: str
    actor_person_id: str
    conversation_id: str
    generation: int
    previous_id: str | None
    command_key: str
    original: str
    source_generation: int
    trigger: int


async def prepare_move(
    session: AsyncSession,
    *,
    identity: str,
    actor: str,
    destination: str,
    previous: str | None,
    command_key: str,
) -> MovePlan:
    row = (
        (await session.execute(select(work).where(work.c.id == identity, user_request_root())))
        .mappings()
        .first()
    )
    if row is None:
        raise ClientError("not_found")
    source = parse_work_source(row["source_json"])
    if (
        not source.trigger_event_id
        or not source.actor_person_id
        or not await same_person_id(session, source.actor_person_id, actor)
    ):
        raise ClientError("not_found")
    original = await session.scalar(
        _personal(actor).where(Conversation.id == row["conversation_id"])
    )
    target = await session.scalar(_personal(actor).where(Conversation.id == destination))
    if original is None or target is None or original.generation != row["generation"]:
        raise ClientError("not_found")
    return MovePlan(
        identity,
        actor,
        destination,
        target.generation,
        previous,
        command_key,
        original.id,
        original.generation,
        source.trigger_event_id,
    )


async def commit_move(writer: AsyncSession, plan: MovePlan) -> dict[str, Any]:
    prior = (
        (await writer.execute(select(moves).where(moves.c.command_key == plan.command_key)))
        .mappings()
        .first()
    )
    if prior is not None:
        if any(
            prior[key] != getattr(plan, key)
            for key in ("work_id", "conversation_id", "previous_id", "actor_person_id")
        ):
            raise ClientError("idempotency_conflict")
        return move_view(prior)
    original = await writer.scalar(
        _personal(plan.actor_person_id).where(
            Conversation.id == plan.original,
            Conversation.generation == plan.source_generation,
        )
    )
    target = await writer.scalar(
        _personal(plan.actor_person_id).where(
            Conversation.id == plan.conversation_id,
            Conversation.generation == plan.generation,
        )
    )
    event = await writer.get(ChatEventModel, plan.trigger)
    if (
        original is None
        or target is None
        or event is None
        or event.id <= original.starts_after_event_id
        or event.canonical_conversation_id != original.id
        or event.suppression_status != "keeper"
        or not event.author_person_id
        or not await same_person_id(writer, event.author_person_id, plan.actor_person_id)
    ):
        raise ClientError("not_found")
    move_id = str(uuid4())
    changed = await writer.scalar(
        update(work)
        .where(
            work.c.id == plan.work_id,
            user_request_root(),
            work.c.conversation_id == plan.original,
            work.c.generation == plan.source_generation,
            work.c.state.not_in(("cancelled", "completed")),
            func.json_extract(work.c.checkpoint_json, "$.move_id") == plan.previous_id,
        )
        .values(
            checkpoint_json=func.json_set(work.c.checkpoint_json, "$.move_id", move_id),
            updated=time.time(),
        )
        .returning(work.c.id)
    )
    if changed is None:
        raise ClientError("version_conflict")
    row = dict(
        id=move_id,
        work_id=plan.work_id,
        conversation_id=target.id,
        generation=target.generation,
        after_event_id=target.last_event_id,
        actor_person_id=plan.actor_person_id,
        previous_id=plan.previous_id,
        command_key=plan.command_key,
    )
    await writer.execute(insert(moves).values(**row))
    return move_view(row)


class MoveChanged(Exception):
    """A different destination won before the send plan was accepted."""


@dataclass(frozen=True)
class DeliveryChoice:
    root: str
    move_id: str | None
    conversation: str | None
    generation: int | None
    person: str

    async def check(self, writer: AsyncSession) -> None:
        now = await writer.scalar(
            select(func.json_extract(work.c.checkpoint_json, "$.move_id")).where(
                work.c.id == self.root
            )
        )
        if now != self.move_id:
            raise MoveChanged()
        if self.conversation is not None and not await writer.scalar(
            _personal(self.person).where(
                Conversation.id == self.conversation, Conversation.generation == self.generation
            )
        ):
            from yuki.social.models import SocialError

            raise SocialError("work_destination_unavailable")


async def delivery_choice(
    session: AsyncSession, owner: str, key: str, recipient: str
) -> DeliveryChoice | None:
    from yuki.runtime.work_reply_receipts import temporary_reply
    from yuki.runtime.work_schema_v1 import effects, inputs
    from yuki.runtime.work_tree import budget_root_id
    from yuki.social.models import SocialError

    root = await budget_root_id(session, owner)
    selected = (
        await session.execute(
            select(
                func.json_extract(work.c.source_json, "$.actor_person_id"),
                func.json_extract(work.c.checkpoint_json, "$.move_id"),
            ).where(work.c.id == root)
        )
    ).one()
    actor, move_id = selected
    if not actor or not await same_person_id(session, actor, recipient):
        return None
    if move_id is None:
        return DeliveryChoice(root, None, None, None, actor)
    # Answering a separate question in the old chat belongs to that request.
    if await session.scalar(
        select(inputs.c.id)
        .join_from(inputs, effects, temporary_reply())
        .where(effects.c.work_id == owner, effects.c.effect_key == key)
    ):
        return None
    row = await current_move(session, root)
    if row is None:
        raise SocialError("work_destination_unavailable")
    choice = DeliveryChoice(root, move_id, row["conversation_id"], row["generation"], actor)
    await choice.check(session)
    return choice
