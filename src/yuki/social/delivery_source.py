"""The original scene of an already authorized Social plan or illustration."""

from __future__ import annotations

from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.identity.person_identity import person_enabled_condition
from yuki.persistence.database import Database
from yuki.persistence.models import ChatEventModel
from yuki.runtime.effect_outcomes import current_result_capture
from yuki.runtime.subagent_schema import children
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_schema_v1 import scope, work
from yuki.social.models import SocialError

if TYPE_CHECKING:
    from yuki.social.service import SocialContext


def capture_context(context: SocialContext) -> dict[str, Any]:
    actor = asdict(context.actor) if context.actor is not None else None
    if actor is not None:
        actor["instruction"] = ""
        actor["mentioned_user_ids"] = ()
        actor["mentioned_person_ids"] = ()
    original = {
        key: getattr(context, key)
        for key in (
            "turn_id",
            "call_id",
            "conversation_id",
            "space_id",
            "trigger_event_id",
            "origin",
            "caused_by_event_id",
            "initiative_run_id",
            "proactive_turn_id",
            "automation_run_id",
            "conversation_key",
        )
    }
    original.update(
        actor=actor,
        presence_id=context.presence_id,
        reply_presence_id=context.reply_presence_id,
    )
    return original


async def capture_source(database: Database, context: SocialContext) -> dict[str, Any]:
    original = capture_context(context)
    control = current_work_control.get()
    capture = current_result_capture.get()
    if capture is not None and not (capture.work_id and capture.effect_key):
        capture = None
    work_id = (
        capture.work_id
        if capture is not None
        else control.current["id"]
        if control is not None and control.current is not None
        else None
    )
    async with database.read_session() as reader:
        conversation = await reader.get(CanonicalConversationModel, context.conversation_id)
        if conversation is None:
            raise SocialError("emoji_source_removed")
        epoch = await reader.scalar(
            select(scope.c.cancel_epoch).where(scope.c.conversation_id == conversation.id)
        )
        child_epoch = (
            await reader.scalar(
                select(children.c.cancel_epoch).where(children.c.work_id == work_id)
            )
            if work_id is not None
            else None
        )
    # A split plan or deferred illustration can outlive this activation. Keep
    # only its actual event references and public summary interval, never text.
    history: dict[str, Any] = {}
    if control is not None and control.session and control.session.source_guard:
        guard = control.session.source_guard
        history["source_event_ids"] = sorted(
            set(guard.version.visible_event_ids).union(guard.additional_events)
        )
        if guard.version.selected_summary_text:
            history["starts_after_event_id"] = guard.version.starts_after_event_id
            history["summary_coverage"] = guard.version.selected_summary_coverage
    return {
        **history,
        "context": original,
        "effect_key": capture.effect_key if capture is not None else None,
        "generation": control.lease.generation if control is not None else conversation.generation,
        "cancel_epoch": (
            control.lease.cancel_epoch
            if control is not None and control.lease.work_id is None
            else epoch or 0
        ),
        "work_id": work_id,
        "work_cancel_epoch": (
            control.lease.cancel_epoch
            if control is not None and control.lease.work_id is not None
            else child_epoch
        ),
    }


async def validate_source(session: AsyncSession, source: dict[str, Any]) -> str | None:
    """Recheck revocation and return the source event's suppression status in this transaction."""
    context = source["context"]
    conversation = await session.get(CanonicalConversationModel, context["conversation_id"])
    if conversation is None or conversation.generation != source["generation"]:
        raise SocialError("emoji_source_obsolete")
    cancel_epoch = await session.scalar(
        select(scope.c.cancel_epoch).where(scope.c.conversation_id == conversation.id)
    )
    if (cancel_epoch or 0) != source["cancel_epoch"]:
        raise SocialError("emoji_source_cancelled")
    work_id = source.get("work_id")
    if work_id is not None:
        original = (
            (await session.execute(select(work.c.state).where(work.c.id == work_id)))
            .mappings()
            .first()
        )
        child_epoch = await session.scalar(
            select(children.c.cancel_epoch).where(children.c.work_id == work_id)
        )
        if original is not None and original["state"] == "suspended":
            raise SocialError("delivery_source_paused")
        if (
            original is None
            or original["state"] == "cancelled"
            or child_epoch != source.get("work_cancel_epoch")
        ):
            raise SocialError("emoji_source_cancelled")
    event_id = context.get("trigger_event_id")
    if event_id is None:
        event_id = context.get("caused_by_event_id")
    suppression = None
    if event_id is not None:
        suppression = await session.scalar(
            select(ChatEventModel.suppression_status).where(
                ChatEventModel.id == event_id,
                ChatEventModel.canonical_conversation_id == conversation.id,
            )
        )
        if suppression is None:
            raise SocialError("emoji_source_removed")
    actor = context.get("actor")
    person_id = actor.get("person_id") if actor is not None else None
    if person_id is not None and not await session.scalar(
        select(person_enabled_condition(person_id))
    ):
        raise SocialError("permission_denied")
    return suppression


async def validate_delivery(
    session: AsyncSession, source: dict[str, Any], operation_id: str, *, resume: bool
) -> None:
    """Recheck the original event, its current actor and physical reservation."""
    from yuki.runtime.work_recovery_schema import deliveries

    suppression = await validate_source(session, source)
    original = source["context"]
    if original["trigger_event_id"] is not None and suppression != "keeper":
        raise SocialError("delivery_source_removed")
    identity = source["work_id"]
    if identity is not None and resume:
        reserved = await session.scalar(
            select(deliveries.c.id)
            .join(work, deliveries.c.work_id == work.c.id)
            .where(
                deliveries.c.id == operation_id,
                deliveries.c.work_id == identity,
                deliveries.c.state == "reserved",
                work.c.generation == source["generation"],
                work.c.conversation_id == original["conversation_id"],
            )
        )
        if reserved is None:
            raise SocialError("delivery_reservation_unavailable")
