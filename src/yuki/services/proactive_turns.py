"""Yuki opens one private turn with a Person through the Person's proactive route.

A source (first: the watchdog) registers a ``pending`` turn; this entry resolves the
Person's already-set active route to its private Conversation and runs one ordinary
Main through ``generate_origin_turn`` as SELF, with the source's facts as this
activation's runtime material. The turn only reports: no Work control is bound and
the Main backend refuses every non-read call except ``send`` for this origin. A turn that
tells a person about their own tasks may not read either: it runs as SELF, whose reads
are not limited to what that person may see.

The turn row is the receipt. A failed attempt is retried once by the caller's
schedule; a turn lost with its process is settled from its Social receipts, and an
unknown delivery is never resent.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.conversation.canonical_db_models import (
    CanonicalConversationModel,
    PersonActiveRouteModel,
)
from yuki.conversation.hydrate import conversation_for_binding
from yuki.conversation.scope import ConversationTurnSnapshot
from yuki.domain.conversations import ConversationScope, ScopeType
from yuki.domain.tool_actor import ToolActor
from yuki.identity.authority import person_is_superuser
from yuki.identity.person_identity import (
    current_person_enabled_condition,
    current_person_id,
    same_person_id,
)
from yuki.identity.routing import RouteSendError
from yuki.persistence.unit_of_work import optional_session
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.proactive_schema import proactive_turns
from yuki.services.reply_hint import reply_hint
from yuki.services.turn_coordinator import TurnSupersededError
from yuki.social.db_models import SocialOperationModel
from yuki.social.repository import (
    SUMMARY_COLUMNS,
    delivery_summary,
    describe_parts,
    part_views,
    sequence_prefix,
)

if TYPE_CHECKING:
    from yuki.admin.config_service import RuntimeConfigService
    from yuki.concurrency import ConcurrencyManager
    from yuki.conversation.scope_repository import ConversationScopeRepository
    from yuki.identity.routing import PresenceRouter
    from yuki.persistence.database import Database
    from yuki.services.turn_coordinator import ConversationTurnCoordinator

logger = logging.getLogger(__name__)

#: A failed attempt is retried once; a second failure waits for the source's next batch.
MAX_ATTEMPTS = 2
#: Tells a person about their own stopped tasks; every other kind reports to superusers.
OWN_TASKS_KIND = "own_tasks"
#: The Social receipt actions a ``send`` records (single, split parent, file caption).
_SEND_ACTIONS = ("send_message", "send_message_sequence", "send_file_caption")


@dataclass(frozen=True, slots=True)
class ProactiveSource:
    """What one source says and how its material is read and fixed at the start."""

    content: str
    # The runtime material still worth saying for this turn, or None (nothing left).
    material: Callable[[str], Awaitable[dict[str, Any] | None]]
    # Runs in the start writer: fix what this turn covers (None: nothing; no history reads).
    on_claim: Callable[[AsyncSession, str, dict[str, Any] | None], Awaitable[None]] | None = None


async def _may_receive(session: AsyncSession, kind: str, person_id: str) -> bool:
    if kind == OWN_TASKS_KIND:
        return bool(await session.scalar(select(current_person_enabled_condition(person_id))))
    return await person_is_superuser(session, person_id)


async def validate_proactive_turn(
    database: Database,
    turn_id: str,
    *,
    conversation_id: str,
    presence_id: str | None,
    admitted: bool = False,
    session: AsyncSession | None = None,
) -> None:
    """The running turn still owns this scene and its recipient may still be told."""
    async with optional_session(database, session, write=False) as reader:
        row = (
            (await reader.execute(select(proactive_turns).where(proactive_turns.c.id == turn_id)))
            .mappings()
            .first()
        )
        if (
            row is None
            or (not admitted and row["state"] != "running")
            or row["conversation_id"] != conversation_id
            or row["presence_id"] != presence_id
        ):
            raise PermissionError("proactive_turn_changed")
        conversation = await reader.get(CanonicalConversationModel, conversation_id)
        if (
            conversation is None
            or conversation.person_id is None
            or not await same_person_id(reader, conversation.person_id, row["person_id"])
        ):
            raise PermissionError("proactive_turn_changed")
        if not await _may_receive(reader, row["source_kind"], row["person_id"]):
            raise PermissionError("proactive_recipient_changed")


def turn_source_key(conversation_id: str, turn_id: str) -> str:
    """The Social receipt key of this turn's sends (``SocialContext.turn_id``)."""
    return f"{conversation_id}:proactive:{turn_id}"


class ProactivePrivateTurns:
    def __init__(
        self,
        database: Database,
        *,
        router: PresenceRouter,
        scopes: ConversationScopeRepository,
        turn_coordinator: ConversationTurnCoordinator,
        concurrency: ConcurrencyManager,
        runtime_config: RuntimeConfigService,
        generate: Callable[..., Awaitable[Any]],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.database = database
        self._router = router
        self._scopes = scopes
        self._turns = turn_coordinator
        self._concurrency = concurrency
        self._config = runtime_config
        self._generate = generate
        self._clock = clock
        self._sources: dict[str, ProactiveSource] = {}

    def register(self, kind: str, source: ProactiveSource) -> None:
        self._sources[kind] = source

    @staticmethod
    async def enqueue(session: AsyncSession, person_id: str, kind: str, now: float) -> str:
        """Register a pending turn inside the caller's short writer."""
        identity = str(uuid.uuid4())
        await session.execute(
            proactive_turns.insert().values(
                id=identity,
                source_kind=kind,
                person_id=person_id,
                state="pending",
                attempts=0,
                created=now,
                updated=now,
            )
        )
        return identity

    async def recover(self, active: frozenset[str] = frozenset()) -> None:
        """Settle running turns no live attempt owns (a lost process or a lost attempt)."""
        async with self.database.read_session() as reader:
            rows = list(
                (
                    await reader.execute(
                        select(proactive_turns).where(proactive_turns.c.state == "running")
                    )
                ).mappings()
            )
        for row in rows:
            if row["id"] in active:
                continue
            await self._finish(row["id"], row["conversation_id"], "process_lost")

    async def due(self, now: float, *, min_interval: float, retry_after: float) -> list[str]:
        """Pending or once-failed turns whose person is past the minimum interval."""
        async with self.database.read_session() as reader:
            rows = list(
                (
                    await reader.execute(
                        select(
                            proactive_turns.c.id,
                            proactive_turns.c.person_id,
                            proactive_turns.c.state,
                            proactive_turns.c.attempts,
                            proactive_turns.c.updated,
                        )
                        .where(
                            proactive_turns.c.state.in_(("pending", "running", "failed")),
                            or_(
                                proactive_turns.c.state != "failed",
                                proactive_turns.c.attempts < MAX_ATTEMPTS,
                            ),
                        )
                        .order_by(proactive_turns.c.created, proactive_turns.c.id)
                    )
                ).mappings()
            )
            busy = {row["person_id"] for row in rows if row["state"] == "running"}
            chosen: list[str] = []
            for row in rows:
                if row["person_id"] in busy:
                    continue
                if row["state"] == "failed" and now - row["updated"] < retry_after:
                    continue
                if row["state"] == "running":
                    continue
                last = await reader.scalar(
                    select(func.max(proactive_turns.c.started)).where(
                        proactive_turns.c.person_id == row["person_id"]
                    )
                )
                if last is not None and now - last < min_interval:
                    continue
                busy.add(row["person_id"])
                chosen.append(row["id"])
        return chosen

    async def attempt(self, turn_id: str) -> str:  # noqa: C901
        """One attempt of one turn; returns the outcome label (for health and tests)."""
        async with self.database.read_session() as reader:
            row = (
                (
                    await reader.execute(
                        select(proactive_turns).where(proactive_turns.c.id == turn_id)
                    )
                )
                .mappings()
                .first()
            )
            if row is None or row["state"] not in {"pending", "failed"}:
                return "not_due"
            if not await _may_receive(reader, row["source_kind"], row["person_id"]):
                reason = (
                    "recipient_disabled"
                    if row["source_kind"] == OWN_TASKS_KIND
                    else "recipient_not_superuser"
                )
                await self._settle(turn_id, "finished", reason, None)
                return reason
            person_id = await current_person_id(reader, row["person_id"])
            route = await reader.get(PersonActiveRouteModel, person_id)
        # Only an already-set route, resolved without provisioning one (§9-3).
        if route is None or route.paused:
            return await self._note(turn_id, "route_none" if route is None else "route_paused")
        try:
            resolved = await self._router.resolve_send_for_binding(
                person_id, route.identity_binding_id, preferred_presence_id=route.presence_id
            )
        except RouteSendError as exc:
            return await self._note(turn_id, f"route_{exc.category}"[:128])
        if resolved.presence_id != route.presence_id:
            # Only the route as set: another Presence of the Binding is not this route.
            return await self._note(turn_id, "route_presence_unavailable")
        async with self.database.read_session() as reader:
            conversation = await conversation_for_binding(
                reader, resolved.binding_id, presence_id=resolved.presence_id
            )
        if conversation is None:
            return await self._note(turn_id, "conversation_missing")
        identity = ConversationScope.private(
            resolved.sender_account_id,
            resolved.external_target_id,
            platform=resolved.platform,
            presence_id=resolved.presence_id,
            conversation_id=conversation.id,
        )
        state = await self._scopes.get(identity)
        if state is None or state.id != conversation.id:
            return await self._note(turn_id, "conversation_missing")
        source = self._sources[row["source_kind"]]
        key = state.runtime_scope_key or identity.key
        async with self._turns.background_turn(key, origin=TurnOrigin.PROACTIVE_PRIVATE) as token:
            if token is None:
                return await self._note(turn_id, "conversation_busy")
            async with self._concurrency.conversation(key):
                if not await self._claim(turn_id, conversation.id, resolved.presence_id):
                    return "not_due"
                # Claimed under the lock: the source attaches nothing more to it, so the
                # material read now is exactly what this turn covers.
                try:
                    material = await source.material(turn_id)
                    if material is None:
                        # Everything cleared before Yuki could say it: say nothing.
                        await self._start(turn_id, source, None)
                        return "cleared_before_start"
                    await self._start(turn_id, source, material)
                    result = await self._run(
                        row, source, material, identity, state, key, token, resolved
                    )
                except TurnSupersededError:
                    return await self._finish(turn_id, conversation.id, "superseded")
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "proactive_turn_failed turn=%s category=%s",
                        turn_id,
                        type(exc).__name__,
                        exc_info=exc,
                    )
                    return await self._finish(turn_id, conversation.id, type(exc).__name__)
        failure = result.outcome.failure if result.outcome is not None else None
        summary = {
            "model_requests": result.model_requests,
            "tool_calls": result.tool_calls_used,
            "messages_sent": result.messages_sent,
        }
        # Told only by a real delivery: a final text without send, or a refused send,
        # leaves the issue untold (retried once, then merged into the next batch).
        return await self._finish(
            turn_id,
            conversation.id,
            failure.code if failure is not None else "no_delivery",
            summary,
        )

    async def _run(
        self,
        row: Mapping[Any, Any],
        source: ProactiveSource,
        material: dict[str, Any],
        identity: ConversationScope,
        state: Any,
        key: str,
        token: Any,
        resolved: Any,
    ) -> Any:
        from yuki.services.agent_tools import ToolRuntime

        turn_id = row["id"]
        snapshot = ConversationTurnSnapshot(
            state.id,
            key,
            state.generation,
            None,
            token.version,
            identity.key,
            proactive_turn_id=turn_id,
        )
        actor = ToolActor(
            user_id="",
            bot_user_id=resolved.sender_account_id,
            group_id=None,
            origin=TurnOrigin.PROACTIVE_PRIVATE,
            instruction=source.content,
            execution_id=f"proactive:{turn_id}",
            conversation_id=state.id,
            presence_id=resolved.presence_id,
            principal_kind="self",
            platform=resolved.platform,
            proactive_turn_id=turn_id,
        )
        presence_id = resolved.presence_id

        def check_turn() -> None:
            # A later human turn owns the next answer. Already accepted sends
            # still settle from the proactive turn's own Social receipts.
            if not self._turns.is_current(token):
                raise TurnSupersededError("proactive turn superseded")

        async def validate() -> None:
            await validate_proactive_turn(
                self.database, turn_id, conversation_id=state.id, presence_id=presence_id
            )
            check_turn()

        context = {"origin": TurnOrigin.PROACTIVE_PRIVATE.value, "proactive_turn_id": turn_id}
        context.update(material)
        context.update(reply_hint())
        return await self._generate(
            content=source.content,
            identity=identity,
            runtime=await self._config.snapshot(),
            turn_token=token,
            turn_snapshot=snapshot,
            before_model_request=validate,
            source_runtime=ToolRuntime(
                inbound=None,
                actor_context=actor,
                actor_is_superuser=False,
                conversation_key=key,
                execution_id=actor.execution_id,
                origin=TurnOrigin.PROACTIVE_PRIVATE,
                conversation_id=state.id,
                scope_type=ScopeType.PRIVATE,
                external_target_id=resolved.external_target_id,
                before_delivery=check_turn,
                send_only=row["source_kind"] == OWN_TASKS_KIND,
                activation_context=lambda: context,
            ),
        )

    async def _claim(self, turn_id: str, conversation_id: str, presence_id: str) -> bool:
        """CAS pending/failed → running; a running turn takes no new source rows."""
        async with self.database.immediate_session() as writer:
            claimed = await writer.execute(
                update(proactive_turns)
                .where(
                    proactive_turns.c.id == turn_id,
                    proactive_turns.c.state.in_(("pending", "failed")),
                )
                .values(
                    state="running",
                    reason=None,
                    conversation_id=conversation_id,
                    presence_id=presence_id,
                    updated=self._clock(),
                )
            )
            return bool(claimed.rowcount == 1)  # type: ignore[attr-defined]

    async def _start(
        self, turn_id: str, source: ProactiveSource, material: dict[str, Any] | None
    ) -> None:
        """Fix what the turn covers; only a real activation counts an attempt."""
        now = self._clock()
        async with self.database.immediate_session() as writer:
            if source.on_claim is not None:
                await source.on_claim(writer, turn_id, material)
            if material is None:
                await writer.execute(
                    update(proactive_turns)
                    .where(proactive_turns.c.id == turn_id, proactive_turns.c.state == "running")
                    .values(state="finished", reason="cleared_before_start", updated=now)
                )
                return
            await writer.execute(
                update(proactive_turns)
                .where(proactive_turns.c.id == turn_id)
                .values(attempts=proactive_turns.c.attempts + 1, started=now, updated=now)
            )

    async def _finish(
        self,
        turn_id: str,
        conversation_id: str | None,
        code: str,
        summary: dict[str, Any] | None = None,
    ) -> str:
        """A complete independent send stands. Never retry a partially delivered plan."""
        sends = await self._receipts(conversation_id, turn_id) if conversation_id else []
        statuses = {send["status"] for send in sends}
        reason: str | None = code
        if "succeeded" in statuses:
            state = "finished"
            if code == "process_lost":
                reason = "recovered_sent"
            elif code == "no_delivery":
                reason = None
        elif "partial" in statuses:
            state, reason = "unknown", "partial_delivery"
        elif "unknown" in statuses:
            state, reason = "unknown", "delivery_unknown"
        else:
            state = "failed"
        await self._settle(
            turn_id, state, reason, {**(summary or {}), "deliveries": sends}, expect="running"
        )
        return state

    async def _receipts(self, conversation_id: str, turn_id: str) -> list[dict[str, Any]]:
        """Keep each original send and its ordered receipt IDs, without copying text."""
        async with self.database.read_session() as reader:
            rows = (
                await reader.execute(
                    select(*SUMMARY_COLUMNS, SocialOperationModel.prepared_json)
                    .where(
                        SocialOperationModel.source_turn_id
                        == turn_source_key(conversation_id, turn_id),
                        SocialOperationModel.source_conversation_id == conversation_id,
                        SocialOperationModel.action.in_(_SEND_ACTIONS),
                    )
                    .order_by(SocialOperationModel.created_at, SocialOperationModel.id)
                )
            ).all()
        physical = {(item.source_turn_id, item.tool_call_id): item for item in rows}
        children = {
            sequence_prefix(item.tool_call_id)
            for item in rows
            if item.action == "send_message_sequence"
        }
        sends = []
        for row in rows:
            if (
                row.action == "send_message"
                and row.tool_call_id.rpartition(":")[0] + ":" in children
            ):
                continue
            layout = json.loads(row.prepared_json) if row.prepared_json else {}
            facts = delivery_summary(row, physical, direct_count=1 if "parts" in layout else None)
            describe_parts(facts["parts"], layout)
            parts = part_views(facts["parts"])
            statuses = {item["status"] for item in parts}
            status = (
                "succeeded"
                if facts["status"] == "succeeded"
                else "unknown"
                if facts["total"] is None
                else "partial"
                if "succeeded" in statuses
                else "unknown"
                if "unknown" in statuses
                else "failed"
            )
            sends.append({"operation_id": row.id, "status": status, "parts": parts})
        return sends

    async def _note(self, turn_id: str, reason: str) -> str:
        """Leave the turn pending with why it could not start; write only on change."""
        async with self.database.read_session() as reader:
            current = await reader.scalar(
                select(proactive_turns.c.reason).where(proactive_turns.c.id == turn_id)
            )
        if current != reason:
            async with self.database.immediate_session() as writer:
                await writer.execute(
                    update(proactive_turns)
                    .where(
                        proactive_turns.c.id == turn_id,
                        proactive_turns.c.state.in_(("pending", "failed")),
                    )
                    .values(reason=reason, updated=self._clock())
                )
        return reason

    async def _settle(
        self,
        turn_id: str,
        state: str,
        reason: str | None,
        summary: dict[str, Any] | None,
        *,
        expect: str | None = None,
    ) -> None:
        async with self.database.immediate_session() as writer:
            query = update(proactive_turns).where(proactive_turns.c.id == turn_id)
            if expect is not None:
                query = query.where(proactive_turns.c.state == expect)
            await writer.execute(
                query.values(
                    state=state,
                    reason=reason[:128] if reason else None,
                    result_json=json.dumps(summary, sort_keys=True) if summary else None,
                    updated=self._clock(),
                )
            )

    async def health(self) -> dict[str, Any]:
        async with self.database.read_session() as reader:
            rows = list(
                (
                    await reader.execute(
                        select(
                            proactive_turns.c.state,
                            proactive_turns.c.reason,
                            func.count(),
                        )
                        .where(
                            proactive_turns.c.state.in_(("pending", "running", "failed")),
                            or_(
                                proactive_turns.c.state != "failed",
                                proactive_turns.c.attempts < MAX_ATTEMPTS,
                            ),
                        )
                        .group_by(proactive_turns.c.state, proactive_turns.c.reason)
                    )
                ).all()
            )
            last = (
                (
                    await reader.execute(
                        select(proactive_turns.c.state, proactive_turns.c.reason)
                        .where(proactive_turns.c.started.is_not(None))
                        .order_by(proactive_turns.c.started.desc())
                        .limit(1)
                    )
                )
                .mappings()
                .first()
            )
        return {
            "open_turns": [
                {"state": state, "reason": reason, "count": count} for state, reason, count in rows
            ],
            "last_turn": dict(last) if last is not None else None,
        }
