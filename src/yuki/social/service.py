"""Canonical social operations shared by chat and delegated automation."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import time
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import ExitStack, asynccontextmanager
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Any, cast
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.admin.config_service import RuntimeConfigService
from yuki.conversation.canonical_db_models import (
    CanonicalConversationModel,
    PersonActiveRouteModel,
    SpaceActiveRouteModel,
)
from yuki.domain.conversations import ConversationScope
from yuki.execution_trace.phases import model_detail
from yuki.execution_trace.recorder import record_confirmed_delivery
from yuki.gateway.local_clients import LOCAL_CLIENT_PLATFORMS
from yuki.gateway.social import (
    TransportEffectError,
    TransportMedia,
    TransportMessage,
    TransportReceipt,
    TransportTarget,
    prepared_transport,
    separate_image,
    transport_payload,
)
from yuki.identity.db_models import (
    AccountAssignmentModel,
    AccountModel,
    AccountSpaceProfileModel,
    CanonicalSpaceModel,
    IdentityBindingModel,
    PresenceModel,
    SpaceBindingModel,
)
from yuki.identity.person_identity import (
    current_person_enabled_condition,
    current_person_id,
    person_enabled_condition,
    person_family_condition,
    person_root_id,
    same_person_condition,
    same_person_id,
)
from yuki.identity.routing import PresenceRouter, ResolvedSend, RouteSendError
from yuki.llm.base import LLMEmptyResponseError
from yuki.media.io import media_io
from yuki.persistence import commit_hints
from yuki.persistence.database import Database, write_failure_committed
from yuki.persistence.models import ChatEventModel
from yuki.persistence.repository_helpers import _event_record
from yuki.persistence.scoped_event_uow import (
    ScopedAppendResult,
    ScopedEventLedgerUnitOfWork,
    ScopedEventPreparation,
)
from yuki.persistence.unit_of_work import optional_session
from yuki.runtime.work_moves import DeliveryChoice, MoveChanged, delivery_choice
from yuki.runtime.work_notifications import delivery_readers, mark_works, work_readers
from yuki.services.message_splitter import OutboundMessageSplitter
from yuki.services.renderer import sanitize_model_output
from yuki.services.turn_coordinator import TurnSupersededError
from yuki.social.content import prepare_for_entry
from yuki.social.models import (
    OperationStatus,
    SocialError,
    SocialMessage,
    SocialReceipt,
    SocialTarget,
)
from yuki.social.repository import (
    SocialOperationRepository,
    check_new_plan,
    payload_hash,
    sequence_prefix,
)

if TYPE_CHECKING:
    from yuki.emoji.library import EmojiLibrary
    from yuki.runtime.work_control import WorkControl
    from yuki.social.continuation import OriginalEntry
    from yuki.workspace.service import WorkspaceService


@dataclass(frozen=True)
class SocialContext:
    turn_id: str
    call_id: str
    conversation_id: str
    person_refs: dict[str, str] = field(default_factory=dict)
    space_id: str | None = None
    # Trusted internal ledger key for an immediate reply. Platform IDs are only
    # transport references and must not reconstruct an already known event.
    trigger_event_id: int | None = None
    origin: str = "social_tool"
    caused_by_event_id: int | None = None
    actor: Any = None
    runtime_snapshot: Any = None
    turn_token: Any = None
    conversation_key: str = ""
    inbound: Any = None
    # Backend-only proof from the current private inbound event, never tool arguments.
    reply_message_id: str | None = None
    reply_presence_id: str | None = None
    sequence_part_index: int | None = None
    initiative_run_id: str | None = None
    automation_run_id: int | None = None
    proactive_turn_id: str | None = None
    before_delivery: Callable[[], None] | None = None
    presence_id: str | None = None
    # Host-owned Social parent; split parts and captions cannot replace the
    # Work effect's original domain reference with one of their own receipts.
    parent_operation_id: str | None = None
    deferred_emoji_id: str | None = None
    media_metadata: dict[str, Any] | None = None
    target_presence_id: str | None = None
    prepared_content: dict[str, Any] | None = None
    delivery_choice: DeliveryChoice | None = None
    dispatch_source: dict[str, Any] | None = None
    original_part: SocialReceipt | None = None
    reservation_tail: tuple[tuple[str, str, str], ...] = ()


def _self_scene(context: SocialContext) -> bool:
    return (
        context.initiative_run_id is not None
        or context.automation_run_id is not None
        or context.proactive_turn_id is not None
    )


def relay_cause(context: SocialContext, conversation_id: str | None) -> int | None:
    """The cause stored on a Yuki message delivered into ``conversation_id``.

    A send into another Conversation keeps the request event that triggered it, so the
    target history can say where the message came from without carrying its body.
    """
    if context.caused_by_event_id is not None or conversation_id == context.conversation_id:
        return context.caused_by_event_id
    return context.trigger_event_id


def _mentioned_accounts(messages: Iterable[dict[str, Any]]) -> list[dict[str, str]]:
    """Project confirmed native targets from the original persisted transport plan."""
    accounts: dict[str, dict[str, str]] = {}
    for message in messages:
        for mention in message["mentions"]:
            account_id = mention.get("account_id")
            if account_id is not None:
                accounts.setdefault(
                    account_id,
                    {
                        "account_id": account_id,
                        "display_name": mention["display_name"],
                        "reference": f"@{{account:{account_id}}}",
                    },
                )
    return list(accounts.values())


def _attachment_snapshot(segments: Iterable[dict[str, Any]]) -> dict[str, Any] | None:
    return next(
        (
            {**item["data"], "attachment_kind": item["type"]}
            for item in segments
            if item["type"] in {"file", "image"} and item["data"].get("artifact_id")
        ),
        None,
    )


def _prepared_parts(prepared: dict[str, Any]) -> tuple[dict[str, Any], ...]:
    """Read the original physical plan, including pre-vector direct receipts."""
    return tuple(prepared["parts"]) if "parts" in prepared else (prepared["message"],)


class SocialService:
    def __init__(
        self,
        database: Database,
        router: PresenceRouter,
        writer: ScopedEventLedgerUnitOfWork,
        *,
        runtime_config: RuntimeConfigService,
        workspace_service: WorkspaceService,
        emoji_library: EmojiLibrary,
    ) -> None:
        self.database = database
        self.router = router
        self.writer = writer
        self.receipts = SocialOperationRepository(database)
        self.runtime_config = runtime_config
        self.workspace_service = workspace_service
        from yuki.emoji.delivery import EmojiDeliveryService

        self.emoji_delivery = EmojiDeliveryService(self, emoji_library)
        # A targeted confirmation can arrive before its original owner releases
        # the plan. The bool asks that owner to recheck the committed successor.
        self._dispatching: dict[str, bool] = {}
        self._resume_task: asyncio.Task[None] | None = None
        self._resume_requested = False
        self._running = False

    @staticmethod
    async def _part_delay(snapshot: Any) -> None:
        delay = random.uniform(snapshot.reply.delay_min_seconds, snapshot.reply.delay_max_seconds)
        if delay > 0:
            await asyncio.sleep(delay)

    async def start_deliveries(self) -> None:
        self._running = True
        self.wake_deliveries()

    async def close_deliveries(self) -> None:
        self._running = False
        if self._resume_task is not None:
            self._resume_task.cancel()
            await asyncio.gather(self._resume_task, return_exceptions=True)

    def wake_deliveries(self) -> None:
        """Coalesce connection and ownership handoffs. The plan owns durability."""
        if not self._running:
            return
        self._resume_requested = True
        if self._resume_task is None or self._resume_task.done():
            import contextvars

            self._resume_task = asyncio.create_task(
                self._drain_deliveries(), name="social:resume", context=contextvars.Context()
            )

    async def _drain_deliveries(self) -> None:
        while self._running and self._resume_requested:
            self._resume_requested = False
            try:
                await self.resume_deliveries()
            except Exception:
                logging.getLogger(__name__).exception("social_resume_failed")

    async def resume_deliveries(self) -> None:
        from yuki.social.continuation import resume_deliveries

        await resume_deliveries(self)

    async def settle_delivery(
        self, operation_id: str, proof: TransportReceipt | TransportEffectError
    ) -> SocialReceipt:
        from yuki.social.continuation import settle_delivery

        return await settle_delivery(self, operation_id, proof)

    @staticmethod
    async def require_notification_recipient(
        session: AsyncSession, context: SocialContext, target_kind: str, target_id: str
    ) -> None:
        """Keep the publication grant at its source even when Yuki selects another entry."""
        from yuki.plugin_host.notification_repository import background_authority_live

        segments = func.json_each(ChatEventModel.segments_json).table_valued("key", "value")
        source_person = (
            select(func.json_extract(segments.c.value, "$.data.source_person_id"))
            .where(
                func.json_extract(segments.c.value, "$.type") == "yuki_context",
                func.json_type(segments.c.value, "$.data.publication").is_not(None),
            )
            .order_by(segments.c.key)
            .limit(1)
            .correlate(ChatEventModel)
            .scalar_subquery()
        )
        original = (
            await session.execute(
                select(
                    ChatEventModel.source_plugin_id,
                    source_person.label("source_person_id"),
                    CanonicalConversationModel.person_id,
                    CanonicalConversationModel.space_id,
                )
                .join(
                    CanonicalConversationModel,
                    CanonicalConversationModel.id == ChatEventModel.canonical_conversation_id,
                )
                .where(
                    ChatEventModel.id == context.caused_by_event_id,
                    ChatEventModel.suppression_status == "keeper",
                    CanonicalConversationModel.id == context.conversation_id,
                    same_person_condition(CanonicalConversationModel.person_id, target_id)
                    if target_kind == "person"
                    else CanonicalConversationModel.space_id == target_id,
                )
            )
        ).first()
        if (
            original is None
            or not original.source_plugin_id
            or not await background_authority_live(
                session,
                plugin_id=original.source_plugin_id,
                source_person_id=(
                    str(original.source_person_id)
                    if original.source_person_id is not None
                    else None
                ),
                conversation_id=context.conversation_id,
                person_id=original.person_id,
                space_id=original.space_id,
            )
        ):
            raise SocialError("permission_denied")

    async def _validate_person_context(
        self, context: SocialContext, *, session: AsyncSession | None = None
    ) -> None:
        actor_id = getattr(context.actor, "person_id", None)
        if actor_id is not None:
            async with optional_session(self.database, session, write=False) as reader:
                if not await reader.scalar(select(person_enabled_condition(actor_id))):
                    raise SocialError("permission_denied")

    async def _validate_self_context(  # noqa: C901
        self, context: SocialContext, *, session: AsyncSession | None = None
    ) -> None:
        if context.proactive_turn_id is not None:
            if (
                context.space_id
                or not context.presence_id
                or context.trigger_event_id is not None
                or context.caused_by_event_id is not None
                or context.inbound is not None
                or context.initiative_run_id is not None
                or context.automation_run_id is not None
                or context.actor is None
                or context.actor.principal_kind != "self"
                or context.actor.proactive_turn_id != context.proactive_turn_id
                or context.actor.conversation_id != context.conversation_id
                or context.actor.presence_id != context.presence_id
            ):
                raise SocialError("invalid_self_context")
            from yuki.services.proactive_turns import validate_proactive_turn

            try:
                await validate_proactive_turn(
                    self.database,
                    context.proactive_turn_id,
                    conversation_id=context.conversation_id,
                    presence_id=context.presence_id,
                    admitted=context.original_part is not None,
                    session=session,
                )
            except PermissionError as exc:
                raise SocialError(str(exc)) from exc
            return
        if context.automation_run_id is not None:
            if (
                not context.presence_id
                or context.trigger_event_id is not None
                or context.caused_by_event_id is not None
                or context.inbound is not None
                or context.actor is None
                or context.actor.principal_kind != "self"
                or context.actor.automation_run_id != context.automation_run_id
                or context.actor.conversation_id != context.conversation_id
                or context.actor.presence_id != context.presence_id
            ):
                raise SocialError("invalid_self_context")
            from yuki.automation.authority import AutomationScene
            from yuki.automation.repository import AutomationRepository

            async with optional_session(self.database, session, write=False) as session:
                owner = await AutomationRepository(self.database).get_for_run(
                    context.automation_run_id, session=session
                )
                conversation = await session.get(
                    CanonicalConversationModel, context.conversation_id
                )
                if (
                    owner is None
                    or conversation is None
                    or owner.creator_kind != "self"
                    or owner.creator_user_id
                    or owner.canonical_creator_person_id is not None
                    or owner.canonical_conversation_id != context.conversation_id
                    or owner.canonical_presence_id != context.presence_id
                    or conversation.space_id != context.space_id
                ):
                    raise SocialError("self_automation_scene_changed")
                try:
                    authority = AutomationScene.model_validate(owner.authority_snapshot)
                except ValueError:
                    raise SocialError("self_automation_scene_changed") from None
                if (
                    authority.principal_kind != "self"
                    or authority.bot_user_id != owner.bot_user_id
                    or authority.bot_user_id != context.actor.bot_user_id
                    or authority.current_group_id != context.actor.group_id
                    or authority.canonical_conversation_id != context.conversation_id
                    or authority.canonical_space_id != context.space_id
                    or authority.canonical_presence_id != context.presence_id
                ):
                    raise SocialError("self_automation_scene_changed")
            return
        if context.initiative_run_id is None and (
            context.actor is None or context.actor.principal_kind != "self"
        ):
            return
        if (
            not context.initiative_run_id
            or not context.presence_id
            or context.trigger_event_id is not None
            or context.caused_by_event_id is not None
            or context.inbound is not None
            or context.actor is None
            or context.actor.principal_kind != "self"
            or context.actor.initiative_run_id != context.initiative_run_id
            or context.actor.conversation_id != context.conversation_id
            or context.actor.presence_id != context.presence_id
        ):
            raise SocialError("invalid_self_context")
        from yuki.conversation.self_initiative import validate_self_initiative

        try:
            await validate_self_initiative(
                self.database,
                context.initiative_run_id,
                conversation_id=context.conversation_id,
                space_id=context.space_id,
                presence_id=context.presence_id,
                session=session,
            )
        except PermissionError as exc:
            raise SocialError(str(exc)) from exc

    @staticmethod
    def _message_arguments(args: dict[str, Any]) -> dict[str, Any]:
        """Validate only the current fixed send contract."""
        outer_fields = {"target", "reply_to"}
        if set(args) - (SocialMessage.model_fields.keys() | outer_fields):
            raise SocialError("invalid_arguments")
        return {key: value for key, value in args.items() if key in SocialMessage.model_fields}

    @staticmethod
    def _canonical_send_arguments(args: dict[str, Any]) -> tuple[dict[str, Any], SocialMessage]:
        """Keep the normalized payload and its validated message for this send."""

        message_arguments = SocialService._message_arguments(args)
        canonical = dict(args)
        raw_text = canonical.get("text", "")
        if isinstance(raw_text, str):
            try:
                canonical["text"] = sanitize_model_output(raw_text)
            except LLMEmptyResponseError:
                canonical["text"] = ""
        if isinstance(canonical.get("text"), str) and canonical["text"].strip() == "NO_REPLY":
            raise SocialError("control_token_not_message")
        if not canonical.get("text") and not any(canonical.get(key) for key in ("file", "sticker")):
            raise SocialError("empty_message_after_sanitization")
        message_arguments["text"] = canonical.get("text", "")
        return canonical, SocialMessage.model_validate(message_arguments)

    async def _path_artifact(
        self,
        message: SocialMessage,
        args: dict[str, Any],
        context: SocialContext,
        target: SocialTarget,
        prior: SocialReceipt | None,
    ) -> dict[str, Any]:
        if prior is not None and prior.prepared is not None:
            frozen = prior.prepared.get("artifact")
            if frozen is not None:
                return cast(dict[str, Any], frozen)
        from yuki.workspace.store import WorkspaceError

        identity = str(
            uuid5(
                NAMESPACE_URL,
                json.dumps(
                    ["yuki:send", context.conversation_id, context.turn_id, context.call_id],
                    separators=(",", ":"),
                ),
            )
        )
        assert message.file is not None
        try:
            metadata = await self.workspace_service.publish_for_send(
                path=cast(str, message.file.path),
                request_id=f"send-publish:{identity}",
                artifact_id=identity,
                source_key="send:"
                + payload_hash("send_message", target, args, context.conversation_id),
                name=message.file.name,
                device_id=message.file.device,
                actor_person_id=getattr(context.actor, "person_id", None),
            )
        except WorkspaceError as exc:
            raise SocialError(str(exc)) from exc
        return metadata

    async def _binding_choice(
        self, args: dict[str, Any], context: SocialContext
    ) -> dict[str, Any] | None:
        # A notification already has an original private entry, including on App.
        if context.origin == "plugin_background":
            return None
        selected = args.get("target")
        if not isinstance(selected, dict) or set(selected) != {"person_id"}:
            return None
        async with self.database.read_session() as session:
            platform = await session.scalar(
                select(AccountModel.platform)
                .select_from(IdentityBindingModel)
                .join(AccountModel, AccountModel.id == IdentityBindingModel.account_id)
                .join(
                    CanonicalConversationModel,
                    CanonicalConversationModel.identity_binding_id == IdentityBindingModel.id,
                )
                .where(CanonicalConversationModel.id == context.conversation_id)
            )
        if platform not in LOCAL_CLIENT_PLATFORMS:
            return None
        target = await self.target("person", selected["person_id"], context)
        async with self.database.read_session() as session:
            bindings = list(
                await session.scalars(
                    select(IdentityBindingModel)
                    .where(
                        person_family_condition(IdentityBindingModel.person_id, str(target.id)),
                        IdentityBindingModel.status == "active",
                    )
                    .order_by(IdentityBindingModel.id)
                )
            )
        return {
            "error": "binding_required",
            "target": target.model_dump(mode="json"),
            "bindings": [
                {"binding_id": row.id, "platform": row.platform, "display_name": row.display_name}
                for row in bindings
            ],
        }

    async def target(
        self,
        kind: str,
        target_id: Any,
        context: SocialContext,
        *,
        validate: bool = True,
        session: AsyncSession | None = None,
    ) -> SocialTarget:
        """An explicit internal Person/Space ID, or the current one of that kind."""
        if target_id:
            raw = str(target_id)
        elif kind == "space" and context.space_id:
            raw = context.space_id
        elif kind == "person" and context.person_refs.get("current_speaker"):
            raw = context.person_refs["current_speaker"]
        else:
            raise SocialError("group_target_required" if kind == "space" else "target_required")
        try:
            target = SocialTarget.model_validate({"kind": kind, "id": raw})
        except ValidationError as exc:
            raise SocialError("invalid_target_id") from exc
        if kind == "person":
            async with optional_session(self.database, session, write=False) as reader:
                raw = await current_person_id(reader, str(target.id))
            target = target.model_copy(update={"id": UUID(raw)})
        if validate:
            await self.check_target(target, session=session)
        return target

    async def send_target(
        self, selected: dict[str, Any], context: SocialContext, session: AsyncSession
    ) -> tuple[SocialTarget, str | None, str | None]:
        """Resolve send's single-key target into (subject, chosen conversation, binding)."""
        if not selected:
            kind = "space" if context.space_id else "person"
            return (
                await self.target(kind, None, context, validate=False, session=session),
                None,
                None,
            )
        (key, value), *rest = selected.items()
        if rest or not isinstance(value, str) or not value:
            raise SocialError("invalid_target")
        if key in {"person_id", "space_id"}:
            kind = "person" if key == "person_id" else "space"
            return (
                await self.target(kind, value, context, validate=False, session=session),
                None,
                None,
            )
        if key == "conversation_id":
            conversation = await session.get(CanonicalConversationModel, value)
            if conversation is None or not (conversation.space_id or conversation.person_id):
                raise SocialError("target_not_found")
            kind = "space" if conversation.space_id else "person"
            owner = conversation.space_id or conversation.person_id
            return (
                await self.target(kind, owner, context, validate=False, session=session),
                value,
                None,
            )
        if key == "binding_id":
            binding = await session.get(IdentityBindingModel, value)
            if binding is None:
                raise SocialError("binding_unavailable")
            if binding.person_id is None:
                raise SocialError("binding_requires_person")
            person = binding.person_id
            return (
                await self.target("person", person, context, validate=False, session=session),
                None,
                value,
            )
        raise SocialError("invalid_target")

    async def check_target(
        self,
        target: SocialTarget,
        *,
        session: AsyncSession | None = None,
        known_event_id: int | None = None,
    ) -> int | None:
        async with optional_session(self.database, session, write=False) as session:
            if target.kind == "person":
                enabled = await session.scalar(
                    select(current_person_enabled_condition(str(target.id)))
                )
                known_query = select(ChatEventModel.id).where(
                    person_family_condition(ChatEventModel.author_person_id, str(target.id)),
                    ChatEventModel.direction == "inbound",
                    ChatEventModel.author_kind == "person",
                )
                if known_event_id is not None:
                    known_query = known_query.where(ChatEventModel.id == known_event_id)
                known = await session.scalar(known_query.limit(1))
                if not enabled or known is None:
                    raise SocialError("contact_not_allowed")
                return int(known)
            else:
                space = await session.get(CanonicalSpaceModel, str(target.id))
                if space is None or not space.enabled:
                    raise SocialError("space_not_allowed")
                return None

    async def _group_directory(
        self, target: SocialTarget, args: dict[str, Any], context: SocialContext
    ) -> dict[str, Any]:
        async with self.database.read_session() as session:
            selected = args.get("target") or {}
            binding_id = selected.get("binding_id")
            conversation_id = selected.get("conversation_id") or context.conversation_id
            conversation = await session.get(CanonicalConversationModel, conversation_id)
            if (
                binding_id is None
                and conversation is not None
                and conversation.space_id == str(target.id)
            ):
                binding_id = conversation.space_binding_id
            statement = select(SpaceBindingModel).where(
                SpaceBindingModel.space_id == str(target.id)
            )
            if binding_id is not None:
                statement = statement.where(SpaceBindingModel.id == binding_id)
            bindings = list(await session.scalars(statement.order_by(SpaceBindingModel.id)))
            if len(bindings) != 1:
                return {
                    "error": "space_entry_ambiguous" if bindings else "space_entry_unavailable",
                    "bindings": [
                        {
                            "binding_id": row.id,
                            "platform": row.platform,
                            "display_name": row.display_name,
                        }
                        for row in bindings
                    ],
                }
            binding = bindings[0]
            cursor = args.get("cursor")
            if cursor:
                try:
                    cursor = str(UUID(cursor))
                except ValueError as exc:
                    raise SocialError("invalid_cursor") from exc
            limit = int(args.get("limit", 20))
            query = (
                select(AccountModel, AccountSpaceProfileModel.display_name)
                .join(
                    AccountSpaceProfileModel, AccountSpaceProfileModel.account_id == AccountModel.id
                )
                .where(AccountSpaceProfileModel.space_binding_id == binding.id)
                .order_by(AccountSpaceProfileModel.account_id)
                .limit(limit + 1)
            )
            if cursor:
                query = query.where(AccountSpaceProfileModel.account_id > cursor)
            rows = (await session.execute(query)).all()
            page = rows[:limit]
            account_ids = [account.id for account, _ in page]
            assignments = (
                {
                    row.account_id: row
                    for row in await session.scalars(
                        select(AccountAssignmentModel).where(
                            AccountAssignmentModel.account_id.in_(account_ids),
                            AccountAssignmentModel.status != "ended",
                        )
                    )
                }
                if account_ids
                else {}
            )
            items = []
            for account, card in page:
                assignment = assignments.get(account.id)
                items.append(
                    {
                        "account_id": account.id,
                        "reference": f"@{{account:{account.id}}}",
                        "display_name": card or account.display_name or "未识别成员",
                        "assignment_id": assignment.id if assignment else None,
                        "person_id": assignment.person_id if assignment else None,
                        "presence_id": assignment.id
                        if assignment and assignment.kind == "yuki"
                        else None,
                    }
                )
            return {
                "items": items,
                "coverage": "observed",
                "binding_id": binding.id,
                "next_cursor": page[-1][0].id if len(rows) > limit else None,
            }

    @staticmethod
    def _route_payload(route: ResolvedSend) -> dict[str, Any]:
        return {
            "presence_id": route.presence_id,
            "binding_id": route.binding_id,
            "conversation_id": route.conversation_id,
            "platform": route.platform,
            "kind": route.kind,
            "route_generation": route.route_generation,
            "thread_id": route.thread_id,
            "provider_id": route.connection.snapshot.provider,
            "sender_account_id": route.sender_account_id,
            "external_target_id": route.external_target_id,
            "source_event_id": route.source_event_id,
            "local_ledger": "local_ledger" in route.connection.snapshot.capabilities,
        }

    async def _stored_route(self, target: SocialTarget, route: dict[str, Any]) -> ResolvedSend:
        if route["conversation_id"]:
            resolved = await self.router.resolve_send_for_conversation(
                route["conversation_id"], presence_id=route["presence_id"]
            )
            if route.get("kind") in {None, "conversation"}:
                return resolved
            return replace(resolved, kind=route["kind"])
        if target.kind == "person":
            return await self.router.resolve_send_for_binding(
                str(target.id), route["binding_id"], preferred_presence_id=route["presence_id"]
            )
        return await self.router.resolve_send_for_space_binding(
            str(target.id), route["binding_id"], preferred_presence_id=route["presence_id"]
        )

    async def route(self, target: SocialTarget, near: str | None = None) -> ResolvedSend:
        """A person's default route, or their account on ``near``'s platform when it is another."""
        # PresenceRouter may provision a missing route; explicit social operations must not.
        async with self.database.read_session() as session:
            model = PersonActiveRouteModel if target.kind == "person" else SpaceActiveRouteModel
            route = cast(
                PersonActiveRouteModel | SpaceActiveRouteModel | None,
                await session.get(model, str(target.id)),
            )
            if route is None or route.paused:
                raise SocialError("route_paused")
            platforms = set(
                await session.scalars(
                    select(PresenceModel.platform).where(
                        PresenceModel.id.in_((near, route.presence_id))
                    )
                )
            )
        if target.kind == "person" and near is not None and len(platforms) > 1:
            beside = await self.router.resolve_send_beside(str(target.id), near)
            if beside is not None:
                return beside
        result = (
            await self.router.resolve_send_for_person(str(target.id))
            if target.kind == "person"
            else await self.router.resolve_send_for_space(str(target.id))
        )
        async with self.database.read_session() as session:
            binding_model = IdentityBindingModel if target.kind == "person" else SpaceBindingModel
            binding = cast(
                IdentityBindingModel | SpaceBindingModel | None,
                await session.get(binding_model, result.binding_id),
            )
            if binding is None or binding.status != "active":
                raise SocialError("binding_unavailable")
        return result

    async def send_route(
        self, target: SocialTarget, context: SocialContext, binding_id: str | None = None
    ) -> ResolvedSend:
        async with self.database.read_session() as session:
            source = await session.get(CanonicalConversationModel, context.conversation_id)
            event = None
            if context.trigger_event_id:
                event = (
                    await session.execute(
                        select(
                            ChatEventModel.canonical_conversation_id,
                            ChatEventModel.ingress_presence_id,
                        ).where(ChatEventModel.id == context.trigger_event_id)
                    )
                ).first()
                if event is None or event.canonical_conversation_id != context.conversation_id:
                    raise SocialError("invalid_reply_context")
            same_entry = source is not None and (
                source.space_id == str(target.id)
                if target.kind == "space"
                else bool(
                    source.person_id
                    and await same_person_id(session, source.person_id, str(target.id))
                )
            )
        presence_id = (
            context.target_presence_id
            or context.reply_presence_id
            or context.presence_id
            or (event.ingress_presence_id if event is not None else None)
        )
        if (
            source is not None
            and same_entry
            and (binding_id is None or source.identity_binding_id == binding_id)
        ):
            return await self.router.resolve_send_for_conversation(
                source.id,
                source_event_id=context.trigger_event_id or context.caused_by_event_id,
                presence_id=presence_id,
            )
        if binding_id is not None:
            if target.kind != "person":
                raise SocialError("binding_requires_person")
            return await self.router.resolve_send_for_binding(
                str(target.id), binding_id, preferred_presence_id=context.target_presence_id
            )
        return await self.route(target, near=presence_id)

    async def _validate_reply_route(
        self,
        session: AsyncSession,
        context: SocialContext,
        target: SocialTarget,
        route: ResolvedSend,
    ) -> None:
        """Recheck the same internal inbound proof used during reply preparation."""
        if (
            route.kind != "conversation"
            or route.conversation_id != context.conversation_id
            or context.trigger_event_id is None
            or _self_scene(context)
        ):
            return
        event = (
            await session.execute(
                select(
                    ChatEventModel.direction,
                    ChatEventModel.canonical_conversation_id,
                    ChatEventModel.ingress_presence_id,
                    ChatEventModel.scope_type,
                    ChatEventModel.sender_user_id,
                    ChatEventModel.group_id,
                    ChatEventModel.author_kind,
                    ChatEventModel.author_person_id,
                    ChatEventModel.suppression_status,
                    CanonicalConversationModel.kind.label("conversation_kind"),
                    CanonicalConversationModel.person_id,
                    CanonicalConversationModel.space_id,
                )
                .join(
                    CanonicalConversationModel,
                    CanonicalConversationModel.id == ChatEventModel.canonical_conversation_id,
                )
                .where(ChatEventModel.id == context.trigger_event_id)
            )
        ).one_or_none()
        if (
            event is None
            or event.direction != "inbound"
            or event.suppression_status != "keeper"
            or event.canonical_conversation_id != context.conversation_id
            or event.ingress_presence_id != route.presence_id
            or event.scope_type != ("private" if target.kind == "person" else "group")
            or event.conversation_kind != ("private" if target.kind == "person" else "space")
            or (target.kind == "space" and event.space_id != str(target.id))
            or (
                target.kind == "person"
                and (
                    not event.person_id
                    or not await same_person_id(session, event.person_id, str(target.id))
                )
            )
            or (
                target.kind == "person"
                and (
                    event.author_kind != "person"
                    or not event.author_person_id
                    or not await same_person_id(session, event.author_person_id, str(target.id))
                )
            )
        ):
            raise SocialError("invalid_reply_context")

    async def reply_reference(
        self, event_id: int, target: SocialTarget, route: ResolvedSend, context: SocialContext
    ) -> str | None:
        async with self.database.read_session() as session:
            event = await session.get(ChatEventModel, event_id)
        if (
            event is None
            or event.event_kind != "message"
            or event.suppression_status != "keeper"
            or event.canonical_conversation_id
            != (
                context.delivery_choice.conversation
                if context.delivery_choice and context.delivery_choice.conversation
                else context.conversation_id
            )
            or (
                route.conversation_id is not None
                and event.canonical_conversation_id != route.conversation_id
            )
            or event.scope_type != ("group" if target.kind == "space" else "private")
        ):
            raise SocialError("reply_event_unavailable")
        async with self.database.read_session() as session:
            presence = await session.get(PresenceModel, event.ingress_presence_id)
            sender = await session.get(PresenceModel, route.presence_id)
        if event.native_message_id is None or presence is None or sender is None:
            return None
        codec = self.router.operations(route).native_reference_namespace
        destination = (
            ConversationScope.private(
                route.sender_account_id,
                route.external_target_id,
                platform=route.platform,
                presence_id=route.presence_id,
                conversation_id=route.conversation_id,
            )
            if target.kind == "person"
            else ConversationScope.group(
                route.sender_account_id,
                route.external_target_id,
                platform=route.platform,
                presence_id=route.presence_id,
                conversation_id=route.conversation_id,
                thread_id=route.thread_id,
            )
        )
        namespace = codec(
            account_id=presence.account_id,
            scope=replace(_event_record(event).scope, platform=presence.platform),
        )
        if namespace is None or namespace != codec(account_id=sender.account_id, scope=destination):
            return None
        return event.native_message_id

    def _connection_changed(self, route: ResolvedSend) -> bool:
        try:
            self.router.validate_prepared_connection(route)
        except RouteSendError:
            return True
        return False

    async def _send_message_sequence(  # noqa: C901, PLR0912
        self,
        args: dict[str, Any],
        context: SocialContext,
        target: SocialTarget,
        route: ResolvedSend,
        message: TransportMessage,
        ledger: tuple[dict[str, Any], ...],
        prior: SocialReceipt | None,
        known_event_id: int | None,
    ) -> dict[str, Any]:
        """Plan protocol parts before dispatch; every actual send owns its receipt."""
        snapshot = context.runtime_snapshot
        if snapshot is None:
            snapshot = await self.runtime_config.snapshot()
        if (
            prior is not None
            and prior.prepared
            and ("parts" in prior.prepared or "message" in prior.prepared)
        ):
            planned = tuple(
                prepared_transport(value, message.media)
                for value in _prepared_parts(prior.prepared)
            )
        else:
            layout = tuple(
                part
                for item in separate_image(message)
                for part in (
                    OutboundMessageSplitter.render_message(item, runtime=snapshot)
                    if item.media is None and item.text
                    else (item,)
                )
            )
            operations = self.router.operations(route)
            planned = tuple(part for item in layout for part in operations.plan_send(item))
        # Re-project the native reference from the trusted internal relation even
        # when the original PREPARED plan encoded an old synthetic reference.
        planned = tuple(
            replace(
                part,
                reply_reference=message.reply_reference
                if part.reply_reference is not None
                else None,
            )
            for part in planned
        )
        illustration: dict[str, Any] | None = None

        def arguments(part: TransportMessage, index: int) -> dict[str, Any]:
            value = dict(args, text=part.text)
            if part.media is None:
                for field in ("file", "as_file", "sticker"):
                    value.pop(field, None)
            if index != 0:
                value.pop("reply_to", None)
            return value

        def segments(part: TransportMessage) -> tuple[dict[str, Any], ...]:
            result = []
            for item in ledger:
                if item["type"] == "text":
                    if part.text:
                        result.append({"type": "text", "data": {"text": part.text}})
                elif item["type"] == "mention":
                    continue
                elif item["type"] not in {"image", "file"} or part.media is not None:
                    result.append(item)
            result.extend(
                {
                    "type": "mention",
                    "data": {
                        **asdict(item),
                        "source": {
                            "platform": route.platform,
                            "external_account_id": item.external_id,
                        },
                    },
                }
                for item in part.mentions
            )
            return tuple(result)

        async def send(
            part: TransportMessage, part_context: SocialContext, payload: dict[str, Any]
        ) -> dict[str, Any]:
            nonlocal illustration
            content = part.text
            if not content and part.media is not None and part.media.kind == "file":
                content = f"[文件: {part.media.filename}]"
            elif (
                not content
                and part.media is not None
                and part_context.deferred_emoji_id is not None
            ):
                summary = next(
                    (
                        item["data"].get("summary", "表情")
                        for item in ledger
                        if item["type"] == "image"
                    ),
                    "表情",
                )
                content = f"[表情: {summary}]" if summary != "表情" else "[表情]"
            result = await self._effect(
                "send_message",
                payload,
                part_context,
                target,
                route,
                "send",
                {"message": part},
                content=content,
                ledger_segments=segments(part),
                known_event_id=known_event_id,
                emoji_request=(args, context) if args.get("sticker") else None,
            )
            if "emoji" in result:
                illustration = result["emoji"]
            return result

        if len(planned) == 1 and (prior is None or prior.action == "send_message"):
            return await send(planned[0], context, args)
        if (
            prior is not None
            and prior.action == "send_message"
            and prior.status is not OperationStatus.PREPARED
            and not self._resumable_local(prior)
        ):
            # An original direct receipt cannot acquire a different physical plan.
            return await self._receipt_result(prior, context)
        from yuki.runtime.effect_outcomes import current_result_capture

        capture = current_result_capture.get()
        if capture is not None and not (capture.work_id and capture.effect_key):
            capture = None
        part_arguments = tuple(arguments(part, index) for index, part in enumerate(planned))
        parent, dispatch = await self.receipts.prepare_sequence(
            before_delivery=context.before_delivery,
            source_turn_id=context.turn_id,
            tool_call_id=context.call_id,
            source_conversation_id=context.conversation_id,
            target=target,
            payload=args,
            parts=part_arguments,
            prepared={
                "message": transport_payload(message),
                "parts": [transport_payload(part) for part in planned],
                "route": self._route_payload(route),
                "artifact": _attachment_snapshot(ledger),
            },
            work_effect=capture if context.parent_operation_id is None else None,
            choice=context.delivery_choice,
        )
        if dispatch and parent.operation_id not in self._dispatching:
            from yuki.runtime.work_activation import current_work_control
            from yuki.runtime.work_repository import WorkConflict, encode_json
            from yuki.social.delivery_source import capture_source

            prefix = sequence_prefix(context.call_id)
            self._dispatching[parent.operation_id] = False
            index = 0
            complete = False
            try:
                source = await capture_source(self.database, context)
                source["reply_to_event_id"] = args.get("reply_to")
                control = current_work_control.get()
                tail: tuple[tuple[str, str, str], ...] = ()
                if control is not None and control.current is not None:
                    tail = tuple(
                        (
                            parent.part_ids[i],
                            "artifact" if planned[i].media else "message",
                            encode_json(
                                {
                                    "target": target.model_dump(mode="json"),
                                    "arguments": part_arguments[i],
                                }
                            ),
                        )
                        for i in range(1, len(planned))
                    )
                for index, part in enumerate(planned):
                    if index:
                        await self._part_delay(snapshot)
                    part_context = replace(
                        context,
                        call_id=f"{prefix}{index}",
                        sequence_part_index=index,
                        parent_operation_id=parent.operation_id,
                        dispatch_source=source,
                        reservation_tail=tail if index == 0 else (),
                    )
                    result = await send(part, part_context, part_arguments[index])
                    if result.get("status") != OperationStatus.SUCCEEDED.value:
                        break
                else:
                    complete = True
            except Exception as exc:
                # A lost connection is not a rejection. Only a still-unclaimed
                # position can be stopped; a confirmed prefix remains confirmed.
                disconnected = (
                    index and isinstance(exc, RouteSendError) and self._connection_changed(route)
                )
                if (
                    not disconnected
                    and not isinstance(exc, WorkConflict)
                    and (index or isinstance(exc, (SocialError, RouteSendError, PermissionError)))
                ):
                    await self.receipts.stop_sequence(
                        parent.operation_id, type(exc).__name__, index=index
                    )
                if not index:
                    raise
                logging.getLogger(__name__).warning(
                    "social_sequence_preflight_failed category=%s", type(exc).__name__
                )
            finally:
                del self._dispatching[parent.operation_id]
                if args.get("sticker"):
                    self.emoji_delivery.wake()
                # Cancellation at a delay or in a commit can leave a live tail.
                # A new connection may already be ready by this point.
                if not complete:
                    self.wake_deliveries()
        result = await self._sequence_result(parent, context)
        if illustration is not None:
            result["emoji"] = illustration
        return result

    async def _sequence_result(
        self, parent: SocialReceipt, context: SocialContext
    ) -> dict[str, Any]:
        async with self.database.read_session() as session:
            result = await self.receipts.delivery_facts(
                session,
                parent.operation_id,
                conversation_id=context.conversation_id,
                tool_call_id=context.call_id,
                planned_file_parts=None,
                origin=context.origin,
                caused_by_event_id=context.caused_by_event_id,
                relay_event_id=context.trigger_event_id,
            )
        assert result is not None
        if parent.prepared is not None:
            accounts = _mentioned_accounts(
                parent.prepared["parts"][index]
                for index, part in enumerate(result["parts"])
                if part["status"] == OperationStatus.SUCCEEDED.value
            )
            if accounts:
                result["mentioned_accounts"] = accounts
        if result["status"] != "succeeded":
            last: dict[str, Any] = next(
                (part for part in result["parts"] if part["status"] != "succeeded"), {}
            )
            result["error"] = last.get("error_category") or (
                "delivery_uncertain" if result["status"] == "uncertain" else "delivery_failed"
            )
        return result

    async def group_members(self, args: dict[str, Any], context: SocialContext) -> dict[str, Any]:
        """Current member directory of one Space entry, for Main and plugin readers alike."""
        from yuki.social.source_keys import social_call_key

        context = replace(context, call_id=social_call_key(context.call_id))
        await self._validate_self_context(context)
        await self._validate_person_context(context)
        selected = args.get("target") or {}
        if len(selected) > 1:
            raise SocialError("invalid_target")
        space_id = selected.get("space_id")
        if selected.get("binding_id") or selected.get("conversation_id"):
            async with self.database.read_session() as session:
                owner = (
                    await session.get(SpaceBindingModel, selected["binding_id"])
                    if selected.get("binding_id")
                    else await session.get(CanonicalConversationModel, selected["conversation_id"])
                )
            space_id = owner.space_id if owner is not None else None
            if not space_id:
                raise SocialError("group_target_required")
        elif selected and space_id is None:
            raise SocialError("group_target_required")
        with model_detail("social_preparation"):
            target = await self.target("space", space_id, context, validate=False)
        return await self._group_directory(target, args, context)

    async def execute(
        self, name: str, args: dict[str, Any], context: SocialContext
    ) -> dict[str, Any]:
        while True:
            try:
                with ExitStack() as resources:
                    return await self._execute(name, args, context, resources)
            except MoveChanged:
                # The plan transaction rolled back. Resolve the new destination
                # outside the writer without changing the original operation.
                continue

    async def _default_choice(
        self, args: dict[str, Any], context: SocialContext
    ) -> DeliveryChoice | None:
        from yuki.runtime.effect_outcomes import current_result_capture

        capture = current_result_capture.get()
        selection = args.get("target") or {}
        if (
            not capture
            or not capture.work_id
            or not capture.effect_key
            or context.space_id
            or context.parent_operation_id
            or context.deferred_emoji_id
            or not isinstance(selection, dict)
            or selection.keys() - {"person_id"}
        ):
            return None
        recipient = selection.get("person_id") or context.person_refs.get("current_speaker")
        if not recipient:
            return None
        async with self.database.read_session() as session:
            return await delivery_choice(session, capture.work_id, capture.effect_key, recipient)

    def _open_attachment(
        self,
        resources: ExitStack,
        artifact_id: str,
        *,
        original: dict[str, Any] | None = None,
        as_file: bool = False,
        emoji: bool = False,
        mime_type: str | None = None,
    ) -> tuple[dict[str, Any], TransportMedia]:
        """Run in media_io. Hand the same pinned descriptor to the planned send."""
        from yuki.services.native_media import image_extension

        meta, stream = self.workspace_service.store.open_verified_blob(artifact_id)
        resources.callback(stream.close)
        if original is not None:
            if (
                not meta["immutable"]
                or meta["sha256"] != original["version"]
                or artifact_id != original["artifact_id"]
            ):
                raise SocialError("delivery_attachment_changed")
            kind, name = original["attachment_kind"], original["filename"]
        else:
            if not meta["immutable"]:
                raise SocialError("artifact_not_immutable")
            image = emoji or (not as_file and image_extension(stream.read(16)) is not None)
            stream.seek(0)
            kind, name = ("image" if image else "file"), meta["name"]
        return meta, TransportMedia(
            kind,
            stream,
            name,
            mime_type or meta.get("mime_type") or "application/octet-stream",
            emoji,
            verified=(os.fstat(stream.fileno()), meta["sha256"]),
        )

    async def _execute(  # noqa: C901, PLR0912
        self, name: str, args: dict[str, Any], context: SocialContext, resources: ExitStack
    ) -> dict[str, Any]:
        from yuki.social.source_keys import social_call_key

        if name == "get_members":
            return await self.group_members(args, context)
        context = replace(context, call_id=social_call_key(context.call_id))
        if name == "send":
            with model_detail("social_preparation"):
                args, message = self._canonical_send_arguments(args)
                prior = await self.receipts.find(context.turn_id, context.call_id)
                replay = await self._replay_receipt(args, context, prior)
                if replay is not None:
                    if message.sticker is not None:
                        illustration = await self._replay_emoji(args, context)
                        if illustration is not None:
                            replay["emoji"] = illustration
                    return replay
                if message.sticker is not None:
                    illustration = await self._replay_emoji(args, context)
                    if illustration is not None and not message.text.strip():
                        return {
                            "status": "unknown"
                            if illustration["status"] == "unknown"
                            else "accepted",
                            "emoji": illustration,
                        }
                await self._validate_person_context(context)
                if prior is None:
                    location = await self._default_choice(args, context)
                    if location is not None:
                        context = replace(context, delivery_choice=location)
                    if location is None or location.conversation is None:
                        choice = await self._binding_choice(args, context)
                        if choice is not None:
                            return choice
        await self._validate_self_context(context)
        if name not in {"send", "read_chat"}:
            await self._validate_person_context(context)
        if name == "read_chat":
            from yuki.social.history import read_history

            return await read_history(self.database, args, context, router=self.router)
        if name == "find_contacts":
            from yuki.social.contacts import read_contacts

            return await read_contacts(self, args, context)
        if name == "interact":
            from yuki.social.interactions import interact

            return await interact(self, args, context)
        if name == "recall_message":
            return await self._recall(args, context)
        if name != "send":
            raise SocialError("unknown_tool")
        selected = args.get("target") or {}
        if not isinstance(selected, dict):
            raise SocialError("invalid_target")
        with model_detail("social_preparation"):
            async with self.database.read_session() as reader:
                target, selected_entry, selected_binding = await self.send_target(
                    selected, context, reader
                )
                if selected and context.origin == "plugin_background":
                    await self.require_notification_recipient(
                        reader, context, target.kind, str(target.id)
                    )
                known_event_id = await self.check_target(target, session=reader)
            if context.delivery_choice is not None and context.delivery_choice.conversation:
                selected_entry = context.delivery_choice.conversation
            original_route = (
                prior.prepared.get("route") if prior is not None and prior.prepared else None
            )
            if original_route is not None:
                route = await self._stored_route(target, original_route)
            elif selected_entry:
                route = await self.router.resolve_send_for_conversation(
                    selected_entry, presence_id=context.target_presence_id
                )
                async with self.database.read_session() as reader:
                    selected_conversation = await reader.get(
                        CanonicalConversationModel, selected_entry
                    )
                    belongs = selected_conversation is not None and (
                        selected_conversation.space_id == str(target.id)
                        if target.kind == "space"
                        else bool(
                            selected_conversation.person_id
                            and await same_person_id(
                                reader, selected_conversation.person_id, str(target.id)
                            )
                        )
                    )
                    if not belongs:
                        raise SocialError("target_entry_mismatch")
            else:
                route = await self.send_route(target, context, selected_binding)
            operations = self.router.operations(route)
            if prior is not None and prior.prepared is not None:
                from yuki.social.content import PreparedContent

                prepared = PreparedContent(
                    prepared_transport(
                        prior.prepared.get("message") or _prepared_parts(prior.prepared)[0]
                    )
                )
            elif context.prepared_content is None and "@" not in message.text:
                from yuki.social.content import PreparedContent

                prepared = PreparedContent(TransportMessage(text=message.text))
            elif context.prepared_content is not None:
                from yuki.social.content import PreparedContent

                prepared = PreparedContent(prepared_transport(context.prepared_content))
            else:
                async with self.database.read_session() as reader:
                    prepared = await prepare_for_entry(
                        reader,
                        message.text,
                        platform=route.platform,
                        space_binding_id=route.binding_id if target.kind == "space" else None,
                        participant_assignment_ids=(route.binding_id, route.presence_id),
                        sender_external_id=route.sender_account_id,
                        conversation_id=route.conversation_id,
                        operations=operations,
                    )
            mentions = prepared.message.mentions
            deferred_only = message.sticker is not None and not prepared.message.text.strip()
            ledger: list[dict[str, Any]] = []
            for mention in mentions:
                data = asdict(mention)
                data["source"] = {
                    "platform": route.platform,
                    "external_account_id": mention.external_id,
                }
                ledger.append({"type": "mention", "data": data})
            reference = None
            if args.get("reply_to") is not None:
                reference = await self.reply_reference(args["reply_to"], target, route, context)
            if message.text:
                ledger.append({"type": "text", "data": {"text": prepared.message.text}})
            media = None
            content = message.text
            emoji_source = None
            emoji_error = None
            if deferred_only:
                try:
                    emoji_source = await self.emoji_delivery.source(context, route)
                except Exception as exc:  # noqa: BLE001
                    emoji_error = str(exc) if isinstance(exc, SocialError) else type(exc).__name__
                if emoji_source is not None:
                    emoji_source["reply_to_event_id"] = args.get("reply_to")
                illustration = await self._admit_emoji(
                    args, context, target, emoji_source, emoji_error
                )
                return {
                    "status": illustration["status"]
                    if illustration["status"] in {"accepted", "unknown"}
                    else "failed",
                    "emoji": illustration,
                }
            artifact_id = message.file.artifact_id if message.file is not None else None
            if message.file is not None and message.file.path is not None:
                published = await self._path_artifact(message, args, context, target, prior)
                if published.get("error"):
                    return {
                        **published,
                        "status": "uncertain" if published.get("uncertain") else "failed",
                        "target": target.model_dump(mode="json"),
                    }
                artifact_id = UUID(published["artifact_id"])
            if artifact_id is not None:
                metadata, media = await media_io(
                    lambda: self._open_attachment(
                        resources,
                        str(artifact_id),
                        original=(prior.prepared or {}).get("artifact") if prior else None,
                        as_file=message.as_file,
                        emoji=context.deferred_emoji_id is not None,
                        mime_type=(context.media_metadata or {}).get("mime_type"),
                    )
                )
                ledger.append(
                    {
                        "type": media.kind,
                        "data": {
                            "artifact_id": str(artifact_id),
                            "name": media.filename,
                            "filename": media.filename,
                            "version": metadata["sha256"],
                            "size": metadata["size"],
                        },
                    }
                )
                if context.deferred_emoji_id is not None:
                    selected = context.media_metadata or {}
                    tags = "、".join(selected.get("tags", ()))
                    ledger[-1]["data"].update(
                        emoji_id=selected.get("id", ""),
                        summary=tags or "表情",
                        tags=list(selected.get("tags", ())),
                        is_sticker=True,
                        mime_type=media.mime_type,
                        animated=selected.get("animated", False),
                    )
                    content = f"[表情: {tags}]" if tags else "[表情]"
                else:
                    content = content or f"[文件: {media.filename}]"
            transport = TransportMessage(prepared.message.text, mentions, reference, media)
        receipt = await self._send_message_sequence(
            args, context, target, route, transport, tuple(ledger), prior, known_event_id
        )
        if prepared.unresolved:
            receipt["unresolved_mentions"] = list(prepared.unresolved)
        if message.sticker is not None:
            receipt.setdefault(
                "emoji", {"status": "not_accepted", "error": "emoji_delivery_unavailable"}
            )
        return receipt

    async def _admit_emoji(
        self,
        args: dict[str, Any],
        context: SocialContext,
        target: SocialTarget,
        source: dict[str, Any] | None,
        error: str | None,
    ) -> dict[str, Any]:
        if source is not None:
            committed_id = None
            try:
                prepared = self.emoji_delivery.prepare_admission(args, context, target, source)
                if context.delivery_choice is None and context.before_delivery is None:
                    # Keep ordinary intent commits and their acknowledgement with the owner.
                    receipt = await self.emoji_delivery.admit(prepared=prepared)
                else:
                    async with self.database.immediate_session() as writer:
                        await check_new_plan(
                            writer, context.delivery_choice, context.before_delivery
                        )
                        receipt = await self.emoji_delivery.admit(prepared=prepared, session=writer)
                committed_id = receipt["intent_id"]
                return receipt
            except (MoveChanged, TurnSupersededError):
                raise
            except Exception as exc:  # noqa: BLE001
                from yuki.persistence.database import write_failure_committed, write_failure_phase

                phase = write_failure_phase(exc)
                if isinstance(exc, SQLAlchemyError) or phase is not None:
                    committed = write_failure_committed(exc)
                    return {
                        "status": "not_accepted" if committed is False else "unknown",
                        "error": "emoji_admission_unconfirmed",
                        **(
                            {"mutation_committed": committed, "database_write_phase": phase}
                            if phase is not None
                            else {}
                        ),
                    }
                error = str(exc) if isinstance(exc, SocialError) else type(exc).__name__
                logging.getLogger(__name__).warning(
                    "social_emoji_admission_failed category=%s", error
                )
            finally:
                self.emoji_delivery.wake(committed_id)
        return {"status": "not_accepted", "error": error or "emoji_delivery_unavailable"}

    async def _replay_emoji(
        self, args: dict[str, Any], context: SocialContext
    ) -> dict[str, Any] | None:
        try:
            return await self.emoji_delivery.replay(args, context)
        except SQLAlchemyError:
            return {"status": "unknown", "error": "emoji_projection_unavailable"}

    @asynccontextmanager
    async def _claim_writer(
        self,
        conversation_id: str,
        work_id: str | None,
        control: WorkControl | None,
    ) -> AsyncIterator[AsyncSession]:
        """The claim, not plan preparation, authorizes the native send.

        A change to shared history can race with preparation. Recheck only
        changed sources outside the writer, then claim under that revision.
        """
        from yuki.runtime.work_repository import TERMINAL, WorkConflict
        from yuki.runtime.work_schema_v1 import work

        while True:
            async with self.database.immediate_session() as session:
                if work_id is None:
                    yield session
                    return
                revision = await session.scalar(
                    select(CanonicalConversationModel.prompt_source_revision)
                    .join(work, work.c.conversation_id == CanonicalConversationModel.id)
                    .where(
                        work.c.id == work_id,
                        work.c.conversation_id == conversation_id,
                        work.c.state.not_in(TERMINAL),
                        work.c.generation == CanonicalConversationModel.generation,
                    )
                )
                if revision is None:
                    raise WorkConflict("social_work_dispatch_obsolete")
                active = control.session if control is not None else None
                if not active or not active.source_guard or active.source_revision == revision:
                    yield session
                    return
            if not await active.source_guard.check(control):
                raise WorkConflict("social_work_dispatch_obsolete")

    async def _effect(  # noqa: C901, PLR0912
        self,
        name: str,
        args: dict[str, Any],
        context: SocialContext,
        target: SocialTarget,
        route: ResolvedSend,
        action: str,
        params: dict[str, Any],
        *,
        content: str | None = None,
        ledger_segments: tuple[dict[str, Any], ...] | None = None,
        known_event_id: int | None = None,
        emoji_request: tuple[dict[str, Any], SocialContext] | None = None,
    ) -> dict[str, Any]:
        from yuki.runtime.effect_outcomes import current_result_capture

        capture = current_result_capture.get()
        if capture is not None and not (capture.work_id and capture.effect_key):
            capture = None
        with model_detail("social_preparation"):
            receipt = context.original_part or await self.receipts.prepare(
                before_delivery=context.before_delivery
                if context.parent_operation_id is None
                else None,
                source_turn_id=context.turn_id,
                tool_call_id=context.call_id,
                source_conversation_id=context.conversation_id,
                action=name,
                target=target,
                payload=args,
                work_effect=capture if context.parent_operation_id is None else None,
                choice=context.delivery_choice if context.parent_operation_id is None else None,
                prepared={
                    "parts": [transport_payload(params["message"])],
                    "route": self._route_payload(route),
                    "artifact": _attachment_snapshot(ledger_segments or ()),
                }
                if action == "send"
                else {"route": self._route_payload(route), "interaction": params["interaction"]}
                if action == "interact"
                else None,
            )
        if action == "send" and receipt.prepared is not None:
            projected = prepared_transport(
                _prepared_parts(receipt.prepared)[0], params["message"].media
            )
            params = {
                "message": replace(projected, reply_reference=params["message"].reply_reference)
            }
        local = action == "send" and "local_ledger" in route.connection.snapshot.capabilities
        original_route = (receipt.prepared or {}).get("route")
        if original_route is not None and (
            original_route.get("provider_id") != route.connection.snapshot.provider
            or original_route.get("local_ledger") != local
            or original_route.get("presence_id") != route.presence_id
        ):
            raise SocialError("prepared_route_changed")
        resume_local = local and self._resumable_local(receipt)
        if receipt.status is not OperationStatus.PREPARED and not resume_local:
            await self._record_work_delivery(receipt)
            return await self._receipt_result(receipt, context)
        if target.kind == "person" and known_event_id is None:
            known_event_id = await self.check_target(target)
        from yuki.runtime.delivery_intents import reserve
        from yuki.runtime.work_activation import current_work_control
        from yuki.runtime.work_repository import encode_json

        work_control = current_work_control.get()
        illustration: dict[str, Any] | None = None
        reservation = (
            encode_json({"target": target.model_dump(mode="json"), "arguments": args})
            if work_control is not None and name.startswith("send_") and name != "send_file_caption"
            else None
        )
        prepared_emoji = None
        if emoji_request is not None and context.sequence_part_index in {None, 0}:
            emoji_arguments, emoji_context = emoji_request
            source = await self.emoji_delivery.source(emoji_context, route)
            source["after_operation_id"] = context.parent_operation_id or receipt.operation_id
            prepared_emoji = self.emoji_delivery.prepare_admission(
                emoji_arguments, emoji_context, target, source
            )
        prepared_append = None
        if local:
            from yuki.persistence.scoped_event_uow import prepare_append

            prepared_append = await prepare_append(content or "", segments=ledger_segments or ())
        dispatch_source = context.dispatch_source
        source_json = None
        if dispatch_source is not None and context.sequence_part_index == 0:
            source_json = encode_json(dispatch_source)
        elif action == "send" and not local and context.parent_operation_id is None:
            # A direct send can require a late physical ACK, never a successor.
            # Keep only the references needed to settle it, without an extra read.
            source_json = encode_json(
                {
                    "context": {
                        "turn_id": context.turn_id,
                        "call_id": context.call_id,
                        "conversation_id": context.conversation_id,
                        "origin": context.origin,
                        "trigger_event_id": context.trigger_event_id,
                        "caused_by_event_id": context.caused_by_event_id,
                    },
                    "actor_person_id": getattr(context.actor, "person_id", None),
                    "reply_to_event_id": args.get("reply_to"),
                    "work_id": work_control.current["id"]
                    if work_control is not None and work_control.current is not None
                    else None,
                    "effect_key": capture.effect_key if capture is not None else None,
                }
            )
        # Probes and preparation never serialize unrelated social operations.
        # The durable prepared -> executing CAS is the sole dispatch owner.
        claimed = False
        try:
            with model_detail("social_claim"):
                async with self._claim_writer(
                    context.conversation_id, capture.work_id if capture else None, work_control
                ) as session:
                    await self._validate_person_context(context, session=session)
                    if dispatch_source is not None:
                        from yuki.social.delivery_source import validate_delivery

                        await validate_delivery(
                            session,
                            dispatch_source,
                            receipt.operation_id,
                            resume=context.original_part is not None,
                        )
                    if context.deferred_emoji_id is not None:
                        await self.emoji_delivery.validate_claim(
                            session, context.deferred_emoji_id, target, route
                        )
                    if context.origin == "plugin_background":
                        await self.require_notification_recipient(
                            session, context, target.kind, str(target.id)
                        )
                    if capture is not None and work_control is not None and reservation is None:
                        await work_control.repository._assert_lease(session, work_control.lease)
                    await self._validate_self_context(context, session=session)
                    await self.check_target(
                        target,
                        session=session,
                        known_event_id=known_event_id,
                    )
                    await self.router.validate_prepared_send(
                        session,
                        route,
                        target_kind=target.kind,
                        target_id=str(target.id),
                    )
                    await self._validate_reply_route(session, context, target, route)
                    if action == "interact":
                        from yuki.social.interactions import validate_subject

                        await validate_subject(session, route, params)
                    readers = []
                    if (
                        reservation is not None
                        and work_control is not None
                        and work_control.current
                    ):
                        readers = await work_readers(session, work_control.current["id"])
                    recipient = (
                        await session.scalar(select(person_root_id(str(target.id))))
                        if local and target.kind == "person"
                        else None
                    )
                    if prepared_emoji is not None:
                        illustration = await self.emoji_delivery.admit(
                            prepared=prepared_emoji, session=session
                        )
                    claimed = await self.receipts.claim(
                        receipt.operation_id,
                        presence_id=route.presence_id,
                        session=session,
                        expected_payload_hash=receipt.payload_hash,
                        parent_operation_id=context.parent_operation_id
                        if context.sequence_part_index is not None
                        else None,
                        sequence_part_index=context.sequence_part_index,
                        resume_local=resume_local,
                        dispatch_source=source_json,
                    )
                    if claimed:
                        if reservation is not None and work_control is not None:
                            await reserve(
                                work_control,
                                receipt.operation_id,
                                "artifact" if params["message"].media is not None else "message",
                                reservation,
                                tail=context.reservation_tail,
                                session=session,
                            )
                        self.router.validate_prepared_connection(route)
                        if action == "send":
                            mark_works(session, readers)
                            commit_hints.mark_change(
                                session, "delivery", conversation=context.conversation_id
                            )
                            if prepared_emoji is None and context.original_part is None:
                                commit_hints.scope_commit(session)
                        if local:
                            from yuki.social.confirmed_content import content_sources_retained

                            kept = await content_sources_retained(
                                session,
                                conversation_id=context.conversation_id,
                                target=target,
                                event_ids=(
                                    context.trigger_event_id,
                                    context.caused_by_event_id,
                                    args.get("reply_to"),
                                ),
                                person_id=getattr(context.actor, "person_id", None),
                            )
                            if not kept:
                                raise SocialError("content_not_retained")
                            appended = await self._append_delivery(
                                session,
                                route,
                                target,
                                context,
                                params,
                                content=content or "",
                                segments=ledger_segments or (),
                                reference=None,
                                reply_to_event_id=args.get("reply_to"),
                                prepared=prepared_append,
                            )
                            if recipient is not None:
                                commit_hints.mark_conversation_change(
                                    session, appended.scope.id, people={recipient}
                                )
                            settlement = await self.receipts.finish(
                                receipt.operation_id,
                                status=OperationStatus.SUCCEEDED,
                                event_id=appended.event.id,
                                session=session,
                            )
                            await self._record_work_delivery(
                                settlement.receipt,
                                session=session,
                                source=context.dispatch_source
                                if context.original_part is not None
                                else None,
                            )
        except BaseException as exc:
            if local and isinstance(exc, Exception):
                try:
                    current = await self.receipts.get(receipt.operation_id)
                except Exception as probe:  # noqa: BLE001
                    exc.add_note(f"local publication lookup failed: {type(probe).__name__}")
                else:
                    if current.status is OperationStatus.SUCCEEDED:
                        result = await self._receipt_result(current, context)
                        if illustration is not None:
                            result["emoji"] = illustration
                        return result
            # The native call has not been entered. A committed remote claim is
            # definitely unattempted; local success is already atomic with its event.
            if not local and claimed and write_failure_committed(exc) is True:
                try:
                    current = await self.receipts.get(receipt.operation_id)
                    if current.status is OperationStatus.EXECUTING:
                        async with self.database.immediate_session() as session:
                            settled = await self.receipts.finish(
                                receipt.operation_id,
                                status=OperationStatus.FAILED,
                                error_category="dispatch_not_entered",
                                session=session,
                            )
                            await self._record_work_delivery(
                                settled.receipt,
                                session=session,
                                source=context.dispatch_source
                                if context.original_part is not None
                                else None,
                            )
                except Exception as cleanup:  # noqa: BLE001
                    exc.add_note(
                        f"unattempted social settlement deferred: {type(cleanup).__name__}"
                    )
            raise
        finally:
            if prepared_emoji is not None:
                self.emoji_delivery.wake()
        if not claimed:
            current = await self.receipts.get(receipt.operation_id)
            await self._record_work_delivery(current)
            return await self._receipt_result(current, context)
        if local:
            await record_confirmed_delivery(receipt.operation_id, appended.event.id)
            result = await self._receipt_result(settlement.result(), context)
            if illustration is not None:
                result["emoji"] = illustration
            return result
        try:
            completed = await self._dispatch_claimed(
                receipt.operation_id,
                route,
                action,
                params,
                target=target,
                context=context,
                content=content,
                ledger_segments=ledger_segments,
                reply_to_event_id=args.get("reply_to") if action == "send" else None,
                destination_kind=target.kind,
            )
        finally:
            if emoji_request is not None:
                self.emoji_delivery.wake()
        result = await self._receipt_result(completed, context)
        if illustration is not None:
            result["emoji"] = illustration
        return result

    @staticmethod
    def _resumable_local(receipt: SocialReceipt) -> bool:
        """An original local prepared effect cannot have issued a native call."""
        route = (receipt.prepared or {}).get("route", {})
        return (
            receipt.status is OperationStatus.EXECUTING
            and route.get("local_ledger") is True
            and bool(route.get("provider_id"))
            and bool(route.get("binding_id"))
            and route.get("presence_id") == receipt.presence_id
            and receipt.event_id is None
            and receipt.original_event_id is None
            and receipt.platform_reference is None
            and bool((receipt.prepared or {}).get("parts"))
        )

    async def _append_delivery(
        self,
        session: AsyncSession,
        route: ResolvedSend | OriginalEntry,
        target: SocialTarget,
        context: SocialContext,
        params: dict[str, Any],
        *,
        content: str,
        segments: tuple[dict[str, Any], ...],
        reference: str | None,
        reply_to_event_id: int | None,
        prepared: ScopedEventPreparation | None,
    ) -> ScopedAppendResult:
        scope = (
            ConversationScope.private(
                route.sender_account_id,
                route.external_target_id,
                platform=route.platform,
                presence_id=route.presence_id,
                conversation_id=route.conversation_id,
            )
            if target.kind == "person"
            else ConversationScope.group(
                route.sender_account_id,
                route.external_target_id,
                platform=route.platform,
                presence_id=route.presence_id,
                conversation_id=route.conversation_id,
                thread_id=route.thread_id,
            )
        )
        return await self.writer.append(
            scope=scope,
            origin_key=reference,
            native_message_id=reference,
            sender_user_id=route.sender_account_id,
            direction="outbound",
            content=content,
            prepared=prepared,
            segments=segments,
            origin=context.origin,
            caused_by_event_id=relay_cause(context, route.conversation_id),
            source_event_id=context.trigger_event_id or context.caused_by_event_id,
            reply_to_message_id=params["message"].reply_reference if "message" in params else None,
            reply_to_event_id=reply_to_event_id,
            session=session,
            identity_binding_id=route.binding_id if target.kind == "person" else None,
            space_binding_id=route.binding_id if target.kind == "space" else None,
        )

    async def _dispatch_claimed(  # noqa: C901, PLR0912
        self,
        operation_id: str,
        route: ResolvedSend,
        action: str,
        params: dict[str, Any],
        *,
        target: SocialTarget,
        context: SocialContext,
        content: str | None,
        ledger_segments: tuple[dict[str, Any], ...] | None,
        reply_to_event_id: Any,
        destination_kind: str,
    ) -> SocialReceipt:
        """The one gateway call and receipt/ledger settlement of a claimed operation.

        Callers own preparation, authority and the durable claim; this core only
        dispatches once and records success, failure or uncertainty.
        """
        dispatched = False
        confirmed = False
        reference = None
        transport_receipt = None
        transport_seconds = None
        try:
            if action == "send" and params["message"].media is not None:
                await params["message"].media.check_snapshot()
            self.router.validate_prepared_connection(route)
            dispatched = True
            operations = self.router.operations(route)
            destination = TransportTarget(
                destination_kind, route.external_target_id, route.thread_id, route.source_event_id
            )
            with model_detail("social_transport"):
                if action == "send":
                    started = time.perf_counter()
                    transport_receipt = await operations.send(
                        route.connection.bot, destination, params["message"]
                    )
                    transport_seconds = time.perf_counter() - started
                    reference = transport_receipt.reference
                    if transport_receipt.file_id is not None and ledger_segments is not None:
                        # The outbound fact a later quote of this file carries.
                        ledger_segments = tuple(
                            {**item, "data": {**item["data"], "file_id": transport_receipt.file_id}}
                            if item["type"] == "file"
                            else item
                            for item in ledger_segments
                        )
                elif action == "interact":
                    await params["perform"](
                        route.connection.bot,
                        destination,
                        params["subject"],
                        params["interaction"].get("emoji", ""),
                    )
                elif action == "recall":
                    await operations.recall(route.connection.bot, destination, params["reference"])
                else:
                    raise SocialError("unknown_transport_effect")
            confirmed = True
            appended = None
            from yuki.persistence.scoped_event_uow import prepare_append

            prepared_append = await prepare_append(
                content or "", segments=ledger_segments if ledger_segments is not None else ()
            )
            with model_detail("social_settlement"):
                async with self.database.immediate_session() as session:
                    from yuki.social.confirmed_content import content_sources_retained

                    sources_kept = content is None or await content_sources_retained(
                        session,
                        plan_id=context.parent_operation_id or operation_id,
                        conversation_id=context.conversation_id,
                        target=target,
                        event_ids=(
                            context.trigger_event_id,
                            context.caused_by_event_id,
                            reply_to_event_id,
                        ),
                        person_id=getattr(context.actor, "person_id", None),
                    )
                    readers = await delivery_readers(session, operation_id)
                    recipient = (
                        await session.scalar(select(person_root_id(str(target.id))))
                        if target.kind == "person" and content is not None and sources_kept
                        else None
                    )
                    if content is not None and sources_kept:
                        appended = await self._append_delivery(
                            session,
                            route,
                            target,
                            context,
                            params,
                            content=content,
                            segments=ledger_segments or (),
                            reference=reference,
                            reply_to_event_id=reply_to_event_id,
                            prepared=prepared_append,
                        )
                    if recipient is not None and appended is not None:
                        commit_hints.mark_conversation_change(
                            session, appended.scope.id, people={recipient}
                        )
                    settlement = await self.receipts.finish(
                        operation_id,
                        status=OperationStatus.SUCCEEDED,
                        platform_reference=reference,
                        event_id=appended.event.id if appended is not None else None,
                        session=session,
                    )
                    await self._record_work_delivery(
                        settlement.receipt,
                        session=session,
                        source=context.dispatch_source
                        if context.original_part is not None
                        else None,
                    )
                    if action == "send":
                        mark_works(session, readers)
                        commit_hints.scope_commit(session)
        except BaseException as exc:
            try:
                persisted = await self.receipts.get(operation_id)
            except Exception as probe:  # noqa: BLE001
                exc.add_note(f"local receipt lookup failed: {type(probe).__name__}")
            else:
                if persisted.status is OperationStatus.UNCERTAIN and action == "send":
                    # The original adapter may return after the owner was fenced.
                    # A real acknowledgement (including definitive rejection) is
                    # evidence about this attempt, never permission to repeat it.
                    if confirmed and transport_receipt is not None:
                        persisted = await self.settle_delivery(operation_id, transport_receipt)
                    elif isinstance(exc, TransportEffectError) and not exc.uncertain:
                        persisted = await self.settle_delivery(operation_id, exc)
                    if not isinstance(exc, Exception):
                        raise
                    return persisted
                if persisted.status in {OperationStatus.SUCCEEDED, OperationStatus.FAILED}:
                    if not isinstance(exc, Exception):
                        raise
                    await self._record_work_delivery(persisted)
                    return persisted
            category = (
                exc.category
                if isinstance(exc, TransportEffectError)
                else type(exc).__name__[: TransportEffectError.MAX_CATEGORY_LENGTH]
            )
            try:
                with model_detail("social_settlement"):
                    async with self.database.immediate_session() as session:
                        settlement = await self.receipts.finish(
                            operation_id,
                            status=OperationStatus.SUCCEEDED
                            if confirmed
                            else OperationStatus.UNCERTAIN
                            if dispatched and getattr(exc, "uncertain", True)
                            else OperationStatus.FAILED,
                            platform_reference=reference if confirmed else None,
                            error_category=None if confirmed else category,
                            session=session,
                        )
                        await self._record_work_delivery(
                            settlement.receipt,
                            session=session,
                            source=context.dispatch_source
                            if context.original_part is not None
                            else None,
                        )
            except Exception as secondary:
                exc.add_note(f"social receipt reconciliation deferred: {type(secondary).__name__}")
                raise exc from secondary
            if not isinstance(exc, Exception):
                raise
        else:
            if appended is not None and transport_receipt is not None:
                await record_confirmed_delivery(
                    operation_id,
                    appended.event.id,
                    transport_seconds=transport_seconds,
                    image_encode_seconds=transport_receipt.image_encode_seconds,
                    call_api_seconds=transport_receipt.call_api_seconds,
                )
        return settlement.result()

    async def replay_send(
        self, args: dict[str, Any], context: SocialContext
    ) -> dict[str, Any] | None:
        prior = await self.receipts.find(context.turn_id, context.call_id)
        return await self._replay_receipt(args, context, prior)

    async def _replay_receipt(
        self,
        args: dict[str, Any],
        context: SocialContext,
        prior: SocialReceipt | None,
        *,
        action: str = "send_message",
    ) -> dict[str, Any] | None:
        if prior is not None and prior.action == "send_message_sequence":
            from yuki.social.db_models import SocialOperationModel

            if prior.payload_hash != payload_hash(
                prior.action, prior.target, args, context.conversation_id
            ):
                raise SocialError("idempotency_conflict")
            async with self.database.read_session() as session:
                dispatched = await session.scalar(
                    select(SocialOperationModel.id)
                    .where(
                        SocialOperationModel.source_turn_id
                        == select(SocialOperationModel.source_turn_id)
                        .where(SocialOperationModel.id == prior.operation_id)
                        .scalar_subquery(),
                        SocialOperationModel.tool_call_id.startswith(
                            sequence_prefix(context.call_id)
                        ),
                        SocialOperationModel.action == "send_message",
                        SocialOperationModel.status != "prepared",
                    )
                    .limit(1)
                )
            if dispatched is not None or prior.status is not OperationStatus.PREPARED:
                return await self._sequence_result(prior, context)
            return None
        if (
            prior is None
            or prior.status is OperationStatus.PREPARED
            or self._resumable_local(prior)
        ):
            return None
        await self.receipts.prepare(
            source_turn_id=context.turn_id,
            tool_call_id=context.call_id,
            source_conversation_id=context.conversation_id,
            action=action,
            target=prior.target,
            payload=args,
        )
        await self._record_work_delivery(prior)
        return await self._receipt_result(prior, context)

    @staticmethod
    async def _record_work_delivery(
        receipt: Any, *, session: AsyncSession | None = None, source: dict[str, Any] | None = None
    ) -> None:
        from yuki.runtime.delivery_intents import record
        from yuki.runtime.effect_outcomes import current_result_capture
        from yuki.runtime.foreground import settle_answer
        from yuki.runtime.work_activation import current_work_control

        control = current_work_control.get()
        if receipt.status is OperationStatus.PREPARED:
            return
        state = (
            "accepted"
            if receipt.status is OperationStatus.SUCCEEDED
            else "failed"
            if receipt.status is OperationStatus.FAILED
            else "unknown"
        )
        if source is not None and session is not None:
            from yuki.runtime.delivery_intents import record_original

            if identity := source.get("work_id"):
                if source.get("effect_key") and state != "unknown":
                    await settle_answer(
                        session,
                        identity,
                        source["effect_key"],
                        "answered" if state == "accepted" else "open",
                    )
                await record_original(
                    session,
                    receipt.operation_id,
                    state,
                    receipt.model_dump(mode="json", exclude={"prepared"}),
                    work_id=identity,
                )
            return
        if control is None or control.current is None:
            return
        if session is not None:
            # The tool journal is published later. Settle the foreground input
            # with the physical receipt, under the original (possibly split) call.
            capture = current_result_capture.get()
            if capture is not None and receipt.action == "send_message" and state != "unknown":
                await settle_answer(
                    session,
                    capture.work_id,
                    capture.effect_key,
                    "answered" if state == "accepted" else "open",
                )
            await record(
                control,
                receipt.operation_id,
                state,
                receipt.model_dump(mode="json", exclude={"prepared"}),
                session=session,
            )
            return
        try:
            await record(
                control,
                receipt.operation_id,
                state,
                receipt.model_dump(mode="json", exclude={"prepared"}),
                session=session,
            )
        except Exception:
            logging.getLogger(__name__).exception("social_work_delivery_record_failed")

    async def _receipt_result(  # noqa: C901
        self, receipt: SocialReceipt, context: SocialContext
    ) -> dict[str, Any]:
        """Read the persisted internal event anchor; never infer it from transport data."""
        result = receipt.model_dump(mode="json")
        result.pop("platform_reference", None)
        prepared = receipt.prepared or {}
        if "interaction" in prepared:
            result["interaction"] = prepared["interaction"]
        if prepared.get("artifact"):
            result.update(prepared["artifact"])
        parts = _prepared_parts(prepared) if "parts" in prepared or "message" in prepared else ()
        if parts:
            result["text_planned"] = bool(parts[0]["text"])
        # Keep each physical receipt intact. The parent projects confirmed content
        # once, from all original anchors in one snapshot.
        if (
            context.sequence_part_index is not None
            or receipt.status is not OperationStatus.SUCCEEDED
            or receipt.action not in {"send_message", "send_file_caption"}
        ):
            return result
        if accounts := _mentioned_accounts(parts):
            result["mentioned_accounts"] = accounts
        result["delivered_text_available"] = False
        if receipt.event_id is None:
            # Historical receipts prove transport but have no authoritative ledger
            # link. Missing content never grants another send or an argument replay.
            return result
        from yuki.conversation.canonical_db_models import CanonicalConversationModel

        try:
            async with self.database.read_session() as session:
                event = await session.get(ChatEventModel, receipt.event_id)
                if (
                    event is None
                    or event.canonical_conversation_id is None
                    or event.direction != "outbound"
                    or event.author_kind != "yuki"
                    or event.author_presence_id != receipt.presence_id
                    or event.event_kind != "message"
                    or event.suppression_status != "keeper"
                    or event.origin != context.origin
                    or event.caused_by_event_id
                    != relay_cause(context, event.canonical_conversation_id)
                ):
                    return result
                conversation = await session.get(
                    CanonicalConversationModel, event.canonical_conversation_id
                )
                if conversation is None:
                    return result
                if receipt.target.kind == "space":
                    if conversation.space_id != str(receipt.target.id):
                        return result
                elif conversation.person_id is None or not await same_person_id(
                    session, conversation.person_id, str(receipt.target.id)
                ):
                    return result
            segments = json.loads(event.segments_json)
            # Historical speech's spoken text is visible content. File/image placeholders
            # are ledger descriptions, not text the Agent actually sent.
            text = (
                event.content
                if any(part.get("type") == "record" for part in segments)
                else "".join(
                    part.get("data", {}).get("text", "")
                    for part in segments
                    if part.get("type") == "text"
                )
            )
            result.update(delivered_text_available=True, delivered_text=text)
        except Exception:
            # A projection read must not downgrade a durable send or tempt a retry.
            logging.getLogger(__name__).exception("social_receipt_content_projection_failed")
        return result

    async def _recall(self, args: dict[str, Any], context: SocialContext) -> dict[str, Any]:
        from yuki.conversation.canonical_db_models import CanonicalConversationModel

        async with self.database.read_session() as session:
            event = await session.get(ChatEventModel, int(args["event_id"]))
            if (
                event is None
                or event.author_kind != "yuki"
                or event.direction != "outbound"
                or not event.author_presence_id
            ):
                raise SocialError("not_own_message")
            if event.native_message_id is None:
                raise SocialError("message_recall_unavailable")
            conversation = await session.get(
                CanonicalConversationModel, event.canonical_conversation_id
            )
            if conversation is None:
                raise SocialError("target_not_found")
            target = SocialTarget(
                kind="person" if conversation.kind == "private" else "space",
                id=UUID(conversation.person_id or conversation.space_id or ""),
            )
        await self.check_target(target)
        route = await self.router.resolve_presence(event.author_presence_id)
        route = replace(
            route,
            external_target_id=(
                event.private_peer_user_id if target.kind == "person" else event.group_id
            )
            or "",
            conversation_id=conversation.id,
            thread_id=conversation.thread_id,
        )
        return await self._effect(
            "recall_own_message",
            args,
            context,
            target,
            route,
            "recall",
            {"reference": event.native_message_id},
        )
