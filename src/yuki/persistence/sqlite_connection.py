"""Own the native SQLite close and the aiosqlite worker exit after pool invalidation."""

from __future__ import annotations

import asyncio
import sqlite3
import weakref
from collections.abc import Awaitable, Callable
from contextlib import closing
from functools import partial
from typing import Any, cast

import aiosqlite
from sqlalchemy import event
from sqlalchemy.engine import Engine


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

    def _buffer(self, statement: str, parameters: Any, many: bool) -> tuple[Any, ...]:
        # One worker turn owns the cursor, including a failure during fetch or close.
        with closing(self._conn.cursor()) as native:
            if many:
                native.executemany(statement, parameters)
            else:
                native.execute(statement, parameters)
            # sqlite3 discards result rows for executemany, including RETURNING.
            if not many and native.description:
                return native.description, -1, -1, native.fetchall()
            return None, native.rowcount, native.lastrowid, ()

    async def buffered(self, statement: str, parameters: Any, many: bool) -> tuple[Any, ...]:
        # The aiosqlite worker returns the callable's result but has no result annotation.
        submit = cast(Callable[..., Awaitable[tuple[Any, ...]]], self._execute)
        return await submit(self._buffer, statement, parameters, many)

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


def install_buffered_calls(engine: Engine) -> None:
    # An INSERT ... RETURNING batch can still dispatch individual statements.
    # Follow the dialect's chosen call, not the size of the original input.
    event.listen(engine, "do_execute", _execute_buffered)
    event.listen(engine, "do_executemany", partial(_execute_buffered, many=True))


def _execute_buffered(
    cursor: Any, statement: str, parameters: Any, context: Any, *, many: bool = False
) -> bool:
    """Handle only SQLAlchemy's already buffered aiosqlite calls, one statement at a time."""
    if cursor.server_side:
        return False
    adapted = context.root_connection.connection.dbapi_connection
    cursor.description, cursor.rowcount, cursor.lastrowid, rows = adapted.run_async(
        lambda connection: connection.buffered(statement, parameters, many)
    )
    # Keep the dialect's own iteration and result conversion. Its buffered
    # cursor takes a deque even for empty SELECT and RETURNING results.
    cursor._rows.extend(rows)
    return True
