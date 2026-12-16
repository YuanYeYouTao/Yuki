"""Own the native SQLite close and the aiosqlite worker exit after pool invalidation."""

from __future__ import annotations

import asyncio
import sqlite3
import weakref
from collections.abc import Callable
from typing import Any

import aiosqlite


class CursorClosingConnection(sqlite3.Connection):
    """Closing closes this connection's cursors first, so the native close is real.

    An unfinalized statement makes ``sqlite3_close_v2`` leave a zombie handle that keeps
    its transaction and locks until the statement is finalized. A cancelled statement is
    left that way: SQLAlchemy invalidates without closing the cursor, and the
    cancellation traceback keeps it. With the cursors closed the handle really closes,
    and SQLite rolls back the unfinished transaction itself.

    Only cursors made through ``cursor()`` are tracked: the C shortcuts ``execute``,
    ``executemany`` and ``executescript`` bypass that method, and Database has no such
    caller.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._cursors: weakref.WeakSet[sqlite3.Cursor] = weakref.WeakSet()

    def cursor(self, *args: Any, **kwargs: Any) -> Any:
        cursor = super().cursor(*args, **kwargs)
        self._cursors.add(cursor)
        return cursor

    def close(self) -> None:
        for cursor in self._cursors:
            cursor.close()
        super().close()


class SQLiteConnection(aiosqlite.Connection):
    """One close request, one completion, including SQLAlchemy force termination.

    aiosqlite 0.22.1 stop() queues physical close and returns its future.
    SQLAlchemy's force-terminate path discards that future. Retaining it here
    lets the writer wait for the same operation without guessing from pool events.
    """

    def __init__(self, connector: Callable[[], sqlite3.Connection]) -> None:
        super().__init__(connector, iter_chunk_size=64)
        self.physical_exit: asyncio.Future[Any] | None = None

    def stop(self) -> asyncio.Future[Any] | None:
        if self.physical_exit is None:
            self.physical_exit = super().stop()
        return self.physical_exit

    async def close(self) -> None:
        # stop's close-and-stop function clears _connection only after close
        # succeeds. Cancellation must not cancel the physical completion future.
        completion = self.stop()
        if completion is not None:
            await asyncio.shield(completion)
