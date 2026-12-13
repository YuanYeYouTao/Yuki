"""Associate physical sends with the direct request a Work was answering."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from sqlalchemy import ColumnElement, and_, func, literal_column, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.runtime.work_schema_v1 import effects, inputs
from yuki.social.db_models import SocialOperationModel as Social
from yuki.social.repository import sequence_prefix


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


async def temporary_answers(
    session: AsyncSession,
    work_ids: Iterable[str],
    *,
    input_id: int | None = None,
    include_adopted: bool = False,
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
    domain = func.json_extract(
        effects.c.receipt_json, literal_column("'$.invocation.original_domain_ref'")
    )
    columns = (
        Social.source_turn_id,
        Social.tool_call_id,
        Social.source_conversation_id,
        Social.target_kind,
        Social.target_id,
        Social.event_id,
    )
    original = (
        select(*columns, Social.status, Social.planned_parts, inputs.c.event_id.label("request"))
        .select_from(effects)
        .join(Social, Social.id == func.substr(domain, 8))
        .where(selected, effects.c.work_id == inputs.c.work_id, domain.like("social:%"))
    )
    temporary = original.join_from(effects, inputs, temporary_reply())
    # Business answers stay visible as Work results but still belong only
    # to the specific follow-up when queried through the prompt API.
    adopted = original.join_from(
        effects,
        inputs,
        inputs.c.event_id
        == func.json_extract(effects.c.receipt_json, "$.invocation.adopted_event_id"),
    ).where(inputs.c.disposition == "adopted")
    rows = await session.execute(union_all(temporary, adopted) if include_adopted else temporary)
    answers: dict[int, int] = {}
    plans = {}
    for row in rows:
        if row.planned_parts:
            plans[row.source_turn_id, sequence_prefix(row.tool_call_id)] = row
        elif row.status == "succeeded" and row.event_id is not None:
            answers[row.event_id] = row.request
    if plans:
        turns = func.json_each(json.dumps(list({key[0] for key in plans}))).table_valued("value")
        parts = await session.execute(
            select(*columns).where(
                Social.source_turn_id.in_(select(turns.c.value)),
                Social.action == "send_message",
                Social.status == "succeeded",
                Social.event_id.is_not(None),
            )
        )
        for part in parts:
            prefix = part.tool_call_id.rpartition(":")[0] + ":"
            parent = plans.get((part.source_turn_id, prefix))
            if parent is not None and part_of(parent, part):
                answers[part.event_id] = parent.request
    return answers
