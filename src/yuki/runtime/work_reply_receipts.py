"""Associate physical sends with the direct request a Work was answering."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from sqlalchemy import ColumnElement, and_, func, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.runtime.work_schema_v1 import effects, inputs
from yuki.runtime.work_tree import descendants
from yuki.social.db_models import SocialOperationModel as Social
from yuki.social.repository import delivery_facts_many, sequence_prefix

_DOMAIN = func.json_extract(
    effects.c.receipt_json, literal_column("'$.invocation.original_domain_ref'")
)


def part_of(parent: Any, child: Any) -> bool:
    prefix = sequence_prefix(parent.tool_call_id)
    index = child.tool_call_id.removeprefix(prefix)
    return (
        parent.source_turn_id == child.source_turn_id
        and parent.source_conversation_id == child.source_conversation_id
        and parent.target_kind == child.target_kind
        and parent.target_id == child.target_id
        and index.isdecimal()
        and int(index) < (parent.planned_parts or 0)
        and child.tool_call_id == f"{prefix}{int(index)}"
    )


def _answers_input() -> ColumnElement[bool]:
    """Older first replies are recorded only by the original input's effect key."""
    return and_(
        inputs.c.work_id == effects.c.work_id,
        or_(
            effects.c.effect_key == inputs.c.effect_key,
            inputs.c.event_id
            == func.json_extract(effects.c.receipt_json, "$.invocation.answered_event_id"),
        ),
    )


def temporary_reply() -> ColumnElement[bool]:
    """Only a live or delivered answer can direct routing and settlement."""
    return and_(_answers_input(), inputs.c.disposition.in_(("sending", "answered")))


async def accepted_deliveries(
    session: AsyncSession, root: str, previous_id: str | None
) -> list[dict[str, Any]]:
    """Read only the closed location's default plans and their physical receipts."""
    plans = (
        await session.execute(
            select(Social.id, Social.prepared_json)
            .select_from(effects)
            .join(Social, Social.id == func.substr(_DOMAIN, 8))
            .where(
                effects.c.work_id.in_(descendants(root, include_self=True)),
                _DOMAIN.like("social:%"),
                func.json_type(Social.prepared_json, "$.work_move_id").is_not(None),
                func.json_extract(Social.prepared_json, "$.work_move_id") == previous_id,
                ~select(inputs.c.id).where(temporary_reply()).exists(),
            )
            .order_by(Social.created_at, Social.id)
        )
    ).all()
    facts = await delivery_facts_many(session, (plan.id for plan in plans))
    return [_delivery_view(plan, facts[plan.id]) for plan in plans]


def _delivery_view(plan: Any, facts: dict[str, Any]) -> dict[str, Any]:
    prepared = json.loads(plan.prepared_json)
    route = prepared["route"]
    parts = []
    result = {"platform": route["platform"], "conversation_id": route["conversation_id"]}
    if facts["stopped"]:
        result["stopped"] = True
    for layout, physical in zip(prepared["parts"], facts["parts"], strict=False):
        part = {"status": physical["status"]}
        if physical.get("event_id"):
            part["event_id"] = physical["event_id"]
        if layout["text"]:
            part["text_planned"] = True
        if layout["media"] and prepared["artifact"]:
            part["attachment_kind"] = prepared["artifact"]["attachment_kind"]
        parts.append(part)
    return {**result, "parts": parts}


async def temporary_plans(session: AsyncSession, work_ids: Iterable[str]) -> dict[str, int]:
    """Original send -> quoted input, even before confirmation or after a refusal."""
    ids = tuple(dict.fromkeys(work_ids))
    if not ids:
        return {}
    owners = func.json_each(json.dumps(ids)).table_valued("value")
    rows = await session.execute(
        select(func.substr(_DOMAIN, 8), inputs.c.event_id)
        .select_from(effects)
        .join(inputs, _answers_input())
        .where(effects.c.work_id.in_(select(owners.c.value)), _DOMAIN.like("social:%"))
    )
    return {plan: event for plan, event in rows}


async def temporary_answers(session: AsyncSession, work_ids: Iterable[str]) -> dict[int, int]:
    """Confirmed outbound event -> original input event, including partial sequences."""
    owners = await temporary_plans(session, work_ids)
    plans = await delivery_facts_many(session, owners)
    return {
        part["event_id"]: owners[key]
        for key, plan in plans.items()
        for part in plan["parts"]
        if part["status"] == "succeeded" and part.get("event_id") is not None
    }


async def sends_while_shown(session: AsyncSession, work_id: str, input_id: int) -> set[str]:
    """Candidate plans for the closed request, excluding later rounds.

    The caller also checks each plan's explicit addressee. Only unquoted
    business sends are shared between a Work and requests it closed.
    """
    shown = func.json_each(effects.c.receipt_json, "$.invocation.open_event_ids").table_valued(
        "value"
    )
    return set(
        await session.scalars(
            select(func.substr(_DOMAIN, 8))
            .select_from(effects)
            .join(inputs, inputs.c.work_id == effects.c.work_id)
            .join(shown, shown.c.value == inputs.c.event_id)
            .where(
                inputs.c.id == input_id,
                effects.c.work_id == work_id,
                inputs.c.disposition == "closed",
                _DOMAIN.like("social:%"),
            )
        )
    )
