"""The claim contract every validated memory write shares, and its source fingerprint."""

from __future__ import annotations

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field

from yuki.memory.enums import (
    MemoryKind,
    MemoryScopeType,
    MemorySourceType,
    MemoryTemporalMode,
)
from yuki.persistence.repository_records import EventRecord

type ClaimScope = Literal[
    MemoryScopeType.PERSON, MemoryScopeType.PERSON_GROUP, MemoryScopeType.GROUP
]


class MemoryClaim(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)

    subject_ref: str = Field(min_length=1)
    scope_type: ClaimScope
    kind: MemoryKind = MemoryKind.FACT
    memory_key: str = Field(min_length=1)
    content: str = Field(min_length=1)
    title: str | None = None
    evidence_quote: str = Field(min_length=1)
    importance: int = Field(default=3, ge=1, le=5)
    confidence: float = Field(default=0.8, ge=0, le=1)
    source_type: MemorySourceType = MemorySourceType.AUTOMATIC
    temporal_mode: MemoryTemporalMode = MemoryTemporalMode.PERSISTENT
    valid_from: str | None = None
    valid_until: str | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def category(self) -> str:
        """The kind, as for ``save_memory``."""

        return self.kind.value


def source_event_fingerprint(event: EventRecord) -> str:
    """Hash immutable source semantics; derived visual text is deliberately excluded."""

    payload = {
        "event_id": event.id,
        "bot_user_id": event.bot_user_id,
        "platform_message_id": event.origin_key,
        "scope_type": event.scope_type.value,
        "sender_user_id": event.sender_user_id,
        "group_id": event.group_id,
        "private_peer_user_id": event.private_peer_user_id,
        "direction": event.direction,
        "content": event.evidence_content,
        "segments": event.segments,
        "reply_to_message_id": event.reply_to_message_id,
        "mentioned_user_ids": event.mentioned_user_ids,
        "reply_sender_user_id": event.reply_sender_user_id,
        "origin": event.origin,
        "occurred_at": event.occurred_at.isoformat(),
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
