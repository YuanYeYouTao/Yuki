"""Project a page of active memory from its original write records."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, Select, and_, literal, or_, select, tuple_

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
    undated: bool = False,
) -> Select[tuple[Fact, datetime, str, str, str]]:
    """The creation event dates a write. Fact IDs break ties and order legacy rows."""
    query = (
        select(
            Fact,
            State.created_at,
            State.reason_code,
            CanonicalPersonModel.display_name,
            CanonicalSpaceModel.name,
        )
        .join(State, and_(State.fact_id == Fact.id, State.action == "created"), isouter=undated)
        .outerjoin(
            CanonicalPersonModel,
            CanonicalPersonModel.id == person_root_id(Fact.canonical_subject_person_id),
        )
        .outerjoin(CanonicalSpaceModel, CanonicalSpaceModel.id == Fact.canonical_subject_space_id)
        .where(Fact.status == "active", Fact.review_state != "quarantined")
    )
    scope: tuple[ColumnElement[bool], ...] = ()
    if person_id is not None:
        scope = (
            Fact.scope_type == "person",
            person_family_condition(Fact.canonical_subject_person_id, person_id),
        )
        query = query.where(*scope)
    if day is not None:
        start = datetime.combine(day, time.min, tzinfo=zone)
        query = query.where(
            State.created_at >= start.astimezone(UTC),
            State.created_at < (start + timedelta(days=1)).astimezone(UTC),
        )
    if before is not None:
        anchor = (
            select(State.created_at)
            .join(Fact, Fact.id == State.fact_id)
            .where(State.action == "created", State.fact_id == before, *scope)
            .correlate(None)
            .scalar_subquery()
        )
        query = query.where(
            or_(anchor.is_not(None), Fact.id < before)
            if undated
            else tuple_(State.created_at, State.fact_id) < tuple_(anchor, literal(before))
        )
    if undated:
        return query.where(State.id.is_(None)).order_by(Fact.id.desc()).limit(limit)
    return query.order_by(State.created_at.desc(), State.fact_id.desc()).limit(limit)
