"""Person profiles (layered memory P4, #227): storage, versions, member lists, eligibility.

Design history: docs/history/2026-11/Yuki-记忆分层P4人物画像任务书-2026-11-22.md §4-§7. Each person
root has at most one public and one private profile. The current entries live only
in the version row the profile points at; versions are appended and never
rewritten. Forgetting a person deletes whole profiles of the affected persons
(``PeopleRepository._forget_person_memory``); member rows cascade with their person.

Every person ID is resolved to its root in a reader before any write. Writes are
short transactions that compare only the version and lock read in the same
transaction; no model, network or history scan runs inside them. Eligibility (§6)
and the per-entry check (§7.4) only read; rendering, the Dream selection step and
the owner CLI share them.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import Select, delete, func, or_, select, true, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from yuki.identity.db_models import CanonicalPersonModel, CanonicalSpaceModel
from yuki.identity.person_identity import person_root_id
from yuki.memory.resident import (
    evidence_origins,
    load_facts,
    private_profile_evidence,
    public_profile_evidence,
    published_fact,
    resolve_listed,
)
from yuki.persistence.database import Database
from yuki.persistence.models import (
    MemoryFactModel,
    MemoryProfileModel,
    MemoryProfileVersionModel,
    MemoryPromptMembersModel,
    MemorySpaceMemberModel,
)
from yuki.persistence.unit_of_work import optional_session
from yuki.time.formatting import stored_utc

MAX_PROFILE_ENTRIES = 10  # entries per profile
MAX_PROFILE_ENTRY_CHARS = 40  # characters per entry after folding whitespace
MAX_PROFILE_RENDERED_IDS = 2  # fact IDs shown per rendered entry; every ID is checked
MAX_SPACE_MEMBERS = 5  # displayed members per group
MAX_GROUP_MEMBER_ENTRIES = 5  # entries per member in a group (P4-Q1); private chats show all
MAX_PROFILE_TOPICS = 4  # topics per profile (记忆意图召回评估 §2)
MAX_PROFILE_TOPIC_CHARS = 8  # characters per topic after folding whitespace
PROFILE_SECTIONS = ("身份", "关系", "兴趣", "做事方式", "相处")
TOPICS_LINE = "- 可查话题："

ProfileAudience = Literal["public", "private"]
ProfileSource = Literal["dream", "owner", "program"]
MembersSource = Literal["dream", "owner"]


class ProfileValidationError(ValueError):
    """A write that does not satisfy the profile contract; ``code`` names the rule."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code


class ProfileConflict(RuntimeError):
    """The profile changed after the caller read it; nothing was written.

    ``version_changed``: ``current_version`` differs from the expected version.
    ``locked``: the caller required an unlocked profile and the owner locked it.
    """

    def __init__(self, code: Literal["version_changed", "locked"]) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True)
class ProfileEntry:
    section: str | None  # one of PROFILE_SECTIONS, or None
    text: str
    fact_ids: tuple[int, ...]  # every supporting fact, in the entry's own order

    def to_json(self) -> dict[str, Any]:
        return {"section": self.section, "text": self.text, "fact_ids": list(self.fact_ids)}

    @classmethod
    def from_json(cls, value: Mapping[str, Any]) -> ProfileEntry:
        return cls(
            section=value["section"],
            text=str(value["text"]),
            fact_ids=tuple(int(item) for item in value["fact_ids"]),
        )


@dataclass(frozen=True, slots=True)
class ProfileVersion:
    version: int
    entries: tuple[ProfileEntry, ...]
    topics: tuple[ProfileEntry, ...] | None  # section None; None: written before topics
    source: ProfileSource
    reason: str
    dream_run_public_id: str | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class Profile:
    person_id: str  # the person root the profile is stored under
    audience: ProfileAudience
    current_version: int  # 0: no version yet
    entries: tuple[ProfileEntry, ...]  # the current version's entries
    topics: tuple[ProfileEntry, ...] | None  # the current version's topics (None: none yet)
    considered_signature: str | None
    attempted_at: datetime | None
    locked: bool
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class ProfileCommit:
    profile: Profile
    written: bool  # False: the entries equalled the current ones, no version was added


@dataclass(frozen=True, slots=True)
class ProfileFacts:
    """The facts a profile may cite now (§6), ascending, and their signature."""

    fact_ids: tuple[int, ...]
    signature: str


@dataclass(frozen=True, slots=True)
class DroppedEntry:
    entry: ProfileEntry
    fact_ids: tuple[int, ...]  # the IDs without an available active end of chain


@dataclass(frozen=True, slots=True)
class EntryCheck:
    """§7.4 result: an entry passes only if every ID resolves to an available fact."""

    entries: tuple[ProfileEntry, ...]  # passing entries, IDs mapped to active successors
    dropped: tuple[DroppedEntry, ...]
    replaced: tuple[tuple[int, int], ...]  # (listed ID, successor) of passing entries

    @property
    def changed(self) -> bool:
        return bool(self.dropped or self.replaced)


@dataclass(frozen=True, slots=True)
class SpaceMembers:
    space_id: str
    person_ids: tuple[str, ...]  # person roots in display order
    source: MembersSource
    dream_run_public_id: str | None
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class RenderedProfile:
    """One profile as a turn renders it: checked entries with successor IDs."""

    person_id: str
    audience: ProfileAudience
    entries: tuple[ProfileEntry, ...]
    topics: tuple[ProfileEntry, ...] = ()


PROFILE_TITLES: dict[ProfileAudience, str] = {
    "public": "[对方·公共画像]",
    "private": "[对方·私聊画像]",
}
GROUP_PROFILES_TITLE = "[群成员画像]"


def profile_signature(fact_ids: Iterable[int]) -> str:
    """SHA-256 of the ascending fact IDs joined by commas."""
    return hashlib.sha256(",".join(str(item) for item in sorted(fact_ids)).encode()).hexdigest()


def validate_entries(entries: Sequence[ProfileEntry]) -> tuple[ProfileEntry, ...]:
    """Structural rules (§7.1, §8.4); returns the entries with whitespace folded."""
    if len(entries) > MAX_PROFILE_ENTRIES:
        raise ProfileValidationError("too_many_entries", str(len(entries)))
    checked: list[ProfileEntry] = []
    for entry in entries:
        if "\n" in entry.text or "\r" in entry.text:
            raise ProfileValidationError("multiline_text")
        text = " ".join(entry.text.split())
        if not text:
            raise ProfileValidationError("empty_text")
        if len(text) > MAX_PROFILE_ENTRY_CHARS:
            raise ProfileValidationError("text_too_long", text)
        if entry.section is not None and entry.section not in PROFILE_SECTIONS:
            raise ProfileValidationError("unknown_section", entry.section)
        if not entry.fact_ids:
            raise ProfileValidationError("empty_facts", text)
        if len(set(entry.fact_ids)) != len(entry.fact_ids):
            raise ProfileValidationError("duplicate_facts", text)
        checked.append(ProfileEntry(entry.section, text, tuple(entry.fact_ids)))
    return tuple(checked)


def validate_topics(topics: Sequence[ProfileEntry]) -> tuple[ProfileEntry, ...]:
    """Topic rules; returns the topics with whitespace folded and no section."""
    if len(topics) > MAX_PROFILE_TOPICS:
        raise ProfileValidationError("too_many_topics", str(len(topics)))
    checked: list[ProfileEntry] = []
    for topic in topics:
        if "\n" in topic.text or "\r" in topic.text:
            raise ProfileValidationError("multiline_topic")
        text = " ".join(topic.text.split())
        if not text:
            raise ProfileValidationError("empty_topic")
        if len(text) > MAX_PROFILE_TOPIC_CHARS:
            raise ProfileValidationError("topic_too_long", text)
        if text in {item.text for item in checked}:
            raise ProfileValidationError("duplicate_topic", text)
        if not topic.fact_ids:
            raise ProfileValidationError("empty_facts", text)
        if len(set(topic.fact_ids)) != len(topic.fact_ids):
            raise ProfileValidationError("duplicate_facts", text)
        checked.append(ProfileEntry(None, text, tuple(topic.fact_ids)))
    return tuple(checked)


def topics_line(topics: Sequence[ProfileEntry]) -> str:
    """``- 可查话题：A、B`` without fact IDs; every ID was checked."""
    return TOPICS_LINE + "、".join(topic.text for topic in topics)


async def person_root(session: AsyncSession, person_id: str) -> str:
    root = await session.scalar(select(person_root_id(person_id)))
    if root is None:
        raise ProfileValidationError("unknown_person", person_id)
    return str(root)


async def profile_fact_sets(
    session: AsyncSession, roots: Collection[str]
) -> dict[tuple[str, ProfileAudience], tuple[int, ...]]:
    """Facts each root's two profiles may cite (§6), ascending, for many roots at once.

    Two queries whatever the number of roots: the roots' person facts (through the
    subject index, merged persons included) and their evidence origins. Person scope
    only; the common resident conditions. Public: ``public_profile_evidence``.
    Private: not an explicit fact (those render on their own) and
    ``private_profile_evidence``.
    """
    wanted = set(roots)
    audiences: tuple[ProfileAudience, ...] = ("public", "private")
    result: dict[tuple[str, ProfileAudience], list[int]] = {
        (root, audience): [] for root in wanted for audience in audiences
    }
    if not wanted:
        return {}
    fact, person = MemoryFactModel, aliased(CanonicalPersonModel)
    family = select(person.id).where(
        or_(person.id.in_(wanted), person.merged_into_person_id.in_(wanted))
    )
    facts = await load_facts(
        session, fact.scope_type == "person", fact.canonical_subject_person_id.in_(family)
    )
    candidates = sorted(
        (item for item in facts.values() if item.eligible and item.subject_root in wanted),
        key=lambda item: item.id,
    )
    origins = await evidence_origins(session, (item.id for item in candidates))
    for item in candidates:
        root = str(item.subject_root)
        evidence = origins.get(item.id, ())
        if public_profile_evidence(evidence, root):
            result[(root, "public")].append(item.id)
        if not item.explicit and private_profile_evidence(evidence, root):
            result[(root, "private")].append(item.id)
    return {key: tuple(value) for key, value in result.items()}


async def profile_fact_ids(
    session: AsyncSession, root: str, audience: ProfileAudience
) -> tuple[int, ...]:
    """Facts ``root``'s profile may cite (§6), ascending."""
    return (await profile_fact_sets(session, (root,)))[(root, audience)]


async def check_many(
    session: AsyncSession,
    items: Sequence[tuple[str, ProfileAudience, Sequence[ProfileEntry]]],
    *,
    published_only: bool = False,
) -> list[EntryCheck]:
    """§7.4 for several profiles in one batch: every cited ID maps to its active
    successor, which must be a fact the profile may cite now.

    Reads only the cited facts, their successors and their evidence: O(cited IDs)
    rows in a constant number of queries (one more per successor-chain step).
    """
    listed = tuple(
        dict.fromkeys(
            fact_id for _, _, entries in items for entry in entries for fact_id in entry.fact_ids
        )
    )
    if not listed:
        return [EntryCheck(tuple(entries), (), ()) for _, _, entries in items]
    if published_only:
        # The authored profile cites specific facts. Hide invalid citations
        # now; only Dream cleanup can publish a replacement in a new version.
        facts = await load_facts(session, MemoryFactModel.id.in_(listed), published_fact())
        current = {i: i for i, fact in facts.items() if fact.active}
    else:
        facts, current = await resolve_listed(session, listed)
    origins = await evidence_origins(session, set(current.values()))

    def usable(fact_id: int, root: str, audience: ProfileAudience) -> bool:
        target = current.get(fact_id)
        if target is None:
            return False
        item = facts[target]
        if not (item.eligible and item.scope_type == "person" and item.subject_root == root):
            return False
        evidence = origins.get(target, ())
        if audience == "public":
            return public_profile_evidence(evidence, root)
        return not item.explicit and private_profile_evidence(evidence, root)

    checks: list[EntryCheck] = []
    for root, audience, entries in items:
        kept: list[ProfileEntry] = []
        dropped: list[DroppedEntry] = []
        replaced: dict[int, int] = {}
        for entry in entries:
            failed = tuple(item for item in entry.fact_ids if not usable(item, root, audience))
            if failed:
                dropped.append(DroppedEntry(entry, failed))
                continue
            replaced.update(
                (item, current[item]) for item in entry.fact_ids if current[item] != item
            )
            mapped = tuple(dict.fromkeys(current[item] for item in entry.fact_ids))
            kept.append(replace(entry, fact_ids=mapped))
        checks.append(EntryCheck(tuple(kept), tuple(dropped), tuple(sorted(replaced.items()))))
    return checks


async def check_entries(
    session: AsyncSession,
    root: str,
    audience: ProfileAudience,
    entries: Sequence[ProfileEntry],
) -> EntryCheck:
    """§7.4 for one profile."""
    return (await check_many(session, ((root, audience, entries),)))[0]


def entry_line(entry: ProfileEntry) -> str:
    """``- [小节] 正文（fact:a,b）``: every ID was checked, the first two are shown."""
    section = f"[{entry.section}] " if entry.section else ""
    shown = ",".join(str(item) for item in entry.fact_ids[:MAX_PROFILE_RENDERED_IDS])
    return f"- {section}{entry.text}（fact:{shown}）"


async def current_entries(
    session: AsyncSession, keys: Collection[tuple[str, ProfileAudience]]
) -> dict[tuple[str, ProfileAudience], tuple[tuple[ProfileEntry, ...], tuple[ProfileEntry, ...]]]:
    """Published entries and topics. Management reads the working version separately."""
    if not keys:
        return {}
    profile, version = MemoryProfileModel, MemoryProfileVersionModel
    rows = await session.execute(
        select(profile.person_id, profile.audience, version.entries_json, version.topics_json)
        .join(
            version,
            (version.profile_id == profile.id)
            & (
                version.version
                == func.coalesce(profile.prompt_before_version, profile.current_version)
            ),
        )
        .where(
            profile.person_id.in_({root for root, _ in keys}),
            profile.audience.in_({audience for _, audience in keys}),
        )
    )
    wanted = set(keys)
    found: dict[
        tuple[str, ProfileAudience], tuple[tuple[ProfileEntry, ...], tuple[ProfileEntry, ...]]
    ] = {}
    for person_id, audience, entries_json, topics_json in rows:
        key = (str(person_id), "private" if audience == "private" else "public")
        if key in wanted:
            found[key] = (_decode(entries_json), _decode_topics(topics_json) or ())
    return found


async def render_private_profiles(
    session: AsyncSession, root: str
) -> tuple[list[str], tuple[RenderedProfile, ...]]:
    """§7.2: the counterpart's public and private profiles, every passing entry and topic."""
    audiences: tuple[ProfileAudience, ...] = ("public", "private")
    stored = await current_entries(session, [(root, audience) for audience in audiences])
    present = [audience for audience in audiences if any(stored.get((root, audience), ()))]
    checks = await check_many(
        session,
        [(root, audience, items) for audience in present for items in stored[(root, audience)]],
        published_only=True,
    )
    lines: list[str] = []
    rendered: list[RenderedProfile] = []
    for index, audience in enumerate(present):
        entries, topics = checks[2 * index].entries, checks[2 * index + 1].entries
        if entries or topics:
            lines.append(PROFILE_TITLES[audience])
            lines.extend(entry_line(entry) for entry in entries)
            if topics:
                lines.append(topics_line(topics))
            rendered.append(RenderedProfile(root, audience, entries, topics))
    return lines, tuple(rendered)


def published_member_roots(space_id: str | None = None) -> Select[tuple[str, str]]:
    """Read the last published order, resolving IDs against live identities."""
    member, saved = MemorySpaceMemberModel, MemoryPromptMembersModel
    ids = func.json_each(saved.person_ids_json).table_valued("key", "value")
    unchanged = (
        select(member.space_id, member.position, member.person_id)
        .outerjoin(saved, saved.space_id == member.space_id)
        .where(saved.space_id.is_(None))
    )
    previous = select(saved.space_id, ids.c.key, ids.c.value).select_from(saved).join(ids, true())
    if space_id is not None:
        unchanged = unchanged.where(member.space_id == space_id)
        previous = previous.where(saved.space_id == space_id)
    members = unchanged.union_all(previous).subquery()
    person = CanonicalPersonModel
    return (
        select(members.c.space_id, func.coalesce(person.merged_into_person_id, person.id))
        .select_from(members)
        .join(person, person.id == members.c.person_id)
        .where(person.enabled.is_(True))
        .order_by(members.c.space_id, members.c.position)
    )


async def render_space_profiles(
    session: AsyncSession, space_id: str
) -> tuple[list[str], tuple[RenderedProfile, ...]]:
    """§7.3: the stored member list's public profiles, first entries of each.

    Members resolve to their root (a member merged after the list was written shows
    once, under the root); the name line lists the root ID and every person ID merged
    into it, so history envelopes with an old ID match. Members without a passing
    entry are left out. A constant number of queries for any list.
    """
    roots: list[str] = []
    for _, root in await session.execute(published_member_roots(space_id)):
        if root not in roots:
            roots.append(str(root))
    if not roots:
        return [], ()
    stored = await current_entries(session, [(root, "public") for root in roots])
    present = [root for root in roots if any(stored.get((root, "public"), ()))]
    checks = await check_many(
        session,
        [(root, "public", items) for root in present for items in stored[(root, "public")]],
        published_only=True,
    )
    shown = {
        root: (
            checks[2 * index].entries[:MAX_GROUP_MEMBER_ENTRIES],
            checks[2 * index + 1].entries,
        )
        for index, root in enumerate(present)
        if checks[2 * index].entries or checks[2 * index + 1].entries
    }
    if not shown:
        return [], ()
    people = await session.execute(
        select(
            CanonicalPersonModel.id,
            CanonicalPersonModel.display_name,
            CanonicalPersonModel.merged_into_person_id,
        )
        .where(
            or_(
                CanonicalPersonModel.id.in_(shown),
                CanonicalPersonModel.merged_into_person_id.in_(shown),
            )
        )
        .order_by(CanonicalPersonModel.id)
    )
    names: dict[str, str] = {}
    merged: dict[str, list[str]] = {}
    for person_id, name, merged_into in people:
        if merged_into is None:
            names[str(person_id)] = " ".join(str(name or "").split())
        else:
            merged.setdefault(str(merged_into), []).append(str(person_id))
    lines = [GROUP_PROFILES_TITLE]
    rendered: list[RenderedProfile] = []
    for root in roots:
        if root not in shown:
            continue
        also = merged.get(root, [])
        tail = "；同一人另有 " + "、".join(f"person:{item}" for item in also) if also else ""
        entries, topics = shown[root]
        lines.append(f"· {names.get(root, '')}（person:{root}{tail}）")
        lines.extend(entry_line(entry) for entry in entries)
        if topics:
            lines.append(topics_line(topics))
        rendered.append(RenderedProfile(root, "public", entries, topics))
    return lines, tuple(rendered)


class ProfileStore:
    """Profiles, their versions and the group member lists."""

    def __init__(self, database: Database) -> None:
        self._database = database

    # ------------------------------------------------------------------ reads
    async def load(self, person_id: str, audience: ProfileAudience) -> Profile | None:
        """The root's profile with its current entries; None when it has no row."""
        async with self._database.read_session() as session:
            root = await person_root(session, person_id)
            row = await session.scalar(_profile_statement(root, audience))
            if row is None:
                return None
            return _profile(row, *await _content(session, row.id, row.current_version))

    async def load_version(
        self, person_id: str, audience: ProfileAudience, version: int
    ) -> ProfileVersion | None:
        async with self._database.read_session() as session:
            root = await person_root(session, person_id)
            row = await session.scalar(
                select(MemoryProfileVersionModel)
                .join(
                    MemoryProfileModel,
                    MemoryProfileModel.id == MemoryProfileVersionModel.profile_id,
                )
                .where(
                    MemoryProfileModel.person_id == root,
                    MemoryProfileModel.audience == audience,
                    MemoryProfileVersionModel.version == version,
                )
            )
        return None if row is None else _version(row)

    async def history(
        self,
        person_id: str,
        audience: ProfileAudience,
        *,
        newest: int | None = None,
        before: int | None = None,
    ) -> tuple[ProfileVersion, ...]:
        """Every version oldest first, or one newest-first window for a chat reply."""
        async with self._database.read_session() as session:
            root = await person_root(session, person_id)
            query = (
                select(MemoryProfileVersionModel)
                .join(
                    MemoryProfileModel,
                    MemoryProfileModel.id == MemoryProfileVersionModel.profile_id,
                )
                .where(
                    MemoryProfileModel.person_id == root, MemoryProfileModel.audience == audience
                )
            )
            version = MemoryProfileVersionModel.version
            if before is not None:
                query = query.where(version < before)
            query = query.order_by(version.desc() if newest is not None else version).limit(newest)
            return tuple(_version(row) for row in await session.scalars(query))

    async def profiles(self) -> tuple[Profile, ...]:
        """Every profile stored under a person root with its current entries, by person
        and audience. Rows of a person merged into another root stay as history and are
        left out: every write resolves to the root, so they are never cleaned or shown."""
        person = CanonicalPersonModel
        async with self._database.read_session() as session:
            rows = (
                await session.execute(
                    select(
                        MemoryProfileModel,
                        MemoryProfileVersionModel.entries_json,
                        MemoryProfileVersionModel.topics_json,
                    )
                    .join(person, person.id == MemoryProfileModel.person_id)
                    .outerjoin(
                        MemoryProfileVersionModel,
                        (MemoryProfileVersionModel.profile_id == MemoryProfileModel.id)
                        & (MemoryProfileVersionModel.version == MemoryProfileModel.current_version),
                    )
                    .where(person.merged_into_person_id.is_(None))
                    .order_by(MemoryProfileModel.person_id, MemoryProfileModel.audience)
                )
            ).all()
        return tuple(
            _profile(row, _decode(entries), _decode_topics(topics)) for row, entries, topics in rows
        )

    async def available(self, person_id: str, audience: ProfileAudience) -> ProfileFacts:
        """The root's currently available facts (§6) and their signature (§8.2)."""
        async with self._database.read_session() as session:
            root = await person_root(session, person_id)
            fact_ids = await profile_fact_ids(session, root, audience)
        return ProfileFacts(fact_ids, profile_signature(fact_ids))

    async def check(
        self, person_id: str, audience: ProfileAudience, entries: Sequence[ProfileEntry]
    ) -> EntryCheck:
        """§7.4 for entries the caller is about to write or render; reads only."""
        async with self._database.read_session() as session:
            root = await person_root(session, person_id)
            return await check_entries(session, root, audience, entries)

    # ----------------------------------------------------------------- writes
    async def commit(
        self,
        person_id: str,
        audience: ProfileAudience,
        entries: Sequence[ProfileEntry],
        *,
        source: ProfileSource,
        reason: str,
        expected_version: int,
        topics: Sequence[ProfileEntry] | None = None,
        signature: str | None = None,
        attempted_at: datetime | None = None,
        lock: bool | None = None,
        require_unlocked: bool = False,
        dream_run_public_id: str | None = None,
        writer: AsyncSession | None = None,
    ) -> ProfileCommit:
        """Write ``entries`` and ``topics`` as the next version if they differ from the
        current ones; ``topics`` None keeps the current version's topics.

        ``expected_version`` is the version the caller based the entries on (0 for a
        profile without versions); any other current version raises
        ``ProfileConflict("version_changed")``. ``require_unlocked`` (the Dream step)
        raises ``ProfileConflict("locked")`` on a locked profile. Identical entries add
        no version; ``signature``, ``attempted_at`` and ``lock`` are stored either way
        when given. Entries are validated structurally here; whether their facts are
        available is the caller's ``check``.
        """
        checked = validate_entries(entries)
        checked_topics = None if topics is None else validate_topics(topics)
        if not reason.strip():
            raise ProfileValidationError("empty_reason")
        async with optional_session(self._database, writer, write=False) as reader:
            root = await person_root(reader, person_id)
        now = datetime.now(UTC)
        async with optional_session(self._database, writer, write=True) as session:
            row = await session.scalar(_profile_statement(root, audience))
            if (row.current_version if row is not None else 0) != expected_version:
                raise ProfileConflict("version_changed")
            if require_unlocked and row is not None and row.locked:
                raise ProfileConflict("locked")
            if row is None:
                row = await _new_row(session, root, audience, now)
            current, current_topics = await _content(session, row.id, row.current_version)
            checked_topics = current_topics if checked_topics is None else checked_topics
            written = (checked, checked_topics) != (current, current_topics)
            if written:
                if row.prompt_before_version is None:
                    row.prompt_before_version = row.current_version
                row.current_version += 1
                session.add(
                    MemoryProfileVersionModel(
                        profile_id=row.id,
                        version=row.current_version,
                        entries_json=_encode(checked),
                        topics_json=_encode_topics(checked_topics),
                        source=source,
                        reason=reason.strip(),
                        dream_run_public_id=dream_run_public_id,
                        created_at=now,
                    )
                )
            if signature is not None:
                row.considered_signature = signature
            if attempted_at is not None:
                row.attempted_at = attempted_at
            if lock is not None:
                row.locked = lock
            row.updated_at = now
            await session.flush()
            return ProfileCommit(_profile(row, checked, checked_topics), written)

    async def record_attempt(
        self, person_id: str, audience: ProfileAudience, attempted_at: datetime
    ) -> None:
        """Store the attempt time of a voided call; entries and signature stay."""
        async with self._database.read_session() as session:
            root = await person_root(session, person_id)
        now = datetime.now(UTC)
        async with self._database.immediate_session() as session:
            row = await session.scalar(_profile_statement(root, audience))
            if row is None:
                row = await _new_row(session, root, audience, now)
            row.attempted_at = attempted_at
            row.updated_at = now

    async def set_locked(
        self,
        person_id: str,
        audience: ProfileAudience,
        locked: bool,
        *,
        writer: AsyncSession | None = None,
    ) -> Profile:
        """Lock (the Dream step skips the model call) or unlock; cleanup still runs."""
        async with optional_session(self._database, writer, write=False) as reader:
            root = await person_root(reader, person_id)
        now = datetime.now(UTC)
        async with optional_session(self._database, writer, write=True) as session:
            row = await session.scalar(_profile_statement(root, audience))
            if row is None:
                row = await _new_row(session, root, audience, now)
            row.locked = locked
            row.updated_at = now
            await session.flush()
            return _profile(row, *await _content(session, row.id, row.current_version))

    # ---------------------------------------------------------------- members
    async def members(self, space_id: str) -> SpaceMembers | None:
        async with self._database.read_session() as session:
            rows = (
                await session.scalars(
                    select(MemorySpaceMemberModel)
                    .where(MemorySpaceMemberModel.space_id == space_id)
                    .order_by(MemorySpaceMemberModel.position)
                )
            ).all()
        return _members(space_id, rows) if rows else None

    async def all_members(self) -> tuple[SpaceMembers, ...]:
        async with self._database.read_session() as session:
            rows = (
                await session.scalars(
                    select(MemorySpaceMemberModel).order_by(
                        MemorySpaceMemberModel.space_id, MemorySpaceMemberModel.position
                    )
                )
            ).all()
        by_space: dict[str, list[MemorySpaceMemberModel]] = {}
        for row in rows:
            by_space.setdefault(row.space_id, []).append(row)
        return tuple(_members(space_id, items) for space_id, items in by_space.items())

    async def pin_members(self, space_id: str, person_ids: Sequence[str]) -> SpaceMembers:
        """Owner list (``source='owner'``): 1-5 distinct roots; Dream leaves it alone."""
        if not person_ids:
            raise ProfileValidationError("no_members")
        if len(person_ids) > MAX_SPACE_MEMBERS:
            raise ProfileValidationError("too_many_members", str(len(person_ids)))
        async with self._database.read_session() as session:
            if await session.get(CanonicalSpaceModel, space_id) is None:
                raise ProfileValidationError("unknown_space", space_id)
            roots = tuple([await person_root(session, item) for item in person_ids])
        if len(set(roots)) != len(roots):
            raise ProfileValidationError("duplicate_member")
        now = datetime.now(UTC)
        async with self._database.immediate_session() as session:
            await _replace_members(session, space_id, roots, "owner", None, now)
        return SpaceMembers(space_id, roots, "owner", None, now)

    async def unpin_members(self, space_id: str) -> SpaceMembers | None:
        """Hand the list back to Dream; the rows stay until the next recomputation."""
        async with self._database.immediate_session() as session:
            await session.execute(
                update(MemorySpaceMemberModel)
                .where(MemorySpaceMemberModel.space_id == space_id)
                .values(source="dream", updated_at=datetime.now(UTC))
            )
        return await self.members(space_id)

    async def replace_dream_members(
        self, ranking: Mapping[str, Sequence[str]], *, dream_run_public_id: str
    ) -> tuple[str, ...]:
        """Replace each given space's Dream list with its ranked roots in one short
        transaction; spaces with an owner list are skipped. Returns the spaces written."""
        now = datetime.now(UTC)
        written: list[str] = []
        async with self._database.immediate_session() as session:
            for space_id, roots in ranking.items():
                pinned = await session.scalar(
                    select(MemorySpaceMemberModel.position).where(
                        MemorySpaceMemberModel.space_id == space_id,
                        MemorySpaceMemberModel.source == "owner",
                    )
                )
                if pinned is not None:
                    continue
                await _replace_members(
                    session, space_id, tuple(roots), "dream", dream_run_public_id, now
                )
                written.append(space_id)
        return tuple(written)


def _profile_statement(root: str, audience: ProfileAudience) -> Any:
    return select(MemoryProfileModel).where(
        MemoryProfileModel.person_id == root, MemoryProfileModel.audience == audience
    )


async def _new_row(
    session: AsyncSession, root: str, audience: ProfileAudience, now: datetime
) -> MemoryProfileModel:
    row = MemoryProfileModel(
        person_id=root,
        audience=audience,
        current_version=0,
        locked=False,
        created_at=now,
        updated_at=now,
    )
    session.add(row)
    await session.flush()
    return row


async def _content(
    session: AsyncSession, profile_id: int, version: int
) -> tuple[tuple[ProfileEntry, ...], tuple[ProfileEntry, ...] | None]:
    if version == 0:
        return (), None
    row = (
        await session.execute(
            select(
                MemoryProfileVersionModel.entries_json, MemoryProfileVersionModel.topics_json
            ).where(
                MemoryProfileVersionModel.profile_id == profile_id,
                MemoryProfileVersionModel.version == version,
            )
        )
    ).one()
    return _decode(row.entries_json), _decode_topics(row.topics_json)


def _encode(entries: Sequence[ProfileEntry]) -> str:
    return json.dumps([entry.to_json() for entry in entries], ensure_ascii=False)


def _decode(value: str | None) -> tuple[ProfileEntry, ...]:
    return (
        () if value is None else tuple(ProfileEntry.from_json(item) for item in json.loads(value))
    )


def _encode_topics(topics: Sequence[ProfileEntry] | None) -> str | None:
    if topics is None:
        return None
    return json.dumps(
        [{"text": topic.text, "fact_ids": list(topic.fact_ids)} for topic in topics],
        ensure_ascii=False,
    )


def _decode_topics(value: str | None) -> tuple[ProfileEntry, ...] | None:
    if value is None:
        return None
    return tuple(
        ProfileEntry(None, str(item["text"]), tuple(int(fact) for fact in item["fact_ids"]))
        for item in json.loads(value)
    )


def _profile(
    row: MemoryProfileModel,
    entries: tuple[ProfileEntry, ...],
    topics: tuple[ProfileEntry, ...] | None,
) -> Profile:
    audience: ProfileAudience = "private" if row.audience == "private" else "public"
    return Profile(
        person_id=row.person_id,
        audience=audience,
        current_version=row.current_version,
        entries=entries,
        topics=topics,
        considered_signature=row.considered_signature,
        attempted_at=None if row.attempted_at is None else stored_utc(row.attempted_at),
        locked=row.locked,
        updated_at=stored_utc(row.updated_at),
    )


def _version(row: MemoryProfileVersionModel) -> ProfileVersion:
    sources: dict[str, ProfileSource] = {"dream": "dream", "owner": "owner", "program": "program"}
    return ProfileVersion(
        version=row.version,
        entries=_decode(row.entries_json),
        topics=_decode_topics(row.topics_json),
        source=sources[row.source],
        reason=row.reason,
        dream_run_public_id=row.dream_run_public_id,
        created_at=stored_utc(row.created_at),
    )


def _members(space_id: str, rows: Sequence[MemorySpaceMemberModel]) -> SpaceMembers:
    source: MembersSource = "owner" if rows[0].source == "owner" else "dream"
    return SpaceMembers(
        space_id=space_id,
        person_ids=tuple(row.person_id for row in rows),
        source=source,
        dream_run_public_id=rows[0].dream_run_public_id,
        updated_at=max(stored_utc(row.updated_at) for row in rows),
    )


async def _replace_members(
    session: AsyncSession,
    space_id: str,
    roots: tuple[str, ...],
    source: MembersSource,
    dream_run_public_id: str | None,
    now: datetime,
) -> None:
    if await session.get(MemoryPromptMembersModel, space_id) is None:
        previous = tuple(
            await session.scalars(
                select(MemorySpaceMemberModel.person_id)
                .where(MemorySpaceMemberModel.space_id == space_id)
                .order_by(MemorySpaceMemberModel.position)
            )
        )
        if previous != roots:
            session.add(
                MemoryPromptMembersModel(space_id=space_id, person_ids_json=json.dumps(previous))
            )
    await session.execute(
        delete(MemorySpaceMemberModel).where(MemorySpaceMemberModel.space_id == space_id)
    )
    session.add_all(
        MemorySpaceMemberModel(
            space_id=space_id,
            position=position,
            person_id=root,
            source=source,
            dream_run_public_id=dream_run_public_id,
            updated_at=now,
        )
        for position, root in enumerate(roots, start=1)
    )
    await session.flush()
