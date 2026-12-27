"""A real 0184 database through upgrade, downgrade, re-upgrade and startup.

Catch before implementing 0185:
* Existing calls are lost, repriced or assigned to today's account.
* API calls, historical calls, zero credits and an unknown rate become indistinguishable.
* The per-account range index includes ordinary API calls or is unusable for a week.
* Rollback changes the 0184 shape or invocation data. Head and ORM disagree, or the
  startup guard depends on a performance index.

Run uv run pytest -q tests/integration/test_plan_usage_migration_e2e.py.
Evidence is written to test-results/plan-usage-migration-e2e.json.
"""

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

from yuki.model_runtime.db_models import ModelInvocationModel
from yuki.persistence.schema_guard import CanonicalSchemaError, require_canonical_schema

INDEX = "ix_model_invocations_plan_created"
ARTIFACT = Path(__file__).resolve().parents[2] / "test-results/plan-usage-migration-e2e.json"


def _schema(db):
    return db.execute(
        "SELECT name, sql FROM sqlite_master WHERE tbl_name='model_invocations' ORDER BY name"
    ).fetchall()


def test_plan_usage_migration_round_trip(tmp_path, monkeypatch):
    path = tmp_path / "plan.db"
    url = f"sqlite+aiosqlite:///{path}"
    monkeypatch.setenv("DATABASE_URL", url)
    config = Config("alembic.ini")
    command.upgrade(config, "0184")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "INSERT INTO model_invocations(task,profile_id,provider,model,success,"
            "prompt_tokens,latency_seconds,created_at,route_head_id,reported_cost) "
            "VALUES('chat_agent','shared','openai','old',1,128,0.2,'2026-12-24','head',0.75)"
        )
        original_schema = _schema(db)
        original = db.execute("SELECT * FROM model_invocations").fetchall()

    command.upgrade(config, "0185")
    with closing(sqlite3.connect(path)) as db, db:
        columns = {row[1]: row for row in db.execute("PRAGMA table_info(model_invocations)")}
        for field in ("plan_account", "plan_credits"):
            assert columns[field][3:5] == (0, None)  # nullable, no default
        assert db.execute("SELECT * FROM model_invocations").fetchall() == [
            (*original[0], None, None)
        ]
        db.executemany(
            "INSERT INTO model_invocations(task,profile_id,provider,model,success,"
            "latency_seconds,created_at,plan_account,plan_credits) "
            "VALUES('chat_agent','shared','openai','new',1,0.3,'2026-12-25',?,?)",
            [("", None), ("plan", 2.5), ("plan", 0.0), ("other", None)],
        )
        states = db.execute(
            "SELECT plan_account, plan_credits FROM model_invocations ORDER BY id"
        ).fetchall()
        assert states == [(None, None), ("", None), ("plan", 2.5), ("plan", 0.0), ("other", None)]
        index = db.execute(f"PRAGMA index_info({INDEX})").fetchall()
        assert [row[2] for row in index] == ["plan_account", "created_at"]
        db.execute("ANALYZE model_invocations")
        entries = db.execute("SELECT stat FROM sqlite_stat1 WHERE idx=?", (INDEX,)).fetchone()
        assert int(entries[0].split()[0]) == 3
        rows = db.execute("SELECT * FROM model_invocations ORDER BY id").fetchall()

    command.downgrade(config, "0184")
    with closing(sqlite3.connect(path)) as db:
        assert _schema(db) == original_schema
        assert db.execute("SELECT * FROM model_invocations ORDER BY id").fetchall() == [
            row[: len(original[0])] for row in rows
        ]
    with pytest.raises(CanonicalSchemaError, match="migration head"):
        asyncio.run(require_canonical_schema(url))

    command.upgrade(config, "0185")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute(
            "SELECT plan_account, plan_credits FROM model_invocations"
        ).fetchall() == [(None, None)] * len(rows)
        plan = db.execute(
            "EXPLAIN QUERY PLAN SELECT sum(plan_credits) FROM model_invocations "
            "WHERE plan_account=? AND plan_account != '' AND created_at >= ?",
            ("plan", "2026-12-22"),
        ).fetchall()
        assert any(INDEX in step[3] for step in plan)
        assert db.execute("PRAGMA foreign_key_check(model_invocations)").fetchall() == []

    command.upgrade(config, "head")
    asyncio.run(require_canonical_schema(url))
    with closing(sqlite3.connect(path)) as db:
        assert {row[1] for row in db.execute("PRAGMA table_info(model_invocations)")} == {
            column.name for column in ModelInvocationModel.__table__.columns
        }
        db.execute(f"DROP INDEX {INDEX}")
    asyncio.run(require_canonical_schema(url))
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    evidence = {
        "revisions": ["0184", "0185", "0184", "0185"],
        "recorded_account_and_credits": states,
        "subscription_index_entries": int(entries[0].split()[0]),
        "query_plan": [step[3] for step in plan],
        "head_guard_passed_without_index": True,
    }
    ARTIFACT.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8")
