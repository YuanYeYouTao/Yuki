"""Frozen human source and unit binding; this is admission, not a Main journal."""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from uuid import uuid4

from sqlalchemy import and_, case, false, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.conversation.initiative_sources import source_revision
from yuki.conversation.ordinary_admission_db_models import OrdinaryTurnAdmissionModel
from yuki.identity.db_models import (
    CanonicalPersonModel,
    CanonicalSpaceModel,
    IdentityBindingModel,
    PresenceModel,
    SpaceBindingModel,
)
from yuki.identity.person_identity import person_enabled_condition, person_root_id
from yuki.persistence.commit_hints import notify_only
from yuki.persistence.database import Database
from yuki.persistence.models import ChatEventModel
from yuki.persistence.repository_helpers import _event_record
from yuki.persistence.repository_records import EventRecord
from yuki.persistence.unit_of_work import optional_session
from yuki.runtime.work_repository import WorkConflict
from yuki.runtime.work_schema_v1 import inputs, prompt_cancellations


@dataclass(frozen=True, slots=True)
class OrdinaryParticipationBinding:
    conversation_id: str
    generation: int
    event_id: int
    source_revision: str
    unit_key: str
    target_hint: str
    basis: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True, slots=True)
class OrdinaryAdmission:
    event_id: int
    conversation_id: str
    generation: int
    source_revision: str
    actor_person_id: str
    presence_id: str
    activation_id: str
    coordinator_version: int
    binding: OrdinaryParticipationBinding | None
    route: str
    work_id: str | None
    input_id: int | None
    reason: str | None = None


class OrdinaryAdmissionConflict(RuntimeError):
    pass


class OrdinaryAdmissionDuplicate(OrdinaryAdmissionConflict):
    """Rollback a competing mailbox publication; the original admission wins."""


def identity_allowed_condition() -> ColumnElement[bool]:
    """Current qualification of an original event and its joined Conversation."""
    event, conversation = ChatEventModel, CanonicalConversationModel
    identity, presence = aliased(IdentityBindingModel), aliased(PresenceModel)
    space, binding = CanonicalSpaceModel, SpaceBindingModel
    return (
        select(identity.id)
        .join(presence, presence.id == event.ingress_presence_id)
        .outerjoin(space, space.id == conversation.space_id)
        .outerjoin(
            binding,
            and_(
                binding.space_id == space.id,
                binding.platform == presence.platform,
                binding.external_space_id == event.group_id,
            ),
        )
        .where(
            identity.person_id == event.author_person_id,
            identity.platform == presence.platform,
            identity.external_account_id == event.sender_user_id,
            identity.status == "active",
            presence.enabled.is_(True),
            presence.external_account_id == event.bot_user_id,
            person_enabled_condition(event.author_person_id),
            or_(
                and_(
                    conversation.kind == "private",
                    conversation.person_id == event.author_person_id,
                ),
                and_(
                    conversation.kind != "private",
                    space.enabled.is_(True),
                    binding.status == "active",
                ),
            ),
        )
        .correlate(event, conversation)
        .exists()
    )


def _dto(row: OrdinaryTurnAdmissionModel) -> OrdinaryAdmission:
    saved = json.loads(row.basis_json)
    basis = saved["basis"] if isinstance(saved, dict) else saved
    reason = saved.get("reason") if isinstance(saved, dict) else None
    binding = None
    if row.unit_key is not None and row.target_hint is not None:
        binding = OrdinaryParticipationBinding(
            row.conversation_id,
            row.generation,
            row.event_id,
            row.source_revision,
            row.unit_key,
            row.target_hint,
            tuple((str(ref[0]), int(ref[1])) for ref in basis),
        )
    return OrdinaryAdmission(
        row.event_id,
        row.conversation_id,
        row.generation,
        row.source_revision,
        row.actor_person_id,
        row.presence_id,
        row.activation_id,
        row.coordinator_version,
        binding,
        row.route,
        row.work_id,
        row.input_id,
        reason,
    )


@dataclass(frozen=True, slots=True)
class PreparedOrdinaryAdmission:
    admission: OrdinaryAdmission
    event: EventRecord
    basis_json: str
    segments_json: str


class OrdinaryAdmissionRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    async def interrupted_private(
        self, reader: AsyncSession, conversation: str, generation: int, actor: str, trigger: int
    ) -> dict[int, str]:
        """Only original admissions still readable by this speaker, in event order."""
        a = OrdinaryTurnAdmissionModel
        pending = dict(
            (
                await reader.execute(
                    select(a.event_id, a.decision_failure)
                    .where(
                        a.conversation_id == conversation,
                        a.generation == generation,
                        a.event_id < trigger,
                        a.actor_person_id == actor,
                        a.decision_failure.is_not(None),
                        ~select(prompt_cancellations.c.event_id)
                        .where(prompt_cancellations.c.event_id == a.event_id)
                        .exists(),
                    )
                    .order_by(a.event_id)
                )
            )
            .tuples()
            .all()
        )
        current = await self.current_admissions(
            conversation, generation, tuple(pending), session=reader
        )
        allowed = {row.event_id for row in current}
        return {i: reason for i, reason in pending.items() if i in allowed and reason is not None}

    async def interrupt_private(self, event_id: int, failure: str) -> None:
        """An admission already happened. Never create a second turn for the same event."""
        a, c = OrdinaryTurnAdmissionModel, CanonicalConversationModel
        async with self.database.immediate_session() as writer:
            notify_only(writer, self.database.commit_hints.internal_commit)
            await writer.execute(
                update(a)
                .where(
                    a.event_id == event_id,
                    a.route == "ordinary",
                    select(c.id)
                    .where(
                        c.id == a.conversation_id, c.generation == a.generation, c.kind == "private"
                    )
                    .exists(),
                )
                .values(decision_failure=failure)
            )

    async def observed_private(self, events: set[int]) -> None:
        """A successful first decision saw these exact admissions, including a silent turn."""
        a = OrdinaryTurnAdmissionModel
        async with self.database.immediate_session() as writer:
            notify_only(writer, self.database.commit_hints.internal_commit)
            await writer.execute(
                update(a).where(a.event_id.in_(events)).values(decision_failure=None)
            )

    async def get(
        self, event_id: int, *, conversation_id: str | None = None, generation: int | None = None
    ) -> OrdinaryAdmission | None:
        async with self.database.read_session() as session:
            row = await session.get(OrdinaryTurnAdmissionModel, event_id)
            if (
                row is None
                or (generation is not None and row.generation != generation)
                or (conversation_id is not None and row.conversation_id != conversation_id)
            ):
                return None
            return _dto(row)

    async def admitted_event_ids(
        self, conversation_id: str, generation: int, event_ids: tuple[int, ...]
    ) -> set[int]:
        if not event_ids:
            return set()
        async with self.database.read_session() as session:
            return set(
                await session.scalars(
                    select(OrdinaryTurnAdmissionModel.event_id).where(
                        OrdinaryTurnAdmissionModel.conversation_id == conversation_id,
                        OrdinaryTurnAdmissionModel.generation == generation,
                        OrdinaryTurnAdmissionModel.event_id.in_(event_ids),
                    )
                )
            )

    async def current(
        self, event_id: int, *, conversation_id: str | None = None, generation: int | None = None
    ) -> OrdinaryAdmission | None:
        rows = await self.current_admissions(conversation_id, generation, (event_id,))
        return rows[0] if rows else None

    async def current_admissions(
        self,
        conversation_id: str | None,
        generation: int | None,
        event_ids: tuple[int, ...],
        *,
        session: AsyncSession | None = None,
    ) -> tuple[OrdinaryAdmission, ...]:
        return tuple(
            _dto(row)
            for row, _event in await self._current_rows(
                conversation_id, generation, event_ids, session=session
            )
        )

    async def current_sources(
        self, conversation_id: str, generation: int, event_ids: tuple[int, ...]
    ) -> tuple[tuple[OrdinaryAdmission, EventRecord], ...]:
        """Return the original source already read by current-admission validation."""
        return tuple(
            (_dto(row), _event_record(event))
            for row, event in await self._current_rows(conversation_id, generation, event_ids)
        )

    async def _current_rows(
        self,
        conversation_id: str | None,
        generation: int | None,
        event_ids: tuple[int, ...],
        *,
        session: AsyncSession | None = None,
    ) -> tuple[tuple[OrdinaryTurnAdmissionModel, ChatEventModel], ...]:
        if not event_ids:
            return ()
        a, e, c = OrdinaryTurnAdmissionModel, ChatEventModel, CanonicalConversationModel
        p = CanonicalPersonModel
        presence, identity = aliased(PresenceModel), aliased(IdentityBindingModel)
        space, binding = CanonicalSpaceModel, SpaceBindingModel
        query = (
            select(a, e)
            .join(e, e.id == a.event_id)
            .join(c, c.id == a.conversation_id)
            .join(p, p.id == a.actor_person_id)
            .join(presence, presence.id == a.presence_id)
            .join(
                identity,
                and_(
                    identity.person_id == p.id,
                    identity.platform == presence.platform,
                    identity.external_account_id == e.sender_user_id,
                ),
            )
            .outerjoin(space, space.id == c.space_id)
            .outerjoin(
                binding,
                and_(
                    binding.space_id == space.id,
                    binding.platform == presence.platform,
                    binding.external_space_id == e.group_id,
                ),
            )
            .where(
                a.event_id.in_(event_ids),
                c.generation == a.generation,
                e.id > c.starts_after_event_id,
                e.suppression_status == "keeper",
                e.canonical_conversation_id == a.conversation_id,
                e.author_person_id == a.actor_person_id,
                e.ingress_presence_id == a.presence_id,
                presence.enabled.is_(True),
                presence.external_account_id == e.bot_user_id,
                identity.status == "active",
                p.enabled.is_(True),
                select(p.enabled)
                .where(p.id == person_root_id(a.actor_person_id))
                .correlate(a)
                .scalar_subquery()
                .is_(True),
                or_(
                    and_(c.kind == "private", c.person_id == p.id, p.enabled.is_(True)),
                    and_(c.kind == "space", space.enabled.is_(True), binding.status == "active"),
                ),
            )
        )
        if conversation_id is not None:
            query = query.where(a.conversation_id == conversation_id)
        if generation is not None:
            query = query.where(a.generation == generation)
        async with optional_session(self.database, session, write=False) as active:
            rows = (await active.execute(query)).all()
            return tuple(
                (row, event)
                for row, event in rows
                if str(source_revision(event)) == row.source_revision
            )

    @staticmethod
    def prepare(
        event: EventRecord,
        generation: int,
        coordinator_version: int,
        binding: OrdinaryParticipationBinding | None = None,
        *,
        reason: str | None = None,
    ) -> PreparedOrdinaryAdmission:
        if (
            not event.author_is_human()
            or not event.canonical_conversation_id
            or not event.ingress_presence_id
            or event.direction != "inbound"
            or event.event_kind != "message"
        ):
            raise OrdinaryAdmissionConflict("ordinary_source_not_human")
        revision = str(source_revision(event))
        if binding is not None and (
            binding.event_id != event.id
            or binding.conversation_id != event.canonical_conversation_id
            or binding.generation != generation
            or binding.source_revision != revision
        ):
            raise OrdinaryAdmissionConflict("ordinary_binding_source_changed")
        basis = binding.basis if binding else ()
        basis_json = json.dumps(
            {"basis": basis, "reason": reason} if reason is not None else basis,
            separators=(",", ":"),
        )
        return PreparedOrdinaryAdmission(
            OrdinaryAdmission(
                event.id,
                event.canonical_conversation_id,
                generation,
                revision,
                event.author_person_id or "",
                event.ingress_presence_id,
                str(uuid4()),
                coordinator_version,
                binding,
                "ordinary",
                None,
                None,
                reason,
            ),
            event,
            basis_json,
            json.dumps(event.segments, ensure_ascii=False, separators=(",", ":")),
        )

    @staticmethod
    def reprepare(
        prepared: PreparedOrdinaryAdmission,
        binding: OrdinaryParticipationBinding,
        *,
        reason: str,
    ) -> PreparedOrdinaryAdmission:
        """Reselect the original uncommitted event without changing its activation."""
        admission = prepared.admission
        if (
            binding.event_id != admission.event_id
            or binding.conversation_id != admission.conversation_id
            or binding.generation != admission.generation
            or binding.source_revision != admission.source_revision
        ):
            raise OrdinaryAdmissionConflict("ordinary_binding_source_changed")
        return replace(
            prepared,
            admission=replace(admission, binding=binding, reason=reason),
            basis_json=json.dumps(
                {"basis": binding.basis, "reason": reason}, separators=(",", ":")
            ),
        )

    def publisher(
        self, admission: PreparedOrdinaryAdmission
    ) -> Callable[[AsyncSession, int], Awaitable[None]]:
        async def publish(session: AsyncSession, input_id: int) -> None:
            existing = await session.get(OrdinaryTurnAdmissionModel, admission.event.id)
            source = (
                await session.execute(
                    select(
                        inputs.c.work_id,
                        case(
                            (
                                func.json_extract(inputs.c.payload_json, "$.origin")
                                == "work_reply",
                                func.json_extract(
                                    inputs.c.payload_json, "$.source_conversation_id"
                                ),
                            ),
                            else_=inputs.c.conversation_id,
                        ).label("conversation_id"),
                        case(
                            (
                                func.json_extract(inputs.c.payload_json, "$.origin")
                                == "work_reply",
                                func.json_extract(inputs.c.payload_json, "$.source_generation"),
                            ),
                            else_=inputs.c.generation,
                        ).label("generation"),
                        inputs.c.event_id,
                    ).where(inputs.c.id == input_id)
                )
            ).first()
            if (
                source is None
                or source.work_id is None
                or source.conversation_id != admission.admission.conversation_id
                or source.generation != admission.admission.generation
                or source.event_id != admission.event.id
            ):
                raise WorkConflict("ordinary_input_source_mismatch")
            if (
                existing is not None
                and existing.activation_id == admission.admission.activation_id
                and existing.route == "work"
                and existing.input_id == input_id
                and existing.work_id == source.work_id
            ):
                return
            if not await self.commit(
                admission,
                session=session,
                work_id=source.work_id,
                input_id=input_id,
            ):
                raise OrdinaryAdmissionDuplicate("ordinary_already_admitted")

        return publish

    async def commit_to_activation(
        self,
        prepared: PreparedOrdinaryAdmission,
        activation: OrdinaryAdmission,
        *,
        session: AsyncSession,
        admission_allowed: Callable[[AsyncSession], Awaitable[bool]] | None = None,
    ) -> bool:
        source = prepared.admission
        if (source.conversation_id, source.generation) != (
            activation.conversation_id,
            activation.generation,
        ):
            raise OrdinaryAdmissionConflict("ordinary_activation_source_mismatch")
        selected = replace(
            prepared,
            admission=replace(
                source,
                activation_id=activation.activation_id,
                coordinator_version=activation.coordinator_version,
            ),
        )
        if await self.commit(selected, session=session, admission_allowed=admission_allowed):
            return True
        existing = await session.get(OrdinaryTurnAdmissionModel, source.event_id)
        if existing is not None and _dto(existing) == selected.admission:
            return False
        if existing is not None:
            raise OrdinaryAdmissionDuplicate("ordinary_already_admitted")
        raise OrdinaryAdmissionConflict("ordinary_admission_disallowed")

    async def commit(
        self,
        prepared: PreparedOrdinaryAdmission,
        *,
        session: AsyncSession | None = None,
        work_id: str | None = None,
        input_id: int | None = None,
        admission_allowed: Callable[[AsyncSession], Awaitable[bool]] | None = None,
        interrupted_request: str | None = None,
    ) -> bool:
        if session is None:
            # A standalone ordinary admission leaves the visible event intact.
            # Work input disposition and coupled writes keep their own notifications.
            async with self.database.immediate_session() as owned:
                if work_id is None and input_id is None:
                    notify_only(owned, self.database.commit_hints.internal_commit)
                return await self.commit(
                    prepared,
                    session=owned,
                    work_id=work_id,
                    input_id=input_id,
                    admission_allowed=admission_allowed,
                    interrupted_request=interrupted_request,
                )
        a, e = prepared.admission, prepared.event
        event, conversation = ChatEventModel, CanonicalConversationModel
        fields = (
            "content",
            "visual_summary",
            "audio_transcript",
            "author_person_id",
            "author_kind",
            "suppression_status",
            "canonical_conversation_id",
            "caused_by_event_id",
            "reply_to_event_id",
            "ingress_presence_id",
            "direction",
            "event_kind",
        )
        current_source = (
            select(event.id)
            .join(conversation, conversation.id == a.conversation_id)
            .where(
                event.id == e.id,
                conversation.generation == a.generation,
                event.id > conversation.starts_after_event_id,
                event.suppression_status == "keeper",
                *(getattr(event, name).is_(getattr(e, name)) for name in fields),
                func.json(event.segments_json) == func.json(prepared.segments_json),
                identity_allowed_condition(),
            )
            .exists()
        )
        existing = (
            select(OrdinaryTurnAdmissionModel.event_id)
            .where(OrdinaryTurnAdmissionModel.event_id == e.id)
            .exists()
        )
        # The original admission wins even if today's source is no longer eligible.
        # No event/Conversation DTO is consumed by this current-fact proof.
        duplicate, allowed = (
            await session.execute(select(existing, case((existing, false()), else_=current_source)))
        ).one()
        if duplicate:
            return False
        if not allowed:
            raise OrdinaryAdmissionConflict("ordinary_source_changed")
        if admission_allowed is not None and not await admission_allowed(session):
            return False
        binding = a.binding
        result = await session.execute(
            insert(OrdinaryTurnAdmissionModel)
            .values(
                event_id=a.event_id,
                conversation_id=a.conversation_id,
                generation=a.generation,
                source_revision=a.source_revision,
                actor_person_id=a.actor_person_id,
                presence_id=a.presence_id,
                activation_id=a.activation_id,
                coordinator_version=a.coordinator_version,
                interrupted_request=interrupted_request,
                unit_key=binding.unit_key if binding else None,
                target_hint=binding.target_hint if binding else None,
                basis_json=prepared.basis_json,
                route="work" if input_id is not None else "ordinary",
                work_id=work_id,
                input_id=input_id,
                created=time.time(),
            )
            .on_conflict_do_nothing(index_elements=[OrdinaryTurnAdmissionModel.event_id])
            .returning(OrdinaryTurnAdmissionModel.event_id)
        )
        return result.scalar_one_or_none() is not None
