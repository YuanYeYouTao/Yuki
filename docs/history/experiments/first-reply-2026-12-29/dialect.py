"""Compare the unmodified aiosqlite dialect against Yuki's hook on two memory DBs.

Use the project virtual environment and the command in README.md.
No product files, live databases or network are used.
"""

import asyncio
import hashlib
import json
import sqlite3
import sys
import threading
from collections import Counter
from pathlib import Path

import aiosqlite
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from yuki.persistence.sqlite_connection import (
    CursorClosingConnection,
    SQLiteConnection,
    install_buffered_calls,
)
from yuki.persistence.sqlite_diagnostics import install_sqlite_diagnostics


async def run(optimized):
    events = []
    db_calls = []
    queue = []
    cases = {}
    interruptions = {}
    loop_thread = threading.get_ident()

    class NativeCursor(sqlite3.Cursor):
        def seen(self, kind):
            assert threading.get_ident() != loop_thread
            db_calls.append(kind)

        def execute(self, *args):
            self.seen("execute")
            return super().execute(*args)

        def executemany(self, *args):
            self.seen("executemany")
            return super().executemany(*args)

        def fetchall(self):
            self.seen("fetchall")
            return super().fetchall()

        def fetchmany(self, *args, **kwargs):
            self.seen("fetchmany")
            return super().fetchmany(*args, **kwargs)

        def close(self):
            self.seen("close")
            super().close()

    class Native(CursorClosingConnection):
        def cursor(self):
            db_calls.append("cursor")
            return super().cursor(factory=NativeCursor)

    class Driver(SQLiteConnection):
        async def _execute(self, action, *args, **kwargs):
            queue.append(action.__name__)
            return await super()._execute(action, *args, **kwargs)

    async def creator():
        return await Driver(lambda: sqlite3.connect(":memory:", factory=Native))

    engine = create_async_engine("sqlite+aiosqlite://", async_creator=creator)
    sync = engine.sync_engine
    if optimized:
        install_buffered_calls(sync)
    diagnostic = install_sqlite_diagnostics(sync)
    for name in ("before_cursor_execute", "after_cursor_execute", "handle_error"):
        sa.event.listen(sync, name, lambda *args, n=name: events.append(n))

    def start():
        events.clear()
        db_calls.clear()
        queue.clear()

    def check(label, result):
        cases[label] = dict(result=result, notifications=events.copy())
        interruptions[label] = dict(worker=queue.copy(), native=db_calls.copy())

    def record(result):
        return dict(
            rows_available=result.returns_rows,
            columns=list(result.keys()) if result.returns_rows else None,
            rowcount=result.rowcount,
            lastrowid=result.lastrowid,
            rows=[list(row) for row in result] if result.returns_rows else None,
        )

    try:
        async with engine.begin() as conn:

            async def query(name, stmt, values=None, **opts):
                start()
                try:
                    current = await conn.execute(
                        sa.text(stmt) if isinstance(stmt, str) else stmt,
                        values,
                        execution_options=opts,
                    )
                    result = record(current)
                except sa.exc.DBAPIError as exc:
                    result = dict(error=exc.__class__.__name__, code=exc.orig.sqlite_errorcode)
                check(name, result)

            await query(
                "create", "CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT UNIQUE, tag TEXT)"
            )
            await query("insert", "INSERT INTO t(name) VALUES(:name)", dict(name="first"))
            await query("many", "INSERT INTO t(name) VALUES(:n)", [{"n": "second"}, {"n": "third"}])
            await query("no-params", "SELECT '100%' AS pct", no_parameters=True)
            await query("empty", "SELECT id, name AS x FROM t WHERE 0")
            await query("single-returning", "UPDATE t SET tag='x' WHERE id=1 RETURNING id,tag")
            await query(
                "many-returning",
                "UPDATE t SET tag=:v WHERE id=:id RETURNING id,tag",
                [dict(v="y", id=-1), dict(v="z", id=-2)],
            )
            t = sa.Table(
                "t",
                sa.MetaData(),
                sa.Column("id", sa.Integer, primary_key=True),
                sa.Column("name", sa.String),
                sa.Column("tag", sa.String),
            )
            await query(
                "insertmanyvalues",
                sa.insert(t).returning(t.c.id, t.c.name),
                [dict(name=f"auto_{i}") for i in range(7)],
                insertmanyvalues_page_size=2,
            )
            await query("multi-returning", "UPDATE t SET tag='y' WHERE id<=3 RETURNING id, tag")
            await query("raw-named", "SELECT :n AS alias, :n AS alias, NULL", dict(n=5))
            await query("unique-error", "INSERT INTO t(name) VALUES ('first')")
            await query(
                "fetch-error",
                "SELECT 1 UNION ALL SELECT 2 UNION ALL SELECT abs(-9223372036854775808)",
            )
            await query("syntax-error", "SELECT 1,")
            await query("recovery", "SELECT id, name,tag FROM t ORDER BY id")
            for label, opts in [("stream", {}), ("yield_per", {"yield_per": 2})]:
                start()
                async with conn.stream(
                    sa.text("SELECT id FROM t ORDER BY id"), execution_options=opts
                ) as rows:
                    first = await rows.fetchone()
                    assert "fetchall" not in db_calls
                    nextrows = await rows.fetchmany(2)
                    check(label, [list(first), *map(list, nextrows)])
                interruptions[label]["native"] = list(db_calls)
                interruptions[label]["worker"] = list(queue)
                assert db_calls[-1] == "close"
            await query("after-stream", "SELECT count(*) FROM t")
    finally:
        await engine.dispose()
    return dict(
        cases=cases,
        details=interruptions,
        timings={k: v["count"] for k, v in diagnostic.snapshot().items()},
    )


def main():
    old, new = asyncio.run(run(False)), asyncio.run(run(True))
    report = dict(
        py=sys.version.split()[0],
        sqlalchemy=sa.__version__,
        sqlite=sqlite3.sqlite_version,
        aiosqlite=aiosqlite.__version__,
        sha256=hashlib.sha256(
            Path("src/yuki/persistence/sqlite_connection.py").read_bytes()
        ).hexdigest(),
        old=old,
        new=new,
        mismatches=[name for name in new["cases"] if old["cases"][name] != new["cases"][name]],
    )
    report["calls"] = {
        k: [len(data["details"][k]["worker"]) for data in [old, new]] for k in old["cases"]
    }
    output = Path("test-results/speed/sqlite-dialect-review.json")
    output.parent.mkdir(exist_ok=True, parents=True)
    output.write_text(json.dumps(report, sort_keys=True, indent=2))
    print(output)
    print(len(new["cases"]), report["mismatches"], report["calls"])
    assert old["cases"] == new["cases"]
    assert old["timings"] == new["timings"]
    assert new["cases"]["many-returning"]["result"]["rows_available"] is False
    assert len(new["cases"]["insertmanyvalues"]["result"]["rows"]) == 7
    assert new["cases"]["fetch-error"]["result"]["error"] == "OperationalError"
    for k in ("stream", "yield_per", "no-params"):
        assert old["details"][k] == new["details"][k]
    for k, v in new["details"].items():
        assert Counter(v["native"])["cursor"] == Counter(v["native"])["close"]
        if k not in ("no-params", "stream", "yield_per"):
            assert len(v["worker"]) == new["cases"][k]["notifications"].count(
                "before_cursor_execute"
            )


if __name__ == "__main__":
    main()
