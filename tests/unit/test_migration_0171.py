"""0171 retires selected representations and rebuilds every public window from events.

Failure cases written before the migration:

* a valid public window keeps chunks frozen by the old renderer (prepared trigger bodies,
  target names, cause Space names), so the next pure render of the same event conflicts;
* a window that was already invalidated loses its original reason;
* checkpoint summaries, generations, chat events or paid compact receipts change;
* ``model_context_selections`` or its source trigger survives, or the schema guard of the
  head still expects them;
* the group file quote lookup has no index and scans every outbound event;
* downgrade leaves the 0170 schema incomplete (table, indexes, source trigger) or keeps
  the new index.
"""

import asyncio
import shutil
import sqlite3
from contextlib import closing
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from tests.unit.test_migration_0119 import _seed_0118

from yuki.persistence.schema_guard import require_canonical_schema


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    path = tmp_path_factory.mktemp("event-render-purity") / "0170.db"
    with pytest.MonkeyPatch.context() as patch:
        _seed_0118(path, patch)
        command.upgrade(Config("alembic.ini"), "0170")
    return path


def _projections(connection):
    return {
        row[0]: row[1:]
        for row in connection.execute(
            "SELECT view_key,epoch_id,revision,tail_ordinal,item_count,byte_size,"
            "invalidated_reason,generation,selected_summary_text,selected_summary_coverage "
            "FROM prompt_projections ORDER BY view_key"
        )
    }


def test_upgrade_invalidates_windows_and_drops_selections(template, tmp_path, monkeypatch):
    path = tmp_path / "upgrade.db"
    shutil.copyfile(template, path)
    url = f"sqlite+aiosqlite:///{path}"
    monkeypatch.setenv("DATABASE_URL", url)
    with closing(sqlite3.connect(path)) as connection, connection:
        valid, invalid = connection.execute(
            "SELECT view_key, conversation_id FROM prompt_projections ORDER BY view_key LIMIT 2"
        ).fetchall()
        epoch = connection.execute(
            "SELECT epoch_id FROM prompt_projections WHERE view_key=?", (valid[0],)
        ).fetchone()[0]
        body = '[{"kind":"model_input","event_ids":[1],"message":{"role":"user","content":"x"}}]'
        connection.execute(
            "UPDATE prompt_projections SET tail_ordinal=1,item_count=1,byte_size=?,"
            "invalidated_reason=NULL WHERE view_key=?",
            (len(body), valid[0]),
        )
        connection.execute(
            "INSERT INTO prompt_projection_chunks(view_key,epoch_id,ordinal,payload_json) "
            "VALUES(?,?,1,?)",
            (valid[0], epoch, body),
        )
        connection.execute(
            "UPDATE prompt_projections SET invalidated_reason='capacity' WHERE view_key=?",
            (invalid[0],),
        )
        connection.execute(
            "INSERT INTO model_context_selections(view_key,conversation_id,generation,"
            "source_key,event_ids_json,min_event_id,max_event_id,payload_json,created_at) "
            "VALUES(?,?,1,?,'[1]',1,1,?,'2026-12-05')",
            (valid[0], valid[1], str(uuid4()), body),
        )
        before = _projections(connection)
        protected = {
            table: connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in ("canonical_conversations", "chat_events", "model_context_observations")
        }

    command.upgrade(Config("alembic.ini"), "0171")

    with closing(sqlite3.connect(path)) as connection:
        after = _projections(connection)
        epoch_id, revision, *_rest, generation, summary, coverage = before[valid[0]]
        assert after[valid[0]] == (
            epoch_id,
            revision + 1,
            0,
            0,
            2,
            "event_render_purity",
            generation,
            summary,
            coverage,
        )
        # Retired by the existing chunk trigger, not rewritten.
        assert not connection.execute(
            "SELECT 1 FROM prompt_projection_chunks WHERE view_key=?", (valid[0],)
        ).fetchall()
        assert after[invalid[0]] == before[invalid[0]]
        for key in set(before) - {valid[0], invalid[0]}:
            assert after[key][5] in (before[key][5], "event_render_purity")
            assert after[key][6:] == before[key][6:]
        assert {
            table: connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in protected
        } == protected
        names = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','trigger','index')"
            )
        }
        assert "model_context_selections" not in names
        assert "context_selection_source_changed" not in names
        plan = " ".join(
            str(row[-1])
            for row in connection.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM chat_events "
                "WHERE canonical_conversation_id=? AND direction='outbound' "
                "AND native_message_id IS NULL AND suppression_status='keeper' "
                "AND author_kind='yuki' AND EXISTS (SELECT 1 FROM json_each(segments_json) "
                "WHERE json_extract(value,'$.type')='file' "
                "AND json_extract(value,'$.data.file_id') IN ('/f'))",
                (valid[1],),
            )
        )
        assert "ix_chat_events_unreferenced_outbound" in plan, plan
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
    # The schema guard knows only the current head.
    command.upgrade(Config("alembic.ini"), "head")
    asyncio.run(require_canonical_schema(url))

    command.downgrade(Config("alembic.ini"), "0170")
    with closing(sqlite3.connect(path)) as connection:
        restored = {
            row[0]: row[1]
            for row in connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE tbl_name='model_context_selections' "
                "OR name IN ('context_selection_source_changed', "
                "'ix_chat_events_unreferenced_outbound')"
            )
        }
    assert set(restored) == {
        "model_context_selections",
        "sqlite_autoindex_model_context_selections_1",
        "ix_context_selection_view",
        "ix_context_selection_scope",
        "ix_context_selection_range",
        "context_selection_source_changed",
    }
