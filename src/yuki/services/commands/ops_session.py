"""Defer session changes until Main has left this turn's conversation slot."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from yuki.admin.audit import add_audit_event
from yuki.admin.models import ControlAuditRef
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.conversation.hydrate import bump_canonical_generation
from yuki.identity.authority import person_is_superuser
from yuki.runtime.work_repository import WorkRepository
from yuki.services.commands.family import CommandRefused, UsageProblem
from yuki.services.commands.results import Caller, others_refused

if TYPE_CHECKING:
    from yuki.conversation.scope import ConversationTurnSnapshot
    from yuki.domain.conversations import ConversationScope
    from yuki.domain.messages import InboundMessage
    from yuki.domain.profiles import UserProfileSnapshot
    from yuki.persistence.database import Database
    from yuki.services.chat import ChatService


@dataclass(slots=True)
class SessionActions:
    snapshot: ConversationTurnSnapshot
    compact: Callable[[str], Awaitable[str]]
    effects: list[Callable[[], Awaitable[None]]]


_current: ContextVar[SessionActions | None] = ContextVar("session_actions", default=None)


@asynccontextmanager
async def session_actions(
    chat: ChatService,
    inbound: InboundMessage,
    identity: ConversationScope,
    profile: UserProfileSnapshot,
    snapshot: ConversationTurnSnapshot | None,
) -> AsyncIterator[None]:
    if snapshot is None:
        yield
        return

    async def compact(focus: str) -> str:
        return await chat.compact(
            replace(inbound, source_event_id=snapshot.trigger_event_id),
            identity,
            profile,
            focus,
            snapshot,
        )

    actions = SessionActions(snapshot, compact, [])
    token = _current.set(actions)
    try:
        yield
    finally:
        _current.reset(token)
    for effect in actions.effects:
        await effect()


class SessionCommands:
    def __init__(self, database: Database) -> None:
        self.database = database

    async def run(self, caller: Caller, action: str, argument: str) -> str:
        if action != "compact" and argument:
            raise UsageProblem()
        actor = caller.actor
        group = actor.space_id is not None
        if group and action != "stop" and not caller.superuser:
            raise others_refused()
        context = _current.get()
        event = actor.trigger_event_id
        if context is None or event is None or event != context.snapshot.trigger_event_id:
            raise CommandRefused("own_message_required", "请在当前会话里自己发消息。")
        snapshot = context.snapshot
        person = caller.person.principal_id.text

        async def apply() -> None:
            if action == "compact":
                await context.compact(argument)
                return
            async with self.database.immediate_session() as writer:
                row = await writer.get(CanonicalConversationModel, snapshot.conversation_id)
                if row is None or row.generation != snapshot.generation:
                    return
                if action == "new":
                    if group and not await person_is_superuser(writer, person):
                        return
                    await bump_canonical_generation(
                        writer, snapshot.conversation_id, event_id=event
                    )
                else:
                    await WorkRepository.cancel_in_session(writer, snapshot.conversation_id)
                await add_audit_event(
                    writer,
                    actor=ControlAuditRef(
                        user_id=actor.user_id,
                        principal_kind="person",
                        principal_id=person,
                        control_request_id=actor.call_id,
                        conversation_key=actor.conversation_key,
                        trigger_event_id=event,
                    ),
                    capability="session",
                    operation=action,
                    target_type="session",
                    target_id=snapshot.conversation_id,
                    before=snapshot.generation,
                    after=row.generation if action == "new" else "停止任务",
                    success=True,
                    error_category=None,
                    duration_seconds=0,
                )

        context.effects.append(apply)
        label = {
            "new": "开始新会话，保留记录和长期记忆",
            "compact": "压缩当前会话的公共历史",
            "stop": "停止这个会话里的任务",
        }[action]
        return f"本轮说完后将{label}。"
