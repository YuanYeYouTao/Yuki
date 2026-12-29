"""Count actual worker queue submissions via the real async ORM connection.

See speed-plan for failure cases, including the separate cancellation and stream suites.
"""

import sqlite3
from collections import Counter

import aiosqlite
import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import IntegrityError, OperationalError
from tests.integration.test_runtime_dispatch_cost_e2e import save


async def test_buffered_execution_and_stream_are_distinct(database, monkeypatch):
    async with database.immediate_session() as writer:
        await writer.execute(text("CREATE TABLE sample(id INTEGER PRIMARY KEY, data BLOB UNIQUE)"))
    calls = Counter()
    submit = aiosqlite.Connection._execute

    async def count(driver, function, *args, **kwargs):
        calls["jobs"] += 1
        return await submit(driver, function, *args, **kwargs)

    def done(*_):
        calls["sql"] += 1

    monkeypatch.setattr(aiosqlite.Connection, "_execute", count)
    engine = database.engine.sync_engine
    event.listen(engine, "after_cursor_execute", done)
    try:
        async with database.immediate_session() as writer:
            calls.clear()
            insert = text("INSERT INTO sample(data) VALUES (:v)")
            result = await writer.execute(insert, {"v": b"one"})
            assert (result.rowcount, result.lastrowid) == (1, 1)
            many = await writer.execute(insert, [{"v": b"two"}, {"v": b"three"}])
            assert many.rowcount == 2
            returned = await writer.execute(
                text("UPDATE sample SET data=:value WHERE id=2 RETURNING id,data"),
                {"value": b"fresh"},
            )
            assert returned.all() == [(2, b"fresh")]
            selected = await writer.execute(text("SELECT data AS item FROM sample ORDER BY id"))
            assert list(selected.keys()) == ["item"]
            assert selected.scalars().all() == [b"one", b"fresh", b"three"]
            empty = await writer.execute(text("SELECT id FROM sample WHERE 0"))
            assert list(empty.keys()) == ["id"] and empty.all() == []
            buffered = dict(calls)
        async with database.read_session() as reader:
            calls.clear()
            stream = await reader.stream_scalars(
                text("SELECT id FROM sample ORDER BY id").execution_options(yield_per=1)
            )
            first = await anext(stream)
            read_first = calls["jobs"]
            assert first == 1 and [item async for item in stream] == [2, 3]
            assert calls["jobs"] > read_first
            streamed = dict(calls)
        with pytest.raises(IntegrityError) as failed:
            async with database.immediate_session() as writer:
                await writer.execute(insert, {"v": b"later"})
                await writer.execute(insert, {"v": b"one"})
        assert failed.value.orig.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE
        async with database.read_session() as reader:
            with pytest.raises(OperationalError):
                await reader.execute(text("SELECT 1 UNION ALL SELECT abs(-9223372036854775808)"))
            assert await reader.scalar(text("SELECT count(*) FROM sample")) == 3
    finally:
        event.remove(engine, "after_cursor_execute", done)
    save("sqlite-calls", dict(buffered=buffered, streamed=streamed))
    assert buffered["jobs"] == buffered["sql"]
