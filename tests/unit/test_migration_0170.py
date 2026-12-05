"""0170 returns already frozen own-message lines to the assistant role (reverts 0169).

Failure cases written before the migration:

* a current public window or selected representation keeps Yuki's own line on the user
  side, so on Gemini the whole public history stays one user Content and no turn can
  reuse the previous turn's implicit cache;
* an inbound line, or a line whose events are not all outbound, becomes assistant;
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
    "message": {"role": "user", "content": "[10:00:00｜Yuki|presence:p1]\n#12>早\n#13>好"},
}
PEER = {
    "kind": "model_input",
    "event_ids": [11],
    "message": {"role": "user", "content": "[09:59:00｜群友|person:a1]\n#11>在吗"},
}
LATER = {
    "kind": "model_input",
    "event_ids": [14],
    "message": {"role": "user", "content": "[10:01:00｜Yuki|presence:p1]\n#14>“引号”"},
}
# Event 16 is gone; without proof every event is outbound the line stays as it is.
UNPROVEN = {
    "kind": "model_input",
    "event_ids": [15, 16],
    "message": {"role": "user", "content": "[10:02:00｜Yuki|presence:p1]\n#15>a\n#16>b"},
}
ALREADY = {
    "kind": "model_input",
    "event_ids": [17],
    "message": {"role": "assistant", "content": "[10:03:00｜Yuki|presence:p1]\n#17>c"},
}


def _dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _as_assistant(item):
    return {**item, "message": {**item["message"], "role": "assistant"}}


def test_frozen_own_lines_return_to_assistant_without_other_changes(monkeypatch):
    migration = importlib.import_module("migrations.versions.0170_own_lines_assistant_again")
    with create_engine("sqlite://").begin() as connection:
        connection.execute(text("CREATE TABLE chat_events(id INTEGER PRIMARY KEY, direction TEXT)"))
        connection.execute(
            text(
                "INSERT INTO chat_events VALUES"
                "(11, 'inbound'), (12, 'outbound'), (13, 'outbound'), (14, 'outbound'),"
                "(15, 'outbound'), (17, 'outbound')"
            )
        )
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
        first, second = _dump([PEER, OWN]), _dump([LATER, UNPROVEN, ALREADY])
        size = 2 + len(first.encode()) - 2 + len(second.encode()) - 2 + 1
        connection.execute(
            text("INSERT INTO prompt_projections VALUES('view', 'epoch', :size, 5)"),
            {"size": size},
        )
        connection.execute(
            text(
                "INSERT INTO prompt_projection_chunks VALUES"
                "('view', 'epoch', 1, :first), ('view', 'epoch', 2, :second)"
            ),
            {"first": first, "second": second},
        )
        for item in (PEER, OWN, LATER, UNPROVEN, ALREADY):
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
        assert chunks == [
            _dump([PEER, _as_assistant(OWN)]),
            _dump([_as_assistant(LATER), UNPROVEN, ALREADY]),
        ]
        expected_size = 2 + sum(len(chunk.encode()) - 2 for chunk in chunks) + 1
        assert connection.execute(
            text("SELECT byte_size, item_count FROM prompt_projections")
        ).one() == (expected_size, 5)
        # The next commit compares selected representations byte for byte.
        assert [
            row[0]
            for row in connection.execute(
                text("SELECT payload_json FROM model_context_selections ORDER BY id")
            )
        ] == [
            _encode_item(item)
            for item in (PEER, _as_assistant(OWN), _as_assistant(LATER), UNPROVEN, ALREADY)
        ]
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
