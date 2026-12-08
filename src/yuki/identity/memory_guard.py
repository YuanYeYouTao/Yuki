"""Canonical live-memory safety guards."""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.persistence.models import (
    ChatEventModel,
)


async def refuse_legacy_live_event(session: AsyncSession, event: ChatEventModel) -> bool:
    """True when a live v2 Memory path must not accept this chat event."""

    if not event.canonical_event_id:
        return True
    conversation_id = event.canonical_conversation_id
    if not conversation_id:
        return True
    conversation = await session.get(CanonicalConversationModel, conversation_id)
    if conversation is None:
        return True
    event_id = int(event.id)
    if event_id <= int(conversation.starts_after_event_id):
        return True
    if event_id <= int(conversation.last_generation_change_event_id):
        return True
    return False
