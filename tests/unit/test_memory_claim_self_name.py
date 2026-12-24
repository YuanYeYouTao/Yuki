"""A claim may quote Yuki's own mention as the model read it or as it is stored.

Dream shows a native @ of Yuki under her character name ("@Yuki …") while the stored text
says "@Agent …". Failure cases:
1. A claim quoting "@Yuki …" is refused by the validator, or the stored quote stops working.
2. "@Yuki" is accepted for an event whose "@Agent" is a member really called that.
"""

from datetime import UTC, datetime

from yuki.domain.conversations import ScopeType
from yuki.memory.claims import MemoryClaim
from yuki.memory.validation import MemoryClaimValidator
from yuki.persistence.repository_records import EventRecord

PERSON = "00000000-0000-4000-8000-000000000001"


def _event(event_id: int, content: str, kind: str = "yuki", **changes: object) -> EventRecord:
    fields: dict[str, object] = {
        "id": event_id,
        "bot_user_id": "8000",
        "origin_key": f"native-{event_id}",
        "platform": "qq",
        "scope_type": ScopeType.GROUP,
        "sender_user_id": "9912345",
        "sender_group_card": "ErrorAila",
        "direction": "inbound",
        "content": content,
        "visual_summary": "",
        "segments": (
            {
                "type": "mention",
                "data": {"kind": kind, "display_name": "Agent", "text_start": 0, "text_end": 6},
            },
        )
        if content.startswith("@Agent")
        else (),
        "occurred_at": datetime(2026, 11, 18, 8, 0, tzinfo=UTC),
        "group_id": "2001",
        "author_kind": "person",
        "author_person_id": PERSON,
    }
    fields.update(changes)
    return EventRecord(**fields)  # type: ignore[arg-type]


CALL = _event(2, "@Agent 妈妈好")


def _claim(quote: str) -> MemoryClaim:
    return MemoryClaim.model_validate(
        {
            "subject_ref": "speaker",
            "scope_type": "person_group",
            "kind": "fact",
            "category": "relationship",
            "memory_key": "nickname",
            "content": "ErrorAila 在本群叫 Yuki 妈妈",
            "evidence_quote": quote,
            "confidence": 0.9,
            "importance": 3,
            "source_type": "automatic",
        }
    )


def test_validator_accepts_the_quote_as_read_or_as_stored() -> None:
    validator = MemoryClaimValidator()
    literal = _event(4, "@Agent 妈妈好", kind="member")

    for quote in ("@Yuki 妈妈好", "@Agent 妈妈好"):
        result = validator.validate_claim_result(_claim(quote), CALL, self_name="Yuki")
        assert result.reason_code != "evidence_quote_not_in_event", result
    refused = validator.validate_claim_result(_claim("@Yuki 妈妈好"), literal, self_name="Yuki")
    assert refused.reason_code == "evidence_quote_not_in_event"
