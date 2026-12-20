"""Run 0180 -> 0181 -> 0180 on the actual schema, then verify head with the startup guard.

Regressions to catch before shipping 0181:
* A missing or unfinished Dream publishes facts, or a rollback becomes a publication.
* A finished run with no audit events gets NULL instead of zero.
* Backfill follows message time, embedding candidates, the last run id, or every run.
* A write at the completion instant is lost, or a later write is included.
* The index, nullability, old rows or downgrade are wrong, or startup needs the index.
"""

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

from yuki.persistence.schema_guard import CanonicalSchemaError, require_canonical_schema

INDEX = "ix_memory_dream_runs_published_state_event_id"
COLUMN = "published_state_event_id"
RESULTS = Path(__file__).resolve().parents[2] / "test-results" / "memory-dream-publication"


@pytest.mark.parametrize(
    ("status", "finished", "expected"),
    [
        ("running", None, None),
        ("completed", "2026-12-18", 0),
        ("partial_failed", "2026-12-20", 42),
    ],
)
def test_backfill_last_dream_publication(tmp_path, monkeypatch, status, finished, expected):
    path = tmp_path / "dream.db"
    url = f"sqlite+aiosqlite:///{path}"
    monkeypatch.setenv("DATABASE_URL", url)
    config = Config("alembic.ini")
    command.upgrade(config, "0180")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        runs = [
            ("target", status, finished),
            ("cancel", "cancelled", "2026-12-21"),
            ("undo", "rolled_back", "2026-12-22"),
            ("next", "running", None),
        ]
        if finished:
            runs.append(("older", "completed", "2026-12-17"))
        db.executemany(
            "INSERT INTO memory_dream_runs(public_id,status,completed_at,mode,"
            "snapshot_max_fact_id,snapshot_created_at,statistics_json,created_at,updated_at) "
            "VALUES(?,?,?,'incremental',8,'2026-12-16','{}','2026-12-16','2026-12-16')",
            runs,
        )
        # Source timestamps predate all runs. Only the audit clock gives the write order.
        db.execute(
            "INSERT INTO memory_facts(id,scope_type,visibility_type,kind,memory_key,category,"
            "content,normalized_content,importance,confidence,source_type,status,created_at,"
            "updated_at) VALUES(8,'self','global','fact','a','a','a','a',3,1,'automatic',"
            "'active','2026-12-01','2026-12-21')"
        )
        db.executemany(
            "INSERT INTO memory_fact_state_events(id,fact_id,action,reason_code,created_at) "
            "VALUES(?,8,?,'fixture',?)",
            [
                (7, "created", "2026-12-19"),
                (42, "confirmed", "2026-12-20"),
                (53, "confirmed", "2026-12-21"),
            ],
        )
        original = db.execute("SELECT * FROM memory_dream_runs ORDER BY id").fetchall()

    command.upgrade(config, "0181")
    with closing(sqlite3.connect(path)) as db:
        columns = {row[1]: row for row in db.execute("PRAGMA table_info(memory_dream_runs)")}
        assert columns[COLUMN][2:4] == ("INTEGER", 0)
        dates = dict(db.execute("SELECT public_id, published_at FROM memory_dream_runs"))
        assert dates == {name: finished if name == "target" else None for name, _, _ in runs}
        values = dict(db.execute(f"SELECT public_id, {COLUMN} FROM memory_dream_runs"))
        assert values == {name: expected if name == "target" else None for name, _, _ in runs}
        plan = db.execute(f"EXPLAIN QUERY PLAN SELECT max({COLUMN}) FROM memory_dream_runs")
        assert any(INDEX in row[3] for row in plan)

    command.downgrade(config, "0180")
    with closing(sqlite3.connect(path)) as db:
        assert INDEX not in {row[1] for row in db.execute("PRAGMA index_list(memory_dream_runs)")}
        assert db.execute("SELECT * FROM memory_dream_runs ORDER BY id").fetchall() == original
        assert not db.execute("PRAGMA foreign_key_check(memory_fact_state_events)").fetchall()

    command.upgrade(config, "head")
    asyncio.run(require_canonical_schema(url))
    with closing(sqlite3.connect(path)) as db:
        assert dict(db.execute(f"SELECT public_id, {COLUMN} FROM memory_dream_runs")) == values
        db.execute(f"DROP INDEX {INDEX}")
        asyncio.run(require_canonical_schema(url))
        db.execute(f"ALTER TABLE memory_dream_runs DROP COLUMN {COLUMN}")
    with pytest.raises(CanonicalSchemaError, match="schema is incomplete"):
        asyncio.run(require_canonical_schema(url))

    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / f"migration-0181-{status}.json").write_text(
        json.dumps(values, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )


def test_pending_prompt_changes_use_partial_indexes_and_cascade(tmp_path, monkeypatch):
    """Pending edits must start empty, clear sparsely and downgrade without changing live rows.

    Replacing a group's member list must not drop the published list. Deleting its
    space must remove it, and the 0180 shape must survive a pending edit.
    """
    path = tmp_path / "pending.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{path}")
    config = Config("alembic.ini")
    command.upgrade(config, "0180")
    person = "ab000000-0000-4000-8000-000000000001"
    space = "ab000000-0000-4000-8000-000000000002"
    fields = {
        "memory_facts": ("prompt_before_title", "TEXT"),
        "memory_resident_sets": ("prompt_before_json", "TEXT"),
        "memory_episode_indexes": ("prompt_before_json", "TEXT"),
        "memory_profiles": ("prompt_before_version", "INTEGER"),
    }
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(
            "INSERT INTO persons(id,enabled,revision,created_at,updated_at) "
            "VALUES(?,1,1,'2026-12-20','2026-12-20')",
            (person,),
        )
        db.execute(
            "INSERT INTO spaces(id,name,enabled,autonomous_enabled,require_mention,revision,"
            "created_at,updated_at) VALUES(?,'G',1,0,1,1,'2026-12-20','2026-12-20')",
            (space,),
        )
        db.execute(
            "INSERT INTO memory_facts(scope_type,visibility_type,kind,memory_key,category,"
            "content,normalized_content,importance,confidence,source_type,status,created_at,"
            "updated_at,title) VALUES('self','global','episode','e','e','e','e',3,1,'automatic',"
            "'active','2026-12-20','2026-12-20','published')"
        )
        db.execute(
            "INSERT INTO memory_profiles(person_id,audience,created_at,updated_at) "
            "VALUES(?,'private','2026-12-20','2026-12-20')",
            (person,),
        )
        db.execute(
            "INSERT INTO memory_episode_indexes(owner_kind,owner_person_id,created_at,updated_at) "
            "VALUES('private',?,'2026-12-20','2026-12-20')",
            (person,),
        )
        db.execute(
            "INSERT INTO memory_resident_sets(owner_kind,source,created_at,updated_at) "
            "VALUES('self','owner','2026-12-20','2026-12-20')"
        )
        before = {table: db.execute(f"SELECT * FROM {table}").fetchall() for table in fields}

    command.upgrade(config, "0181")
    plans = {}
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        for table, (column, kind) in fields.items():
            columns = {row[1]: row for row in db.execute(f"PRAGMA table_info({table})")}
            assert columns[column][2:5] == (kind, 0, None)
            assert db.execute(f"SELECT {column} FROM {table}").fetchall() == [(None,)]
            db.execute(f"UPDATE {table} SET {column}=?", (0 if kind == "INTEGER" else "[]",))
            sql = f"UPDATE {table} SET {column}=NULL WHERE {column} IS NOT NULL"
            plan = [row[3] for row in db.execute(f"EXPLAIN QUERY PLAN {sql}")]
            assert any(f"ix_{table}_{column}" in step for step in plan), plan
            plans[table] = plan
        db.execute(
            "INSERT INTO memory_prompt_members(space_id,person_ids_json) VALUES(?,?)",
            (space, json.dumps([person])),
        )
        db.execute("DELETE FROM spaces WHERE id=?", (space,))
        assert not db.execute("SELECT * FROM memory_prompt_members").fetchall()

    command.downgrade(config, "0180")
    with closing(sqlite3.connect(path)) as db:
        assert not db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='memory_prompt_members'"
        ).fetchall()
        for table in fields:
            assert db.execute(f"SELECT * FROM {table}").fetchall() == before[table]
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / "migration-0181-clear-plans.json").write_text(
        json.dumps(plans, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )
