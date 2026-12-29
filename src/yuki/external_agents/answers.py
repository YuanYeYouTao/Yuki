"""Read the native callback's receipt without issuing another respond command."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from yuki.client_api.errors import ClientError
from yuki.external_agents.db_models import AgentOperationModel
from yuki.identity.person_identity import same_person_id


def settlement(result: dict[str, Any] | None) -> str:
    if result is None or result.get("answered") is False:
        return "in_flight"
    error = result.get("error")
    if error is None and result.get("response_submitted") is True:
        return "submitted"
    if (error.get("code") if isinstance(error, dict) else error) == "request_resolved":
        return "resolved"
    if result.get("status") == "unknown" or result.get("uncertain"):
        return "unknown"
    if result.get("pending"):
        return "in_flight"
    if error or result.get("status") == "failed":
        return "failed"
    return "unknown"


async def original_answer(
    session: AsyncSession,
    actor: str,
    operation_id: str,
    permission_id: str,
    *,
    work_id: str | None = None,
) -> dict[str, str]:
    """Request IDs belong to a device. The internal permission event pins the callback."""
    row = await session.get(AgentOperationModel, operation_id)
    if (
        row is None
        or row.action != "respond"
        or not await same_person_id(session, row.actor_person_id, actor)
    ):
        raise ClientError("not_found")
    source = json.loads(row.source_json)
    if source.get("answer_event_id") != permission_id or (
        work_id is not None and (row.work_id or source.get("unowned_work_id")) != work_id
    ):
        raise ClientError("not_found")
    return {"settlement": settlement(json.loads(row.result_json) if row.result_json else None)}
