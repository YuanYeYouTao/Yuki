"""0169 moves already frozen own-message lines to the uniform user-side role.

Failure cases written before the migration (task book §5):

* a current public window or selected representation keeps an assistant line, so the
  next request still shows Yuki answering in plain text;
* the rewrite changes any content, event IDs, key order or encoding, so the next commit
  of the same event raises ``selected representation is immutable``;
* the chunk byte accounting drifts from the stored payloads;
* paid compact receipts (``model_context_observations``) are rewritten;
* a second run changes anything.
"""

import importlib
import json

from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text


def _encode_item(item):
    # The stored JSON form of a frozen fragment at that schema version.
    return json.dumps(item, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


OWN = {
    "kind": "model_input",
    "event_ids": [12, 13],
    "message": {"role": "assistant", "content": "[10:00:00｜Yuki|presence:p1]\n#12>早\n#13>好"},
}
PEER = {
    "kind": "model_input",
    "event_ids": [11],
    "message": {"role": "user", "content": "[09:59:00｜群友|person:a1]\n#11>在吗"},
}
LATER = {
    "kind": "model_input",
    "event_ids": [14],
    "message": {"role": "assistant", "content": "[10:01:00｜Yuki|presence:p1]\n#14>“引号”"},
}


def _dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _as_user(item):
    return {**item, "message": {**item["message"], "role": "user"}}


def test_frozen_own_lines_become_user_events_without_other_changes(monkeypatch):
    migration = importlib.import_module("migrations.versions.0169_uniform_outbound_projection")
    with create_engine("sqlite://").begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE prompt_projections(view_key TEXT PRIMARY KEY, epoch_id TEXT, "
                "byte_size INTEGER, item_count INTEGER)"
            )
        )
        connection.execute(
            text(
                "CREATE TABLE prompt_projection_chunks(view_key TEXT, epoch_id TEXT, "
                "ordinal INTEGER, payload_json TEXT, PRIMARY KEY(view_key, epoch_id, ordinal))"
            )
        )
        connection.execute(
            text("CREATE TABLE model_context_selections(id INTEGER PRIMARY KEY, payload_json TEXT)")
        )
        connection.execute(
            text(
                "CREATE TABLE model_context_observations(id INTEGER PRIMARY KEY, payload_json TEXT)"
            )
        )
        first, second = _dump([PEER, OWN]), _dump([LATER])
        size = 2 + len(first.encode()) - 2 + len(second.encode()) - 2 + 1
        connection.execute(
            text("INSERT INTO prompt_projections VALUES('view', 'epoch', :size, 3)"),
            {"size": size},
        )
        connection.execute(
            text(
                "INSERT INTO prompt_projection_chunks VALUES"
                "('view', 'epoch', 1, :first), ('view', 'epoch', 2, :second)"
            ),
            {"first": first, "second": second},
        )
        for item in (PEER, OWN, LATER):
            connection.execute(
                text("INSERT INTO model_context_selections(payload_json) VALUES(:payload)"),
                {"payload": _encode_item(item)},
            )
        receipt = _dump({"phase": "response", "public": [OWN["message"]]})
        connection.execute(
            text("INSERT INTO model_context_observations(payload_json) VALUES(:payload)"),
            {"payload": receipt},
        )
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        migration.upgrade()

        chunks = [
            row[0]
            for row in connection.execute(
                text("SELECT payload_json FROM prompt_projection_chunks ORDER BY ordinal")
            )
        ]
        assert chunks == [_dump([PEER, _as_user(OWN)]), _dump([_as_user(LATER)])]
        expected_size = 2 + sum(len(chunk.encode()) - 2 for chunk in chunks) + 1
        assert connection.execute(
            text("SELECT byte_size, item_count FROM prompt_projections")
        ).one() == (expected_size, 3)
        # The next commit compares selected representations byte for byte.
        assert [
            row[0]
            for row in connection.execute(
                text("SELECT payload_json FROM model_context_selections ORDER BY id")
            )
        ] == [_encode_item(item) for item in (PEER, _as_user(OWN), _as_user(LATER))]
        assert (
            connection.execute(text("SELECT payload_json FROM model_context_observations")).scalar()
            == receipt
        )

        snapshot = {
            table: connection.execute(text(f"SELECT * FROM {table}")).all()
            for table in (
                "prompt_projections",
                "prompt_projection_chunks",
                "model_context_selections",
                "model_context_observations",
            )
        }
        migration.upgrade()
        assert {
            table: connection.execute(text(f"SELECT * FROM {table}")).all() for table in snapshot
        } == snapshot
