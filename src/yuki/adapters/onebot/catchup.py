"""OneBot reconnect catch-up for messages missed while the reverse WS was disconnected."""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from operator import itemgetter
from typing import Any

from nonebot.adapters.onebot.v11 import (
    ActionFailed,
    Bot,
    GroupMessageEvent,
    Message,
    MessageEvent,
    PrivateMessageEvent,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.adapters.onebot.address import QQ_ADDRESS
from yuki.adapters.onebot.lifecycle import OneBotConnectionMonitor
from yuki.adapters.onebot.normalizer import normalize_event
from yuki.adapters.onebot.sender import OneBotSender
from yuki.admin.audit import group_switches
from yuki.config import Settings
from yuki.conversation.canonical_db_models import (
    CanonicalConversationModel,
    CanonicalEventReceiptModel,
    SpaceBindingIngestRouteModel,
)
from yuki.domain.conversations import ConversationScope, ScopeType
from yuki.gateway.registry import GatewayConnectionRegistry, RegistryClosed
from yuki.identity.db_models import (
    AccountModel,
    CanonicalPersonModel,
    CanonicalSpaceModel,
    IdentityBindingModel,
    PresenceModel,
    SpaceBindingModel,
)
from yuki.identity.errors import CanonicalIdentityError
from yuki.identity.person_identity import current_person_enabled_condition
from yuki.identity.receipt_compat import transport_namespace
from yuki.persistence.database import Database
from yuki.persistence.models import ChatEventModel
from yuki.services.policies import CommandName, parse_message_command

logger = logging.getLogger(__name__)

DEFAULT_CLOCK_SKEW_SECONDS = 30.0
DEFAULT_HISTORY_COUNT = 20
DEFAULT_MAX_PRIVATE_TARGETS = 50


@dataclass(frozen=True, slots=True)
class _CatchupTarget:
    scope_type: ScopeType
    external_id: str
    target_id: str
    generation_floor: datetime | None
    space_id: str | None = None


@dataclass(slots=True)
class _Recovery:
    routes_settled: asyncio.Event | None
    rescan: bool = False


@dataclass(frozen=True, slots=True)
class CatchupReport:
    presence_id: str
    targets_checked: int = 0
    messages_fetched: int = 0
    messages_replayed: int = 0
    messages_skipped_duplicate: int = 0
    messages_skipped_filtered: int = 0
    target_errors: int = 0


def _parse_occurred_at(raw_time: object) -> datetime | None:
    if isinstance(raw_time, bool) or not isinstance(raw_time, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(float(raw_time), UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _normalize_timestamp(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _extract_history_items(payload: object) -> list[dict[str, Any]] | None:
    """An explicit empty list closes a gap. An unreadable page cannot."""
    if isinstance(payload, dict):
        for key in ("messages", "message_list", "list", "data"):
            candidate = payload.get(key)
            if isinstance(candidate, dict):
                candidate = candidate.get("messages", candidate.get("list"))
            if isinstance(candidate, list):
                payload = candidate
                break
    if isinstance(payload, list) and all(isinstance(item, dict) for item in payload):
        return payload
    return None


def _parse_int_field(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _coerce_message_payload(raw: dict[str, Any]) -> tuple[Any, str]:
    payload = raw.get("message")
    if payload is None:
        payload = raw.get("raw_message") or ""
    if not isinstance(payload, (list, str)):
        payload = str(payload)
    raw_message = str(raw.get("raw_message") or "")
    if not raw_message and isinstance(payload, str):
        raw_message = payload
    return payload, raw_message


def _coerce_message_event(
    raw: dict[str, Any],
    *,
    self_id: int,
    scope_type: ScopeType,
    external_id: str,
) -> MessageEvent | None:
    message_id_int = _parse_int_field(raw.get("message_id"))
    raw_sender_obj = raw.get("sender")
    sender_raw: dict[str, Any] = raw_sender_obj if isinstance(raw_sender_obj, dict) else {}
    user_id_int = _parse_int_field(raw.get("user_id", sender_raw.get("user_id")))
    time_val = raw.get("time")
    if (
        message_id_int is None
        or user_id_int is None
        or isinstance(time_val, bool)
        or not isinstance(time_val, (int, float))
    ):
        return None
    raw_sub_type = str(raw.get("sub_type") or "").strip()
    coerced_message, raw_message = _coerce_message_payload(raw)
    sender = {**sender_raw, "user_id": sender_raw.get("user_id", user_id_int)}
    font_raw = _parse_int_field(raw.get("font") or 0)
    if font_raw is None or _parse_int_field(sender["user_id"]) != user_id_int:
        return None
    if scope_type is ScopeType.GROUP:
        if _parse_int_field(raw.get("group_id", external_id)) != int(external_id):
            return None
    elif str(user_id_int) != external_id:
        return None
    base: dict[str, Any] = {
        "time": int(time_val),
        "self_id": self_id,
        "post_type": "message",
        "message_id": message_id_int,
        "user_id": user_id_int,
        "message": coerced_message,
        "raw_message": raw_message,
        "font": font_raw,
        "sender": sender,
    }
    try:
        if scope_type is ScopeType.GROUP:
            base["message_type"] = "group"
            base["sub_type"] = raw_sub_type or "normal"
            base["group_id"] = int(external_id)
            event: MessageEvent = GroupMessageEvent.model_validate(base)
            if isinstance(raw.get("group_name"), str):
                object.__setattr__(event, "group_name", raw["group_name"])
        else:
            base["message_type"] = "private"
            base["sub_type"] = raw_sub_type or "friend"
            event = PrivateMessageEvent.model_validate(base)
        if not getattr(event, "original_message", None):
            event.original_message = Message(event.message)
        return event
    except Exception:  # noqa: BLE001
        return None


class OneBotReconnectCatchup:
    """Fetches missed QQ group/private messages on reverse-WS reconnect without duplicates."""

    def __init__(
        self,
        *,
        database: Database,
        settings: Settings,
        registry: GatewayConnectionRegistry,
        monitor: OneBotConnectionMonitor,
        processor_provider: Any,
        clock_skew_seconds: float = DEFAULT_CLOCK_SKEW_SECONDS,
        history_count: int = DEFAULT_HISTORY_COUNT,
        max_private_targets: int = DEFAULT_MAX_PRIVATE_TARGETS,
    ) -> None:
        self._database = database
        self._settings = settings
        self._registry = registry
        self._monitor = monitor
        self._processor_provider = processor_provider
        self._started_at = datetime.now(UTC)
        self._clock_skew_seconds = max(0.0, clock_skew_seconds)
        self._history_count = max(1, history_count)
        self._max_private_targets = max(0, max_private_targets)
        self._tasks: dict[str, tuple[Bot, asyncio.Task[CatchupReport], _Recovery]] = {}
        self._retiring: set[asyncio.Task[CatchupReport]] = set()

    def schedule(
        self,
        bot: Bot,
        *,
        presence_id: str | None = None,
        routes_settled: asyncio.Event | None = None,
    ) -> asyncio.Task[CatchupReport] | None:
        """Recover only the Presence still attached to this exact handle."""
        if self._settings.onebot_reconnect_catchup_max_age_seconds <= 0:
            return None
        try:
            current = self._registry.resolve_by_handle(bot).snapshot
        except RegistryClosed:
            return None
        if current.platform != "qq" or not current.presence_id:
            return None
        if presence_id is not None and presence_id != current.presence_id:
            return None
        presence_id = current.presence_id
        self._monitor.begin_catchup(current.external_account_id)
        previous = self._tasks.get(presence_id)
        if previous is not None and not previous[1].done():
            handle, active, recovery = previous
            if handle is bot and not active.cancelling():
                # The page may already be in Main. Keep that admission alive
                # and re-read history for the subsequent gap on this socket.
                recovery.rescan = True
                if routes_settled is not None:
                    recovery.routes_settled = routes_settled
                return active
            self.cancel_for_presence(presence_id)
            self._retiring.add(active)
        recovery = _Recovery(routes_settled)
        task = asyncio.create_task(
            self._recover(bot, presence_id, recovery),
            name=f"onebot-catchup:{presence_id}",
        )
        self._tasks[presence_id] = (bot, task, recovery)

        def _cleanup(finished: asyncio.Task[CatchupReport]) -> None:
            self._retiring.discard(finished)
            current = self._tasks.get(presence_id)
            if current is not None and current[1] is finished:
                self._tasks.pop(presence_id, None)

        task.add_done_callback(_cleanup)
        return task

    def cancel_for_presence(self, presence_id: str, *, bot: object | None = None) -> None:
        current = self._tasks.get(presence_id)
        if current is None:
            return
        tracked_bot, task, _ = current
        if bot is not None and tracked_bot is not bot:
            return
        if not task.cancelling():
            task.cancel()

    async def close(self) -> None:
        tasks = self._retiring.union(task for _, task, _ in self._tasks.values())
        for presence_id in self._tasks:
            self.cancel_for_presence(presence_id)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def run_for_connection(
        self, bot: Bot, *, presence_id: str, routes_settled: asyncio.Event | None = None
    ) -> CatchupReport:
        return await self._recover(bot, presence_id, _Recovery(routes_settled))

    async def _recover(self, bot: Bot, presence_id: str, recovery: _Recovery) -> CatchupReport:
        while True:
            recovery.rescan = False
            report = await self._scan(bot, presence_id, recovery)
            if not recovery.rescan:
                return report

    async def _scan(self, bot: Bot, presence_id: str, recovery: _Recovery) -> CatchupReport:
        self_id_info = self._validate_active_connection(bot, presence_id)
        if self_id_info is None:
            return CatchupReport(presence_id=presence_id)
        self_id_str, self_id_int = self_id_info

        since, account_id, peers = await self._load_plan(presence_id, self_id_str)
        if since is None or account_id is None:
            if not recovery.rescan:
                self._monitor.complete_catchup(bot)
            return CatchupReport(presence_id=presence_id)

        counts = {"fetched": 0, "replayed": 0, "dup": 0, "filtered": 0, "errors": 0}
        # A target owns the order of its page. Neither a remote history RPC
        # nor a full Main turn in another conversation is a prerequisite.
        async with asyncio.TaskGroup() as batch:

            def replay(target: _CatchupTarget) -> asyncio.Task[None]:
                return batch.create_task(
                    self._process_target(
                        bot,
                        processor=self._processor_provider(),
                        presence_id=presence_id,
                        account_id=account_id,
                        self_id_str=self_id_str,
                        self_id_int=self_id_int,
                        since=since,
                        target=target,
                        counts=counts,
                    )
                )

            pending = [replay(target) for target in peers]
            if recovery.routes_settled is not None:
                await recovery.routes_settled.wait()
            if self._validate_active_connection(bot, presence_id) is not None:
                pending.extend(replay(target) for target in await self._group_targets(presence_id))

        if not recovery.rescan and not counts["errors"] and not any(t.cancelled() for t in pending):
            self._monitor.complete_catchup(bot)

        report = CatchupReport(
            presence_id=presence_id,
            targets_checked=len(pending),
            messages_fetched=counts["fetched"],
            messages_replayed=counts["replayed"],
            messages_skipped_duplicate=counts["dup"],
            messages_skipped_filtered=counts["filtered"],
            target_errors=counts["errors"],
        )
        logger.info(
            "onebot_catchup_complete presence_id=%s targets=%d fetched=%d "
            "replayed=%d duplicates=%d filtered=%d errors=%d",
            report.presence_id,
            report.targets_checked,
            report.messages_fetched,
            report.messages_replayed,
            report.messages_skipped_duplicate,
            report.messages_skipped_filtered,
            report.target_errors,
        )
        return report

    def _validate_active_connection(self, bot: Bot, presence_id: str) -> tuple[str, int] | None:
        try:
            resolution = self._registry.resolve_by_handle(bot)
        except RegistryClosed:
            return None
        if resolution.snapshot.platform != "qq" or resolution.snapshot.presence_id != presence_id:
            return None
        self_id_str = str(bot.self_id).strip()
        self_id_int = _parse_int_field(self_id_str)
        if self_id_int is None:
            return None
        return self_id_str, self_id_int

    async def _fetch_target_history(
        self, bot: Bot, target: _CatchupTarget
    ) -> list[dict[str, Any]] | None:
        try:
            if target.scope_type is ScopeType.GROUP:
                payload = await bot.call_api(
                    "get_group_msg_history",
                    group_id=int(target.external_id),
                    count=self._history_count,
                )
            else:
                payload = await bot.call_api(
                    "get_friend_msg_history",
                    user_id=int(target.external_id),
                    count=self._history_count,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            code = exc.info.get("retcode") if isinstance(exc, ActionFailed) else None
            logger.warning(
                "onebot_catchup_fetch_failed scope=%s target=%s category=%s retcode=%s",
                target.scope_type.value,
                target.target_id,
                type(exc).__name__,
                code if type(code) is int else "unknown",
            )
            return None
        items = _extract_history_items(payload)
        if items is None:
            logger.warning(
                "onebot_catchup_fetch_failed scope=%s target=%s category=invalid_history",
                target.scope_type.value,
                target.target_id,
            )
        return items

    async def _process_target(
        self,
        bot: Bot,
        *,
        processor: Any,
        presence_id: str,
        account_id: str,
        self_id_str: str,
        self_id_int: int,
        since: datetime,
        target: _CatchupTarget,
        counts: dict[str, int],
    ) -> None:
        if self._validate_active_connection(bot, presence_id) is None:
            return
        items = await self._fetch_target_history(bot, target)
        if items is None:
            counts["errors"] += 1
            return
        floor = (
            target.generation_floor
            if target.generation_floor is not None and target.generation_floor > since
            else since
        )
        page = [
            (stamp, raw)
            for raw in items
            if (stamp := _parse_occurred_at(raw.get("time"))) and stamp >= floor
        ]
        counts["fetched"] += len(items)
        counts["filtered"] += len(items) - len(page)
        if not page:
            return
        page.sort(key=itemgetter(0))
        changes: deque[tuple[datetime, bool]] = deque()
        if target.space_id:
            start = page[0][0]
            end = page[-1][0].replace(microsecond=datetime.max.microsecond)
            async with self._database.read_session() as session:
                changes.extend(await group_switches(session, target.space_id, start, end))
        # OneBot's integer timestamps cannot order a message against a close
        # later in that same second. Keep subsecond evidence where provided.
        closures = {stamp.replace(microsecond=0) for stamp, on in changes if not on}
        enabled = True
        for occurred_at, raw in page:
            if self._validate_active_connection(bot, presence_id) is None:
                break
            while changes and changes[0][0] <= occurred_at:
                _, enabled = changes.popleft()
            if not enabled or (isinstance(raw["time"], int) and occurred_at in closures):
                counts["filtered"] += 1
                continue
            outcome = await self._replay_item(
                bot,
                raw=raw,
                processor=processor,
                presence_id=presence_id,
                account_id=account_id,
                self_id_str=self_id_str,
                self_id_int=self_id_int,
                target=target,
            )
            counts[outcome] += 1

    async def _replay_item(
        self,
        bot: Bot,
        *,
        raw: dict[str, Any],
        processor: Any,
        presence_id: str,
        account_id: str,
        self_id_str: str,
        self_id_int: int,
        target: _CatchupTarget,
    ) -> str:
        event = _coerce_message_event(
            raw,
            self_id=self_id_int,
            scope_type=target.scope_type,
            external_id=target.external_id,
        )
        if event is None or str(event.user_id) == self_id_str:
            return "filtered"
        inbound = normalize_event(event, ignored_bot_users=self._settings.ignored_bot_users)
        if inbound.is_self_message or not inbound.ingress_key:
            return "filtered"
        command, _arg, _triggered = parse_message_command(inbound, self._settings.ai_prefix)
        if command is CommandName.FORGETME:
            return "filtered"
        scope = inbound.scope(bot_user_id=self_id_str)
        if await self._already_recorded(
            account_id=account_id,
            presence_id=presence_id,
            scope=scope,
            ingress_key=inbound.ingress_key,
            native_message_id=inbound.native_message_id,
        ):
            return "dup"
        try:
            with self._monitor.track_in_flight(bot):
                result = await processor.handle(inbound, OneBotSender(bot, event))
            return "dup" if result.reason == "duplicate_delivery" else "replayed"
        except asyncio.CancelledError:
            raise
        except CanonicalIdentityError as exc:
            if exc.category == "receipt_conflict" and await self._already_recorded(
                account_id=account_id,
                presence_id=presence_id,
                scope=scope,
                ingress_key=inbound.ingress_key,
                native_message_id=inbound.native_message_id,
            ):
                return "dup"
            logger.warning("onebot_catchup_message_failed category=%s", exc.category)
            return "errors"
        except Exception as exc:  # noqa: BLE001
            logger.warning("onebot_catchup_message_failed exception=%s", type(exc).__name__)
            return "errors"

    async def _load_plan(
        self, presence_id: str, self_id: str
    ) -> tuple[datetime | None, str | None, list[_CatchupTarget]]:
        max_age = self._settings.onebot_reconnect_catchup_max_age_seconds
        now = datetime.now(UTC)
        disconnected = _normalize_timestamp(self._monitor.disconnected_at(self_id))
        async with self._database.read_session() as session:
            presence = await session.get(PresenceModel, presence_id)
            if presence is None or not presence.enabled:
                return None, None, []
            account_id = presence.account_id
            earliest = now - timedelta(seconds=max_age)
            if disconnected is not None:
                since = max(disconnected - timedelta(seconds=self._clock_skew_seconds), earliest)
            else:
                # Only pre-start observations can bound downtime. A live push from
                # another chat may already have arrived during connection setup.
                last_occurred = await session.scalar(
                    select(func.max(ChatEventModel.occurred_at)).where(
                        ChatEventModel.ingress_presence_id == presence_id,
                        ChatEventModel.observed_at < self._started_at,
                    )
                )
                last_occurred = _normalize_timestamp(last_occurred)
                if last_occurred is None:
                    return None, account_id, []
                since = max(last_occurred - timedelta(seconds=self._clock_skew_seconds), earliest)

            targets: list[_CatchupTarget] = []
            # Only addressable peers count toward the recent-chat limit for this Presence.
            if self._max_private_targets > 0:
                private_rows = (
                    await session.execute(
                        select(
                            CanonicalConversationModel.id,
                            AccountModel.external_account_id,
                            CanonicalConversationModel.last_generation_change_event_id,
                            CanonicalConversationModel.starts_after_event_id,
                            CanonicalConversationModel.updated_at,
                            func.max(ChatEventModel.occurred_at).label("last_at"),
                        )
                        .select_from(CanonicalConversationModel)
                        .join(
                            IdentityBindingModel,
                            IdentityBindingModel.id
                            == CanonicalConversationModel.identity_binding_id,
                        )
                        .join(
                            AccountModel,
                            AccountModel.id == IdentityBindingModel.account_id,
                        )
                        .join(
                            CanonicalPersonModel,
                            CanonicalPersonModel.id == IdentityBindingModel.person_id,
                        )
                        .outerjoin(
                            ChatEventModel,
                            ChatEventModel.canonical_conversation_id
                            == CanonicalConversationModel.id,
                        )
                        .where(
                            CanonicalConversationModel.kind == "private",
                            CanonicalConversationModel.entry_presence_id == presence_id,
                            AccountModel.platform == "qq",
                            AccountModel.external_account_id.regexp_match(QQ_ADDRESS),
                            IdentityBindingModel.status == "active",
                            current_person_enabled_condition(CanonicalPersonModel.id),
                        )
                        .group_by(
                            CanonicalConversationModel.id,
                            AccountModel.external_account_id,
                            CanonicalConversationModel.last_generation_change_event_id,
                            CanonicalConversationModel.starts_after_event_id,
                            CanonicalConversationModel.updated_at,
                        )
                        .order_by(func.max(ChatEventModel.occurred_at).desc())
                        .limit(self._max_private_targets)
                    )
                ).all()
                seen_peers: set[str] = set()
                for conv_id, peer_id, gen_event_id, starts_after_id, updated_at, _ in private_rows:
                    if peer_id in seen_peers:
                        continue
                    seen_peers.add(peer_id)
                    anchor_id = max(
                        (item for item in (gen_event_id, starts_after_id) if item and item > 0),
                        default=None,
                    )
                    floor = await self._generation_floor_for_anchor(
                        session,
                        conversation_id=conv_id,
                        anchor_id=anchor_id,
                        updated_at=updated_at,
                    )
                    targets.append(
                        _CatchupTarget(
                            scope_type=ScopeType.PRIVATE,
                            external_id=peer_id,
                            target_id=conv_id,
                            generation_floor=floor,
                        )
                    )
            return since, account_id, targets

    async def _group_targets(self, presence_id: str) -> list[_CatchupTarget]:
        targets: list[_CatchupTarget] = []
        async with self._database.read_session() as session:
            # Enabled, non-paused QQ groups owned by this ingest Presence.
            group_rows = (
                await session.execute(
                    select(
                        SpaceBindingModel.id,
                        SpaceBindingModel.space_id,
                        SpaceBindingModel.external_space_id,
                    )
                    .join(
                        SpaceBindingIngestRouteModel,
                        SpaceBindingIngestRouteModel.space_binding_id == SpaceBindingModel.id,
                    )
                    .join(
                        CanonicalSpaceModel,
                        CanonicalSpaceModel.id == SpaceBindingModel.space_id,
                    )
                    .join(
                        PresenceModel,
                        PresenceModel.id == SpaceBindingIngestRouteModel.ingest_presence_id,
                    )
                    .where(
                        PresenceModel.enabled.is_(True),
                        SpaceBindingModel.platform == "qq",
                        SpaceBindingModel.external_space_id.regexp_match(QQ_ADDRESS),
                        SpaceBindingModel.status == "active",
                        CanonicalSpaceModel.enabled.is_(True),
                        SpaceBindingIngestRouteModel.ingest_presence_id == presence_id,
                        SpaceBindingIngestRouteModel.paused.is_(False),
                    )
                )
            ).all()
            seen_groups: set[str] = set()
            for binding_id, space_id, external_group_id in group_rows:
                if external_group_id in seen_groups:
                    continue
                seen_groups.add(external_group_id)
                floor = await self._group_generation_floor(session, binding_id)
                targets.append(
                    _CatchupTarget(
                        scope_type=ScopeType.GROUP,
                        external_id=external_group_id,
                        target_id=binding_id,
                        space_id=space_id,
                        generation_floor=floor,
                    )
                )
        return targets

    async def _group_generation_floor(
        self, session: AsyncSession, space_binding_id: str
    ) -> datetime | None:
        row = (
            await session.execute(
                select(
                    CanonicalConversationModel.id,
                    CanonicalConversationModel.last_generation_change_event_id,
                    CanonicalConversationModel.starts_after_event_id,
                    CanonicalConversationModel.updated_at,
                ).where(
                    CanonicalConversationModel.kind == "space",
                    CanonicalConversationModel.space_binding_id == space_binding_id,
                    CanonicalConversationModel.thread_id.is_(None),
                )
            )
        ).first()
        if row is None:
            return None
        conv_id, gen_event_id, starts_after_id, updated_at = row
        anchor_id = max(
            (item for item in (gen_event_id, starts_after_id) if item and item > 0),
            default=None,
        )
        return await self._generation_floor_for_anchor(
            session,
            conversation_id=conv_id,
            anchor_id=anchor_id,
            updated_at=updated_at,
        )

    async def _generation_floor_for_anchor(
        self,
        session: AsyncSession,
        *,
        conversation_id: str,
        anchor_id: int | None,
        updated_at: datetime | None,
    ) -> datetime | None:
        if anchor_id is None:
            return None
        value = await session.scalar(
            select(ChatEventModel.occurred_at).where(ChatEventModel.id == anchor_id)
        )
        if value is not None:
            return _normalize_timestamp(value)
        # Anchor event may have been deleted (e.g. privacy erasure advancing starts_after_event_id).
        fallback = await session.scalar(
            select(func.max(ChatEventModel.occurred_at)).where(
                ChatEventModel.canonical_conversation_id == conversation_id,
                ChatEventModel.id <= anchor_id,
            )
        )
        if fallback is not None:
            return _normalize_timestamp(fallback)
        return _normalize_timestamp(updated_at)

    async def _already_recorded(
        self,
        *,
        account_id: str,
        presence_id: str,
        scope: ConversationScope,
        ingress_key: str,
        native_message_id: str | None,
    ) -> bool:
        namespace = transport_namespace(scope)
        async with self._database.read_session() as session:
            # Check receipts first (ignoring event_type so sub_type differences and
            # privacy-erased receipts without keeper rows are both cleanly skipped).
            receipt_id = await session.scalar(
                select(CanonicalEventReceiptModel.id)
                .where(
                    CanonicalEventReceiptModel.ingress_account_id == account_id,
                    CanonicalEventReceiptModel.transport_namespace == namespace,
                    CanonicalEventReceiptModel.ingress_key == ingress_key,
                )
                .limit(1)
            )
            if receipt_id is not None:
                return True
            if native_message_id:
                filters = [
                    ChatEventModel.ingress_presence_id == presence_id,
                    ChatEventModel.native_message_id == native_message_id,
                    ChatEventModel.scope_type == scope.scope_type.value,
                ]
                if scope.scope_type is ScopeType.GROUP:
                    filters.append(ChatEventModel.group_id == scope.group_id)
                else:
                    filters.append(
                        ChatEventModel.private_peer_user_id == scope.private_peer_user_id
                    )
                event_id = await session.scalar(select(ChatEventModel.id).where(*filters).limit(1))
                if event_id is not None:
                    return True
        return False
