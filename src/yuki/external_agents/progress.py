"""Read public reports independently of the volume of native tool activity."""

from __future__ import annotations

from datetime import UTC
from typing import Any

from sqlalchemy import Select, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.external_agents.db_models import (
    AgentEventModel as Event,
)
from yuki.external_agents.db_models import (
    AgentGrantModel,
    AgentInstanceModel,
)
from yuki.external_agents.db_models import (
    AgentOperationModel as Operation,
)
from yuki.external_agents.model_usage import ASSISTANT
from yuki.external_agents.repository import execution_key
from yuki.runtime.subagent_schema import children


def _field(path: str) -> Any:
    return func.json_extract(Event.payload_json, "$.payload." + path)


# A plan can have text too. Claude's nested assistant belongs to a different
# speaker. Unattributed fragments remain available on the original timeline.
_REPORT = case(
    (_field("item.type") == "agentMessage", func.coalesce(_field("item.text"), _field("text"))),
    (
        ASSISTANT
        & _field("assistant.parent_tool_use_id").is_(None)
        & _field("assistant.task_id").is_(None)
        & _field("tool").is_(None),
        _field("text"),
    ),
)


# In particular an ACP permission's tool can be a whole request object.
_ACTIVITY = case(
    (
        (Event.kind == "progress")
        & (func.json_type(Event.payload_json, "$.payload.item.type") == "text"),
        _field("item.type"),
    ),
    (
        (Event.kind == "progress")
        & (func.json_type(Event.payload_json, "$.payload.tool") == "text"),
        _field("tool"),
    ),
    else_=Event.kind,
)


def _events(records: Any, *, reports: bool, limit: int, cursor: str | None) -> Select[Any]:
    """Use the (operation_id, id) index to take only the newest candidates per
    operation. A queued operation's creation time says nothing about event order.
    """
    ids = (
        select(Event.id)
        .where(
            Event.operation_id == Operation.id,
            or_(records.c.revoked_at.is_(None), Event.created_at <= records.c.revoked_at),
        )
        .correlate(Operation, records)
    )
    if reports:
        ids = ids.where(Event.kind == "progress", func.trim(_REPORT) != "")
        if cursor:
            ids = ids.where(Event.id < int(cursor))
    ids = ids.order_by(Event.id.desc()).limit(limit + 1 if reports else 1)
    return (
        select(
            Operation.work_id,
            Operation.session_id,
            Event.operation_id,
            Event.id,
            Event.created_at,
            func.json_extract(Event.payload_json, "$.execution_id").label("execution"),
            (_REPORT if reports else _ACTIVITY).label("value"),
        )
        .select_from(records)
        .join(Operation, Operation.work_id == records.c.work_id)
        .join(Event, Event.id.in_(ids))
        .order_by(Event.id.desc())
    )


async def progress(
    reader: AsyncSession,
    accessible: Select[Any],
    *,
    limit: int,
    cursor: str | None = None,
    directory: bool = False,
) -> dict[str, dict[str, Any]]:
    """Project only records admitted by native_access, with the timeline's grant cutoff."""
    records = (
        select(
            children.c.work_id,
            AgentGrantModel.revoked_at,
            func.coalesce(
                AgentGrantModel.label, func.json_extract(AgentInstanceModel.catalog_json, "$.label")
            ).label("agent"),
            AgentGrantModel.id.label("grant_id"),
            func.json_extract(children.c.executor_json, "$.device_id").label("device"),
        )
        .outerjoin(
            AgentGrantModel,
            AgentGrantModel.id == func.json_extract(children.c.executor_json, "$.grant_id"),
        )
        .outerjoin(
            AgentInstanceModel,
            AgentInstanceModel.id == func.json_extract(children.c.executor_json, "$.instance_id"),
        )
        .where(children.c.work_id.in_(accessible))
        .subquery()
    )
    result: dict[str, dict[str, Any]] = {}
    for record in await reader.execute(select(records)):
        item: dict[str, Any] = {"recent_messages": []}
        if directory:
            item["executor"] = {"label": record.agent}
            if record.grant_id is None:
                item["executor"]["device_id"] = record.device
        result[record.work_id] = item
    if not result:
        return result
    for reports in (False, True):
        query = _events(records, reports=reports, limit=limit, cursor=cursor)
        for row in await reader.execute(query):
            item = result[row.work_id]
            messages = item["recent_messages"]
            if reports and len(messages) == limit:
                item["next_cursor"] = messages[-1]["cursor"]
                continue
            origin = {
                "at": row.created_at.replace(tzinfo=UTC).isoformat(),
                "cursor": str(row.id),
                "operation_id": row.operation_id,
            }
            if row.execution and row.session_id:
                origin["execution_id"] = execution_key(row.session_id, row.execution)
            if reports:
                messages.append(dict(origin, text=row.value))
            else:
                item.setdefault("latest_activity", dict(origin, kind=row.value))
    return result
