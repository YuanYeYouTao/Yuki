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
from yuki.social.repository import sequence_prefix

_SEND_COLUMNS = (
    Social.source_turn_id,
    Social.tool_call_id,
    Social.source_conversation_id,
    Social.target_kind,
    Social.target_id,
    Social.event_id,
    Social.status,
)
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


def temporary_reply() -> ColumnElement[bool]:
    """The input records its first reply. Later explicit sends record the input."""
    return and_(
        inputs.c.work_id == effects.c.work_id,
        inputs.c.disposition.in_(("sending", "answered")),
        or_(
            effects.c.effect_key == inputs.c.effect_key,
            inputs.c.event_id
            == func.json_extract(effects.c.receipt_json, "$.invocation.answered_event_id"),
        ),
    )


def _physical_sends(turn_ids: set[str]) -> Any:
    turns = func.json_each(json.dumps(list(turn_ids))).table_valued("value")
    return select(*_SEND_COLUMNS).where(
        Social.source_turn_id.in_(select(turns.c.value)), Social.action == "send_message"
    )


async def accepted_deliveries(
    session: AsyncSession, root: str, previous_id: str | None
) -> list[dict[str, Any]]:
    """Read only the closed location's default plans and their physical receipts."""
    plans = (
        await session.execute(
            select(*_SEND_COLUMNS, Social.planned_parts, Social.prepared_json)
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
    turns = {p.source_turn_id for p in plans if p.planned_parts}
    children = {}
    if turns:
        children = {
            (part.source_turn_id, part.tool_call_id): part
            for part in await session.execute(_physical_sends(turns))
        }
    return [_delivery_view(plan, children) for plan in plans]


def _delivery_view(plan: Any, children: dict[tuple[str, str], Any]) -> dict[str, Any]:
    prepared = json.loads(plan.prepared_json)
    route = prepared["route"]
    parts = []
    result = {"platform": route["platform"], "conversation_id": route["conversation_id"]}
    if plan.planned_parts and plan.status == "failed":
        result["stopped"] = True
    for index, layout in enumerate(prepared["parts"]):
        physical = plan
        if plan.planned_parts:
            key = f"{sequence_prefix(plan.tool_call_id)}{index}"
            physical = children.get((plan.source_turn_id, key))
            if physical is None or not part_of(plan, physical):
                physical = None
        part = {"status": physical.status if physical else "not_sent"}
        if physical and physical.event_id:
            part["event_id"] = physical.event_id
        if layout["text"]:
            part["text_planned"] = True
        if layout["media"] and prepared["artifact"]:
            part["attachment_kind"] = prepared["artifact"]["attachment_kind"]
        parts.append(part)
    return {**result, "parts": parts}


async def temporary_answers(
    session: AsyncSession,
    work_ids: Iterable[str],
    *,
    input_id: int | None = None,
) -> dict[int, int]:
    """Confirmed outbound event -> original input event, including partial sequences.

    Work delivery intents reserve physical messages. The effect that names
    their temporary recipient is attached to the parent send instead.
    """
    ids = tuple(dict.fromkeys(work_ids))
    if not ids and input_id is None:
        return {}
    owners = func.json_each(json.dumps(ids)).table_valued("value")
    selected: ColumnElement[bool] = inputs.c.work_id.in_(select(owners.c.value))
    if input_id is not None:
        selected = selected | (inputs.c.id == input_id)
    return await _confirmed(session, _sends(selected).join_from(effects, inputs, temporary_reply()))


async def sends_while_shown(session: AsyncSession, work_id: str, input_id: int) -> set[int]:
    """What a Work sent for itself while a request it then closed was before it.

    They stay the Work's own results. Whoever wrote that request sees them as its
    outcome too, because nothing else will answer it.
    """
    shown = func.json_each(effects.c.receipt_json, "$.invocation.open_event_ids").table_valued(
        "value"
    )
    sent = await _confirmed(
        session,
        _sends(inputs.c.id == input_id)
        .join_from(effects, inputs, inputs.c.work_id == effects.c.work_id)
        .join(shown, shown.c.value == inputs.c.event_id)
        .where(effects.c.work_id == work_id, inputs.c.disposition == "closed"),
    )
    return sent.keys() - (await temporary_answers(session, (work_id,))).keys()


def _sends(selected: ColumnElement[bool]) -> Any:
    return (
        select(*_SEND_COLUMNS, Social.planned_parts, inputs.c.event_id.label("request"))
        .select_from(effects)
        .join(Social, Social.id == func.substr(_DOMAIN, 8))
        .where(selected, effects.c.work_id == inputs.c.work_id, _DOMAIN.like("social:%"))
    )


async def _confirmed(session: AsyncSession, sends: Any) -> dict[int, int]:
    rows = await session.execute(sends)
    answers: dict[int, int] = {}
    plans = {}
    for row in rows:
        if row.planned_parts:
            plans[row.source_turn_id, sequence_prefix(row.tool_call_id)] = row
        elif row.status == "succeeded" and row.event_id is not None:
            answers[row.event_id] = row.request
    if plans:
        parts = await session.execute(
            _physical_sends({key[0] for key in plans}).where(
                Social.status == "succeeded", Social.event_id.is_not(None)
            )
        )
        for part in parts:
            prefix = part.tool_call_id.rpartition(":")[0] + ":"
            parent = plans.get((part.source_turn_id, prefix))
            if parent is not None and part_of(parent, part):
                answers[part.event_id] = parent.request
    return answers
