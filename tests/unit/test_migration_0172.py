"""0172 retires a public checkpoint only for a change to a source it covers (#768).

Failure cases written before the migration:

* the upgraded triggers differ from the current schema, so the head's schema guard
  rejects the database;
* a checkpoint the old rule had already invalidated (stale projection source
  revision) comes back, although a covered event may have changed under the old
  triggers, which did not record it;
* a valid checkpoint, the projection window, a generation or a chat event changes;
* after the upgrade a newer event's transcript still retires the checkpoint, or a
  change to a covered event does not;
* downgrade leaves retirement statements in the 0171 triggers, or the round trip
  cannot be upgraded again.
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

_COLUMNS = (
    "view_key,epoch_id,revision,tail_ordinal,item_count,byte_size,invalidated_reason,"
    "generation,source_revision,starts_after_event_id,selected_summary_text,"
    "selected_summary_coverage,selected_summary_kind,selected_summary_renderer"
)
_TRIGGERS = (
    "prompt_projection_event_delete",
    "prompt_projection_event_update",
    "prompt_projection_audio_update",
    "prompt_projection_owner_update",
    "prompt_projection_event_metadata_update",
)


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    path = tmp_path_factory.mktemp("checkpoint-covered-source") / "0171.db"
    with pytest.MonkeyPatch.context() as patch:
        _url, identities = _seed_0118(path, patch)
        command.upgrade(Config("alembic.ini"), "0171")
    return path, identities


def _projections(connection):
    return {
        row[0]: row[1:]
        for row in connection.execute(
            f"SELECT {_COLUMNS} FROM prompt_projections ORDER BY view_key"
        )
    }


def _summary(connection, conversation):
    return connection.execute(
        "SELECT selected_summary_text, selected_summary_coverage FROM prompt_projections "
        "WHERE conversation_id=?",
        (conversation,),
    ).fetchone()


def test_upgrade_keeps_valid_checkpoints_and_retires_stale_ones(template, tmp_path, monkeypatch):
    source, (valid, stale, _other) = template
    path = tmp_path / "upgrade.db"
    shutil.copyfile(source, path)
    url = f"sqlite+aiosqlite:///{path}"
    monkeypatch.setenv("DATABASE_URL", url)
    with closing(sqlite3.connect(path)) as connection, connection:
        # A valid paid checkpoint over events 2 and 4; 6 and 8 are newer.
        connection.execute(
            "UPDATE prompt_projections SET selected_summary_text='paid checkpoint', "
            "selected_summary_coverage=5, selected_summary_kind='compact', "
            "selected_summary_renderer=2, source_revision=("
            "SELECT prompt_source_revision FROM canonical_conversations WHERE id=?) "
            "WHERE conversation_id=?",
            (valid, valid),
        )
        # The old rule already dropped this one: its projection revision is stale.
        connection.execute(
            "UPDATE prompt_projections SET selected_summary_text='stale checkpoint', "
            "selected_summary_coverage=3, selected_summary_kind='compact', "
            "selected_summary_renderer=2, source_revision=("
            "SELECT prompt_source_revision - 1 FROM canonical_conversations WHERE id=?) "
            "WHERE conversation_id=?",
            (stale, stale),
        )
        before = _projections(connection)
        protected = {
            table: connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in ("canonical_conversations", "chat_events", "prompt_projection_chunks")
        }

    command.upgrade(Config("alembic.ini"), "0172")

    with closing(sqlite3.connect(path)) as connection, connection:
        after = _projections(connection)
        assert after[valid] == before[valid]
        assert after[stale] == (*before[stale][:-4], None, 0, None, None)
        assert {key: value for key, value in after.items() if key not in {valid, stale}} == {
            key: value for key, value in before.items() if key not in {valid, stale}
        }
        assert {
            table: connection.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in protected
        } == protected
        assert not connection.execute("PRAGMA foreign_key_check").fetchall()
    asyncio.run(require_canonical_schema(url))

    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("UPDATE chat_events SET audio_transcript='new voice' WHERE id=6")
        connection.execute("UPDATE chat_events SET sender_nickname='renamed' WHERE id=8")
        assert _summary(connection, valid) == ("paid checkpoint", 5)
        connection.execute("UPDATE chat_events SET content='corrected source' WHERE id=4")
        assert _summary(connection, valid) == (None, 0)

    command.downgrade(Config("alembic.ini"), "0171")
    with closing(sqlite3.connect(path)) as connection:
        installed = dict(
            connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name IN "
                f"({','.join('?' for _ in _TRIGGERS)})",
                _TRIGGERS,
            ).fetchall()
        )
    assert set(installed) == set(_TRIGGERS)
    assert not any("selected_summary_text" in sql for sql in installed.values())
    command.upgrade(Config("alembic.ini"), "head")
    asyncio.run(require_canonical_schema(url))
