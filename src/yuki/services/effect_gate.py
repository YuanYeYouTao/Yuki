"""Per-scope linearization gate for bounded external effects."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from weakref import WeakValueDictionary

from yuki.conversation.scope import ConversationTurnSnapshot


class EffectGateTimeoutError(TimeoutError):
    """The scope gate could not be obtained within its bounded wait."""


class EffectPermitRejectedError(RuntimeError):
    """The generation or coordinator fence rejected an effect."""


FenceValidator = Callable[[ConversationTurnSnapshot], Awaitable[bool]]


@dataclass
class _ScopeGate:
    # The first reader takes the scope and the last one releases it. A queued
    # writer holds the entrance while waiting, so later readers cannot pass it.
    entrance: asyncio.Lock = field(default_factory=asyncio.Lock)
    scope: asyncio.Lock = field(default_factory=asyncio.Lock)
    readers: int = 0


class ConversationEffectGate:
    """Linearize exclusive effects and permit independent reads per scope."""

    def __init__(self) -> None:
        # Holders and waiters retain their own strong reference until exit.
        self._locks: WeakValueDictionary[str, _ScopeGate] = WeakValueDictionary()
        self.superseded_rejections = 0

    @asynccontextmanager
    async def hold(
        self, scope_key: str, *, timeout_seconds: float, shared: bool = False
    ) -> AsyncIterator[None]:
        gate = self._locks.get(scope_key)
        if gate is None:
            self._locks[scope_key] = gate = _ScopeGate()
        try:
            async with asyncio.timeout(timeout_seconds), gate.entrance:
                if not shared or not gate.readers:
                    await gate.scope.acquire()
                if shared:
                    gate.readers += 1
        except TimeoutError as exc:
            raise EffectGateTimeoutError(f"effect gate timed out for {scope_key}") from exc
        try:
            yield
        finally:
            if shared:
                gate.readers -= 1
            if not gate.readers:
                gate.scope.release()

    @asynccontextmanager
    async def permit(
        self,
        snapshot: ConversationTurnSnapshot,
        *,
        validate: FenceValidator,
        timeout_seconds: float,
        shared: bool = False,
    ) -> AsyncIterator[None]:
        """Validate inside the gate and issue a one-use linearization permit."""

        async with self.hold(snapshot.scope_key, timeout_seconds=timeout_seconds, shared=shared):
            if not await validate(snapshot):
                self.superseded_rejections += 1
                raise EffectPermitRejectedError("turn generation was superseded")
            yield
