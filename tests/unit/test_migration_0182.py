"""0182: the hourly extraction and the history rebuild go, distilling from episodes starts.

Failure cases written before the migration:

* the upgrade stops on queued or half-done extraction jobs, or on a rebuild run with items
  and proposals that point at them;
* it removes chat events, facts, their evidence, or settings that are not the rebuild's;
* an episode written before the upgrade is queued for distilling, whatever its status, so
  the first night pays for the whole history;
* a Dream run that was planned or running before the upgrade is planned a second time after
  it, or its clusters read as distilling;
* a night after the upgrade cannot plan, or the queue outlives a forgotten person's facts;
* the head schema guard rejects the upgraded database;
* a downgrade does not restore the 0181 shape, or the round trip cannot upgrade again.
"""

import asyncio
import sqlite3
from contextlib import closing

from alembic import command
from alembic.config import Config

from yuki.memory.dream.repository import DreamRepository
from yuki.persistence.database import Database
from yuki.persistence.schema_guard import require_canonical_schema

PERSON = "00000000-0000-4000-8000-000000000001"
AT = "2026-12-20 00:00:00.000000"


def _schema(connection):
    return dict(
        connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    )


def _insert(connection, table, **values) -> None:
    """Insert one row, filling every other required column with its type's empty value."""

    for _cid, name, kind, required, default, primary in connection.execute(
        f"PRAGMA table_info({table})"
    ).fetchall():
        if name not in values and required and default is None and not primary:
            values[name] = (
                0
                if kind.startswith(("INT", "BOOL", "FLOAT"))
                else AT
                if kind == "DATETIME"
                else "{}"
                if name.endswith("_json")
                else ""
            )
    connection.execute(
        f"INSERT INTO {table}({','.join(values)}) VALUES({','.join('?' * len(values))})",
        tuple(values.values()),
    )


def _seed(connection) -> None:
    # Only the columns the upgrade reads or drops are realistic; the rest stay empty.
    connection.execute("PRAGMA foreign_keys=OFF")
    connection.execute("PRAGMA ignore_check_constraints=ON")
    _insert(connection, "persons", id=PERSON, enabled=1, revision=1, display_name="person-A")
    for index, status in enumerate(("pending", "processing", "failed"), 1):
        _insert(
            connection,
            "chat_events",
            id=index,
            scope_type="private",
            direction="inbound",
            content="hello",
            segments_json="[]",
            canonical_event_id=f"00000000-0000-4000-8000-00000000010{index}",
            author_kind="person",
            author_person_id=PERSON,
            suppression_status="none",
        )
        _insert(
            connection,
            "memory_jobs",
            id=index,
            event_id=index,
            status=status,
            canonical_person_id=PERSON,
            next_attempt_at=AT,
        )
    _insert(connection, "memory_rebuild_runs", id=1, public_id="rebuild", status="extracting")
    _insert(connection, "memory_rebuild_items", id=1, run_id=1, event_id=1, status="staged")
    _insert(
        connection,
        "memory_rebuild_proposals",
        id=1,
        run_id=1,
        item_id=1,
        event_id=1,
        claim_index=0,
        review_status="pending",
        commit_status="pending",
    )
    connection.execute("UPDATE memory_jobs SET rebuild_run_id=1, processing_source='rebuild'")
    for key in ("memory.rebuild_enabled", "memory.dream_enabled"):
        _insert(
            connection,
            "runtime_config_overrides",
            config_key=key,
            scope_type="global",
            value_json="true",
            value_type="boolean",
            apply_mode="hot",
            version=1,
        )
    for index, status in enumerate(("active", "superseded", "invalidated"), 1):
        _insert(
            connection,
            "memory_facts",
            id=index,
            scope_type="self",
            visibility_type="private",
            canonical_visibility_person_id=PERSON,
            kind="episode",
            content=f"old episode {index}",
            importance=3,
            source_type="automatic",
            authority="agent_reflection",
            status=status,
            invalidated_reason="user_retracted" if status == "invalidated" else None,
        )
    _insert(
        connection,
        "memory_evidence",
        id=1,
        fact_id=1,
        event_id=1,
        relation="agent_reflection",
        authority="agent_reflection",
        excerpt="hello",
    )
    for index, status in enumerate(("planned", "running", "completed"), 1):
        _insert(
            connection,
            "memory_dream_runs",
            id=index,
            public_id=f"dream-{index}",
            mode="incremental",
            status=status,
            statistics_json=(
                '{"eligible_facts":0,"ready_facts":0,"missing_embeddings":0,'
                '"ambiguous_bot_facts":0,"partitions":0,"candidate_clusters":0,'
                '"isolated_facts":0,"estimated_model_calls":0}'
            ),
        )
    _insert(
        connection,
        "memory_dream_clusters",
        id=1,
        run_id=2,
        cluster_key="key",
        kind="episode",
        status="pending",
        fact_ids_json="[1]",
    )


KEPT = ("chat_events", "memory_facts", "memory_evidence", "persons")


def _rows(connection, table):
    return connection.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()


def test_upgrade_drops_the_queues_and_starts_distilling_from_here(tmp_path, monkeypatch):
    path = tmp_path / "distill.db"
    url = f"sqlite+aiosqlite:///{path}"
    monkeypatch.setenv("DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "0181")
    with closing(sqlite3.connect(path)) as connection, connection:
        _seed(connection)
        before = {table: _rows(connection, table) for table in KEPT}

    command.upgrade(Config("alembic.ini"), "head")

    asyncio.run(require_canonical_schema(url))
    with closing(sqlite3.connect(path)) as connection:
        tables = _schema(connection)
        assert not [name for name in tables if "rebuild" in name or "memory_jobs" in name]
        assert {table: _rows(connection, table) for table in KEPT} == before
        assert connection.execute(
            "SELECT config_key FROM runtime_config_overrides"
        ).fetchall() == [("memory.dream_enabled",)]
        assert _rows(connection, "memory_distill_pending") == []
        assert connection.execute(
            "SELECT count(*) FROM memory_dream_runs WHERE organize_planned_at IS NULL"
        ).fetchone() == (0,)
        assert connection.execute("SELECT step FROM memory_dream_clusters").fetchall() == [
            ("organize",)
        ]

    async def reads() -> None:
        database = Database(url)
        try:
            repository = DreamRepository(database)
            assert await repository.pending_episodes() == ()
            run = await repository.active_run()
            assert run is not None and run.organize_planned
        finally:
            await database.close()

    asyncio.run(reads())

    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("INSERT INTO memory_distill_pending(fact_id) VALUES(3)")
        connection.execute("DELETE FROM memory_facts WHERE id=3")
        assert _rows(connection, "memory_distill_pending") == []


def test_round_trip_restores_0181(tmp_path, monkeypatch):
    path = tmp_path / "round.db"
    url = f"sqlite+aiosqlite:///{path}"
    monkeypatch.setenv("DATABASE_URL", url)
    command.upgrade(Config("alembic.ini"), "0181")

    def shape():
        with closing(sqlite3.connect(path)) as connection:
            return {
                name: connection.execute(f"PRAGMA table_info({name})").fetchall()
                if sql and sql.upper().startswith("CREATE TABLE")
                else sql
                for name, sql in _schema(connection).items()
            }

    before = shape()
    command.upgrade(Config("alembic.ini"), "head")
    command.downgrade(Config("alembic.ini"), "0181")
    assert shape() == before
    command.upgrade(Config("alembic.ini"), "head")
    asyncio.run(require_canonical_schema(url))
