"""One ``read_session()`` reads one committed snapshot (#814).

Failure cases this file and the full suite cover:

1. A writer commits between two SELECTs of one reader; the second SELECT must not
   see that commit (a torn read would mix the old first row with the new second).
2. A reader still holding its snapshot after exit would pin the WAL on the pooled
   connection: later readers would read stale data and checkpoints could not
   finish. After the reader exits, a new reader sees the commit and a passive
   checkpoint copies the whole log.
3. A hand-written ``BEGIN`` left inside a reader now fails with "cannot start a
   transaction within a transaction"; every reader in the suite runs without one.
4. A reader that waits for model, network, file or lock work keeps its snapshot
   for the wait. Such readers end before the wait (audited separately).
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

from sqlalchemy import text

from yuki.persistence.database import Database

RESULTS = Path(__file__).resolve().parents[2] / "test-results" / "read-session-snapshot"


async def test_reader_keeps_one_snapshot_across_a_concurrent_commit(database: Database) -> None:
    async with database.immediate_session() as writer:
        await writer.execute(
            text("CREATE TABLE snapshot_probe(id INTEGER PRIMARY KEY, amount INTEGER NOT NULL)")
        )
        await writer.execute(text("INSERT INTO snapshot_probe VALUES (1, 100), (2, 0)"))

    async with database.read_session() as reader:
        first = await reader.scalar(text("SELECT amount FROM snapshot_probe WHERE id = 1"))
        # A real concurrent writer moves 50 from row 1 to row 2 and commits.
        async with database.immediate_session() as writer:
            await writer.execute(text("UPDATE snapshot_probe SET amount = 50 WHERE id = 1"))
            await writer.execute(text("UPDATE snapshot_probe SET amount = 50 WHERE id = 2"))
        second = await reader.scalar(text("SELECT amount FROM snapshot_probe WHERE id = 2"))
        pinned = _passive_checkpoint(database)

    async with database.read_session() as reader:
        after = (
            await reader.execute(text("SELECT id, amount FROM snapshot_probe ORDER BY id"))
        ).all()
    released = _passive_checkpoint(database)

    evidence = {
        "reader_first_row_1": first,
        "reader_second_row_2": second,
        "reader_total": first + second,
        "checkpoint_while_reader_open": pinned,
        "next_reader_rows": [list(row) for row in after],
        "checkpoint_after_reader_exit": released,
    }
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / "concurrent-commit.json").write_text(json.dumps(evidence, indent=2) + "\n")

    assert (first, second) == (100, 0)
    assert [tuple(row) for row in after] == [(1, 50), (2, 50)]
    assert pinned["checkpointed"] < pinned["log"]
    assert released["checkpointed"] == released["log"]


def _passive_checkpoint(database: Database) -> dict[str, int]:
    path = database.url.removeprefix("sqlite+aiosqlite:///")
    with closing(sqlite3.connect(path, timeout=0)) as connection:
        busy, log, checkpointed = connection.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    return {"busy": busy, "log": log, "checkpointed": checkpointed}
