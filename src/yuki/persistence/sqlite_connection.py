"""Own the native SQLite close and the aiosqlite worker exit after pool invalidation."""

from __future__ import annotations

import asyncio
import sqlite3
import weakref
from collections.abc import Callable
from typing import Any

import aiosqlite


class RollbackOnCloseConnection(sqlite3.Connection):
    """Closing releases this connection's statements and transaction before the handle.

    CPython 3.12's legacy transaction control closes without ROLLBACK, and a cancelled
    statement stays unfinalized: SQLAlchemy invalidates without closing the cursor and
    the cancellation traceback keeps it. ``sqlite3_close_v2`` then leaves a zombie that
    holds the transaction and its locks until that cursor is collected. ROLLBACK keeps
    the read transaction of a still-active statement, so open cursors are closed first.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._cursors: weakref.WeakSet[sqlite3.Cursor] = weakref.WeakSet()

    def cursor(self, *args: Any, **kwargs: Any) -> Any:
        cursor = super().cursor(*args, **kwargs)
        self._cursors.add(cursor)
        return cursor

    def close(self) -> None:
        try:
            for cursor in self._cursors:
                cursor.close()
            if self.in_transaction:
                self.rollback()
        finally:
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
