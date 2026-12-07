"""One participation scope's live controller and the current facts its decisions read.

Identity and source reads are made for one decision; neither is a persisted owner map.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from yuki_participation.controller import Controller
from yuki_participation.models import Scope, SourceRef
from yuki_participation.session import ObservationSession
from yuki_participation.snapshot import Layout

from yuki.conversation.autonomy_binding import InitiativeSource, InitiativeSourceKind
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.conversation.initiative_sources import (
    EVENT_IDENTITY_REVISION_FIELDS,
    EVENT_TEXT_REVISION_FIELDS,
    source_revision,
)
from yuki.domain.conversations import ConversationScope
from yuki.identity.person_identity import current_person_ids
from yuki.memory.self_origin import read_self_initiative_revisions
from yuki.persistence.database import Database
from yuki.persistence.event_repository import ConversationReadVersion
from yuki.persistence.models import ChatEventModel
from yuki.persistence.repository_helpers import keeper_event_clause
from yuki.persistence.repository_records import EventRecord
from yuki.persistence.unit_of_work import optional_session


@dataclass(frozen=True)
class Scene:
    conversation_id: str
    generation: int
    space_id: str
    presence_id: str
    group_id: str
    bot_user_id: str
    enabled: bool
    autonomous_enabled: bool
    platform: str
    thread_id: str | None = None

    @property
    def scope(self) -> Scope:
        return Scope(conversation_id=self.conversation_id, generation=self.generation)

    @property
    def identity(self) -> ConversationScope:
        return ConversationScope.group(
            self.bot_user_id,
            self.group_id,
            platform=self.platform,
            presence_id=self.presence_id,
            conversation_id=self.conversation_id,
            thread_id=self.thread_id,
        )


@dataclass
class ScopeSession:
    scene: Scene
    controller: Controller
    observation: ObservationSession | None
    revision: int
    layout: Layout | None = None
    context: tuple[ConversationReadVersion, tuple[EventRecord, ...]] | None = None
    social_effects: tuple[tuple[tuple[Any, ...], ...], dict[str, Any]] | None = None
    pins: int = 0
    idle_until: float = 0.0

    def idle(self) -> bool:
        state = self.controller.state
        queue = self.observation.queue if self.observation is not None else None
        return not (
            state.pending
            or state.candidates
            or (queue is not None and (queue.pending or queue.in_flight is not None))
        )


def actor_ids(
    item: ScopeSession,
    additional: Iterable[str] = (),
    *,
    include_continuation_targets: bool = False,
) -> set[str]:
    """Collect controller actors before entering a database writer."""
    ids = set(additional)
    ids.update(item.controller.participation_actor_ids())
    for event in item.controller.state.events.values():
        if event.kind == "human":
            ids.update((event.author, event.target))
            resolved = item.controller.resolved_unit(event)
            if resolved is not None:
                ids.add(resolved.target)
    for boundary in item.controller.state.boundaries.values():
        ids.update((boundary.author, boundary.target))
    if include_continuation_targets:
        # Current SELF units and semantic targets can outlive their raw human
        # source. Include them before the writer's fixed-ID identity lookup.
        ids.update(item.controller.participation_identity_ids())
        ids.update(proposal.target_hint for proposal in item.controller.state.proposals.values())
        for candidate in item.controller.state.candidates.values():
            ids.update((candidate.event.author, candidate.event.target))
    return ids


async def actor_identity(
    database: Database,
    item: ScopeSession,
    additional: Iterable[str] = (),
    *,
    session: AsyncSession | None = None,
) -> Callable[[str], str]:
    ids = actor_ids(item, additional)
    if not ids:
        return lambda actor: actor
    async with optional_session(database, session, write=False) as reader:
        roots = await current_person_ids(reader, ids)
    return lambda actor: roots.get(actor, actor)


async def sources_current(
    database: Database,
    item: ScopeSession,
    refs: tuple[SourceRef, ...],
    *,
    session: AsyncSession | None = None,
    source_revisions: Mapping[int, str] | None = None,
) -> dict[SourceRef, bool]:
    """Verify sources; shared digests belong only to the supplied read snapshot."""
    if not refs:
        return {}
    if session is None:
        async with database.read_session() as owned:
            await owned.execute(text("BEGIN"))
            return await sources_current(database, item, refs, session=owned)
    identities: dict[str, set[int]] = {"event": set(), "memory": set()}
    for ref in refs:
        kind, _, identity = ref.event_id.partition(":")
        if kind in identities and identity.isdecimal():
            identities[kind].add(int(identity))
    digests: dict[str, str] = {}
    conversation = await session.get(CanonicalConversationModel, item.scene.conversation_id)
    current_generation = (
        conversation is not None and conversation.generation == item.scene.generation
    )
    event_ids = tuple(identities["event"])
    for start in range(0, len(event_ids) if current_generation else 0, 128):
        rows = await session.execute(
            select(
                ChatEventModel.id,
                *(
                    getattr(ChatEventModel, name)
                    for name in (*EVENT_TEXT_REVISION_FIELDS, *EVENT_IDENTITY_REVISION_FIELDS)
                ),
                ChatEventModel.segments_json,
            ).where(
                ChatEventModel.id.in_(event_ids[start : start + 128]),
                ChatEventModel.canonical_conversation_id == item.scene.conversation_id,
                ChatEventModel.id > (conversation.starts_after_event_id if conversation else 0),
                keeper_event_clause(),
            )
        )
        for row in rows:
            revision = source_revisions.get(row.id) if source_revisions is not None else None
            if revision is None:
                revision = str(source_revision(row))
            digests[f"event:{row.id}"] = revision
    fact_ids = tuple(identities["memory"])
    for start in range(0, len(fact_ids) if current_generation else 0, 32):
        revisions = await read_self_initiative_revisions(
            database,
            canonical_conversation_id=item.scene.conversation_id,
            fact_ids=fact_ids[start : start + 32],
            session=session,
        )
        digests.update({f"memory:{fact_id}": revision for fact_id, revision in revisions.items()})
    versions = cast(
        dict[str, Any], item.controller.state.host_checkpoint.get("source_versions", {})
    )
    valid = {
        ref: ref.event_id in digests
        and versions.get(ref.event_id) == [ref.revision, digests[ref.event_id]]
        for ref in refs
    }
    invalid = tuple(ref for ref, current in valid.items() if not current)
    if invalid:
        current_identity = await actor_identity(database, item, session=session)
        for ref in invalid:
            item.controller.observe_source_change(ref, actor_identity=current_identity)
    return valid


def frozen_source(item: ScopeSession, ref: SourceRef) -> InitiativeSource:
    """The source version this controller observed, as an initiative source."""
    kind, _, identity = ref.event_id.partition(":")
    version = cast(
        dict[str, Any], item.controller.state.host_checkpoint.get("source_versions", {})
    ).get(ref.event_id)
    if version is None or version[0] != ref.revision:
        raise ValueError("initiative_source_changed")
    digest = version[1]
    return InitiativeSource(InitiativeSourceKind(kind), identity, digest)
