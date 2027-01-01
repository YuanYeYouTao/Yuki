"""Upgrade real 0191 group profiles and reopen them with the application.

Failures to catch before 0192: missing or shared marks, changed names or ownership,
legacy inserts without defaults, lost marks on reopen, an unindexed member lookup,
startup accepting an incomplete schema, or rollback losing existing observations.
"""

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config

from yuki.identity.db_models import AccountSpaceProfileModel
from yuki.persistence.schema_guard import CanonicalSchemaError, require_canonical_schema


def test_observed_group_accounts_survive_upgrade(tmp_path, monkeypatch):
    path = tmp_path / "groups.db"
    url = f"sqlite+aiosqlite:///{path}"
    monkeypatch.setenv("DATABASE_URL", url)
    config = Config("alembic.ini")
    command.upgrade(config, "0191")
    account, space, group = (str(uuid4()) for _ in range(3))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute(
            "INSERT INTO accounts(id,platform,external_account_id,created_at,updated_at) "
            "VALUES(?,'qq','alice',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)",
            (account,),
        )
        db.execute(
            "INSERT INTO spaces(id,name,enabled,autonomous_enabled,require_mention,revision,"
            "created_at,updated_at) VALUES(?,'club',1,0,1,1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)",
            (space,),
        )
        db.execute(
            "INSERT INTO space_bindings(id,space_id,platform,external_space_id,display_name,"
            "status,revision,first_seen_at,last_seen_at,created_at,updated_at) "
            "VALUES(?,?,'qq','club','','active',1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,"
            "CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)",
            (group, space),
        )
        legacy_insert = (
            "INSERT INTO account_space_profiles(account_id,space_binding_id,display_name,"
            "first_seen_at,last_seen_at) VALUES(?,?,'Alice',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"
        )
        db.execute(legacy_insert, (account, group))
        original = db.execute("SELECT * FROM account_space_profiles").fetchone()

    command.upgrade(config, "head")
    asyncio.run(require_canonical_schema(url))
    read = "SELECT bot_marked,bot_revision FROM account_space_profiles"
    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute(read).fetchall() == [(0, 1)]
        db.execute("UPDATE account_space_profiles SET bot_marked=1,bot_revision=2")
    with closing(sqlite3.connect(path)) as db:
        reopened = db.execute(read).fetchall()
        assert reopened == [(1, 2)]
        plan = db.execute(
            f"EXPLAIN QUERY PLAN {read} WHERE account_id=? AND space_binding_id=?",
            (account, group),
        ).fetchall()
        assert all("SCAN" not in row[3] for row in plan)
    command.downgrade(config, "0191")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT * FROM account_space_profiles").fetchone() == original
    command.upgrade(config, "head")
    asyncio.run(require_canonical_schema(url))
    with closing(sqlite3.connect(path)) as db, db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(account_space_profiles)")}
        assert columns == set(AccountSpaceProfileModel.__table__.columns.keys())
        db.execute("DELETE FROM account_space_profiles")
        db.execute(legacy_insert, (account, group))
        defaults = db.execute(read).fetchone()
        assert defaults == (0, 1)
        assert not db.execute("PRAGMA foreign_key_check(account_space_profiles)").fetchall()
        db.execute("ALTER TABLE account_space_profiles DROP COLUMN bot_marked")
    with pytest.raises(CanonicalSchemaError):
        asyncio.run(require_canonical_schema(url))
    target = Path(__file__).resolve().parents[2] / "test-results/group-bot-mark/migration.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(
            {"defaults": defaults, "plan": [row[3] for row in plan], "reopened": reopened},
            indent=2,
        )
        + "\n"
    )
