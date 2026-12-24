"""Deterministic subject aliases derived from trusted ledger metadata."""

from __future__ import annotations

from dataclasses import dataclass, replace

from sqlalchemy import select

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.domain.conversations import ScopeType
from yuki.identity.db_models import PresenceModel
from yuki.identity.ownership_interval import historical_person_ids
from yuki.identity.person_identity import current_person_ids, person_family_ids
from yuki.memory.enums import MemoryScopeType, SelfMemoryVisibility
from yuki.persistence.database import Database
from yuki.persistence.models import ChatEventModel
from yuki.persistence.repository_records import EventRecord


@dataclass(frozen=True, slots=True)
class ResolvedSubject:
    scope_type: MemoryScopeType
    subject_user_id: str | None
    group_id: str | None
    visibility_type: SelfMemoryVisibility | None = None
    visibility_user_id: str | None = None
    visibility_group_id: str | None = None
    canonical_subject_person_id: str | None = None
    canonical_subject_space_id: str | None = None
    canonical_visibility_person_id: str | None = None
    canonical_visibility_space_id: str | None = None


@dataclass(frozen=True, slots=True)
class SubjectResolutionContext:
    """One event's model aliases and their backend-owned resolutions."""

    resolved_subjects: tuple[tuple[str, ResolvedSubject], ...]
    speaker_person_ids: tuple[str, ...] = ()

    def resolve(self, subject_ref: str) -> ResolvedSubject | None:
        return next((value for key, value in self.resolved_subjects if key == subject_ref), None)


class SubjectResolver:
    """Map model-visible aliases to backend-owned event subjects."""

    @staticmethod
    def context(event: EventRecord) -> SubjectResolutionContext:
        resolved: list[tuple[str, ResolvedSubject]] = [
            (
                "speaker:person",
                ResolvedSubject(
                    MemoryScopeType.PERSON,
                    event.sender_user_id,
                    None,
                    canonical_subject_person_id=event.author_person_id,
                ),
            )
        ]
        if event.scope_type is ScopeType.GROUP and event.group_id:
            resolved.append(
                (
                    "speaker:person_group",
                    ResolvedSubject(
                        MemoryScopeType.PERSON_GROUP,
                        event.sender_user_id,
                        event.group_id,
                        canonical_subject_person_id=event.author_person_id,
                    ),
                )
            )
            resolved.append(
                ("group:group", ResolvedSubject(MemoryScopeType.GROUP, None, event.group_id))
            )
            for member in dict.fromkeys(event.mentioned_person_ids):
                if member in {"", event.author_person_id}:
                    continue
                resolved.append(
                    (
                        f"member_{member}:person_group",
                        ResolvedSubject(
                            MemoryScopeType.PERSON_GROUP,
                            None,
                            event.group_id,
                            canonical_subject_person_id=member,
                        ),
                    )
                )
            reply_author = event.reply_sender_user_id or ""
            if reply_author or event.reply_to_event_id is not None:
                resolved.append(
                    (
                        "reply_author:person_group",
                        ResolvedSubject(
                            MemoryScopeType.PERSON_GROUP,
                            reply_author,
                            event.group_id,
                        ),
                    )
                )
        return SubjectResolutionContext(
            tuple(resolved),
            speaker_person_ids=(event.author_person_id,) if event.author_person_id else (),
        )

    @staticmethod
    def resolve(
        event: EventRecord,
        *,
        subject_ref: str,
        scope_type: MemoryScopeType,
        context: SubjectResolutionContext | None = None,
    ) -> ResolvedSubject | None:
        if subject_ref == "self" and scope_type is MemoryScopeType.SELF:
            return ResolvedSubject(scope_type, None, None)
        selected = context or SubjectResolver.context(event)
        return selected.resolve(f"{subject_ref}:{scope_type.value}")


class SubjectContextBuilder:
    """Resolve one event's aliases to the people and Space it really came from."""

    def __init__(self, *, database: Database | None = None) -> None:
        self._database = database

    async def resolve_target(self, event: EventRecord, target: ResolvedSubject) -> ResolvedSubject:
        """Keep the event's owner and resolve transport selectors at its real ingress."""
        if self._database is None:
            return target
        async with self._database.read_session() as session:
            conversation = (
                await session.get(CanonicalConversationModel, event.canonical_conversation_id)
                if event.canonical_conversation_id
                else None
            )
            presence = (
                await session.get(PresenceModel, event.ingress_presence_id)
                if event.ingress_presence_id
                else None
            )
            platform = presence.platform if presence is not None else None

            async def person(account: str | None) -> str | None:
                if account == event.sender_user_id:
                    return event.author_person_id
                if account is None or platform is None:
                    return None

                observed_at = await session.scalar(
                    select(ChatEventModel.observed_at).where(ChatEventModel.id == event.id)
                )
                if observed_at is None:
                    return None
                people = await historical_person_ids(session, platform, (account,), observed_at)
                return people.get(account)

            return replace(
                target,
                canonical_subject_person_id=(
                    target.canonical_subject_person_id or await person(target.subject_user_id)
                ),
                canonical_subject_space_id=(
                    target.canonical_subject_space_id or conversation.space_id
                    if conversation is not None
                    and target.scope_type in {MemoryScopeType.GROUP, MemoryScopeType.PERSON_GROUP}
                    else target.canonical_subject_space_id
                ),
                canonical_visibility_person_id=(
                    target.canonical_visibility_person_id or await person(target.visibility_user_id)
                    if target.visibility_type is SelfMemoryVisibility.PRIVATE
                    else target.canonical_visibility_person_id
                ),
                canonical_visibility_space_id=(
                    target.canonical_visibility_space_id or conversation.space_id
                    if conversation is not None
                    and target.visibility_type is SelfMemoryVisibility.GROUP
                    else target.canonical_visibility_space_id
                ),
            )

    async def build(self, event: EventRecord) -> SubjectResolutionContext:
        if (
            self._database is not None
            and not event.mentioned_person_ids
            and event.mentioned_user_ids
            and event.ingress_presence_id
            and not any(
                part.get("type") == "yuki_context"
                and isinstance(data := part.get("data"), dict)
                and "mentioned_person_ids" in data
                for part in event.segments
            )
        ):
            async with self._database.read_session() as session:
                presence = await session.get(PresenceModel, event.ingress_presence_id)
                if presence is not None:
                    observed_at = await session.scalar(
                        select(ChatEventModel.observed_at).where(ChatEventModel.id == event.id)
                    )
                    persons = (
                        await historical_person_ids(
                            session, presence.platform, event.mentioned_user_ids, observed_at
                        )
                        if observed_at is not None
                        else {}
                    )
                    event = replace(
                        event,
                        mentioned_person_ids=tuple(
                            dict.fromkeys(
                                persons[account]
                                for account in event.mentioned_user_ids
                                if account in persons
                            )
                        ),
                    )
        context = SubjectResolver.context(event)
        if self._database is not None and event.author_person_id:
            async with self._database.read_session() as session:
                roots = await current_person_ids(session, (event.author_person_id,))
                if event.author_person_id in roots:
                    context = replace(
                        context,
                        speaker_person_ids=await person_family_ids(session, event.author_person_id),
                    )
        if self._database is not None and event.reply_to_event_id is not None:
            async with self._database.read_session() as session:
                reply = await session.get(ChatEventModel, event.reply_to_event_id)
                reply_person_id = reply.author_person_id if reply is not None else None
            context = replace(
                context,
                resolved_subjects=tuple(
                    (ref, replace(target, canonical_subject_person_id=reply_person_id))
                    if ref == "reply_author:person_group"
                    else (ref, target)
                    for ref, target in context.resolved_subjects
                    if ref != "reply_author:person_group" or reply_person_id is not None
                ),
            )
        return replace(
            context,
            resolved_subjects=tuple(
                [
                    (ref, await self.resolve_target(event, target))
                    for ref, target in context.resolved_subjects
                ]
            ),
        )
