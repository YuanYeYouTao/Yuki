"""Validate original observation references retained by paid Work journals."""

from __future__ import annotations

import json

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.conversation.observation_models import ContextObservationModel
from yuki.execution_trace.db_models import ExecutionTraceStateModel


def encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


async def validate_observations(
    session: AsyncSession,
    conversation_id: str,
    generation: int,
    actor_id: str,
    read_scope: str,
    sources: tuple[tuple[str, int], ...],
    *,
    snapshot_privacy_generation: int | None = None,
) -> bool:
    """Every cited observation still exists unchanged under this snapshot's read grant.

    Supplied privacy must come from this transaction.
    """
    if not sources:
        return True
    ids = tuple(identity for identity, _ in sources)
    if len(set(ids)) != len(ids) or not actor_id or not read_scope:
        return False
    privacy = (
        await privacy_generation(session)
        if snapshot_privacy_generation is None
        else snapshot_privacy_generation
    )
    found: dict[str, int] = {}
    for start in range(0, len(ids), 256):
        rows = await session.execute(
            select(ContextObservationModel.id, ContextObservationModel.version).where(
                ContextObservationModel.id.in_(ids[start : start + 256]),
                ContextObservationModel.conversation_id == conversation_id,
                ContextObservationModel.generation == generation,
                ContextObservationModel.actor_id == actor_id,
                ContextObservationModel.read_scope == read_scope,
                ContextObservationModel.privacy_generation == privacy,
            )
        )
        found.update((identity, version) for identity, version in rows)
    return found == dict(sources)


async def privacy_generation(session: AsyncSession) -> int:
    return int(
        await session.scalar(
            select(ExecutionTraceStateModel.privacy_generation).where(
                ExecutionTraceStateModel.id == 1
            )
        )
        or 0
    )
