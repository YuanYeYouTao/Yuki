"""Read-only native model facts. Only request-scoped observations are additive."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Sequence
from typing import Any

from sqlalchemy import Select, func, select
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.external_agents.db_models import AgentEventModel, AgentOperationModel

# Assistant snapshots have the native request id. Neither the native session
# aggregate nor an internal task's running total names a disjoint set of calls.
ASSISTANT = func.json_type(AgentEventModel.payload_json, "$.payload.assistant") == "object"
ASSISTANT_FIELDS = (
    AgentEventModel.operation_id,
    func.json_extract(AgentEventModel.payload_json, "$.sequence").label("sequence"),
    func.json_extract(AgentEventModel.payload_json, "$.payload.assistant").label("assistant"),
)
_TOKENS = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)


def _snapshot(assistant: dict[str, Any]) -> dict[str, int]:
    usage = assistant.get("usage")
    if not isinstance(usage, dict):
        return {}
    return {key: usage[key] for key in _TOKENS if type(usage.get(key)) is int}


def assistant_reports(facts: Sequence[Row[Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    """A split message can report one request several times. Keep each field's
    latest snapshot in journal order, even if transport replay arrived later.
    """
    main: set[str] = set()
    children: set[str] = set()
    snapshots: dict[tuple[str, str], dict[str, int]] = {}
    unidentified = 0
    for row in sorted(facts, key=lambda item: item.sequence or 0):
        if row.assistant is None:
            continue
        assistant = json.loads(row.assistant)
        model = assistant.get("model")
        if isinstance(model, str) and model:
            group = children if assistant.get("parent_tool_use_id") is not None else main
            group.add(model)
        request = assistant.get("request_id")
        if not isinstance(request, str) or not request:
            unidentified += 1
            continue
        snapshots.setdefault((row.operation_id, request), {}).update(_snapshot(assistant))

    known: Counter[str] = Counter()
    for usage in snapshots.values():
        known.update(usage)
    return (
        {"main": sorted(main) or "unknown", "children": sorted(children) or "unknown"},
        {
            "known": dict(known) or "unknown",
            "reported_requests": len(snapshots),
            "requests_without_usage": sum(not usage for usage in snapshots.values()),
            "unidentified_frames": unidentified,
            "coverage": "reported_requests_only",
        },
    )


async def root_usage(reader: AsyncSession, root: str, visible: Select[Any]) -> dict[str, Any]:
    """Use the original root at dispatch, even after a different Work resumes the record."""
    operations = select(AgentOperationModel.id).where(
        AgentOperationModel.work_id.in_(visible),
        AgentOperationModel.action.in_(("prompt", "queue", "followup")),
        func.json_extract(AgentOperationModel.source_json, "$.delegation_root_id") == root,
    )
    facts = await reader.execute(
        select(*ASSISTANT_FIELDS).where(AgentEventModel.operation_id.in_(operations), ASSISTANT)
    )
    _, usage = assistant_reports(facts.all())
    return usage
