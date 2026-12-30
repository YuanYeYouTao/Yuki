"""Resizable FIFO admission for independent service queues."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from types import TracebackType


class Capacity:
    """One event loop owns admissions. Shrinking never revokes a granted slot."""

    def __init__(self, limit: int) -> None:
        self._active = 0
        self._waiting: OrderedDict[asyncio.Future[None], None] = OrderedDict()
        self.resize(limit)

    def locked(self) -> bool:
        return self._active >= self._limit

    def resize(self, limit: int) -> None:
        if limit < 1:
            raise ValueError("capacity must be positive")
        self._limit = limit
        self._admit()

    def _admit(self) -> None:
        while self._waiting and not self.locked():
            waiter, _ = self._waiting.popitem(last=False)
            if not waiter.cancelled():
                self._active += 1
                waiter.set_result(None)

    async def acquire(self) -> bool:
        if not self.locked():
            self._active += 1
            return True
        waiter = asyncio.get_running_loop().create_future()
        self._waiting[waiter] = None
        try:
            await waiter
        except asyncio.CancelledError:
            if waiter.cancelled():
                self._waiting.pop(waiter, None)
            else:
                # Granted, then cancelled before the caller could enter.
                self.release()
            raise
        return True

    def release(self) -> None:
        self._active -= 1
        self._admit()

    async def __aenter__(self) -> None:
        await self.acquire()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.release()
