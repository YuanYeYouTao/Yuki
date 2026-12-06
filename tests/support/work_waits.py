"""Offer one stored event to the waiting Work of its Conversation."""

from __future__ import annotations

from sqlalchemy import select

from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_wait import WorkWaitRepository


async def match_event(waits: WorkWaitRepository, *, event_id: int, kind: str) -> int | None:
    async with waits.repository.database.read_session() as reader:
        conversation_id = await reader.scalar(
            select(ChatEventModel.canonical_conversation_id).where(ChatEventModel.id == event_id)
        )
        if conversation_id is None:
            return None
        prepared = await waits.prepare_event_waits(reader, conversation_id)
    return await waits._match_prepared_event(
        event_id=event_id,
        kind=kind,
        conversation_id=conversation_id,
        prepared=prepared,
        on_delivery=None,
        prepare_source=None,
    )
