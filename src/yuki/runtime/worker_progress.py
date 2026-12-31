"""Project a Yuki worker's own actions and messages to its direct parent."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import Select, case, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.runtime.work_control import _iso
from yuki.runtime.work_schema_v1 import effects, inputs, work


def with_latest_effect(workers: Select[Any]) -> Select[Any]:
    """One indexed seek per authorized Work, returning the time and action, not its result."""
    latest = (
        select(effects.c.effect_key)
        .where(effects.c.work_id == work.c.id)
        .order_by(effects.c.updated.desc(), effects.c.effect_key.desc())
        .limit(1)
        .correlate(work)
        .scalar_subquery()
    )
    kind = func.coalesce(
        func.json_extract(effects.c.receipt_json, "$.outcome.tool"),
        func.json_extract(effects.c.receipt_json, "$.invocation.tool_id"),
        effects.c.kind,
    )
    return workers.outerjoin(effects, effects.c.effect_key == latest).add_columns(
        effects.c.updated, kind
    )


def _messages(parents: dict[str, str], size: int, cursor: str | None) -> Select[Any]:
    # message_task writes the envelope on the recipient, including after consumption.
    # Other notices also use kind=subagent. Their text need not be JSON.
    child = func.json_extract(inputs.c.payload_json, "$.child_id")
    text = func.json_extract(inputs.c.payload_json, "$.text")
    message = case((func.json_valid(text), text), else_="{}")
    query = select(inputs.c.id).where(
        inputs.c.kind == "subagent",
        tuple_(inputs.c.work_id, child).in_([(owner, key) for key, owner in parents.items()]),
        func.json_extract(message, "$.sender_work_id") == child,
        func.json_extract(message, "$.target_work_id") == inputs.c.work_id,
        func.json_extract(message, "$.kind").in_(("subagent_message", "subagent_question")),
    )
    if cursor is not None:
        before = int(cursor)
        if not 0 < before < 2**63:
            raise ValueError("invalid_work_progress_cursor")
        query = query.where(inputs.c.id < before)
    if len(parents) == 1:
        ids = (
            query.where(inputs.c.work_id == next(iter(parents.values())))
            .order_by(inputs.c.id.desc())
            .limit(size)
        )
    else:
        # Rank only input IDs in the requested parents' mailboxes, once for all siblings.
        rank = func.row_number().over(partition_by=child, order_by=inputs.c.id.desc())
        ranked = (
            query.where(inputs.c.work_id.in_(set(parents.values())))
            .add_columns(rank.label("position"))
            .subquery()
        )
        ids = select(ranked.c.id).where(ranked.c.position <= size)
    return (
        select(inputs.c.id, inputs.c.created, text)
        .where(inputs.c.id.in_(ids))
        .order_by(inputs.c.id.desc())
    )


def _delivered(activity: dict[str, tuple[float, str]], created: float, body: str) -> dict[str, Any]:
    message: dict[str, Any] = json.loads(body)
    sender = message["sender_work_id"]
    if sender not in activity or created > activity[sender][0]:
        activity[sender] = (created, message["kind"])
    return message


async def read_progress(
    reader: AsyncSession, workers: Select[Any], limit: int, cursor: str | None
) -> dict[str, dict[str, Any]]:
    parents = {}
    activity = {}
    for worker, parent, updated, kind in await reader.execute(with_latest_effect(workers)):
        parents[worker] = parent
        if updated is not None:
            activity[worker] = (updated, kind)
    if not parents:
        return {}

    views: dict[str, dict[str, Any]] = {key: {"recent_messages": []} for key in parents}

    # The activity is always current, even when the caller is reading older mail.
    if cursor is not None:
        for _, created, body in await reader.execute(_messages(parents, 1, None)):
            _delivered(activity, created, body)

    for row_id, created, body in await reader.execute(_messages(parents, limit + 1, cursor)):
        message = _delivered(activity, created, body)
        worker = message["sender_work_id"]
        view = views[worker]
        messages = view["recent_messages"]
        if len(messages) == limit:
            view["next_cursor"] = messages[-1]["cursor"]
        else:
            messages.append(
                {
                    "at": _iso(created),
                    "cursor": str(row_id),
                    "kind": message["kind"],
                    "message_id": message["message_id"],
                    "text": message["text"],
                    **({"reply_to": message["reply_to"]} if message.get("reply_to") else {}),
                }
            )
    for worker, (stamp, kind) in activity.items():
        views[worker]["latest_activity"] = {"at": _iso(stamp), "kind": kind}
    return views
