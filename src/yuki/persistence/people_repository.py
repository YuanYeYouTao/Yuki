"""Repositories for people, memberships, groups, and private access."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    Integer,
    String,
    and_,
    case,
    cast,
    delete,
    false,
    func,
    or_,
    select,
    true,
    update,
)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, SessionTransaction, aliased
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.sql.selectable import Select

from yuki.client_api.db_models import ClientDeviceModel
from yuki.conversation.autonomy_db_models import (
    AutonomyBindingModel,
    InitiativeFeedbackModel,
    InitiativeRunModel,
)
from yuki.conversation.canonical_db_models import (
    CanonicalConversationModel,
    ControlCommandReceiptModel,
    ConversationLegacyAliasModel,
)
from yuki.domain.audio import parse_transcripts, serialize_transcripts
from yuki.domain.conversations import ConversationScope, ScopeType
from yuki.domain.profiles import UserProfileSnapshot
from yuki.execution_trace.db_models import ExecutionTraceEntryModel, ExecutionTraceStateModel
from yuki.identity.canonical_repository import (
    forget_person_by_id,
    trip,
)
from yuki.identity.db_models import (
    CanonicalPersonModel,
    CanonicalSpaceModel,
    IdentityBindingModel,
    PresenceModel,
)
from yuki.identity.ownership_interval import BindingOwnership
from yuki.identity.person_identity import person_family_ids
from yuki.identity.person_state import (
    load_canonical_aliases,
    load_canonical_group,
    load_canonical_members_in_group,
    load_canonical_membership_count,
    load_canonical_person_enabled,
    load_canonical_profile,
    load_canonical_profiles,
    set_canonical_person_enabled,
    set_canonical_space_flags,
)
from yuki.memory.dream.db_models import (
    MemoryDreamClusterModel,
    MemoryDreamClusterPreviewModel,
)
from yuki.model_runtime.db_models import ModelInvocationModel
from yuki.persistence.database import Database, write_failure_retryable
from yuki.persistence.history_search import prepare_terms
from yuki.persistence.history_search_index import replace_event
from yuki.persistence.models import (
    AdminOperationEventModel,
    AutomationModel,
    AutomationVersionModel,
    ChatEventModel,
    MembershipModel,
    MemoryClaimCandidateEvidenceModel,
    MemoryClaimCandidateModel,
    MemoryEvidenceModel,
    MemoryFactModel,
    MemoryProfileModel,
    MemoryPromptMembersModel,
    MemoryResidentSetModel,
    MemorySelfReflectionRunModel,
    MemorySelfReflectionStateModel,
    MemoryToolReceiptModel,
    PersonAliasModel,
    RuntimeConfigOverrideModel,
    ToolArtifactModel,
    WebSearchRunModel,
)
from yuki.persistence.repository_records import (
    GroupSetting,
    PrivateUserSetting,
)
from yuki.persistence.unit_of_work import optional_session
from yuki.plugin_host.db_models import (
    PluginAgentMessageModel,
    PluginAgentSessionModel,
    PluginBackgroundTargetGrantModel,
    PluginBackgroundTurnJobModel,
    PluginConfigValueModel,
    PluginNotificationOutboxModel,
    PluginStateModel,
)
from yuki.runtime import protocol_erasure
from yuki.runtime.proactive_schema import proactive_turns, watchdog_issues
from yuki.runtime.work_recovery_schema import deliveries
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import effects, inputs, moves, work
from yuki.runtime.work_wait_schema import waits
from yuki.sandbox.command_secrets import CommandSecrets
from yuki.sandbox.db_models import SandboxTaskContinuationModel, SandboxTaskRunModel
from yuki.sandbox.resource_cleanup import ResourceCleanupPreparation, TaskRetirement
from yuki.skills.db_models import SkillModel
from yuki.social.db_models import SocialEmojiIntentModel, SocialOperationModel


def _redact_privacy_json(value: str, pattern: re.Pattern[str], marker: str) -> str:
    """Redact parsed values without corrupting numeric or escaped JSON tokens."""
    if not value:
        return value

    def redact(item: object) -> object:
        if isinstance(item, str):
            return pattern.sub(lambda _match: marker, item)
        if isinstance(item, list):
            return [redact(child) for child in item]
        if isinstance(item, dict):
            return {
                pattern.sub(lambda _match: marker, str(key)): redact(child)
                for key, child in item.items()
            }
        if isinstance(item, int) and not isinstance(item, bool) and pattern.fullmatch(str(item)):
            return marker
        return item

    return json.dumps(redact(json.loads(value)), ensure_ascii=False, separators=(",", ":"))


def _forget_quote_snapshot(value: str, accounts: set[str]) -> str:
    """Drop an off-ledger quote's text when the quoted sender is the forgotten person."""
    if not value:
        return value
    segments = json.loads(value)
    for segment in segments:
        if (
            segment.get("type") == "yuki_context"
            and str(segment["data"].get("reply_sender_user_id")) in accounts
        ):
            segment["data"].pop("reply_text", None)
    return json.dumps(segments, ensure_ascii=False, separators=(",", ":"))


def _erase_person_configuration_snapshots(value: str, person_ids: tuple[str, ...]) -> str:
    """Forget archived Person config values while retaining original effect metadata."""
    material = json.loads(value)
    if isinstance(material, dict):
        for item in material.get("discarded_configurations", ()):
            if isinstance(item, dict) and isinstance(item.get("row"), dict):
                if item["row"].get("canonical_person_id") in person_ids:
                    item.pop("row")
    return json.dumps(material, ensure_ascii=False)


def _privacy_json_match(
    column: InstrumentedAttribute[str], aliases: tuple[str, ...]
) -> ColumnElement[bool]:
    """Match decoded JSON keys/values, retaining malformed matching rows for rollback."""
    decoded = func.json_tree(
        case((func.json_valid(column) == 1, column), else_="null")
    ).table_valued("key", "atom")
    return or_(
        *[column.contains(alias) for alias in aliases],
        select(decoded.c.atom)
        .where(
            or_(
                *[cast(decoded.c.atom, String).contains(alias) for alias in aliases],
                *[cast(decoded.c.key, String).contains(alias) for alias in aliases],
            )
        )
        .exists(),
    )


@dataclass(frozen=True)
class _EventRedaction:
    event_id: int
    conversation_id: str | None
    author_person_id: str | None
    author_kind: str | None
    values: dict[str, str]
    terms: tuple[str, ...]


class PrivacyPreparationChanged(ValueError):
    def __init__(self) -> None:
        super().__init__("privacy_preparation_changed")


@dataclass(frozen=True)
class _PrivacySelection:
    query: Select[Any]
    rows: tuple[tuple[Any, ...], ...]

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(str(row[0]) for row in self.rows)

    async def verify(self, session: AsyncSession) -> None:
        if tuple(tuple(row) for row in await session.execute(self.query)) != self.rows:
            raise PrivacyPreparationChanged()


async def _privacy_selection(reader: AsyncSession, query: Select[Any]) -> _PrivacySelection:
    # The first column is the original identity. A stale WAL snapshot compares
    # the very same ordered projection on a new reader, before writer admission.
    ordered = query.distinct().order_by(query.selected_columns[0])
    return _PrivacySelection(ordered, tuple(tuple(row) for row in await reader.execute(ordered)))


@dataclass(frozen=True)
class PersonForgetPreparation:
    snapshot: SessionTransaction | None
    person_id: str
    person_ids: tuple[str, ...]
    ownership: tuple[BindingOwnership, ...]
    private_ids: tuple[str, ...]
    affected_ids: tuple[str, ...]
    work_ids: tuple[str, ...]
    input_ids: tuple[int, ...]
    retired_prefixes: tuple[protocol_erasure.RetiredPrefix, ...]
    delivery_plan_ids: tuple[str, ...]
    unclaimed_delivery_ids: tuple[str, ...]
    emoji_ids: tuple[str, ...]
    erased_event_ids: str
    owned_event_ids: str
    source_receipt_ids: tuple[int, ...]
    source_artifact_ids: tuple[str, ...]
    redactions: tuple[_EventRedaction, ...]
    audit_redactions: tuple[tuple[int, dict[str, str]], ...]
    sandbox_request_ids: tuple[str, ...]
    initiative_ids: tuple[str, ...]
    reflection_checkpoint_ids: tuple[int, ...]
    resource_cleanup: ResourceCleanupPreparation
    sources: tuple[_PrivacySelection, ...]
    peer_cleanup_results: tuple[dict[str, Any], ...] | None = None

    @property
    def legacy_aliases(self) -> tuple[str, ...]:
        return tuple(
            sorted(
                {
                    item.account
                    for item in self.ownership
                    if not item.bounded and item.platform == "qq"
                }
            )
        )


def _privacy_owned_events(
    person_id: str | tuple[str, ...],
    private_ids: tuple[str, ...],
    ownership: tuple[BindingOwnership, ...],
) -> ColumnElement[bool]:
    person_ids = (person_id,) if isinstance(person_id, str) else person_id
    legacy = [
        and_(
            ChatEventModel.author_person_id.is_(None),
            or_(ChatEventModel.author_kind.is_(None), ChatEventModel.author_kind == "person"),
            _ownership_window(item),
            or_(
                ChatEventModel.sender_user_id == item.account,
                and_(
                    ChatEventModel.canonical_conversation_id.is_(None),
                    ChatEventModel.private_peer_user_id == item.account,
                ),
            ),
        )
        for item in ownership
    ]
    return func.coalesce(
        or_(
            ChatEventModel.author_person_id.in_(person_ids),
            ChatEventModel.canonical_conversation_id.in_(private_ids),
            *legacy,
        ),
        false(),
    )


def _ownership_window(item: BindingOwnership) -> ColumnElement[bool]:
    source: ColumnElement[bool] = ChatEventModel.ingress_presence_id.in_(
        select(PresenceModel.id).where(PresenceModel.platform == item.platform)
    )
    if item.platform == "qq":
        source = or_(source, ChatEventModel.ingress_presence_id.is_(None))
    conditions: list[ColumnElement[bool]] = [source]
    if item.starts_at is not None:
        conditions.append(ChatEventModel.observed_at >= item.starts_at)
    if item.ends_at is not None:
        conditions.append(ChatEventModel.observed_at < item.ends_at)
    return and_(*conditions)


def _privacy_mentions(
    person_id: str | tuple[str, ...], ownership: tuple[BindingOwnership, ...]
) -> ColumnElement[bool]:
    person_ids = (person_id,) if isinstance(person_id, str) else person_id
    conditions = [_privacy_json_match(ChatEventModel.segments_json, person_ids)]
    segments = func.json_each(
        case(
            (func.json_valid(ChatEventModel.segments_json) == 1, ChatEventModel.segments_json),
            else_="[]",
        )
    ).table_valued("value")
    for item in ownership:
        # An off-ledger quote snapshot of this person's message (canonical_uow).
        quoted = (
            select(segments.c.value)
            .where(
                func.json_extract(segments.c.value, "$.type") == "yuki_context",
                cast(func.json_extract(segments.c.value, "$.data.reply_sender_user_id"), String)
                == item.account,
            )
            .exists()
        )
        conditions.append(and_(_ownership_window(item), quoted))
        if item.platform != "qq":
            continue
        actual_mention = (
            select(segments.c.value)
            .where(
                func.json_extract(segments.c.value, "$.type") == "at",
                cast(func.json_extract(segments.c.value, "$.data.qq"), String) == item.account,
            )
            .exists()
        )
        damaged_source = and_(
            func.json_valid(ChatEventModel.segments_json) == 0,
            ChatEventModel.segments_json.contains(item.account),
        )
        conditions.append(and_(_ownership_window(item), or_(actual_mention, damaged_source)))
    return or_(false(), *conditions)


async def _work_erasure(
    reader: AsyncSession,
    *,
    person_ids: tuple[str, ...],
    private_ids: tuple[str, ...],
    event_ids: set[int],
    initiative_ids: tuple[str, ...],
    artifact_ids: tuple[str, ...],
) -> tuple[_PrivacySelection, _PrivacySelection, _PrivacySelection]:
    """Follow durable ownership and copied evidence, not shared prompt visibility.

    The event/initiative/artifact selections have their own source proofs. Reuse
    their exact IDs here so the writer need not reread history for each edge.
    """
    events = select(func.json_each(json.dumps(sorted(event_ids))).table_valued("value").c.value)

    def original(conversation: Any, source: Any) -> ColumnElement[bool]:
        return or_(
            conversation.in_(private_ids),
            func.json_extract(source, "$.actor_person_id").in_(person_ids),
            func.json_extract(source, "$.trigger_event_id").in_(events),
            func.json_extract(source, "$.initiative_run_id").in_(initiative_ids),
        )

    task = SandboxTaskRunModel
    task_source = original(task.source_conversation_id, task.source_json)
    copied = func.json_each(effects.c.receipt_json, "$.outcome.source_event_ids").table_valued(
        "value"
    )
    condition = func.json_each(waits.c.conditions_json).table_valued("value")
    attached = select(work.c.id).where(
        or_(
            original(work.c.conversation_id, work.c.source_json),
            work.c.id.in_(select(inputs.c.work_id).where(inputs.c.event_id.in_(events))),
            work.c.id.in_(select(moves.c.work_id).where(moves.c.actor_person_id.in_(person_ids))),
            work.c.id.in_(
                select(func.json_extract(task.source_json, "$.work_id")).where(task_source)
            ),
            work.c.id.in_(
                select(ToolArtifactModel.work_id).where(
                    ToolArtifactModel.handle_id.in_(artifact_ids)
                )
            ),
            work.c.id.in_(
                select(effects.c.work_id).where(
                    select(copied.c.value).where(cast(copied.c.value, Integer).in_(events)).exists()
                )
            ),
            work.c.id.in_(
                select(waits.c.work_id).where(
                    or_(
                        and_(
                            waits.c.principal_kind == "person", waits.c.principal_id.in_(person_ids)
                        ),
                        select(condition.c.value)
                        .where(
                            or_(
                                func.json_extract(condition.c.value, "$.question_event_id").in_(
                                    events
                                ),
                                func.json_extract(condition.c.value, "$.matched.event_id").in_(
                                    events
                                ),
                            )
                        )
                        .exists(),
                    )
                )
            ),
        )
    )
    # A parent's checkpoint can carry its worker's result, and a worker can
    # retain the parent's instruction. UNION visits each related node once.
    tree = attached.cte("erased_work", recursive=True)
    tree = tree.union(
        select(work.c.parent_work_id)
        .join(tree, work.c.id == tree.c.id)
        .where(work.c.parent_work_id.is_not(None)),
        select(work.c.id).join(tree, work.c.parent_work_id == tree.c.id),
    )
    return (
        await _privacy_selection(reader, select(tree.c.id)),
        await _privacy_selection(reader, select(inputs.c.id).where(inputs.c.event_id.in_(events))),
        await _privacy_selection(reader, select(task.request_id).where(task_source)),
    )


async def _delivery_erasure(
    reader: AsyncSession,
    *,
    person_ids: tuple[str, ...],
    private_ids: tuple[str, ...],
    event_ids: set[int],
    work_ids: tuple[str, ...],
    stale_work_ids: tuple[str, ...],
) -> tuple[_PrivacySelection, _PrivacySelection]:
    """Select private bodies while their original Work and events still exist."""
    events = select(func.json_each(json.dumps(sorted(event_ids))).table_valued("value").c.value)

    def removed(row: Any, source: Any) -> ColumnElement[bool]:
        copied = func.json_each(source, "$.source_event_ids").table_valued("value")
        return or_(
            row.source_conversation_id.in_(private_ids),
            and_(row.target_kind == "person", row.target_id.in_(person_ids)),
            and_(
                source.is_not(None),
                or_(
                    func.json_extract(source, "$.context.actor.person_id").in_(person_ids),
                    func.json_extract(source, "$.actor_person_id").in_(person_ids),
                    func.json_extract(source, "$.context.caused_by_event_id").in_(events),
                    func.json_extract(source, "$.work_id").in_(work_ids),
                    func.json_extract(source, "$.context.trigger_event_id").in_(events),
                    func.json_extract(source, "$.reply_to_event_id").in_(events),
                    select(copied.c.value).where(copied.c.value.in_(events)).exists(),
                    select(ChatEventModel.id)
                    .where(
                        ChatEventModel.id.in_(events),
                        ChatEventModel.canonical_conversation_id == row.source_conversation_id,
                        ChatEventModel.id > func.json_extract(source, "$.starts_after_event_id"),
                        ChatEventModel.id <= func.json_extract(source, "$.summary_coverage"),
                    )
                    .exists(),
                ),
            ),
        )

    plan = SocialOperationModel
    emoji = SocialEmojiIntentModel
    # Before the first physical claim, only the original effect binds the plan.
    # A stale prompt cannot revoke an unrelated earlier completed effect.
    original_plans = select(
        func.json_extract(effects.c.receipt_json, "$.invocation.original_domain_ref")
    ).where(
        or_(
            effects.c.work_id.in_(work_ids),
            and_(effects.c.work_id.in_(stale_work_ids), effects.c.state == "prepared"),
        )
    )
    # A split operation stores its text once on the parent. Each physical
    # child can also own a Work reservation with the corresponding arguments.
    parts = aliased(plan)
    selected = (
        select(plan.id)
        .where(
            plan.prepared_json.is_not(None),
            or_(
                removed(plan, plan.dispatch_source_json),
                plan.event_id.in_(events),
                plan.id.in_(select(parts.parent_operation_id).where(parts.event_id.in_(events))),
                ("social:" + plan.id).in_(original_plans),
            ),
        )
        .cte("erased_plans")
    )
    return (
        await _privacy_selection(
            reader,
            select(plan.id, plan.status).where(
                or_(
                    plan.id.in_(select(selected.c.id)),
                    plan.parent_operation_id.in_(select(selected.c.id)),
                ),
            ),
        ),
        await _privacy_selection(reader, select(emoji.id).where(removed(emoji, emoji.source_json))),
    )


class PeopleRepository:
    """Keep one global person and exact per-group memberships."""

    command_secrets: CommandSecrets | None = None

    def __init__(self, database: Database) -> None:
        self._database = database

    @property
    def database(self) -> Database:
        """Canonical storage for host-owned identity read policies."""
        return self._database

    async def affected_conversation_scopes(
        self,
        person_id: str,
    ) -> tuple[ConversationScope, ...]:
        """Resolve every conversation whose retained projection may mention a person."""

        async with self._database.read_session() as session:
            if await session.get(CanonicalPersonModel, person_id) is None:
                return ()
            person_ids = await person_family_ids(session, person_id)
            ownership = tuple(
                BindingOwnership.of(item)
                for item in await session.scalars(
                    select(IdentityBindingModel).where(
                        IdentityBindingModel.person_id.in_(person_ids)
                    )
                )
            )
            private_ids = tuple(
                await session.scalars(
                    select(CanonicalConversationModel.id).where(
                        CanonicalConversationModel.kind == "private",
                        CanonicalConversationModel.person_id.in_(person_ids),
                    )
                )
            )
            rows = (
                await session.execute(
                    select(
                        ChatEventModel.bot_user_id,
                        ChatEventModel.scope_type,
                        ChatEventModel.group_id,
                        ChatEventModel.private_peer_user_id,
                        ChatEventModel.canonical_conversation_id,
                        ChatEventModel.ingress_presence_id,
                        PresenceModel.platform,
                        CanonicalConversationModel.thread_id,
                    )
                    .outerjoin(
                        PresenceModel, PresenceModel.id == ChatEventModel.ingress_presence_id
                    )
                    .outerjoin(
                        CanonicalConversationModel,
                        CanonicalConversationModel.id == ChatEventModel.canonical_conversation_id,
                    )
                    .where(
                        or_(
                            _privacy_owned_events(person_ids, private_ids, ownership),
                            _privacy_mentions(person_ids, ownership),
                        )
                    )
                    .distinct()
                )
            ).all()
        scopes: dict[str, ConversationScope] = {}
        for (
            bot_user_id,
            scope_type,
            group_id,
            private_peer_user_id,
            conversation_id,
            presence_id,
            platform,
            thread_id,
        ) in rows:
            entry = dict(
                platform=platform or "qq",
                conversation_id=conversation_id,
                presence_id=presence_id,
                thread_id=thread_id,
            )
            if scope_type == ScopeType.GROUP.value and group_id is not None:
                scope = ConversationScope.group(str(bot_user_id), str(group_id), **entry)
            elif private_peer_user_id is not None:
                scope = ConversationScope.private(
                    str(bot_user_id),
                    str(private_peer_user_id),
                    **entry,
                )
            else:
                continue
            scopes[scope.key] = scope
        return tuple(scopes[key] for key in sorted(scopes))

    async def get(
        self,
        *,
        user_id: str | None = None,
        group_id: str | None = None,
        include_nickname: bool = True,
        person_id: str | None = None,
        space_id: str | None = None,
        platform: str = "qq",
    ) -> UserProfileSnapshot | None:
        async with self._database.read_session() as session:
            loaded = await load_canonical_profile(
                session,
                user_id=user_id,
                group_id=group_id,
                include_nickname=include_nickname,
                person_id=person_id,
                space_id=space_id,
                platform=platform,
            )
            if loaded is None:
                return None
            nickname, card = loaded
            identity = user_id if user_id is not None else person_id
            assert identity is not None
            return UserProfileSnapshot(
                user_id=identity,
                scope_type=ScopeType.GROUP if space_id or group_id else ScopeType.PRIVATE,
                nickname=nickname,
                group_id=group_id if user_id is not None else space_id,
                group_card=card,
            )

    async def get_many(
        self,
        user_ids: tuple[str, ...],
        *,
        group_id: str | None = None,
        person_ids: Mapping[str, str] | None = None,
        members_only: bool = False,
        session: AsyncSession | None = None,
        platform: str = "qq",
        space_id: str | None = None,
    ) -> dict[str, UserProfileSnapshot]:
        """Batch the requested people and current-group cards without per-person reads."""

        unique_ids = tuple(dict.fromkeys(user_ids))
        if not unique_ids:
            return {}
        if session is None:
            async with self._database.read_session() as owned_session:
                return await self.get_many(
                    unique_ids,
                    group_id=group_id,
                    person_ids=person_ids,
                    members_only=members_only,
                    session=owned_session,
                    platform=platform,
                    space_id=space_id,
                )
        profiles = await load_canonical_profiles(
            session,
            unique_ids,
            group_id=group_id,
            person_ids=person_ids,
            members_only=members_only,
            platform=platform,
            space_id=space_id,
        )
        return {
            item: UserProfileSnapshot(
                user_id=item,
                scope_type=ScopeType.GROUP if group_id else ScopeType.PRIVATE,
                nickname=profiles[item][0],
                group_id=group_id,
                group_card=profiles[item][1],
            )
            for item in unique_ids
            if item in profiles
        }

    async def aliases(self, person_id: str | None, *, limit: int = 20) -> tuple[str, ...]:
        async with self._database.read_session() as session:
            return await load_canonical_aliases(session, person_id, limit=limit)

    async def membership_count(self, person_id: str | None) -> int:
        async with self._database.read_session() as session:
            return await load_canonical_membership_count(session, person_id)

    async def members_in_group(
        self,
        user_ids: tuple[str, ...],
        group_id: str,
        *,
        person_ids: Mapping[str, str] | None = None,
        session: AsyncSession | None = None,
    ) -> frozenset[str]:
        """Return only identities with a real membership in the exact group."""

        unique_ids = tuple(dict.fromkeys(user_ids))
        if not unique_ids:
            return frozenset()
        if session is None:
            async with self._database.read_session() as owned_session:
                return await self.members_in_group(
                    unique_ids, group_id, person_ids=person_ids, session=owned_session
                )
        return await load_canonical_members_in_group(
            session, unique_ids, group_id, person_ids=person_ids
        )

    async def set_enabled(
        self,
        user_id: str,
        enabled: bool,
        *,
        session: AsyncSession | None = None,
    ) -> PrivateUserSetting:
        if session is None:
            async with self._database.immediate_session() as owned_session:
                return await self.set_enabled(
                    user_id,
                    enabled,
                    session=owned_session,
                )
        now = datetime.now(UTC)
        return await set_canonical_person_enabled(session, user_id, enabled, now=now)

    async def get_enabled(
        self,
        user_id: str,
        *,
        session: AsyncSession | None = None,
    ) -> PrivateUserSetting | None:
        if session is None:
            async with self._database.read_session() as owned_session:
                return await self.get_enabled(user_id, session=owned_session)
        return await load_canonical_person_enabled(session, user_id)

    async def delete_person_id(
        self,
        person_id: str,
        retirement: TaskRetirement,
        *,
        marker: str = "[已删除用户]",
        operation_id: str | None = None,
    ) -> bool:
        external = await self.prepare_person_forget_resources(
            person_id,
            retirement,
            operation_id=operation_id or f"person-forget:{person_id}",
            marker=marker,
        )

        async def erase(writer: AsyncSession, prepared: PersonForgetPreparation) -> bool:
            return await self.apply_person_forget(writer, prepared, marker=marker)

        return bool(await self.commit_person_forget(person_id, external, erase, marker=marker))

    async def commit_person_forget[T](
        self,
        person_id: str,
        external: PersonForgetPreparation | None,
        erase: Callable[[AsyncSession, PersonForgetPreparation], Awaitable[T]],
        *,
        marker: str = "[已删除用户]",
    ) -> T | None:
        """Upgrade the exact prepared reader. Only a stale snapshot needs revalidation."""
        prepared = None
        while True:
            async with self._database.read_session() as reader:
                if prepared is None:
                    prepared = await self.prepare_person_forget(
                        person_id, marker=marker, session=reader, closed_resources=external
                    )
                    if prepared is None:
                        return None
                else:
                    # An unrelated concurrent change need not repeat preparation.
                    # Proof queries and resource inspection stay outside the writer.
                    try:
                        await self.verify_person_forget(reader, prepared)
                        prepared = replace(prepared, snapshot=reader.sync_session.get_transaction())
                    except PrivacyPreparationChanged:
                        prepared = None
                        continue
                try:
                    async with self._database.immediate_session(snapshot=reader) as writer:
                        result = await erase(writer, prepared)
                except OperationalError as exc:
                    if getattr(
                        exc.orig, "sqlite_errorcode", None
                    ) != sqlite3.SQLITE_BUSY_SNAPSHOT or not write_failure_retryable(exc):
                        raise
                    continue
            if self.command_secrets is not None:
                await self.command_secrets.forget(prepared.person_ids)
            return result

    async def prepare_person_forget_resources(
        self,
        person_id: str,
        retirement: TaskRetirement,
        *,
        operation_id: str,
        marker: str = "[已删除用户]",
    ) -> PersonForgetPreparation | None:
        """Retire this person's native tasks before the erase; returns None when none exist."""
        async with self._database.read_session() as reader:
            prepared = await self.prepare_person_forget(person_id, session=reader, marker=marker)
        if prepared is None or not prepared.resource_cleanup.has_external_resources:
            return None
        receipts = await retirement.cleanup_tasks(
            prepared.resource_cleanup.tasks, operation_id, purge=True
        )
        return replace(prepared, peer_cleanup_results=tuple(receipts))

    async def prepare_person_forget(  # noqa: C901, PLR0912
        self,
        person_id: str,
        *,
        session: AsyncSession,
        marker: str = "[已删除用户]",
        closed_resources: PersonForgetPreparation | None = None,
    ) -> PersonForgetPreparation | None:
        async with optional_session(self._database, session, write=False) as reader:
            if await reader.get(CanonicalPersonModel, person_id) is None:
                return None
            person_ids = await person_family_ids(reader, person_id)
            ownership = tuple(
                BindingOwnership.of(item)
                for item in sorted(
                    await reader.scalars(
                        select(IdentityBindingModel).where(
                            IdentityBindingModel.person_id.in_(person_ids)
                        )
                    ),
                    key=lambda item: item.id,
                )
            )
            private_ids = tuple(
                await reader.scalars(
                    select(CanonicalConversationModel.id)
                    .where(
                        CanonicalConversationModel.kind == "private",
                        CanonicalConversationModel.person_id.in_(person_ids),
                    )
                    .order_by(CanonicalConversationModel.id)
                )
            )
            legacy = tuple(
                sorted(
                    {
                        item.account
                        for item in ownership
                        if not item.bounded and item.platform == "qq"
                    }
                )
            )
            owned = _privacy_owned_events(person_ids, private_ids, ownership)
            mentions = _privacy_mentions(person_ids, ownership)
            erased_events = select(ChatEventModel.id).where(or_(owned, mentions))

            copied_tools = func.json_each(
                MemoryToolReceiptModel.source_event_ids_json
            ).table_valued("value")
            source_receipt_ids = tuple(
                await reader.scalars(
                    select(MemoryToolReceiptModel.id).where(
                        select(copied_tools.c.value)
                        .where(cast(copied_tools.c.value, Integer).in_(erased_events))
                        .exists()
                    )
                )
            )
            copied_artifacts = func.json_each(
                ToolArtifactModel.access_json, "$.source_event_ids"
            ).table_valued("value")
            source_artifact_ids = tuple(
                await reader.scalars(
                    select(ToolArtifactModel.handle_id).where(
                        select(copied_artifacts.c.value)
                        .where(cast(copied_artifacts.c.value, Integer).in_(erased_events))
                        .exists()
                    )
                )
            )
            redactions = []
            for event in await reader.scalars(select(ChatEventModel).where(mentions, ~owned)):
                presence = (
                    await reader.get(PresenceModel, event.ingress_presence_id)
                    if event.ingress_presence_id
                    else None
                )
                platform = presence.platform if presence is not None else "qq"
                aliases = {
                    *person_ids,
                    *(
                        item.account
                        for item in ownership
                        if item.platform == platform and item.contains(event.observed_at)
                    ),
                }
                pattern = re.compile(
                    r"(?<![A-Za-z0-9_-])(?:"
                    + "|".join(re.escape(item) for item in sorted(aliases, key=len, reverse=True))
                    + r")(?![A-Za-z0-9_-])"
                )
                values = dict(
                    content=pattern.sub(lambda _: marker, event.content),
                    visual_summary=pattern.sub(lambda _: marker, event.visual_summary),
                    audio_transcript=serialize_transcripts(
                        tuple(
                            replace(item, text=pattern.sub(lambda _: marker, item.text))
                            for item in parse_transcripts(event.audio_transcript)
                        )
                    ),
                    segments_json=_redact_privacy_json(
                        _forget_quote_snapshot(event.segments_json, aliases), pattern, marker
                    ),
                )
                redactions.append(
                    _EventRedaction(
                        event_id=event.id,
                        conversation_id=event.canonical_conversation_id
                        if event.suppression_status in (None, "keeper")
                        else None,
                        author_person_id=event.author_person_id,
                        author_kind=event.author_kind,
                        values=values,
                        terms=await asyncio.to_thread(
                            prepare_terms, values["content"], values["audio_transcript"]
                        ),
                    )
                )
            audit_redactions = []
            audit_aliases = (*person_ids, *legacy)
            pattern = re.compile(
                r"(?<![A-Za-z0-9_-])(?:"
                + "|".join(re.escape(item) for item in sorted(audit_aliases, key=len, reverse=True))
                + r")(?![A-Za-z0-9_-])"
            )
            audit_match = or_(
                AdminOperationEventModel.actor_user_id.in_(audit_aliases),
                AdminOperationEventModel.target_id.in_(audit_aliases),
                *[
                    AdminOperationEventModel.conversation_key.contains(item)
                    for item in audit_aliases
                ],
                _privacy_json_match(AdminOperationEventModel.before_json, audit_aliases),
                _privacy_json_match(AdminOperationEventModel.after_json, audit_aliases),
            )
            for audit in await reader.scalars(select(AdminOperationEventModel).where(audit_match)):
                audit_redactions.append(
                    (
                        audit.id,
                        dict(
                            actor_user_id=marker
                            if audit.actor_user_id in audit_aliases
                            else audit.actor_user_id,
                            target_id=marker
                            if audit.target_id in audit_aliases
                            else audit.target_id,
                            conversation_key=pattern.sub(lambda _: marker, audit.conversation_key),
                            before_json=_redact_privacy_json(
                                _erase_person_configuration_snapshots(
                                    audit.before_json, person_ids
                                ),
                                pattern,
                                marker,
                            ),
                            after_json=_redact_privacy_json(audit.after_json, pattern, marker),
                        ),
                    )
                )
            sources = func.json_each(InitiativeRunModel.sources_json).table_valued("value")
            owned_events = select(ChatEventModel.id).where(owned)
            owned_facts = select(MemoryFactModel.id).where(
                or_(
                    MemoryFactModel.canonical_subject_person_id.in_(person_ids),
                    MemoryFactModel.canonical_visibility_person_id.in_(person_ids),
                )
            )
            source_erased = (
                select(sources.c.value)
                .where(
                    or_(
                        and_(
                            func.json_extract(sources.c.value, "$.kind") == "event",
                            cast(func.json_extract(sources.c.value, "$.source_id"), Integer).in_(
                                owned_events
                            ),
                        ),
                        and_(
                            func.json_extract(sources.c.value, "$.kind") == "memory",
                            cast(func.json_extract(sources.c.value, "$.source_id"), Integer).in_(
                                owned_facts
                            ),
                        ),
                    )
                )
                .exists()
            )
            support = func.json_each(InitiativeRunModel.support_refs_json).table_valued("value")
            support_erased = (
                select(support.c.value)
                .where(
                    or_(
                        support.c.value.in_(
                            select("event:" + cast(ChatEventModel.id, String)).where(owned)
                        ),
                        support.c.value.in_(
                            select("memory:" + cast(MemoryFactModel.id, String)).where(
                                or_(
                                    MemoryFactModel.canonical_subject_person_id.in_(person_ids),
                                    MemoryFactModel.canonical_visibility_person_id.in_(person_ids),
                                )
                            )
                        ),
                    )
                )
                .exists()
            )
            initiative_ids = tuple(
                await reader.scalars(
                    select(InitiativeRunModel.id).where(
                        or_(
                            InitiativeRunModel.conversation_id.in_(private_ids),
                            source_erased,
                            support_erased,
                        )
                    )
                )
            )
            erased_events = select(ChatEventModel.id).where(or_(owned, mentions))
            erased_tools = select(MemoryToolReceiptModel.id).where(
                or_(
                    MemoryToolReceiptModel.canonical_person_id.in_(person_ids),
                    MemoryToolReceiptModel.trigger_event_id.in_(erased_events),
                    MemoryToolReceiptModel.initiative_run_id.in_(initiative_ids),
                    MemoryToolReceiptModel.id.in_(source_receipt_ids),
                )
            )
            affected_facts = select(MemoryFactModel.id).where(
                or_(
                    MemoryFactModel.id.in_(owned_facts),
                    MemoryFactModel.id.in_(
                        select(MemoryEvidenceModel.fact_id).where(
                            or_(
                                MemoryEvidenceModel.event_id.in_(erased_events),
                                MemoryEvidenceModel.tool_receipt_id.in_(erased_tools),
                            )
                        )
                    ),
                )
            )
            affected_candidates = select(MemoryClaimCandidateEvidenceModel.candidate_id).where(
                MemoryClaimCandidateEvidenceModel.event_id.in_(erased_events)
            )
            checkpoint = MemorySelfReflectionRunModel.checkpoint_json
            copied_sources = []
            for field, source_ids in (
                ("event_map", erased_events),
                ("tool_map", erased_tools),
                ("fact_map", affected_facts),
                ("candidate_map", affected_candidates),
            ):
                copies = func.json_each(checkpoint, f"$.{field}").table_valued("value")
                copy_erased: ColumnElement[bool] = cast(
                    func.json_extract(copies.c.value, "$.id"), Integer
                ).in_(source_ids)
                if field == "event_map":
                    copied_mentions = func.json_each(
                        copies.c.value, "$.mentioned_person_ids"
                    ).table_valued("value")
                    copy_erased = or_(
                        copy_erased,
                        func.json_extract(copies.c.value, "$.author_person_id").in_(person_ids),
                        func.json_extract(copies.c.value, "$.canonical_conversation_id").in_(
                            private_ids
                        ),
                        select(copied_mentions.c.value)
                        .where(copied_mentions.c.value.in_(person_ids))
                        .exists(),
                    )
                elif field == "tool_map":
                    copy_erased = or_(
                        copy_erased,
                        cast(func.json_extract(copies.c.value, "$.trigger_event_id"), Integer).in_(
                            erased_events
                        ),
                        func.json_extract(copies.c.value, "$.initiative_run_id").in_(
                            initiative_ids
                        ),
                    )
                elif field == "fact_map":
                    copy_erased = or_(
                        copy_erased,
                        func.json_extract(copies.c.value, "$.canonical_subject_person_id").in_(
                            person_ids
                        ),
                        func.json_extract(copies.c.value, "$.canonical_visibility_person_id").in_(
                            person_ids
                        ),
                    )
                copied_sources.append(select(copies.c.value).where(copy_erased).exists())
            reflection_checkpoint_ids = set(
                await reader.scalars(
                    select(MemorySelfReflectionRunModel.id).where(
                        checkpoint.is_not(None), or_(*copied_sources)
                    )
                )
            )
            checkpoint_match = checkpoint.is_not(None) & or_(*copied_sources)
            # Old checkpoints stored rendered context without a separate event map.
            # Read only the program's original envelope, never a body/platform label.
            context = func.json_each(checkpoint, "$.payload.context_events").table_valued("value")
            erased_context_ids: set[int] = set()
            event_conversations: dict[str, set[int]] = {}
            for event_id, conversation in await reader.execute(
                erased_events.add_columns(ChatEventModel.canonical_conversation_id)
            ):
                erased_context_ids.add(event_id)
                if conversation is not None:
                    event_conversations.setdefault(conversation, set()).add(event_id)
            context_owners = select(CanonicalConversationModel).where(
                CanonicalConversationModel.id.in_(tuple(event_conversations))
            )
            owners = tuple(await reader.scalars(context_owners))
            work_proof, input_proof, task_proof = await _work_erasure(
                reader,
                person_ids=person_ids,
                private_ids=private_ids,
                event_ids=erased_context_ids,
                initiative_ids=initiative_ids,
                artifact_ids=source_artifact_ids,
            )
            journal_proof = await _privacy_selection(
                reader,
                protocol_erasure.surviving_journals(tuple(event_conversations), work_proof.ids),
            )
            media_proof = await _privacy_selection(
                reader, protocol_erasure.media_evidence(journal_proof.ids)
            )
            retired_prefixes = await protocol_erasure.retirements(
                self._database,
                journal_proof.rows,
                media_proof.rows,
                erased_context_ids,
                event_conversations,
            )
            stale_work_ids = tuple(item.work_id for item in retired_prefixes)
            plan_proof, emoji_proof = await _delivery_erasure(
                reader,
                person_ids=person_ids,
                private_ids=private_ids,
                event_ids=erased_context_ids,
                work_ids=work_proof.ids,
                stale_work_ids=stale_work_ids,
            )
            affected = {*private_ids, *(owner.id for owner in owners)}
            affected.update(
                await reader.scalars(
                    select(work.c.conversation_id).where(work.c.id.in_(work_proof.ids))
                )
            )
            resources = await ResourceCleanupPreparation.prepare(
                reader,
                conversation_ids=tuple(sorted(affected)),
                work_ids=work_proof.ids,
                additional_request_ids=task_proof.ids,
            )
            legacy_context = (
                select(
                    MemorySelfReflectionRunModel.id,
                    func.json_extract(context.c.value, "$.rendered"),
                )
                .select_from(MemorySelfReflectionRunModel)
                .join(context, true())
                .where(
                    checkpoint.is_not(None),
                    or_(
                        MemorySelfReflectionRunModel.canonical_person_id.in_(
                            tuple(item.person_id for item in owners if item.person_id)
                        ),
                        MemorySelfReflectionRunModel.canonical_space_id.in_(
                            tuple(item.space_id for item in owners if item.space_id)
                        ),
                    ),
                )
            )
            for run_id, rendered in await reader.execute(legacy_context):
                envelope = re.match(
                    r"^\[发送者:.{0,128}\|(?:person:[^|]+|presence:[^|]+|[a-z_]+)"
                    r"\|事件:#([1-9]\d*)(?=[|\]])",
                    rendered,
                )
                if envelope and int(envelope[1]) in erased_context_ids:
                    reflection_checkpoint_ids.add(run_id)
            rendered = func.json_extract(context.c.value, "$.rendered")
            # Atomic prefix preserves the reader regex's greedy capture before
            # restricting the captured ID to the actual erased source selection.
            envelope_pattern = (
                r"(?>^\[发送者:.{0,128}\|(?:person:[^|]+|presence:[^|]+|[a-z_]+)"
                r"\|事件:#(?=[1-9]\d*(?=[|\]])))(?:"
                + "|".join(str(identity) for identity in sorted(erased_context_ids))
                + r")(?=[|\]])"
            )
            legacy_match = (
                select(MemorySelfReflectionRunModel.id)
                .select_from(MemorySelfReflectionRunModel)
                .join(context, true())
                .where(
                    checkpoint.is_not(None),
                    or_(
                        MemorySelfReflectionRunModel.canonical_person_id.in_(
                            tuple(item.person_id for item in owners if item.person_id)
                        ),
                        MemorySelfReflectionRunModel.canonical_space_id.in_(
                            tuple(item.space_id for item in owners if item.space_id)
                        ),
                    ),
                    rendered.regexp_match(envelope_pattern),
                    true() if erased_context_ids else false(),
                )
            )
            proof_queries = (
                select(
                    IdentityBindingModel.id,
                    IdentityBindingModel.person_id,
                    IdentityBindingModel.external_account_id,
                    IdentityBindingModel.history_starts_at,
                    IdentityBindingModel.ended_at,
                    IdentityBindingModel.platform,
                ).where(IdentityBindingModel.person_id.in_(person_ids)),
                select(CanonicalConversationModel.id).where(
                    CanonicalConversationModel.kind == "private",
                    CanonicalConversationModel.person_id.in_(person_ids),
                ),
                select(ChatEventModel.id, ChatEventModel.canonical_conversation_id).where(
                    or_(owned, mentions)
                ),
                select(
                    ChatEventModel.id,
                    ChatEventModel.content,
                    ChatEventModel.visual_summary,
                    ChatEventModel.audio_transcript,
                    ChatEventModel.segments_json,
                    ChatEventModel.canonical_conversation_id,
                    ChatEventModel.author_person_id,
                    ChatEventModel.author_kind,
                    ChatEventModel.suppression_status,
                    ChatEventModel.observed_at,
                    PresenceModel.platform,
                )
                .outerjoin(PresenceModel, PresenceModel.id == ChatEventModel.ingress_presence_id)
                .where(mentions, ~owned),
                select(MemoryToolReceiptModel.id).where(
                    select(copied_tools.c.value)
                    .where(cast(copied_tools.c.value, Integer).in_(erased_events))
                    .exists()
                ),
                select(ToolArtifactModel.handle_id).where(
                    select(copied_artifacts.c.value)
                    .where(cast(copied_artifacts.c.value, Integer).in_(erased_events))
                    .exists()
                ),
                select(InitiativeRunModel.id).where(
                    or_(
                        InitiativeRunModel.conversation_id.in_(private_ids),
                        source_erased,
                        support_erased,
                    )
                ),
                select(MemorySelfReflectionRunModel.id, checkpoint).where(
                    or_(checkpoint_match, MemorySelfReflectionRunModel.id.in_(legacy_match))
                ),
                select(
                    AdminOperationEventModel.id,
                    AdminOperationEventModel.actor_user_id,
                    AdminOperationEventModel.target_id,
                    AdminOperationEventModel.conversation_key,
                    AdminOperationEventModel.before_json,
                    AdminOperationEventModel.after_json,
                ).where(audit_match),
            )
            source_proofs = tuple(
                [await _privacy_selection(reader, query) for query in proof_queries]
            )
        prepared = PersonForgetPreparation(
            snapshot=reader.sync_session.get_transaction(),
            delivery_plan_ids=plan_proof.ids,
            unclaimed_delivery_ids=tuple(
                identity for identity, status in plan_proof.rows if status == "prepared"
            ),
            emoji_ids=emoji_proof.ids,
            person_id=person_id,
            person_ids=person_ids,
            ownership=ownership,
            private_ids=private_ids,
            affected_ids=tuple(sorted(affected)),
            work_ids=work_proof.ids,
            input_ids=tuple(map(int, input_proof.ids)),
            retired_prefixes=retired_prefixes,
            erased_event_ids=json.dumps(sorted(erased_context_ids)),
            owned_event_ids=json.dumps(
                sorted(erased_context_ids.difference(item.event_id for item in redactions))
            ),
            source_receipt_ids=source_receipt_ids,
            source_artifact_ids=source_artifact_ids,
            redactions=tuple(redactions),
            audit_redactions=tuple(audit_redactions),
            sandbox_request_ids=resources.request_ids,
            initiative_ids=initiative_ids,
            reflection_checkpoint_ids=tuple(sorted(reflection_checkpoint_ids)),
            resource_cleanup=resources,
            sources=(
                *source_proofs,
                work_proof,
                input_proof,
                task_proof,
                plan_proof,
                emoji_proof,
                journal_proof,
                media_proof,
            ),
        )
        if closed_resources is not None:
            if (
                prepared.person_ids,
                prepared.ownership,
                prepared.private_ids,
                prepared.affected_ids,
            ) != (
                closed_resources.person_ids,
                closed_resources.ownership,
                closed_resources.private_ids,
                closed_resources.affected_ids,
            ):
                raise ValueError("external_agent_cleanup_source_changed")
            closed_resources.resource_cleanup.verify(resources)
            prepared = replace(prepared, peer_cleanup_results=closed_resources.peer_cleanup_results)
        return prepared

    @staticmethod
    async def verify_person_forget(
        session: AsyncSession, prepared: PersonForgetPreparation
    ) -> None:
        person_id = prepared.person_id
        person_ids = await person_family_ids(session, person_id)
        if person_ids != prepared.person_ids:
            raise PrivacyPreparationChanged()
        for source in prepared.sources:
            await source.verify(session)
        try:
            await prepared.resource_cleanup.validate(session)
        except ValueError as exc:
            if (
                str(exc) != "external_agent_cleanup_source_changed"
                or prepared.peer_cleanup_results is not None
            ):
                raise
            raise PrivacyPreparationChanged() from exc

    async def apply_person_forget(
        self,
        session: AsyncSession,
        prepared: PersonForgetPreparation,
        *,
        marker: str = "[已删除用户]",
    ) -> bool:
        """Apply only to the same read transaction promoted by commit_person_forget."""
        if (
            prepared.snapshot is None
            or prepared.snapshot is not session.sync_session.get_transaction()
        ):
            raise PrivacyPreparationChanged()
        person_id = prepared.person_id
        person_ids = prepared.person_ids
        if prepared.resource_cleanup.has_external_resources:
            if prepared.peer_cleanup_results is None:
                raise ValueError("external_agent_cleanup_unconfirmed")
        ownership = prepared.ownership
        legacy = prepared.legacy_aliases
        await session.execute(
            update(MemorySelfReflectionRunModel)
            .where(MemorySelfReflectionRunModel.id.in_(prepared.reflection_checkpoint_ids))
            .values(checkpoint_json=None)
        )
        event_ids = select(func.json_each(prepared.erased_event_ids).table_valued("value").c.value)
        await session.execute(
            delete(MemoryClaimCandidateModel).where(
                MemoryClaimCandidateModel.id.in_(
                    select(MemoryClaimCandidateEvidenceModel.candidate_id).where(
                        MemoryClaimCandidateEvidenceModel.event_id.in_(event_ids)
                    )
                )
            )
        )
        await session.execute(
            delete(WebSearchRunModel).where(
                or_(
                    WebSearchRunModel.trigger_event_id.in_(event_ids),
                    *[WebSearchRunModel.conversation_key == f"private:{item}" for item in legacy],
                    *[
                        WebSearchRunModel.conversation_key.like(f"group:%:user:{item}")
                        for item in legacy
                    ],
                )
            )
        )

        # Event and observation triggers invalidate paid prompt sources without
        # changing the group generation, its start watermark or its Work lease.
        await protocol_erasure.retire_prefixes(session, prepared.retired_prefixes)
        await WorkRepository.purge_private_material(
            session,
            projection_ids=prepared.affected_ids,
            work_ids=prepared.work_ids,
            retired_scopes=prepared.private_ids,
            input_ids=prepared.input_ids,
        )
        await session.execute(
            delete(SandboxTaskContinuationModel).where(
                SandboxTaskContinuationModel.request_id.in_(prepared.sandbox_request_ids)
            )
        )
        await session.execute(
            delete(SandboxTaskRunModel).where(
                SandboxTaskRunModel.request_id.in_(prepared.sandbox_request_ids)
            )
        )
        await session.execute(
            delete(MemoryToolReceiptModel).where(
                MemoryToolReceiptModel.initiative_run_id.in_(prepared.initiative_ids)
            )
        )
        await session.execute(
            delete(InitiativeFeedbackModel).where(
                InitiativeFeedbackModel.run_id.in_(prepared.initiative_ids)
            )
        )
        await session.execute(
            delete(InitiativeRunModel).where(InitiativeRunModel.id.in_(prepared.initiative_ids))
        )
        await session.execute(
            update(InitiativeRunModel)
            .where(InitiativeRunModel.target_person_id.in_(person_ids))
            .values(target_person_id=None)
        )
        await session.execute(
            delete(AutonomyBindingModel).where(
                AutonomyBindingModel.conversation_id.in_(prepared.private_ids)
            )
        )
        await self._forget_person_plugin(session, person_ids, legacy)
        await self._forget_person_automations(session, person_ids)
        # An approved skill is everybody's: the foreign keys take only the person off it.
        await session.execute(
            delete(SkillModel).where(
                SkillModel.teacher_person_id.in_(person_ids), ~SkillModel.common
            )
        )
        await self._forget_person_memory(
            session, person_ids, prepared.source_receipt_ids, erased_events=event_ids
        )
        await session.execute(
            update(ToolArtifactModel)
            .where(ToolArtifactModel.handle_id.in_(prepared.source_artifact_ids))
            .values(deleting=True)
        )
        await self._forget_person_conversation(session, prepared.private_ids, legacy)
        trip("after_forget_plugin")
        trip("after_forget_automations")
        trip("after_forget_memory")
        trip("after_forget_conversation")
        for redaction in prepared.redactions:
            changed = await session.scalar(
                update(ChatEventModel)
                .where(ChatEventModel.id == redaction.event_id)
                .values(**redaction.values)
                .returning(ChatEventModel.id)
            )
            if changed is not None:
                await replace_event(
                    session,
                    redaction.event_id,
                    redaction.conversation_id,
                    redaction.terms,
                    author_person_id=redaction.author_person_id,
                    author_kind=redaction.author_kind,
                )
        await session.execute(
            delete(RuntimeConfigOverrideModel).where(
                RuntimeConfigOverrideModel.scope_type == "user",
                RuntimeConfigOverrideModel.canonical_person_id.in_(person_ids),
            )
        )
        if legacy:
            for owner in legacy:
                await session.execute(
                    update(RuntimeConfigOverrideModel)
                    .where(RuntimeConfigOverrideModel.updated_by == owner)
                    .values(updated_by=marker)
                )
        for audit_id, values in prepared.audit_redactions:
            await session.execute(
                update(AdminOperationEventModel)
                .where(AdminOperationEventModel.id == audit_id)
                .values(**values)
            )
        await session.execute(
            delete(SocialEmojiIntentModel).where(SocialEmojiIntentModel.id.in_(prepared.emoji_ids))
        )
        # A split parent remains "prepared" even after all parts settled.
        # Revoke its remaining authority and remove its body, preserving the
        # original physical statuses, hashes and sources for an outstanding ACK.
        plan = SocialOperationModel
        pending = and_(
            plan.status == "prepared",
            or_(
                plan.planned_parts.is_(None),
                plan.presence_id.is_(None),
                plan.dispatch_source_json.is_not(None),
            ),
        )
        await session.execute(
            update(plan)
            .where(plan.id.in_(prepared.delivery_plan_ids))
            .values(
                status=case((pending, "failed"), else_=plan.status),
                error_category=case(
                    (pending, "delivery_source_removed"), else_=plan.error_category
                ),
                prepared_json=None,
                dispatch_source_json=case((plan.next_part.is_(None), plan.dispatch_source_json)),
                next_part=None,
            )
        )
        await session.execute(
            update(deliveries)
            .where(deliveries.c.id.in_(prepared.delivery_plan_ids))
            .values(
                state=case(
                    (deliveries.c.id.in_(prepared.unclaimed_delivery_ids), "failed"),
                    else_=deliveries.c.state,
                ),
                payload_json="{}",
            )
        )
        device_ids = select(ClientDeviceModel.id).where(ClientDeviceModel.person_id.in_(person_ids))
        audit_ids = select(AdminOperationEventModel.id).where(
            or_(
                AdminOperationEventModel.actor_user_id.in_(person_ids),
                and_(
                    AdminOperationEventModel.target_type == "person",
                    AdminOperationEventModel.target_id.in_(person_ids),
                ),
                AdminOperationEventModel.actor_principal_id.in_(device_ids),
                AdminOperationEventModel.actor_principal_id.in_(
                    tuple(item.binding_id for item in ownership)
                ),
            )
        )
        await session.execute(
            delete(ControlCommandReceiptModel).where(
                or_(
                    ControlCommandReceiptModel.audit_id.in_(audit_ids),
                    ControlCommandReceiptModel.principal_id.in_(device_ids),
                    ControlCommandReceiptModel.principal_id.in_(person_ids),
                )
            )
        )
        await session.execute(
            delete(AdminOperationEventModel).where(AdminOperationEventModel.id.in_(audit_ids))
        )
        owned_event_ids = select(
            func.json_each(prepared.owned_event_ids).table_valued("value").c.value
        )
        await session.execute(
            update(ChatEventModel)
            .where(ChatEventModel.reply_to_event_id.in_(owned_event_ids))
            .values(reply_to_event_id=None, reply_to_message_id=None)
        )
        await session.execute(
            update(ChatEventModel)
            .where(ChatEventModel.caused_by_event_id.in_(owned_event_ids))
            .values(caused_by_event_id=None)
        )
        await session.execute(delete(ChatEventModel).where(ChatEventModel.id.in_(owned_event_ids)))
        await session.execute(
            delete(MembershipModel).where(MembershipModel.canonical_person_id.in_(person_ids))
        )
        await session.execute(
            delete(PersonAliasModel).where(PersonAliasModel.canonical_person_id.in_(person_ids))
        )
        # Yuki-opened turns and the watchdog's told-once rows name the person (0160).
        await session.execute(
            delete(watchdog_issues).where(watchdog_issues.c.person_id.in_(person_ids))
        )
        await session.execute(
            delete(proactive_turns).where(proactive_turns.c.person_id.in_(person_ids))
        )
        await forget_person_by_id(session, person_id)
        return True

    @staticmethod
    async def _forget_person_plugin(
        session: AsyncSession,
        person_ids: tuple[str, ...],
        owner_externals: tuple[str, ...],
    ) -> None:
        """Delete Person-owned plugin rows before the generic shadow-null loop.

        A publication/job keeps its own source even when today's grant changes.
        """

        for model in (PluginNotificationOutboxModel, PluginBackgroundTurnJobModel):
            await session.execute(
                delete(model).where(
                    or_(
                        model.canonical_target_person_id.in_(person_ids),
                        model.source_person_id.in_(person_ids),
                    )
                )
            )
        await session.execute(
            delete(PluginBackgroundTargetGrantModel).where(
                or_(
                    PluginBackgroundTargetGrantModel.canonical_created_by_person_id.in_(person_ids),
                    PluginBackgroundTargetGrantModel.canonical_target_person_id.in_(person_ids),
                    PluginBackgroundTargetGrantModel.created_by_user_id.in_(owner_externals),
                )
            )
        )
        await session.execute(
            delete(PluginStateModel).where(
                PluginStateModel.canonical_person_id.in_(person_ids),
            )
        )
        await session.execute(
            delete(PluginConfigValueModel).where(
                PluginConfigValueModel.scope_type == "user",
                PluginConfigValueModel.canonical_person_id.in_(person_ids),
            )
        )
        await session.execute(
            delete(PluginAgentSessionModel).where(
                PluginAgentSessionModel.scope_type == "user",
                PluginAgentSessionModel.canonical_owner_person_id.in_(person_ids),
            )
        )
        await session.execute(
            delete(PluginAgentMessageModel).where(
                PluginAgentMessageModel.canonical_sender_person_id.in_(person_ids),
            )
        )

    @staticmethod
    async def _forget_person_automations(
        session: AsyncSession, person_ids: tuple[str, ...]
    ) -> None:
        """Delete automations this Person created or is the send target of."""

        await session.execute(
            delete(AutomationModel).where(
                or_(
                    AutomationModel.id.in_(
                        select(AutomationVersionModel.automation_id).where(
                            AutomationVersionModel.canonical_target_person_id.in_(person_ids)
                        )
                    ),
                    AutomationModel.canonical_conversation_id.in_(
                        select(CanonicalConversationModel.id).where(
                            CanonicalConversationModel.person_id.in_(person_ids)
                        )
                    ),
                    AutomationModel.canonical_creator_person_id.in_(person_ids),
                )
            )
        )

    @staticmethod
    async def _prune_self_resident_set(session: AsyncSession) -> None:
        """Remove deleted SELF IDs before SQLite can reuse them for unrelated facts."""
        row = await session.scalar(
            select(MemoryResidentSetModel).where(MemoryResidentSetModel.owner_kind == "self")
        )
        if row is None:
            return
        current = json.loads(row.fact_ids_json)
        previous = json.loads(row.prompt_before_json) if row.prompt_before_json is not None else []
        # Use only the primary key. A scope predicate can scan the entire SELF index.
        remaining = set(
            await session.scalars(
                select(MemoryFactModel.id).where(MemoryFactModel.id.in_({*current, *previous}))
            )
        )
        retained = [item for item in current if item in remaining]
        if retained != current:
            row.fact_ids_json = json.dumps(retained)
            row.revision += 1
            row.updated_at = datetime.now(UTC)
        published = [item for item in previous if item in remaining]
        if published != previous:
            # An empty published list must still hide the pending selection.
            row.prompt_before_json = json.dumps(published)

    @staticmethod
    async def _forget_person_memory(
        session: AsyncSession,
        person_ids: tuple[str, ...],
        source_receipt_ids: tuple[int, ...] = (),
        *,
        erased_events: Select[tuple[int]] | None = None,
    ) -> None:
        """Delete Person-owned live Memory rows before canonical Person delete.

        Clusters first (RESTRICT on persons). Profiles of every person root whose
        facts are affected (owned or seen by this Person, or evidenced by its
        receipts or erased events) next, whole with their versions, so no snapshot
        keeps text derived from what is erased. Facts next so their evidence
        CASCADE stays on this Person. Jobs/receipts/reflection after that, so
        another Person's evidence is not removed via receipt CASCADE. Dream
        run ledgers stay as provenance.
        """

        person_dream = or_(
            MemoryDreamClusterModel.canonical_subject_person_id.in_(person_ids),
            MemoryDreamClusterModel.canonical_visibility_person_id.in_(person_ids),
        )
        await session.execute(delete(MemoryDreamClusterModel).where(person_dream))
        # A group's distilled output names each person it wrote about.
        await session.execute(
            delete(MemoryDreamClusterPreviewModel).where(
                MemoryDreamClusterPreviewModel.cluster_id.in_(
                    select(MemoryDreamClusterModel.id).where(
                        MemoryDreamClusterModel.step == "distill"
                    )
                ),
                or_(
                    *(
                        func.instr(MemoryDreamClusterPreviewModel.proposal_json, person_id) > 0
                        for person_id in person_ids
                    )
                ),
            )
        )
        erased_receipts = select(MemoryToolReceiptModel.id).where(
            or_(
                MemoryToolReceiptModel.canonical_person_id.in_(person_ids),
                MemoryToolReceiptModel.id.in_(source_receipt_ids),
            )
        )
        erased_evidence = [MemoryEvidenceModel.tool_receipt_id.in_(erased_receipts)]
        if erased_events is not None:
            erased_evidence.append(MemoryEvidenceModel.event_id.in_(erased_events))
        # Only groups edited since the last Dream have a saved roster. Keep
        # an empty roster so a pending replacement cannot become visible early.
        for roster in await session.scalars(select(MemoryPromptMembersModel)):
            previous = json.loads(roster.person_ids_json)
            retained = [person for person in previous if person not in person_ids]
            if retained != previous:
                roster.person_ids_json = json.dumps(retained)
        subject = aliased(CanonicalPersonModel)
        await session.execute(
            delete(MemoryProfileModel).where(
                MemoryProfileModel.person_id.in_(
                    select(func.coalesce(subject.merged_into_person_id, subject.id))
                    .select_from(MemoryFactModel)
                    .join(subject, subject.id == MemoryFactModel.canonical_subject_person_id)
                    .where(
                        or_(
                            MemoryFactModel.canonical_subject_person_id.in_(person_ids),
                            MemoryFactModel.canonical_visibility_person_id.in_(person_ids),
                            MemoryFactModel.id.in_(
                                select(MemoryEvidenceModel.fact_id).where(or_(*erased_evidence))
                            ),
                        )
                    )
                )
            )
        )
        await session.execute(
            delete(MemoryFactModel).where(
                or_(
                    MemoryFactModel.canonical_subject_person_id.in_(person_ids),
                    MemoryFactModel.canonical_visibility_person_id.in_(person_ids),
                    MemoryFactModel.id.in_(
                        select(MemoryEvidenceModel.fact_id).where(
                            MemoryEvidenceModel.tool_receipt_id.in_(source_receipt_ids)
                        )
                    ),
                )
            )
        )
        await PeopleRepository._prune_self_resident_set(session)
        await session.execute(
            delete(MemoryToolReceiptModel).where(
                or_(
                    MemoryToolReceiptModel.canonical_person_id.in_(person_ids),
                    MemoryToolReceiptModel.id.in_(source_receipt_ids),
                )
            )
        )
        await session.execute(
            delete(MemorySelfReflectionStateModel).where(
                MemorySelfReflectionStateModel.canonical_person_id.in_(person_ids)
            )
        )
        await session.execute(
            delete(MemorySelfReflectionRunModel).where(
                MemorySelfReflectionRunModel.canonical_person_id.in_(person_ids)
            )
        )

    @staticmethod
    def _bot_id_from_private_alias(scope_key: str) -> str | None:
        if not scope_key.startswith("bot:") or ":private:" not in scope_key:
            return None
        bot, separator, _peer = scope_key.removeprefix("bot:").partition(":private:")
        if not separator or not bot:
            return None
        return bot

    @staticmethod
    async def _private_conversation_alias_keys(
        session: AsyncSession,
        conversation_ids: tuple[str, ...],
        owner_externals: tuple[str, ...],
    ) -> tuple[str, ...]:
        keys: set[str] = set()
        if conversation_ids:
            for key in await session.scalars(
                select(ConversationLegacyAliasModel.scope_key).where(
                    ConversationLegacyAliasModel.conversation_id.in_(conversation_ids)
                )
            ):
                keys.add(str(key))
        bots = {
            str(item) for item in await session.scalars(select(PresenceModel.external_account_id))
        }
        for key in tuple(keys):
            bot = PeopleRepository._bot_id_from_private_alias(key)
            if bot:
                bots.add(bot)
        for owner in owner_externals:
            keys.add(f"private:{owner}")
            for bot in bots:
                keys.add(ConversationScope.private(bot, owner).key)
        return tuple(sorted(keys))

    @staticmethod
    async def _forget_person_conversation(
        session: AsyncSession,
        conversation_ids: tuple[str, ...],
        owner_externals: tuple[str, ...],
    ) -> None:
        """Delete Person-owned correlations before private Conversation delete.

        Inbound FKs to canonical_conversations (current schema/ORM):
        RESTRICT: chat_events, conversation_scopes, web_search_runs,
        plugin_notification_outbox, plugin_background_turn_jobs,
        model_invocations.
        CASCADE: canonical Conversation projections.
        Deferred NO ACTION: conversation aliases (deleted later).

        Ledger retain: attributable chat_events are deleted later; leftover
        mention-only events keep redact + application SET NULL (nullable
        column). The plugin cleanup already deleted Person-owned rows;
        leftover Space/global plugin correlation
        may SET NULL (nullable) so RESTRICT does not block delete.
        """

        alias_keys = await PeopleRepository._private_conversation_alias_keys(
            session, conversation_ids, owner_externals
        )
        web_match = []
        if conversation_ids:
            web_match.append(WebSearchRunModel.canonical_conversation_id.in_(conversation_ids))
        if alias_keys:
            web_match.append(WebSearchRunModel.conversation_key.in_(alias_keys))
        # Prompts and tool results can mention a Person in any conversation.
        # Disposable diagnostics must not retain content after privacy deletion.

        await session.execute(
            sqlite_insert(ExecutionTraceStateModel)
            .values(id=1, privacy_generation=1)
            .on_conflict_do_update(
                index_elements=["id"],
                set_={"privacy_generation": ExecutionTraceStateModel.privacy_generation + 1},
            )
        )
        await session.execute(delete(ExecutionTraceEntryModel))
        if web_match:
            await session.execute(delete(WebSearchRunModel).where(or_(*web_match)))
        if conversation_ids:
            await session.execute(
                delete(ModelInvocationModel).where(
                    ModelInvocationModel.canonical_conversation_id.in_(conversation_ids)
                )
            )
            await session.execute(
                update(PluginNotificationOutboxModel)
                .where(
                    PluginNotificationOutboxModel.canonical_conversation_id.in_(conversation_ids)
                )
                .values(canonical_conversation_id=None)
            )
            await session.execute(
                update(PluginBackgroundTurnJobModel)
                .where(PluginBackgroundTurnJobModel.canonical_conversation_id.in_(conversation_ids))
                .values(canonical_conversation_id=None)
            )


class GroupSettingsRepository:
    """Persist group observation and autonomous participation settings."""

    def __init__(self, database: Database) -> None:
        self._database = database

    async def get(
        self,
        group_id: str,
        *,
        session: AsyncSession | None = None,
    ) -> GroupSetting | None:
        if session is None:
            async with self._database.read_session() as owned_session:
                return await self.get(group_id, session=owned_session)
        return await load_canonical_group(session, group_id)

    async def set_enabled(
        self,
        group_id: str,
        enabled: bool,
        *,
        session: AsyncSession | None = None,
    ) -> GroupSetting:
        if session is None:
            async with self._database.immediate_session() as owned_session:
                return await self.set_enabled(group_id, enabled, session=owned_session)
        from yuki.runtime.work_wait import WorkWaitRepository

        space = await session.get(CanonicalSpaceModel, group_id)
        before = space.enabled if space else None
        setting = await set_canonical_space_flags(
            session, group_id, enabled=enabled, now=datetime.now(UTC)
        )
        if space is not None and space.enabled != before:
            await WorkWaitRepository.space_changed(session, space)
        return setting

    async def set_autonomous_enabled(
        self,
        group_id: str,
        enabled: bool,
        *,
        session: AsyncSession | None = None,
    ) -> GroupSetting:
        """Update only the group's autonomous participation switch."""

        if session is None:
            async with self._database.immediate_session() as owned_session:
                return await self.set_autonomous_enabled(
                    group_id,
                    enabled,
                    session=owned_session,
                )
        now = datetime.now(UTC)
        return await set_canonical_space_flags(
            session, group_id, autonomous_enabled=enabled, now=now
        )


class PrivateUserSettingsRepository:
    """Private chats are allowed unless the person's row explicitly disables them."""

    def __init__(
        self,
        database: Database,
    ) -> None:
        self._people = PeopleRepository(
            database,
        )

    async def get(
        self,
        user_id: str,
        *,
        session: AsyncSession | None = None,
    ) -> PrivateUserSetting | None:
        return await self._people.get_enabled(user_id, session=session)

    async def set_enabled(
        self,
        user_id: str,
        enabled: bool,
        *,
        session: AsyncSession | None = None,
    ) -> PrivateUserSetting:
        return await self._people.set_enabled(
            user_id,
            enabled,
            session=session,
        )
