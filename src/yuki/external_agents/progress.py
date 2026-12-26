"""Read public reports independently of the volume of native tool activity."""

from __future__ import annotations

from datetime import UTC
from typing import Any

from sqlalchemy import ColumnElement, Row, Select, and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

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
from yuki.runtime.work_repository import TERMINAL
from yuki.runtime.work_schema_v1 import work


def _field(path: str) -> Any:
    return func.json_extract(Event.payload_json, "$.payload." + path)


# A plan can have text too. Claude's nested assistant belongs to a different
# speaker. Unattributed fragments remain available on the original timeline.
_REPORT = case(
    (_field("acp_message.message_id").is_not(None), _field("acp_message.text")),
    (_field("item.type") == "agentMessage", func.coalesce(_field("item.text"), _field("text"))),
    (
        ASSISTANT
        & _field("assistant.parent_tool_use_id").is_(None)
        & _field("assistant.task_id").is_(None)
        & _field("tool").is_(None),
        _field("text"),
    ),
)


def _reports_messages() -> Select[Any]:
    """The agent sends its messages one by one, so its final answer repeats the last."""
    said = aliased(Event)
    return select(said.id).where(
        said.operation_id == Operation.id,
        said.kind == "progress",
        or_(
            func.json_extract(said.payload_json, "$.payload.acp_message.message_id").is_not(None),
            func.json_extract(said.payload_json, "$.payload.item.type") == "agentMessage",
            func.json_type(said.payload_json, "$.payload.assistant") == "object",
        ),
    )


# In particular an ACP permission's tool can be a whole request object.
_ACTIVITY = case(
    (
        (Event.kind == "progress")
        & _field("native.sessionUpdate").in_(
            ("tool_call", "tool_call_update", "plan", "usage_update")
        ),
        _field("native.sessionUpdate"),
    ),
    (_field("acp_message.text").is_not(None), "acp_message"),
    (_field("acp_preview.text").is_not(None), "acp_preview"),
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


def _events(
    records: Any, projection: str, *, limit: int, cursor: str | None, finals: bool = False
) -> Select[Any]:
    """Use the (operation_id, id) index to take only the newest candidates per
    operation. A queued operation's creation time says nothing about event order.
    ``finals`` counts a turn's final answer as its message when it reported no other.
    """
    ids = (
        select(Event.id)
        .where(
            Event.operation_id == Operation.id,
            or_(records.c.revoked_at.is_(None), Event.created_at <= records.c.revoked_at),
        )
        .correlate(Operation, records)
    )
    value: Any = _ACTIVITY
    count = 1
    if projection == "report":
        value = _REPORT
        count = limit + 1
        spoken: ColumnElement[bool] = and_(Event.kind == "progress", func.trim(_REPORT) != "")
        if finals:
            final = (Event.kind == "completed") & (func.trim(_field("text")) != "")
            value = case((final, _field("text")), else_=_REPORT)
            spoken = or_(spoken, final & ~_reports_messages().correlate(Operation).exists())
        ids = ids.where(spoken)
        if cursor:
            ids = ids.where(Event.id < int(cursor))
    elif projection == "preview":
        # A newer public report supersedes a preview. Tool events do not.
        value = _field("acp_preview.text")
        ids = ids.where(
            Event.kind == "progress",
            or_(value.is_not(None), _field("acp_message.text").is_not(None)),
        )
    ids = ids.order_by(Event.id.desc()).limit(count)
    query = (
        select(
            Operation.work_id,
            Operation.session_id,
            Event.operation_id,
            Event.id,
            Event.created_at,
            func.json_extract(Event.payload_json, "$.execution_id").label("execution"),
            value.label("value"),
            func.coalesce(_field("acp_message.message_id"), _field("acp_preview.message_id")).label(
                "message_id"
            ),
        )
        .select_from(records)
        .join(Operation, Operation.work_id == records.c.work_id)
        .join(Event, Event.id.in_(ids))
        .order_by(Event.id.desc())
    )
    if projection == "preview":
        query = query.join(work, work.c.id == Operation.work_id).where(
            work.c.state.not_in(TERMINAL),
            Operation.action == "prompt",
            Operation.detached_at.is_(None),
            func.json_extract(Operation.result_json, "$.pending") == 1,
        )
    return query


def _add_event(item: dict[str, Any], projection: str, row: Row[Any], limit: int) -> None:
    origin = {
        "at": row.created_at.replace(tzinfo=UTC).isoformat(),
        "cursor": str(row.id),
        "operation_id": row.operation_id,
    }
    if row.execution and row.session_id:
        origin["execution_id"] = execution_key(row.session_id, row.execution)
    if projection == "activity":
        item.setdefault("latest_activity", dict(origin, kind=row.value))
        return
    if row.message_id:
        origin["message_id"] = row.message_id
    if projection == "preview":
        if row.value:
            item.setdefault("latest_preview", dict(origin, text=row.value))
        return
    messages = item["recent_messages"]
    if len(messages) == limit:
        item["next_cursor"] = messages[-1]["cursor"]
    else:
        messages.append(dict(origin, text=row.value))


async def progress(
    reader: AsyncSession,
    accessible: Select[Any],
    *,
    limit: int,
    cursor: str | None = None,
    directory: bool = False,
    finals: bool = False,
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
    for projection in ("activity", "report", "preview"):
        query = _events(records, projection, limit=limit, cursor=cursor, finals=finals)
        for row in await reader.execute(query):
            _add_event(result[row.work_id], projection, row, limit)
    return result
