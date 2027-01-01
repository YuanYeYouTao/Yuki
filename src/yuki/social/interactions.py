"""Current-entry native gestures. The original Social operation owns the only dispatch."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.identity.db_models import AccountSpaceProfileModel, IdentityBindingModel
from yuki.identity.person_identity import current_person_enabled_condition
from yuki.identity.routing import ResolvedSend
from yuki.persistence.models import ChatEventModel
from yuki.social.models import SocialError, SocialTarget

if TYPE_CHECKING:
    from yuki.social.service import SocialContext, SocialService


async def group_member(
    session: AsyncSession,
    route: ResolvedSend,
    assignment: str,
) -> IdentityBindingModel:
    member = await session.scalar(
        select(IdentityBindingModel)
        .join(
            AccountSpaceProfileModel,
            AccountSpaceProfileModel.account_id == IdentityBindingModel.account_id,
        )
        .where(
            IdentityBindingModel.id == assignment,
            IdentityBindingModel.status == "active",
            AccountSpaceProfileModel.space_binding_id == route.binding_id,
            current_person_enabled_condition(IdentityBindingModel.person_id),
        )
    )
    if member is None or member.platform != route.platform:
        raise SocialError("member_unavailable")
    return member


async def validate_subject(
    session: AsyncSession, route: ResolvedSend, params: dict[str, Any]
) -> None:
    """Recheck original mutable facts at claim. Private ownership is part of the route."""
    data = params["interaction"]
    if "event_id" in data:
        current = await session.scalar(
            select(ChatEventModel.native_message_id).where(
                ChatEventModel.id == data["event_id"],
                ChatEventModel.canonical_conversation_id == route.conversation_id,
                ChatEventModel.suppression_status == "keeper",
            )
        )
        if current != params["subject"]:
            raise SocialError("reply_event_unavailable")
    elif "assignment_id" in data:
        member = await group_member(session, route, data["assignment_id"])
        if member.external_account_id != params["subject"]:
            raise SocialError("member_unavailable")


async def _resolve_subject(
    service: SocialService,
    args: dict[str, Any],
    context: SocialContext,
    target: SocialTarget,
    route: ResolvedSend,
) -> tuple[str, dict[str, Any]]:
    data = dict(args)
    if args["action"] == "react":
        if args.keys() != {"action", "event_id", "emoji"}:
            raise SocialError("reaction_target_required")
        subject = await service.reply_reference(args["event_id"], target, route, context)
        if not subject:
            raise SocialError("reply_event_unavailable")
    elif target.kind == "space":
        if args.keys() != {"action", "assignment_id"}:
            raise SocialError("member_assignment_required")
        async with service.database.read_session() as session:
            member = await group_member(session, route, args["assignment_id"])
        subject = member.external_account_id
        data.update(person_id=member.person_id, account_id=member.account_id)
        if not await service.router.operations(route).is_member(
            route.connection.bot, route.external_target_id, subject
        ):
            raise SocialError("member_unavailable")
    else:
        if args.keys() != {"action"}:
            raise SocialError("invalid_target")
        subject = route.external_target_id
        data["person_id"] = str(target.id)
    return subject, data


async def interact(
    service: SocialService, args: dict[str, Any], context: SocialContext
) -> dict[str, Any]:
    action = args["action"]
    if action != "list":
        prior = await service.receipts.find(context.turn_id, context.call_id)
        replay = await service._replay_receipt(args, context, prior, action="interact")
        if replay is not None:
            return replay
    target = await service.target("space" if context.space_id else "person", None, context)
    route = await service.send_route(target, context)
    if route.conversation_id != context.conversation_id:
        raise SocialError("invalid_reply_context")
    platform = service.router.operations(route)
    actions = platform.interactions(target.kind)
    if action == "list":
        return {
            "platform": route.platform,
            "actions": {key: item.description for key, item in actions.items()},
        }
    operation = actions.get(action)
    if operation is None:
        raise SocialError("interaction_unsupported")
    subject, data = await _resolve_subject(service, args, context, target, route)
    return await service._effect(
        "interact",
        args,
        context,
        target,
        route,
        "interact",
        {"perform": operation.perform, "subject": subject, "interaction": data},
        content="",
        ledger_segments=({"type": "interaction", "data": data},),
    )
