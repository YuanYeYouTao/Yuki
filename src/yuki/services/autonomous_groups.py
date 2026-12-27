"""Coalesce ordinary group replies during each conversation's quiet window."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sqlalchemy.exc import SQLAlchemyError

from yuki.admin.config_service import RuntimeConfigService
from yuki.conversation.scope import runtime_conversation_key
from yuki.domain.messages import InboundMessage
from yuki.llm.base import LLMError
from yuki.runtime.observability import (
    RuntimeTurnCorrelation,
    bind_runtime_turn,
    new_runtime_turn_id,
)
from yuki.runtime.origin import TurnOrigin
from yuki.services.turn_coordinator import TurnInterruptedError, TurnSupersededError

if TYPE_CHECKING:
    from yuki.services.semantic_participation import SemanticParticipationService

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _GroupState:
    # Admission uses the latest observation; durable history already lives in the ledger.
    message: InboundMessage
    # Host-owned ordinary admission for the latest implicit human source.
    ordinary_attempt: Callable[[], Awaitable[int]]
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None


class AutonomousGroupService:
    """Debounce ordinary admission for the latest implicit group input."""

    def __init__(
        self,
        *,
        runtime_config: RuntimeConfigService,
        participation: SemanticParticipationService | None = None,
    ) -> None:
        self._participation = participation
        self._runtime_config = runtime_config
        self._states: dict[str, _GroupState] = {}
        self._closed = False

    def observe(
        self,
        message: InboundMessage,
        *,
        ordinary_attempt: Callable[[], Awaitable[int]],
    ) -> None:
        group_id = message.group_id
        if self._closed or group_id is None:
            return
        scope_key = runtime_conversation_key(identity=message.scope(), inbound=message)
        state = self._states.get(scope_key)
        if state is None:
            state = _GroupState(message=message, ordinary_attempt=ordinary_attempt)
            self._states[scope_key] = state
        else:
            # Classification may finish out of order. An older source
            # must neither replace the newer slot nor extend its quiet window.
            latest = state.message.source_event_id
            source = message.source_event_id
            if latest is not None and source is not None and source < latest:
                return
            state.message = message
            state.ordinary_attempt = ordinary_attempt
            if source is not None and source == latest:
                self._ensure_task(scope_key, state)
                return
        state.changed.set()
        self._ensure_task(scope_key, state)

    def is_current_ordinary_input(self, message: InboundMessage) -> bool:
        scope_key = runtime_conversation_key(identity=message.scope(), inbound=message)
        state = self._states.get(scope_key)
        return (
            state is not None
            and state.message.source_event_id == message.source_event_id
            and not state.changed.is_set()
        )

    def _ensure_task(self, scope_key: str, state: _GroupState) -> None:
        """Keep exactly one coalescing worker alive for one group."""

        if self._closed:
            return
        if state.task is not None and not state.task.done():
            return
        task = asyncio.create_task(
            self._after_silence(scope_key),
            name="conversation-scope-autonomous",
        )
        state.task = task

        def task_done(completed: asyncio.Task[None]) -> None:
            self._task_done(scope_key, completed)

        task.add_done_callback(task_done)

    def _task_done(self, scope_key: str, completed: asyncio.Task[None]) -> None:
        """Own a detached task, consume its outcome, and release its state reference."""

        try:
            completed.result()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.exception(
                "autonomous_group_task_failed exception_category=%s",
                type(exc).__name__,
            )
        state = self._states.get(scope_key)
        if state is None or state.task is not completed:
            return
        state.task = None
        # A message can arrive between the worker's final event check and this
        # callback. Its event is the hand-off that prevents that update being lost.
        if state.changed.is_set() and not self._closed:
            self._ensure_task(scope_key, state)
        else:
            self._states.pop(scope_key, None)

    async def _after_silence(self, scope_key: str) -> None:
        state = self._states[scope_key]
        while state.changed.is_set():
            state.changed.clear()
            try:
                runtime = await self._runtime_config.snapshot(group_id=state.message.space_id)
                try:
                    await asyncio.wait_for(
                        state.changed.wait(),
                        timeout=runtime.conversation_policy().autonomous_debounce_seconds,
                    )
                except TimeoutError:
                    pass
                if state.changed.is_set():
                    continue
                correlation = RuntimeTurnCorrelation(
                    turn_id=new_runtime_turn_id(), origin=TurnOrigin.USER_MESSAGE
                )
                with bind_runtime_turn(correlation):
                    await state.ordinary_attempt()
            except (TurnInterruptedError, TurnSupersededError):
                pass
            except (SQLAlchemyError, LLMError, OSError, RuntimeError, ValueError, TypeError) as exc:
                logger.warning(
                    "autonomous_group_task_failed exception_category=%s",
                    type(exc).__name__,
                )

    def observe_context(self, message: InboundMessage, *, direct: bool) -> None:
        if self._participation is not None:
            self._participation.observe_context(message, direct=direct)

    async def close(self) -> None:
        self._closed = True
        tasks = [
            state.task
            for state in self._states.values()
            if state.task is not None and not state.task.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._states.clear()
