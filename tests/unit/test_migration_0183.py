"""0183: a computer's owner lets one Person use one ability of it.

Failure cases written before the migration:

* the upgrade changes an existing device, agent grant or person;
* a grant without its device, owner, grantee, ability, label or request is accepted, or
  one ``request_id`` makes two grants;
* deleting a device leaves its grants behind;
* a Person's computers or a device's grants are found by a table scan;
* the head schema guard rejects the upgraded database;
* a downgrade does not restore the 0182 shape, or the round trip cannot upgrade again.
"""

import asyncio
import sqlite3
from contextlib import closing

import pytest
from alembic import command
from alembic.config import Config

from yuki.persistence.schema_guard import require_canonical_schema

ROW = ("g1", "d1", "p1", "p2", "receive_files", "工作电脑", "r1", "2026-12-25")
INSERT = (
    "INSERT INTO client_device_grants(id,device_id,owner_person_id,grantee_person_id,access,"
    "label,request_id,created_at) VALUES(?,?,?,?,?,?,?,?)"
)


def _schema(connection):
    return connection.execute(
        "SELECT name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()


def test_grants_of_a_computer_are_their_own_table(tmp_path, monkeypatch):
    path = tmp_path / "grants.db"
    url = f"sqlite+aiosqlite:///{path}"
    monkeypatch.setenv("DATABASE_URL", url)
    config = Config("alembic.ini")
    command.upgrade(config, "0182")
    with closing(sqlite3.connect(path)) as connection:
        before = _schema(connection)
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute(
            "INSERT INTO client_devices(id,person_id,token_hash,purpose,label,created_at) "
            "VALUES('d1','p1','hash','connector','Mac','2026-12-25')"
        )
        connection.commit()
        device = connection.execute("SELECT * FROM client_devices").fetchall()

    command.upgrade(config, "head")
    asyncio.run(require_canonical_schema(url))
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("SELECT * FROM client_devices").fetchall() == device
        connection.execute(INSERT, ROW)
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            connection.execute(INSERT, ("g2", *ROW[1:]))
        for position in range(1, len(ROW)):
            row = [f"other-{index}" for index in range(len(ROW))]
            row[position] = None
            with pytest.raises(sqlite3.IntegrityError, match="NOT NULL"):
                connection.execute(INSERT, row)
        for column in ("grantee_person_id", "owner_person_id", "device_id"):
            [plan] = connection.execute(
                f"EXPLAIN QUERY PLAN SELECT id FROM client_device_grants WHERE {column}='x'"
            ).fetchall()
            assert "SEARCH" in plan[3] and "USING INDEX ix_client_device_grants_" in plan[3]
        assert {
            (row[3], row[2], row[6])
            for row in connection.execute("PRAGMA foreign_key_list(client_device_grants)")
        } == {
            ("device_id", "client_devices", "CASCADE"),
            ("owner_person_id", "persons", "CASCADE"),
            ("grantee_person_id", "persons", "CASCADE"),
        }

    command.downgrade(config, "0182")
    with closing(sqlite3.connect(path)) as connection:
        assert _schema(connection) == before
        assert connection.execute("SELECT * FROM client_devices").fetchall() == device
    command.upgrade(config, "head")
    asyncio.run(require_canonical_schema(url))
