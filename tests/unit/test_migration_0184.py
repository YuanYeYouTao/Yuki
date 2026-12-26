"""0184: skills, their versions and the published directory (#958).

Failure cases written before the migration:

* the upgrade changes an existing person or event;
* two skills share a name, or two versions of one skill share a number;
* a skill that is not common has no teacher, so that it would belong to nobody;
* an unknown status is accepted;
* deleting a skill leaves its versions; deleting an event deletes a version or is
  slowed down by a scan of the versions;
* forgetting a person keeps their ID on an approved skill or keeps their directory;
* the head schema guard rejects the upgraded database;
* a downgrade does not restore the 0183 shape, or the round trip cannot upgrade again.
"""

import asyncio
import sqlite3
from contextlib import closing

import pytest
from alembic import command
from alembic.config import Config

from yuki.persistence.schema_guard import require_canonical_schema

DAY = "2026-12-26"
PERSON = "12345678-1234-4123-8123-123456789001"
SKILL = (
    "INSERT INTO skills(id,name,status,common,pinned,version,teacher_person_id,use_count,"
    "created_at,updated_at) VALUES(?,?,?,?,0,1,?,0,?,?)"
)
VERSION = (
    "INSERT INTO skill_versions(skill_id,version,purpose,body,author_person_id,source_event_id,"
    "created_at) VALUES(?,?,'when','how',?,?,?)"
)


def _schema(connection):
    return connection.execute(
        "SELECT name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()


def test_skills_keep_their_versions_and_lose_only_their_people(tmp_path, monkeypatch):
    path = tmp_path / "skills.db"
    url = f"sqlite+aiosqlite:///{path}"
    monkeypatch.setenv("DATABASE_URL", url)
    config = Config("alembic.ini")
    command.upgrade(config, "0183")
    with closing(sqlite3.connect(path)) as connection:
        before = _schema(connection)

    command.upgrade(config, "head")
    asyncio.run(require_canonical_schema(url))
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(
            "INSERT INTO persons(id,display_name,enabled,is_superuser,revision,created_at,"
            "updated_at) VALUES(?,'',1,0,1,?,?)",
            (PERSON, DAY, DAY),
        )
        connection.execute(SKILL, (1, "a", "active", 1, PERSON, DAY, DAY))
        connection.execute(VERSION, (1, 1, PERSON, None, DAY))
        for values, problem in (
            ((2, "a", "active", 1, PERSON, DAY, DAY), "UNIQUE"),
            ((2, "b", "gone", 1, PERSON, DAY, DAY), "CHECK"),
            ((2, "b", "active", 0, None, DAY, DAY), "CHECK"),
        ):
            with pytest.raises(sqlite3.IntegrityError, match=problem):
                connection.execute(SKILL, values)
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            connection.execute(VERSION, (1, 1, PERSON, None, DAY))
        for person in (None, PERSON):
            connection.execute(
                "INSERT INTO skill_directories(person_id,entries_json,published_at) "
                "VALUES(?,'[]',?)",
                (person, DAY),
            )
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            connection.execute(
                "INSERT INTO skill_directories(person_id,entries_json,published_at) "
                "VALUES(?,'[]',?)",
                (PERSON, DAY),
            )
        for table, column in (
            ("skills", "teacher_person_id"),
            ("skill_versions", "author_person_id"),
            ("skill_versions", "source_event_id"),
            ("skill_directories", "person_id"),
        ):
            [plan] = connection.execute(
                f"EXPLAIN QUERY PLAN SELECT id FROM {table} WHERE {column}='1'"
            ).fetchall()
            assert "SEARCH" in plan[3], (table, column, plan)
        connection.execute("DELETE FROM persons WHERE id=?", (PERSON,))
        assert connection.execute("SELECT teacher_person_id FROM skills").fetchall() == [(None,)]
        assert connection.execute("SELECT author_person_id FROM skill_versions").fetchall() == [
            (None,)
        ]
        assert connection.execute("SELECT person_id FROM skill_directories").fetchall() == [(None,)]
        connection.execute("DELETE FROM skills WHERE id=1")
        assert connection.execute("SELECT * FROM skill_versions").fetchall() == []
        connection.commit()

    command.downgrade(config, "0183")
    with closing(sqlite3.connect(path)) as connection:
        assert _schema(connection) == before
        assert connection.execute("SELECT id FROM persons").fetchall() == []
    command.upgrade(config, "head")
    asyncio.run(require_canonical_schema(url))
