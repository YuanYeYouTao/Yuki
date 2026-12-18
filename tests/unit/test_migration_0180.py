"""0180: a grant names one instance and one Person only (owner decisions of 2026-12-18).

Failure cases written before the migration:

* the upgrade loses or rewrites a grant's ID, instance, owner, grantee, label, request,
  creation or revocation facts;
* the upgrade keeps ``space_binding_id``, ``scope_json``, ``environment_json`` or the
  foreign key to ``space_bindings``;
* the grantee index still leads with the group, or is missing, so a grantee's catalog
  plans a table scan; the instance and owner indexes, the ``request_id`` uniqueness or
  the operations' grant index are lost;
* the head schema guard rejects the upgraded database;
* a downgrade over grants made under 0180 drops or invents their group and scope;
* a downgrade of an empty table does not restore the 0179 shape, or the round trip
  cannot upgrade again.
"""

import asyncio
import sqlite3
from contextlib import closing

import pytest
from alembic import command
from alembic.config import Config

from yuki.persistence.schema_guard import require_canonical_schema

KEPT = (
    "id",
    "instance_id",
    "owner_person_id",
    "grantee_person_id",
    "label",
    "request_id",
    "created_at",
    "revoked_at",
    "revoke_request_id",
)


def _schema(connection):
    return dict(
        connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    )


def _seed(connection) -> None:
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.executemany(
        "INSERT INTO external_agent_grants(id,instance_id,owner_person_id,grantee_person_id,"
        "space_binding_id,label,scope_json,environment_json,request_id,created_at,revoked_at,"
        "revoke_request_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        [
            (
                "g1",
                "i1",
                "owner",
                "grantee",
                "sb",
                "Reviewer",
                "{}",
                "{}",
                "r1",
                "2026-12-18",
                None,
                None,
            ),
            (
                "g2",
                "i1",
                "owner",
                "other",
                "sb",
                "Old",
                "{}",
                "{}",
                "r2",
                "2026-12-17",
                "2026-12-18",
                "rv2",
            ),
        ],
    )


def test_upgrade_keeps_grant_facts_and_drops_group_scope_environment(tmp_path, monkeypatch):
    path = tmp_path / "grants.db"
    url = f"sqlite+aiosqlite:///{path}"
    monkeypatch.setenv("DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "0179")
    with closing(sqlite3.connect(path)) as connection, connection:
        _seed(connection)
        before = connection.execute(
            f"SELECT {','.join(KEPT)} FROM external_agent_grants ORDER BY id"
        ).fetchall()

    command.upgrade(Config("alembic.ini"), "0180")

    with closing(sqlite3.connect(path)) as connection:
        columns = [row[1] for row in connection.execute("PRAGMA table_info(external_agent_grants)")]
        assert columns == list(KEPT)
        assert (
            connection.execute(
                f"SELECT {','.join(KEPT)} FROM external_agent_grants ORDER BY id"
            ).fetchall()
            == before
        )
        assert sorted(
            row[2] for row in connection.execute("PRAGMA foreign_key_list(external_agent_grants)")
        ) == ["external_agent_instances", "persons", "persons"]
        indexes = {
            name: [row[2] for row in connection.execute(f"PRAGMA index_info({name})")]
            for (name,) in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='index' "
                "AND tbl_name='external_agent_grants' AND sql IS NOT NULL"
            )
        }
        assert indexes == {
            "ix_external_agent_grants_grantee": ["grantee_person_id"],
            "ix_external_agent_grants_instance": ["instance_id", "grantee_person_id"],
            "ix_external_agent_grants_owner": ["owner_person_id"],
        }
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO external_agent_grants(id,instance_id,owner_person_id,"
                "grantee_person_id,label,request_id,created_at) "
                "VALUES('g3','i1','owner','grantee','x','r1','2026-12-18')"
            )
        plan = [
            row[3]
            for row in connection.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM external_agent_grants "
                "WHERE grantee_person_id IN ('grantee') AND revoked_at IS NULL"
            )
        ]
        assert plan == [
            "SEARCH external_agent_grants USING INDEX ix_external_agent_grants_grantee "
            "(grantee_person_id=?)"
        ]
        assert "ix_external_agent_operations_grant" in _schema(connection)

    command.upgrade(Config("alembic.ini"), "head")
    asyncio.run(require_canonical_schema(url))

    # Grants made under 0180 name no group or scope 0179 could hold: refused, kept.
    with pytest.raises(RuntimeError, match="restore code forward"):
        command.downgrade(Config("alembic.ini"), "0179")
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT count(*) FROM external_agent_grants").fetchone() == (2,)


def test_empty_round_trip_restores_0179(tmp_path, monkeypatch):
    path = tmp_path / "empty.db"
    url = f"sqlite+aiosqlite:///{path}"
    monkeypatch.setenv("DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "0179")
    with closing(sqlite3.connect(path)) as connection:
        columns = [row[1] for row in connection.execute("PRAGMA table_info(external_agent_grants)")]
        indexes = sorted(
            (name, sql)
            for name, sql in _schema(connection).items()
            if name.startswith("ix_external_agent_grants")
        )
    command.upgrade(Config("alembic.ini"), "head")
    command.downgrade(Config("alembic.ini"), "0179")
    with closing(sqlite3.connect(path)) as connection:
        restored = [
            row[1] for row in connection.execute("PRAGMA table_info(external_agent_grants)")
        ]
        assert sorted(restored) == sorted(columns)
        assert "space_bindings" in [
            row[2] for row in connection.execute("PRAGMA foreign_key_list(external_agent_grants)")
        ]
        assert (
            sorted(
                (name, sql)
                for name, sql in _schema(connection).items()
                if name.startswith("ix_external_agent_grants")
            )
            == indexes
        )
    command.upgrade(Config("alembic.ini"), "head")
    asyncio.run(require_canonical_schema(url))
