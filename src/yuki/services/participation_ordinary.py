"""Pure continuation facts and source freezes for ordinary participation admission.

The participation host owns the live scope cache; these helpers take the scope session,
reader and binding they need and never reach the host.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, cast

from sqlalchemy import DateTime, and_, bindparam, func, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement
from yuki_participation.controller import ContinuationFacts, original_actor
from yuki_participation.models import CandidateKind, ScopedEvent, SourceRef
from yuki_participation.participation import (
    ParticipationUnit,
    UnitBinding,
    UnitParticipation,
)

from yuki.conversation.autonomy_binding import InitiativeSource, InitiativeSourceKind
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.conversation.initiative_sources import (
    EVENT_IDENTITY_REVISION_FIELDS,
    EVENT_TEXT_REVISION_FIELDS,
    MEMORY_REVISION_FIELDS,
    MEMORY_TIME_REVISION_FIELDS,
    event_mentions_expression,
    memory_revision,
    memory_revision_time_columns,
    source_revision,
)
from yuki.conversation.ordinary_admission import OrdinaryParticipationBinding
from yuki.identity.db_models import CanonicalPersonModel
from yuki.memory.repository import readable_evidence_predicate
from yuki.memory.self_origin import (
    self_execution_source_sql,
    self_initiative_fact_condition,
    self_initiative_fact_visibility,
)
from yuki.persistence.models import (
    ChatEventModel,
    MemoryEvidenceModel,
    MemoryFactModel,
    MemoryToolReceiptModel,
)
from yuki.persistence.repository_helpers import keeper_event_clause
from yuki.persistence.repository_records import EventRecord
from yuki.runtime.work_schema_v1 import work
from yuki.services.participation_scope import ScopeSession, frozen_source
from yuki.time.formatting import stored_utc


def invitation_unit(
    item: ScopeSession,
    event: ScopedEvent,
    *,
    actor_identity: Callable[[str], str] = original_actor,
    family: frozenset[str] | None = None,
) -> ParticipationUnit | None:
    candidate = item.controller.state.candidates.get(event.ref.event_id)
    observation = item.controller.state.observations.get(event.ref.event_id)
    if (
        candidate is None
        or observation is None
        or candidate.kind != CandidateKind.CONVERSATION
        or candidate.event.ref != event.ref
        or candidate.support.kind != "observed"
        or candidate.support.strength(time.time()) <= 0
        or not (
            item.controller.invitation_current(event, time.time(), actor_identity=actor_identity)
            if family is None
            else item.controller.invitation_current_for_family(
                event, time.time(), family=family, actor_identity=actor_identity
            )
        )
    ):
        return None
    interaction = observation.answers.get("interaction_mark")
    floor = observation.answers.get("floor_state")
    if (
        interaction is None
        or interaction.choice not in {"invite_yuki", "extend_yuki"}
        or floor is None
        or floor.choice != "yuki"
    ):
        return None
    return ParticipationUnit(thread=candidate.event.thread, target=candidate.event.target)


def host_binding(
    row: EventRecord,
    item: ScopeSession,
    unit: ParticipationUnit,
    basis: tuple[SourceRef, ...],
) -> OrdinaryParticipationBinding:
    return OrdinaryParticipationBinding(
        conversation_id=item.scene.conversation_id,
        generation=item.scene.generation,
        event_id=row.id,
        source_revision=str(source_revision(row)),
        unit_key=unit.thread,
        target_hint=row.author_person_id or unit.target,
        basis=tuple((ref.event_id, ref.revision) for ref in dict.fromkeys(basis)),
    )


def invitation_basis(item: ScopeSession, event: ScopedEvent) -> tuple[SourceRef, ...]:
    observation = item.controller.state.observations.get(event.ref.event_id)
    if observation is None:
        return (event.ref,)
    return tuple(dict.fromkeys((event.ref, *observation.snapshot.context)))


ImplicitReason = Literal["semantic_invitation", "continuation"]


def continuation_basis(
    item: ScopeSession, matched: UnitParticipation, event: ScopedEvent
) -> tuple[SourceRef, ...]:
    # A logical current unit may represent another original Person. A new input
    # still belongs to its own original actor's existing unit and source proof.
    own = item.controller.participation_own_basis(matched.unit.thread, event.author, time.time())
    return tuple(dict.fromkeys((*matched.binding.basis, *own, event.ref)))


@dataclass(frozen=True)
class PreparedContinuation:
    root: str | None
    family: frozenset[str]
    facts: ContinuationFacts | None
    unit: UnitBinding | None
    source_digests: tuple[tuple[SourceRef, str], ...]
    space_id: str
    event_checks: tuple[tuple[int, ColumnElement[bool]], ...]
    memory_checks: tuple[tuple[int, ColumnElement[bool]], ...]
    memory_windows: tuple[tuple[datetime | None, datetime | None], ...]
    memory_condition: ColumnElement[bool] | None
    automation_ids_json: str
    evidence_ids_json: str
    sources_valid: bool
    invalid_refs: tuple[SourceRef, ...] = ()


def invalid_continuation(space_id: str) -> PreparedContinuation:
    return PreparedContinuation(
        None, frozenset(), None, None, (), space_id, (), (), (), None, "[]", "[]", False
    )


async def current_family(session: AsyncSession, actor: str) -> tuple[str, frozenset[str]]:
    original = aliased(CanonicalPersonModel)
    root_value = func.coalesce(
        select(func.coalesce(original.merged_into_person_id, original.id))
        .where(original.id == actor)
        .scalar_subquery(),
        actor,
    )
    roots: dict[str, str] = dict(
        (
            await session.execute(
                select(
                    CanonicalPersonModel.id,
                    func.coalesce(
                        CanonicalPersonModel.merged_into_person_id, CanonicalPersonModel.id
                    ),
                ).where(
                    or_(
                        CanonicalPersonModel.id == root_value,
                        CanonicalPersonModel.merged_into_person_id == root_value,
                    )
                )
            )
        )
        .tuples()
        .all()
    )
    root = roots.get(actor, actor)
    members = set(roots)
    members.update((actor, root))
    return root, frozenset(members)


def _automation_run_id(source: object) -> int | None:
    if not isinstance(source, str) or not source.startswith("automation:"):
        return None
    value, separator, _ = source.removeprefix("automation:").partition(":")
    if not separator:
        return None
    try:
        identity = int(value)
    except ValueError:
        return None
    if str(identity) != value or not -(2**63) <= identity < 2**63:
        return None
    return identity


async def automation_source_ids(session: AsyncSession, evidence_ids: tuple[int, ...]) -> str:
    """Prepare original automation run keys from this batch's own evidence receipts."""

    sources: set[str] = set()
    source_expression: ColumnElement[str | None] = literal_column(
        self_execution_source_sql("memory_tool_receipts.execution_id")
    )
    for start in range(0, len(evidence_ids), 32):
        values = await session.scalars(
            select(source_expression)
            .select_from(MemoryEvidenceModel)
            .join(
                MemoryToolReceiptModel,
                MemoryToolReceiptModel.id == MemoryEvidenceModel.tool_receipt_id,
            )
            .where(
                MemoryEvidenceModel.id.in_(evidence_ids[start : start + 32]),
                MemoryEvidenceModel.event_id.is_(None),
                MemoryToolReceiptModel.trigger_event_id.is_(None),
                MemoryToolReceiptModel.initiative_run_id.is_(None),
            )
        )
        sources.update(value for value in values if isinstance(value, str))
    parents: set[str] = set()
    source_ids = tuple(sources)
    for start in range(0, len(source_ids), 128):
        values = await session.scalars(
            select(
                func.coalesce(
                    func.json_extract(work.c.source_json, "$.execution_source.parent_execution_id"),
                    func.json_extract(work.c.source_json, "$.parent_execution_id"),
                )
            ).where(work.c.id.in_(source_ids[start : start + 128]))
        )
        parents.update(value for value in values if isinstance(value, str))
    identities = {
        identity
        for source in (*sources, *parents)
        if (identity := _automation_run_id(source)) is not None
    }
    return json.dumps(sorted(identities), separators=(",", ":"))


async def freeze_continuation(  # noqa: C901, PLR0912
    reader: AsyncSession,
    conversation: CanonicalConversationModel,
    item: ScopeSession,
    event: ScopedEvent,
    unit: UnitBinding,
    root: str,
    family: frozenset[str],
) -> tuple[PreparedContinuation, tuple[SourceRef, ...]]:
    """Freeze this family's current facts and the exact rows behind them in one reader."""
    space_id = item.scene.space_id
    basis_set = frozenset(unit.basis)
    event_checks: list[tuple[int, ColumnElement[bool]]] = []
    memory_checks: list[tuple[int, ColumnElement[bool]]] = []
    memory_windows: list[tuple[datetime | None, datetime | None]] = []
    valid = True
    invalid: set[SourceRef] = set()
    moment = time.time()
    facts = item.controller.continuation_family_facts(
        event.ref, moment, family=family, binding=unit
    )
    refs = basis_set | frozenset(
        ref for ref, _event_ref, _seen, _invalidated, usable in facts.sources if usable
    )
    sources: list[tuple[SourceRef, InitiativeSource]] = []
    for ref in sorted(refs, key=lambda value: (value.event_id, value.revision)):
        try:
            sources.append((ref, frozen_source(item, ref)))
        except ValueError:
            if ref in basis_set:
                valid = False
            else:
                invalid.add(ref)
    event_ids = tuple(
        int(source.source_id) for _, source in sources if source.kind is InitiativeSourceKind.EVENT
    )
    memory_ids = tuple(
        int(source.source_id) for _, source in sources if source.kind is InitiativeSourceKind.MEMORY
    )
    memory_condition = (
        self_initiative_fact_condition(
            space_id,
            bindparam("participation_basis_now", type_=DateTime(timezone=True)),
            prepared_automation_ids=True,
            prepared_evidence_ids=True,
        )
        if memory_ids
        else None
    )
    events: dict[int, ChatEventModel] = {}
    mentions: dict[int, str] = {}
    mention_values = event_mentions_expression()
    for start in range(0, len(event_ids), 128):
        page = event_ids[start : start + 128]
        rows = await reader.execute(
            select(ChatEventModel, mention_values).where(
                ChatEventModel.id.in_(page),
                ChatEventModel.canonical_conversation_id == conversation.id,
                ChatEventModel.id > conversation.starts_after_event_id,
                keeper_event_clause(),
            )
        )
        for row, mention in rows:
            events[row.id] = row
            mentions[row.id] = mention
    memories: dict[int, MemoryFactModel] = {}
    evidence_ids: dict[int, int] = {}
    memory_raw_windows: dict[int, tuple[str | None, str | None]] = {}
    raw_valid_from, raw_valid_until = memory_revision_time_columns()
    if memory_ids:
        evidence = aliased(MemoryEvidenceModel, name="continuation_evidence")
        witness = (
            select(evidence.id)
            .where(
                evidence.fact_id == MemoryFactModel.id,
                readable_evidence_predicate(
                    evidence=evidence,
                    evidence_table=evidence,
                    evidence_alias="continuation_evidence",
                ),
            )
            .order_by(evidence.id)
            .limit(1)
            .correlate(MemoryFactModel)
            .scalar_subquery()
        )
        for start in range(0, len(memory_ids), 32):
            page = memory_ids[start : start + 32]
            rows = await reader.execute(
                select(MemoryFactModel, MemoryEvidenceModel.id, raw_valid_from, raw_valid_until)
                .join(MemoryEvidenceModel, MemoryEvidenceModel.id == witness)
                .where(
                    MemoryFactModel.id.in_(page),
                    self_initiative_fact_visibility(
                        space_id,
                        bindparam("participation_basis_now", type_=DateTime(timezone=True)),
                    ),
                ),
                {"participation_basis_now": datetime.now(UTC)},
            )
            for row, evidence_id, valid_from, valid_until in rows:
                memories[row.id] = row
                evidence_ids[row.id] = evidence_id
                memory_raw_windows[row.id] = (valid_from, valid_until)
    automation_ids_json = await automation_source_ids(reader, tuple(evidence_ids.values()))

    def utc(value: datetime | None) -> datetime | None:
        return None if value is None else stored_utc(value)

    for ref, source in sources:
        identity = int(source.source_id)
        if source.kind is InitiativeSourceKind.EVENT:
            row = events.get(identity)
            if row is None or str(source_revision(row)) != source.revision:
                if ref in basis_set:
                    valid = False
                else:
                    invalid.add(ref)
                continue
            event_checks.append(
                (
                    identity,
                    and_(
                        ChatEventModel.id == identity,
                        mention_values.is_(mentions[identity]),
                        *(
                            func.coalesce(getattr(ChatEventModel, name), "")
                            == (getattr(row, name) or "")
                            for name in EVENT_TEXT_REVISION_FIELDS
                        ),
                        *(
                            getattr(ChatEventModel, name).is_(getattr(row, name))
                            for name in EVENT_IDENTITY_REVISION_FIELDS
                        ),
                    ),
                )
            )
        else:
            memory_row = memories.get(identity)
            if memory_row is None or memory_revision(memory_row) != source.revision:
                if ref in basis_set:
                    valid = False
                else:
                    invalid.add(ref)
                continue
            memory_windows.append((utc(memory_row.valid_from), utc(memory_row.valid_until)))
            memory_checks.append(
                (
                    identity,
                    and_(
                        MemoryFactModel.id == identity,
                        *(
                            getattr(MemoryFactModel, name).is_(getattr(memory_row, name))
                            for name in MEMORY_REVISION_FIELDS
                            if name not in MEMORY_TIME_REVISION_FIELDS
                        ),
                        raw_valid_from.is_(memory_raw_windows[identity][0]),
                        raw_valid_until.is_(memory_raw_windows[identity][1]),
                    ),
                )
            )
    return PreparedContinuation(
        root,
        family,
        facts,
        unit,
        tuple((ref, source.revision) for ref, source in sources),
        space_id,
        tuple(event_checks),
        tuple(memory_checks),
        tuple(memory_windows),
        memory_condition,
        automation_ids_json,
        json.dumps(sorted(evidence_ids.values()), separators=(",", ":")),
        valid,
    ), tuple(sorted(invalid, key=lambda value: (value.event_id, value.revision)))


async def continuation_sources_current(
    binding: OrdinaryParticipationBinding,
    prepared: PreparedContinuation,
    session: AsyncSession,
) -> bool:
    conversation = await session.get(CanonicalConversationModel, binding.conversation_id)
    if (
        conversation is None
        or conversation.generation != binding.generation
        or conversation.kind != "space"
        or conversation.person_id is not None
        or conversation.space_id != prepared.space_id
    ):
        return False
    for start in range(0, len(prepared.event_checks), 128):
        page = prepared.event_checks[start : start + 128]
        actual = set(
            await session.scalars(
                select(ChatEventModel.id).where(
                    ChatEventModel.id > conversation.starts_after_event_id,
                    or_(*(condition for _, condition in page)),
                )
            )
        )
        if actual != {identity for identity, _ in page}:
            return False
    for start in range(0, len(prepared.memory_checks), 32):
        page = prepared.memory_checks[start : start + 32]
        actual = set(
            await session.scalars(
                select(MemoryFactModel.id).where(
                    cast(ColumnElement[bool], prepared.memory_condition),
                    or_(*(condition for _, condition in page)),
                ),
                {
                    "participation_basis_now": datetime.now(UTC),
                    "participation_automation_ids": prepared.automation_ids_json,
                    "participation_evidence_ids": prepared.evidence_ids_json,
                },
            )
        )
        if actual != {identity for identity, _ in page}:
            return False
    now = datetime.now(UTC)
    if any(
        (valid_from is not None and valid_from > now)
        or (valid_until is not None and valid_until <= now)
        for valid_from, valid_until in prepared.memory_windows
    ):
        return False
    return True
