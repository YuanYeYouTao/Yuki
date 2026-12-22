"""Recover message task anchors from current canonical state, without granting tools."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.automation.control_context import resolve_execution_identity
from yuki.automation.repository import AutomationRepository
from yuki.conversation.autonomy_db_models import InitiativeRunModel
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.conversation.self_initiative import validate_self_initiative
from yuki.domain.messages import InboundMessage, SenderIdentity
from yuki.domain.tool_actor import ToolActor, notification_actor
from yuki.identity.authority import person_is_superuser, require_counterpart
from yuki.identity.db_models import (
    CanonicalPersonModel,
    CanonicalSpaceModel,
    IdentityBindingModel,
    PresenceModel,
    SpaceBindingModel,
)
from yuki.identity.person_identity import current_person_id, same_person_id
from yuki.persistence.database import Database
from yuki.persistence.models import AutomationRunModel, ChatEventModel
from yuki.plugin_host.db_models import PluginBackgroundTurnJobModel
from yuki.plugin_host.notification_repository import PluginNotificationRepository, _turn_record
from yuki.plugin_host.work_authority import authorize_plugin_work
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.trigger import SelfInitiativeTrigger
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_source import (
    AutomationWorkSource,
    MessageWorkSource,
    PluginBackgroundWorkSource,
    PluginInvocationWorkSource,
    ReleasedWorkSource,
    RetiredEntrypointWorkSource,
    SelfWorkSource,
    WorkSource,
)
from yuki.time.formatting import stored_utc

if TYPE_CHECKING:
    from yuki.plugin_host.facades import HostPluginContext


@dataclass(frozen=True)
class MessageTaskSource:
    request_id: str
    conversation_id: str
    generation: int
    event_id: int
    origin: str
    actor_person_id: str
    actor_user_id: str
    target_person_id: str | None
    target_space_id: str | None
    presence_id: str
    bot_user_id: str
    binding_id: str
    external_target_id: str
    content: str
    platform: str
    thread_id: str | None = None

    def inbound(self, original: Any, **extra: Any) -> InboundMessage:
        """The original ledger event as the trusted inbound; never a new message."""

        return InboundMessage(
            ingress_key=None,
            native_message_id=original.native_message_id,
            source_event_id=original.id,
            author_kind=original.author_kind,
            author_account_id=original.author_account_id,
            segments=original.segments,
            occurred_at=original.occurred_at,
            event_type="message",
            scope_type=original.scope_type,
            sender=SenderIdentity(
                self.actor_user_id, nickname=original.sender_nickname, nickname_known=True
            ),
            text=original.content,
            bot_user_id=self.bot_user_id,
            platform=self.platform,
            group_id=original.group_id,
            received_at=original.occurred_at,
            person_id=self.actor_person_id,
            space_id=self.target_space_id,
            conversation_id=self.conversation_id,
            presence_id=self.presence_id,
            thread_id=self.thread_id,
            mentioned_person_ids=original.mentioned_person_ids,
            reply_to_event_id=original.reply_to_event_id,
            reply_to_message_id=original.reply_to_message_id,
            **extra,
        )


@dataclass(frozen=True)
class SelfTaskSource:
    """Accepted SELF scene; it deliberately has no message anchor.

    A group wake targets its group; a wake in a private Conversation (#541) has no Space,
    targets that Conversation's counterpart account and acts with that Person's authority.
    """

    request_id: str
    conversation_id: str
    generation: int
    run_id: str
    target_space_id: str | None
    presence_id: str
    bot_user_id: str
    binding_id: str
    external_target_id: str
    content: str
    platform: str
    thread_id: str | None = None
    origin: str = TurnOrigin.SELF_INITIATIVE.value
    actor_user_id: str = ""
    actor_person_id: str | None = None
    event_id: None = None

    def actor(self, execution_id: str) -> ToolActor:
        """The stable SELF principal of the original run, with its counterpart's authority."""
        return ToolActor(
            user_id="",
            bot_user_id=self.bot_user_id,
            group_id=self.external_target_id if self.target_space_id else None,
            origin=TurnOrigin.SELF_INITIATIVE,
            instruction=self.content,
            execution_id=execution_id,
            person_id=self.actor_person_id,
            conversation_id=self.conversation_id,
            presence_id=self.presence_id,
            principal_kind="self",
            initiative_run_id=self.run_id,
            platform=self.platform,
            space_id=self.target_space_id,
        )

    def trigger(self) -> SelfInitiativeTrigger:
        return SelfInitiativeTrigger(
            run_id=self.run_id,
            conversation_id=self.conversation_id,
            generation=self.generation,
            space_id=self.target_space_id,
            presence_id=self.presence_id,
            group_id=self.external_target_id if self.target_space_id else None,
            user_id=None if self.target_space_id else self.external_target_id,
            bot_user_id=self.bot_user_id,
            instruction=self.content,
            platform=self.platform,
            thread_id=self.thread_id,
        )


@dataclass(frozen=True)
class AutomationTaskSource:
    """The original scheduled run and creator, without a message or initiative."""

    request_id: str
    conversation_id: str
    generation: int
    automation_run_id: int
    principal_kind: Literal["person", "self"]
    actor_person_id: str | None
    actor_user_id: str = field(compare=False)
    target_person_id: str | None
    target_space_id: str | None
    presence_id: str
    bot_user_id: str
    external_target_id: str = field(compare=False)
    content: str = field(compare=False)
    platform: str
    thread_id: str | None = None
    origin: str = TurnOrigin.SCHEDULED_AUTOMATION.value
    event_id: None = None
    actor_is_superuser: bool = False
    automation_id: int | None = None
    automation_created_at: datetime | None = None
    scheduled_for: datetime | None = None

    @property
    def creator_person_id(self) -> str | None:
        """Who made the schedule; SELF's own has nobody, whoever it acts for."""
        return self.actor_person_id if self.principal_kind == "person" else None

    def activation_context(self) -> dict[str, Any]:
        return {
            "origin": self.origin,
            "automation_id": self.automation_id,
            "run_id": self.automation_run_id,
            "creator": {"kind": self.principal_kind, "person_id": self.creator_person_id},
            "source": {"conversation_id": self.conversation_id, "platform": self.platform},
            "created_at": self.automation_created_at.isoformat()
            if self.automation_created_at
            else None,
            "scheduled_for": self.scheduled_for.isoformat() if self.scheduled_for else None,
            "instruction": (
                "本次安排已经到期，继续完成这次发生尚未完成的工作；原话中的相对时间属于原安排。"
            ),
        }

    def actor(self, execution_id: str) -> ToolActor:
        return ToolActor(
            user_id=self.actor_user_id,
            bot_user_id=self.bot_user_id,
            group_id=self.external_target_id if self.target_space_id else None,
            origin=TurnOrigin.SCHEDULED_AUTOMATION,
            instruction=self.content,
            execution_id=execution_id,
            person_id=self.actor_person_id,
            conversation_id=self.conversation_id,
            presence_id=self.presence_id,
            principal_kind=self.principal_kind,
            automation_run_id=self.automation_run_id if self.principal_kind == "self" else None,
            platform=self.platform,
            space_id=self.target_space_id,
        )


@dataclass(frozen=True)
class BackgroundTaskSource:
    """Original plugin Job and canonical target; a private one acts for its recipient."""

    request_id: str
    conversation_id: str
    generation: int
    event_id: int
    plugin_id: str
    job_id: int
    target_person_id: str | None
    target_space_id: str | None
    presence_id: str
    bot_user_id: str
    external_target_id: str
    content: str
    platform: str
    thread_id: str | None = None
    origin: str = TurnOrigin.PLUGIN_BACKGROUND.value
    actor_person_id: str | None = None

    @property
    def actor_user_id(self) -> str:
        return self.external_target_id if self.actor_person_id is not None else ""

    def actor(self, execution_id: str) -> ToolActor | None:
        return notification_actor(
            person_id=self.actor_person_id,
            user_id=self.actor_user_id,
            bot_user_id=self.bot_user_id,
            instruction=self.content,
            execution_id=execution_id,
            conversation_id=self.conversation_id,
            presence_id=self.presence_id,
            platform=self.platform,
        )


TaskSource = MessageTaskSource | SelfTaskSource | AutomationTaskSource | BackgroundTaskSource


async def _original_space_binding(
    session: AsyncSession,
    conversation: CanonicalConversationModel,
    presence: PresenceModel,
    legacy_external_id: str | None,
) -> SpaceBindingModel | None:
    if conversation.space_binding_id is not None:
        binding = await session.get(SpaceBindingModel, conversation.space_binding_id)
    else:
        # Actual old Conversations can predate the entry column. Their saved
        # transport provenance is only a reader, never a new owner lookup.
        binding = await session.scalar(
            select(SpaceBindingModel).where(
                SpaceBindingModel.space_id == conversation.space_id,
                SpaceBindingModel.platform == presence.platform,
                SpaceBindingModel.external_space_id == legacy_external_id,
            )
        )
    if (
        binding is None
        or binding.space_id != conversation.space_id
        or binding.platform != presence.platform
    ):
        return None
    return binding


async def recover_background_source(
    database: Database,
    conversation_id: str,
    source: PluginBackgroundWorkSource,
    *,
    request_id: str,
) -> BackgroundTaskSource:
    async with database.read_session() as session:
        job = await session.scalar(
            select(PluginBackgroundTurnJobModel).where(
                PluginBackgroundTurnJobModel.source_event_id == source.trigger_event_id,
                PluginBackgroundTurnJobModel.plugin_id == source.plugin_id,
                PluginBackgroundTurnJobModel.canonical_conversation_id == conversation_id,
            )
        )
        if job is None:
            raise ValueError("plugin_turn_work_source_mismatch")
        record = _turn_record(job, generation=source.generation)
    context = await PluginNotificationRepository(database).load_background_context(
        record, work_id=request_id
    )
    async with database.read_session() as session:
        presence = await session.get(PresenceModel, source.presence_id)
        event = await session.get(ChatEventModel, record.source_event_id)
        conversation = await session.get(CanonicalConversationModel, conversation_id)
        if (
            event is None
            or conversation is None
            or presence is None
            or not presence.enabled
            or presence.external_account_id != event.bot_user_id
        ):
            raise ValueError("task_presence_disabled")
    return BackgroundTaskSource(
        request_id,
        conversation_id,
        context.generation,
        record.source_event_id,
        record.plugin_id,
        record.id,
        context.person_id,
        context.space_id,
        presence.id,
        presence.external_account_id,
        event.group_id or event.private_peer_user_id or "",
        event.content,
        presence.platform,
        conversation.thread_id,
        actor_person_id=source.actor_person_id,
    )


async def recover_automation_source(
    database: Database,
    conversation_id: str,
    source: AutomationWorkSource,
    *,
    request_id: str,
) -> AutomationTaskSource:
    async with database.read_session() as session:
        run = await session.get(AutomationRunModel, source.automation_run_id)
        owner = (
            await AutomationRepository(database).get_for_run(run.id, session=session)
            if run
            else None
        )
        conversation = await session.get(CanonicalConversationModel, conversation_id)
        if (
            run is None
            or owner is None
            or conversation is None
            or owner.id != source.automation_id
            or source.parent_execution_id
            != (
                f"automation:{run.id}:{source.step_id}:{owner.script_hash}"
                if source.step_id is not None
                else f"automation:{run.id}:{owner.script_hash}"
            )
            or (source.script_hash is not None and source.script_hash != owner.script_hash)
            or source.conversation_id != conversation_id
            or conversation.generation != source.generation
            or owner.creator_kind != (source.principal_kind or "person")
            or (
                owner.creator_kind != "self"
                and owner.canonical_creator_person_id != source.actor_person_id
            )
            or owner.canonical_presence_id != source.presence_id
            or owner.bot_user_id != source.bot_user_id
            or (
                owner.authority_snapshot.get("canonical_conversation_id") is not None
                and owner.authority_snapshot["canonical_conversation_id"] != conversation.id
            )
        ):
            raise ValueError("automation_task_source_changed")
        presence = await session.get(PresenceModel, owner.canonical_presence_id)
        if presence is None or presence.external_account_id != owner.bot_user_id:
            raise ValueError("task_presence_disabled")
        actor_person = owner.canonical_creator_person_id
        actor_user = ""
        actor_is_superuser = False
        if owner.creator_kind == "self":
            scene = owner.authority_snapshot
            if (
                actor_person is not None
                or source.actor_user_id
                or source.trigger_event_id is not None
                or source.initiative_run_id is not None
                or scene.get("canonical_conversation_id") != conversation_id
                or scene.get("canonical_space_id") != conversation.space_id
                or scene.get("canonical_presence_id") != presence.id
            ):
                raise ValueError("invalid_self_automation_source")
            if source.actor_person_id:
                actor_person = source.actor_person_id
                await require_counterpart(session, conversation, actor_person)
                actor_is_superuser = await person_is_superuser(session, actor_person)
        else:
            assert actor_person is not None
            actor_user, permission = await resolve_execution_identity(
                session,
                owner_id=actor_person,
                conversation_id=conversation.id,
                presence_id=presence.id,
            )
            actor_user = source.actor_user_id or owner.creator_user_id or actor_user
            actor_is_superuser = permission.value == "superuser"
        if conversation.space_id:
            space = await session.get(CanonicalSpaceModel, conversation.space_id)
            binding = await _original_space_binding(
                session, conversation, presence, source.current_group_id
            )
            if space is None or not space.enabled or binding is None:
                raise ValueError("task_space_binding_unavailable")
            target = source.current_group_id or ""
        elif owner.creator_kind == "self":
            # A SELF schedule made in a private Conversation (#541) targets its counterpart.
            counterpart = await session.get(IdentityBindingModel, conversation.identity_binding_id)
            target = counterpart.external_account_id if counterpart is not None else ""
        else:
            target = actor_user
        content = await session.scalar(select(work.c.goal).where(work.c.id == request_id))
        return AutomationTaskSource(
            request_id,
            conversation_id,
            conversation.generation,
            run.id,
            "self" if owner.creator_kind == "self" else "person",
            actor_person,
            actor_user,
            conversation.person_id,
            conversation.space_id,
            presence.id,
            owner.bot_user_id,
            target,
            content or source.instruction or "",
            presence.platform,
            conversation.thread_id,
            actor_is_superuser=actor_is_superuser,
            automation_id=owner.id,
            automation_created_at=owner.created_at,
            scheduled_for=stored_utc(run.scheduled_for),
        )


async def recover_self_source(
    database: Database,
    conversation_id: str,
    source: SelfWorkSource,
    *,
    request_id: str,
) -> SelfTaskSource:
    """Recheck the accepted run and original scene, never a controller's latest actor.

    Owner switches stop admission only. They cannot invalidate already accepted work;
    generation reset and disabled identity still fence execution. Work owns its
    continuation; settling the original initiative does not close its children.
    """
    # SelfWorkSource itself carries no account or trigger event.
    if source.conversation_id != conversation_id or not source.instruction.strip():
        raise ValueError("invalid_self_task_source")
    async with database.read_session() as session:
        run = await session.get(InitiativeRunModel, source.initiative_run_id)
        conversation = await session.get(CanonicalConversationModel, conversation_id)
        if (
            run is None
            or conversation is None
            or conversation.kind != ("space" if run.space_id else "private")
            or run.conversation_id != conversation.id
            or run.generation != source.generation
            or conversation.generation != run.generation
            or run.space_id != conversation.space_id
            or run.space_id != source.space_id
            or run.presence_id != source.presence_id
        ):
            raise ValueError("self_task_source_changed")
        space = await session.get(CanonicalSpaceModel, run.space_id) if run.space_id else None
        presence = await session.get(PresenceModel, run.presence_id)
        if run.space_id is not None and (space is None or not space.enabled):
            raise ValueError("task_space_disabled")
        if (
            presence is None
            or not presence.enabled
            or presence.external_account_id != source.bot_user_id
        ):
            raise ValueError("task_presence_disabled")
        if run.space_id is None:
            # A wake in a private Conversation: its counterpart is the original target.
            binding_row: Any = await session.get(
                IdentityBindingModel, conversation.identity_binding_id
            )
            target = source.user_id
            if target is None or binding_row is None or binding_row.external_account_id != target:
                raise ValueError("task_private_binding_unavailable")
            if source.actor_person_id:
                await require_counterpart(session, conversation, source.actor_person_id)
        else:
            binding_row = await _original_space_binding(
                session, conversation, presence, source.group_id
            )
            target = source.group_id
            if binding_row is None or not target:
                raise ValueError("task_space_binding_unavailable")
        recovered = SelfTaskSource(
            request_id,
            conversation.id,
            run.generation,
            run.id,
            run.space_id,
            presence.id,
            presence.external_account_id,
            binding_row.id,
            target,
            source.instruction,
            presence.platform,
            thread_id=conversation.thread_id,
            actor_person_id=source.actor_person_id or None,
        )

    try:
        await validate_self_initiative(
            database,
            recovered.run_id,
            conversation_id=recovered.conversation_id,
            space_id=recovered.target_space_id,
            presence_id=recovered.presence_id,
        )
    except PermissionError as exc:
        raise ValueError(str(exc)) from exc
    return recovered


async def recover_execution_source(
    database: Database,
    conversation_id: str,
    source: WorkSource,
    *,
    request_id: str,
    lookup_plugin_host: Callable[[str], HostPluginContext | None] | None = None,
) -> TaskSource:
    match source:
        case PluginInvocationWorkSource():
            authorize_plugin_work(
                lookup_plugin_host(source.plugin_id) if lookup_plugin_host is not None else None,
                source,
            )
            return await recover_execution_source(
                database,
                conversation_id,
                source.execution_source or source.message_source(),
                request_id=request_id,
                lookup_plugin_host=lookup_plugin_host,
            )
        case PluginBackgroundWorkSource():
            return await recover_background_source(
                database, conversation_id, source, request_id=request_id
            )
        case AutomationWorkSource():
            return await recover_automation_source(
                database, conversation_id, source, request_id=request_id
            )
        case SelfWorkSource():
            return await recover_self_source(
                database, conversation_id, source, request_id=request_id
            )
        case MessageWorkSource():
            return await recover_source(database, conversation_id, source, request_id=request_id)
        case RetiredEntrypointWorkSource() | ReleasedWorkSource():
            # Suspended by migration 0060, or released by the worker archive: it names no
            # owner the Host could revalidate.
            raise ValueError(
                "automation_task_source_changed"
                if source.origin == "scheduled_automation"
                else "not_a_message_task"
            )


async def recover_source(  # noqa: C901, PLR0912
    database: Database,
    conversation_id: str,
    source: MessageWorkSource,
    *,
    request_id: str,
) -> MessageTaskSource:
    """Shared canonical validation for a persisted message-origin work source."""
    async with database.read_session() as session:
        conversation = await session.get(CanonicalConversationModel, conversation_id)
        generation = source.generation
        if conversation is None or generation is None or conversation.generation != generation:
            raise ValueError("task_conversation_changed")
        event_id = source.trigger_event_id
        if event_id is None or event_id <= 0:
            raise ValueError("invalid_task_event_anchor")
        query = select(ChatEventModel).where(
            ChatEventModel.id == event_id,
            ChatEventModel.canonical_conversation_id == conversation.id,
            ChatEventModel.bot_user_id == source.bot_user_id,
            ChatEventModel.event_kind == "message",
            ChatEventModel.direction == "inbound",
            ChatEventModel.author_kind == "person",
            ChatEventModel.id > conversation.starts_after_event_id,
        )
        events = list(await session.scalars(query.limit(2)))
        if len(events) != 1:
            raise ValueError("task_source_event_unavailable")
        event = events[0]
        if source.actor_person_id is not None and event.author_person_id != source.actor_person_id:
            raise ValueError("task_source_identity_unavailable")
        if not event.author_person_id or not event.ingress_presence_id:
            raise ValueError("task_source_identity_unavailable")
        if event.ingress_presence_id != source.presence_id:
            raise ValueError("task_source_presence_changed")
        actor = await session.get(CanonicalPersonModel, event.author_person_id)
        current_actor = await session.get(
            CanonicalPersonModel, await current_person_id(session, event.author_person_id)
        )
        presence = await session.get(PresenceModel, event.ingress_presence_id)
        if actor is None or not actor.enabled or current_actor is None or not current_actor.enabled:
            raise ValueError("task_actor_disabled")
        if presence is None or presence.external_account_id != event.bot_user_id:
            raise ValueError("task_presence_disabled")
        if conversation.kind == "private":
            if (
                not conversation.person_id
                or not await same_person_id(session, conversation.person_id, actor.id)
                or event.private_peer_user_id != event.sender_user_id
            ):
                raise ValueError("task_target_changed")
            if conversation.identity_binding_id is None:
                raise ValueError("task_target_changed")
            binding_id, external_target = conversation.identity_binding_id, event.sender_user_id
        else:
            space = await session.get(CanonicalSpaceModel, conversation.space_id)
            if space is None or not space.enabled:
                raise ValueError("task_space_disabled")
            if source.origin == TurnOrigin.AUTONOMOUS_GROUP and not space.autonomous_enabled:
                raise ValueError("task_autonomous_disabled")
            binding = await _original_space_binding(session, conversation, presence, event.group_id)
            if binding is None or not event.group_id:
                raise ValueError("task_space_binding_unavailable")
            binding_id, external_target = binding.id, event.group_id
        return MessageTaskSource(
            request_id,
            conversation.id,
            generation,
            event.id,
            source.origin,
            actor.id,
            event.sender_user_id,
            conversation.person_id,
            conversation.space_id,
            presence.id,
            presence.external_account_id,
            binding_id,
            external_target,
            event.content,
            platform=presence.platform,
            thread_id=conversation.thread_id,
        )
