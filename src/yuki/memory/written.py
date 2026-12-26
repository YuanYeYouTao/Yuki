"""Project a page of active memory from its original write records."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import Select, and_, select

from yuki.identity.db_models import CanonicalPersonModel, CanonicalSpaceModel
from yuki.identity.person_identity import person_family_condition, person_root_id
from yuki.persistence.models import MemoryFactModel as Fact
from yuki.persistence.models import MemoryFactStateEventModel as State


def written_memories(
    *,
    zone: ZoneInfo,
    limit: int,
    person_id: str | None = None,
    day: date | None = None,
    before: int | None = None,
) -> Select[tuple[Fact, datetime, str, str, str]]:
    """Fact IDs follow insertion order. Dream can backdate the fact, never its state event."""
    query = (
        select(
            Fact,
            State.created_at,
            State.reason_code,
            CanonicalPersonModel.display_name,
            CanonicalSpaceModel.name,
        )
        .outerjoin(State, and_(State.fact_id == Fact.id, State.action == "created"))
        .outerjoin(
            CanonicalPersonModel,
            CanonicalPersonModel.id == person_root_id(Fact.canonical_subject_person_id),
        )
        .outerjoin(CanonicalSpaceModel, CanonicalSpaceModel.id == Fact.canonical_subject_space_id)
        .where(Fact.status == "active", Fact.review_state != "quarantined")
    )
    if person_id is not None:
        query = query.where(
            Fact.scope_type == "person",
            person_family_condition(Fact.canonical_subject_person_id, person_id),
        )
    if day is not None:
        start = datetime.combine(day, time.min, tzinfo=zone)
        query = query.where(
            State.created_at >= start.astimezone(UTC),
            State.created_at < (start + timedelta(days=1)).astimezone(UTC),
        )
    if before is not None:
        query = query.where(Fact.id < before)
    return query.order_by(Fact.id.desc()).limit(limit)
