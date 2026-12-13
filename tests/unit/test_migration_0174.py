"""0174 indexes the unresolved effects of a Work tree (#815).

Failure cases written before the migration:

* the upgrade misses the index, or freezes a predicate other than the literal the runtime
  query spells, so the unresolved read silently goes back to evaluating every receipt;
* the index omits an unresolved receipt variant or holds a settled one;
* a page of the unresolved read still plans a full Work scan or a sort;
* the head schema guard rejects the upgraded database;
* downgrade leaves the index or changes other schema, or the round trip cannot upgrade
  again.
"""

import asyncio
import json
import sqlite3
from contextlib import closing

from alembic import command
from alembic.config import Config
from tests.unit.test_work_history_scans import EFFECT_CASES

from yuki.persistence.schema_guard import require_canonical_schema
from yuki.runtime.effect_schema import UNRESOLVED_EFFECT_SQL

INDEX = "ix_runtime_effects_work_unresolved"


def _schema(connection):
    return dict(
        connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    )


def test_upgrade_indexes_exactly_the_unresolved_effects(tmp_path, monkeypatch):
    path = tmp_path / "effects.db"
    url = f"sqlite+aiosqlite:///{path}"
    monkeypatch.setenv("DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "0173")
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute(
            "INSERT INTO runtime_work(id,conversation_id,generation,source_key,source_json,goal,"
            "state,created,updated) VALUES('w','c',1,'s','{}','g','running',1,1)"
        )
        connection.executemany(
            "INSERT INTO runtime_work_effects(effect_key,work_id,kind,state,receipt_json,"
            "created,updated) VALUES(?,'w',?,?,?,1,1)",
            [
                (name, kind, state, json.dumps(receipt))
                for name, (kind, state, receipt, _open) in EFFECT_CASES.items()
            ],
        )
        before = _schema(connection)

    command.upgrade(Config("alembic.ini"), "0174")

    with closing(sqlite3.connect(path)) as connection:
        assert _schema(connection)[INDEX] == (
            f"CREATE INDEX {INDEX} ON runtime_work_effects (work_id, effect_key) "
            f"WHERE {UNRESOLVED_EFFECT_SQL}"
        )
        indexed = connection.execute(
            f"SELECT effect_key FROM runtime_work_effects INDEXED BY {INDEX} "
            f"WHERE work_id='w' AND {UNRESOLVED_EFFECT_SQL} ORDER BY effect_key"
        ).fetchall()
        assert [key for (key,) in indexed] == sorted(
            name for name, case in EFFECT_CASES.items() if case[3]
        )
        plan = [
            row[3]
            for row in connection.execute(
                "EXPLAIN QUERY PLAN SELECT receipt_json FROM runtime_work_effects "
                f"WHERE work_id=? AND effect_key>? AND {UNRESOLVED_EFFECT_SQL} "
                "ORDER BY effect_key LIMIT 128",
                ("w", ""),
            )
        ]
        assert plan == [
            f"SEARCH runtime_work_effects USING INDEX {INDEX} (work_id=? AND effect_key>?)"
        ]
    command.upgrade(Config("alembic.ini"), "head")
    asyncio.run(require_canonical_schema(url))

    command.downgrade(Config("alembic.ini"), "0173")
    with closing(sqlite3.connect(path)) as connection:
        assert _schema(connection) == before
    command.upgrade(Config("alembic.ini"), "head")
    asyncio.run(require_canonical_schema(url))
