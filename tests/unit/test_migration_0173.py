"""0173 drops dead schema and adds the missing lookup indexes (#813, #783, #784, #815).

Failure cases written before the migration:

* the upgrade fails on a database that still holds rows in the dead tables (a recall
  item cascades from its receipt) or values in the two dropped columns;
* a trigger body still names a dropped column: SQLite does not check trigger bodies
  when it drops a column, so the next privacy-generation change or observation delete
  fails at run time;
* a surviving row changes: the Work journal, observations, Work, inputs, chat events;
* deleting an observation no longer releases the ``observation`` artifact refs that
  rows written before 2026-10-13 may still own;
* a new index is missing, or a foreign-key child lookup on ``chat_events`` still scans;
* an unused ``chat_events`` index survives the upgrade, or downgrade does not bring it
  back;
* the head schema guard rejects the upgraded database, or a foreign key breaks;
* downgrade does not restore the 0172 tables, indexes and triggers (equal up to
  whitespace, the two columns back), or the round trip cannot upgrade again.
"""

import asyncio
import shutil
import sqlite3
from contextlib import closing

import pytest
from alembic import command
from alembic.config import Config
from tests.unit.test_migration_0119 import _seed_0118

from yuki.persistence.schema_guard import require_canonical_schema

NOW = "2026-12-06 00:00:00"
DEAD = (
    "memory_recall_receipts",
    "memory_recall_items",
    "memory_activation_states",
    "memory_reflection_jobs",
    "memory_dream_runtime",
    "runtime_automation_budgets",
    "processed_events",
)
UNUSED_CHAT_EVENT_INDEXES = {
    "ix_chat_events_sender_time",
    "ix_chat_events_group_time",
    "ix_chat_events_private_peer_time",
    "ix_chat_events_bot_scope_private_id",
}
LOOKUPS = {
    "runtime_work_inputs": ("event_id", "ix_runtime_work_inputs_event"),
    "memory_tool_receipts": ("trigger_event_id", "ix_memory_tool_receipts_trigger_event"),
    "memory_fact_relations": ("source_event_id", "ix_memory_fact_relations_source_event"),
    "memory_fact_state_events": ("source_event_id", "ix_memory_fact_state_events_source_event"),
    "model_context_observations": ("source_event_id", "ix_context_observation_source_event"),
    "memory_rebuild_proposals": ("event_id", "ix_memory_rebuild_proposals_event"),
    "external_agent_operations": ("instance_id", "ix_external_agent_operations_instance"),
}
OBSERVATION_COLUMNS = (
    "id,conversation_id,generation,actor_id,read_scope,source_key,source_work_id,"
    "source_event_id,version,privacy_generation,payload_json,summary_view_key,created_at"
)
SURVIVING = (
    "runtime_work",
    "runtime_work_inputs",
    "chat_events",
    "tool_artifacts",
    "tool_artifact_refs",
    "canonical_conversations",
)


def _schema(connection):
    return {
        (kind, name): " ".join((sql or "").split())
        for kind, name, sql in connection.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"
        )
    }


def _columns(connection, table):
    return {
        (row[1], row[2], row[3], row[4])
        for row in connection.execute(f'PRAGMA table_info("{table}")')
    }


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    path = tmp_path_factory.mktemp("dead-schema") / "0172.db"
    with pytest.MonkeyPatch.context() as patch:
        _url, identities = _seed_0118(path, patch)
        command.upgrade(Config("alembic.ini"), "0172")
    conversation = identities[0]
    with closing(sqlite3.connect(path)) as connection, connection:
        work_id = connection.execute(
            "SELECT id FROM runtime_work WHERE conversation_id=?", (conversation,)
        ).fetchone()[0]
        connection.execute(
            "INSERT INTO runtime_work_journal(work_id,chain_id,contract,source_revision,phase,"
            "payload_json,archived_journal_json,updated) "
            "VALUES(?,'chain','current:1',1,'response','{\"paid\":\"reply\"}',?,1)",
            (work_id, '{"payload_json":"{}","contract":"retired:1"}'),
        )
        connection.execute(
            "INSERT INTO runtime_work_inputs(conversation_id,generation,source_key,event_id,"
            "work_id,kind,state,created) VALUES(?,1,'input:1',2,?,'message','consumed',1)",
            (conversation, work_id),
        )
        for identity, event in (("observation-old", 2), ("observation-new", None)):
            connection.execute(
                "INSERT INTO model_context_observations(id,conversation_id,generation,actor_id,"
                "read_scope,source_key,source_event_id,version,privacy_generation,payload_json,"
                "parent_sources_json,created_at) VALUES(?,?,1,'actor','main',?,?,1,0,'{}',?,?)",
                (
                    identity,
                    conversation,
                    f"source:{identity}",
                    event,
                    '[["observation-new",1]]' if identity == "observation-old" else "[]",
                    NOW,
                ),
            )
        connection.execute(
            "INSERT INTO tool_artifacts(handle_id,provider_id,tool_name,relative_path,"
            "media_type,byte_size,created_at,expires_at) "
            "VALUES('note','provider','tool','note.txt','text/plain',4,?,?)",
            (NOW, NOW),
        )
        connection.execute(
            "INSERT INTO tool_artifact_refs VALUES('observation','observation-old','note')"
        )
        # Dead tables still hold rows on a real database.
        connection.execute("PRAGMA foreign_keys=OFF")
        connection.execute(
            "INSERT INTO memory_recall_receipts(id,turn_id,origin,mode,purpose,created_at,"
            "updated_at,expires_at) VALUES(1,'turn','chat','none','recall',?,?,?)",
            (NOW, NOW, NOW),
        )
        connection.execute(
            "INSERT INTO memory_recall_items(receipt_id,fact_id,target_role) VALUES(1,1,'r')"
        )
        connection.execute(
            "INSERT INTO memory_activation_states(fact_id,activation,activation_updated_at) "
            "VALUES(1,0.5,?)",
            (NOW,),
        )
        connection.execute(
            "INSERT INTO memory_reflection_jobs(fingerprint,issue_type,fact_id,next_attempt_at,"
            "created_at,updated_at) VALUES('f','duplicate',1,?,?,?)",
            (NOW, NOW, NOW),
        )
        connection.execute("INSERT INTO memory_dream_runtime VALUES(1,?)", (NOW,))
        connection.execute("INSERT INTO runtime_automation_budgets(run_id) VALUES(1)")
        connection.execute("INSERT INTO processed_events VALUES('event',?,?)", (NOW, NOW))
    return path


def test_upgrade_drops_dead_schema_keeps_rows_and_indexes_lookups(template, tmp_path, monkeypatch):
    path = tmp_path / "upgrade.db"
    shutil.copyfile(template, path)
    url = f"sqlite+aiosqlite:///{path}"
    monkeypatch.setenv("DATABASE_URL", url)
    with closing(sqlite3.connect(path)) as connection:
        before_schema = _schema(connection)
        before_columns = {
            table: _columns(connection, table)
            for table in ("runtime_work_journal", "model_context_observations")
        }
        surviving = {
            table: connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in SURVIVING
        }
        journal = connection.execute(
            "SELECT work_id,chain_id,contract,source_revision,phase,payload_json,updated "
            "FROM runtime_work_journal"
        ).fetchall()
        observations = connection.execute(
            f"SELECT {OBSERVATION_COLUMNS} FROM model_context_observations ORDER BY id"
        ).fetchall()

    command.upgrade(Config("alembic.ini"), "0173")

    with closing(sqlite3.connect(path)) as connection, connection:
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master")}
        assert not tables & set(DEAD)
        assert not tables & UNUSED_CHAT_EVENT_INDEXES
        assert "archived_journal_json" not in {
            row[0] for row in _columns(connection, "runtime_work_journal")
        }
        assert "parent_sources_json" not in {
            row[0] for row in _columns(connection, "model_context_observations")
        }
        assert not connection.execute(
            "SELECT name FROM sqlite_master WHERE sql LIKE '%parent_sources_json%' "
            "OR sql LIKE '%archived_journal_json%'"
        ).fetchall()
        assert {
            table: connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in SURVIVING
        } == surviving
        assert connection.execute("SELECT * FROM runtime_work_journal").fetchall() == journal
        assert (
            connection.execute(
                f"SELECT {OBSERVATION_COLUMNS} FROM model_context_observations ORDER BY id"
            ).fetchall()
            == observations
        )
        for table, (column, index) in LOOKUPS.items():
            plan = " ".join(
                row[3]
                for row in connection.execute(
                    f"EXPLAIN QUERY PLAN SELECT 1 FROM {table} WHERE {column}=?", (1,)
                )
            )
            assert f"USING COVERING INDEX {index}" in plan, plan
        plan = " ".join(
            row[3]
            for row in connection.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM runtime_work WHERE conversation_id=? "
                "AND generation=? AND runtime_work.state NOT IN "
                "('completed', 'failed', 'cancelled') ORDER BY created",
                ("c", 1),
            )
        )
        assert "ix_runtime_work_open_scope" in plan and "TEMP B-TREE" not in plan, plan
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
    command.upgrade(Config("alembic.ini"), "head")
    asyncio.run(require_canonical_schema(url))

    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("PRAGMA foreign_keys=ON")
        # An observation written before 2026-10-13 still releases its artifact refs.
        connection.execute("DELETE FROM model_context_observations WHERE id='observation-old'")
        assert not connection.execute("SELECT * FROM tool_artifact_refs").fetchall()
        # Both privacy triggers run on the new table shape.
        connection.execute("INSERT INTO execution_trace_state(id,privacy_generation) VALUES(1,0)")
        connection.execute("UPDATE execution_trace_state SET privacy_generation=1")
        assert not connection.execute("SELECT * FROM model_context_observations").fetchall()
        connection.execute("DELETE FROM chat_events WHERE id=2")
        assert connection.execute("SELECT event_id FROM runtime_work_inputs").fetchall() == [
            (None,)
        ]

    shutil.copyfile(template, path)
    command.upgrade(Config("alembic.ini"), "0173")
    command.downgrade(Config("alembic.ini"), "0172")
    with closing(sqlite3.connect(path)) as connection:
        restored = _schema(connection)
        assert {("index", name) for name in UNUSED_CHAT_EVENT_INDEXES} <= set(restored)
        for table in ("runtime_work_journal", "model_context_observations"):
            assert _columns(connection, table) == before_columns[table]
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
    rebuilt = {("table", "runtime_work_journal"), ("table", "model_context_observations")}
    assert {key: sql for key, sql in restored.items() if key not in rebuilt} == {
        key: sql for key, sql in before_schema.items() if key not in rebuilt
    }
    command.upgrade(Config("alembic.ini"), "head")
    asyncio.run(require_canonical_schema(url))
