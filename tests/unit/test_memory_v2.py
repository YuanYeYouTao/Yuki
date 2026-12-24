"""Identity, lifecycle, and context contracts for Memory V2."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy.exc import IntegrityError
from tests.support.event_seed import seed_event

from yuki.domain.conversations import ScopeType
from yuki.memory.claims import (
    MemoryClaim,
)
from yuki.memory.enums import (
    MemoryEvidenceRelation,
    MemoryKind,
    MemoryScopeType,
    MemorySourceType,
)
from yuki.memory.models import MemoryEvidenceCreate, MemoryFactCreate
from yuki.memory.repository import MemoryFactRepository
from yuki.memory.service import MemoryFactService
from yuki.memory.validation import MemoryClaimValidator
from yuki.persistence.database import Database
from yuki.persistence.repositories import EventLedgerRepository
from yuki.persistence.repository_records import EventRecord


def _event(
    *,
    event_id: int = 1,
    sender_user_id: str = "1001",
    scope_type: ScopeType = ScopeType.PRIVATE,
    group_id: str | None = None,
) -> EventRecord:
    return EventRecord(
        id=event_id,
        bot_user_id="8000",
        origin_key=f"event-{event_id}",
        scope_type=scope_type,
        sender_user_id=sender_user_id,
        direction="inbound",
        content="我准备考研",
        visual_summary="",
        segments=(),
        occurred_at=datetime.now(UTC),
        group_id=group_id,
        private_peer_user_id=sender_user_id if scope_type is ScopeType.PRIVATE else None,
    )


def _claim(**overrides: object) -> MemoryClaim:
    values: dict[str, object] = {
        "subject_ref": "speaker",
        "scope_type": "person",
        "kind": "fact",
        "memory_key": "education:plan",
        "category": "education",
        "content": "准备考研",
        "evidence_quote": "我准备考研",
        "importance": 4,
        "confidence": 0.9,
        "source_type": "automatic",
    }
    values.update(overrides)
    return MemoryClaim.model_validate(values)


def test_validator_owns_event_and_speaker_identity() -> None:
    event = _event(event_id=42, sender_user_id="1001")
    validated = MemoryClaimValidator().validate(_claim(), event, self_name="Yuki")
    assert validated is not None
    fact, evidence = validated
    assert fact.subject_user_id == "1001"
    assert fact.group_id is None
    assert evidence.event_id == 42
    assert evidence.source_speaker_user_id == "1001"


def test_validator_rejects_unknown_subject_and_private_group_claims() -> None:
    event = _event()
    validator = MemoryClaimValidator()
    assert validator.validate(_claim(subject_ref="other_person"), event, self_name="Yuki") is None
    assert (
        validator.validate(
            _claim(subject_ref="group", scope_type="group"),
            event,
            self_name="Yuki",
        )
        is None
    )


def test_validator_rejects_non_event_evidence_but_trusts_model_paraphrase() -> None:
    event = _event()
    validator = MemoryClaimValidator()
    assert (
        validator.validate(_claim(evidence_quote="上下文里有人准备考研"), event, self_name="Yuki")
        is None
    )
    assert (
        validator.validate(
            _claim(content="准备出国", evidence_quote="我准备考研"),
            event,
            self_name="Yuki",
        )
        is not None
    )


async def _append_event(
    ledger: EventLedgerRepository,
    *,
    message_id: str,
    user_id: str = "1001",
    content: str = "我准备考研",
    group_id: str | None = None,
    direction: str = "inbound",
    sender_is_bot: bool = False,
) -> EventRecord:
    row, _ = await seed_event(
        ledger,
        bot_user_id="8000",
        origin_key=message_id,
        scope_type=ScopeType.GROUP if group_id else ScopeType.PRIVATE,
        sender_user_id=user_id,
        direction=direction,
        content=content,
        group_id=group_id,
        private_peer_user_id=None if group_id else user_id,
        sender_is_bot=sender_is_bot,
    )
    return row


def _fact(
    *,
    content: str,
    memory_key: str = "education:plan",
    source_type: MemorySourceType = MemorySourceType.AUTOMATIC,
    user_id: str | None = "1001",
    group_id: str | None = None,
    scope_type: MemoryScopeType = MemoryScopeType.PERSON,
    kind: MemoryKind = MemoryKind.FACT,
) -> MemoryFactCreate:
    return MemoryFactCreate(
        scope_type=scope_type,
        subject_user_id=user_id,
        group_id=group_id,
        kind=kind,
        memory_key=memory_key,
        category="test",
        content=content,
        importance=4,
        confidence=0.9,
        source_type=source_type,
    )


@pytest.mark.asyncio
async def test_fact_and_evidence_write_rolls_back_as_one_transaction(database: Database) -> None:
    service = MemoryFactService(MemoryFactRepository(database))
    with pytest.raises(IntegrityError):
        await service.remember(
            _fact(content="事务测试"),
            evidence=MemoryEvidenceCreate(
                event_id=999_999,
                source_speaker_user_id="1001",
                relation=MemoryEvidenceRelation.SELF_STATEMENT,
                excerpt="不存在的事件",
            ),
        )
    assert not await service.list_person("1001")
