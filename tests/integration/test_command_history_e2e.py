"""Start a Manager on its old jobs volume, replay receipts and inspect actual sweep work.

Failures to reproduce before implementation:
* Startup changes the job schema on another project's volume or rebuilds it on every start.
* A new plan groups queued and running jobs by state, UUID or wall clock, reordering the
  old recovery FIFO or the original ACP receipts.
* Both periodic queries visit every completed job. Measure SQLite VM work rather than
  pinning a planner, index name or latency. A completed command must leave the active set
  without removing its durable receipt.

Artifact: test-results/command-history.json.
"""

import json
import os
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from yuki.sandbox import persistent
from yuki.sandbox.legacy_acp_protocol import atomic_json, operation_key
from yuki.workspace.store import WorkspaceStore

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Manager requires Unix files")
ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "command-history.json"


def observe(database, sweep):
    steps = 0
    queries = []

    def step():
        nonlocal steps
        steps += 1
        return 0

    database.set_trace_callback(queries.append)
    database.set_progress_handler(step, 1)
    try:
        sweep()
    finally:
        database.set_progress_handler(None, 0)
        database.set_trace_callback(None)
    return {
        "steps": steps,
        "plan": [row[3] for row in database.execute("EXPLAIN QUERY PLAN " + queries[0])],
    }


async def test_recover_commands_and_collect_exits_without_scanning_history(tmp_path, monkeypatch):
    def open_manager(project="original"):
        return persistent.PersistentManager(
            tmp_path / "manager",
            WorkspaceStore(tmp_path / "artifacts"),
            "image",
            "network",
            "",
            tmp_path / "home",
            testing=True,
            project=project,
        )

    history = 8192
    old = open_manager()
    first, peer, second, third, prompt, other = (str(uuid4()) for _ in range(6))
    try:
        old.set_setting("project", old.project)
        old.set_setting("execd_token", "fixture")
        with old.db:
            old.db.executemany(
                "INSERT INTO jobs VALUES (?,?,?,'{}','succeeded','{}',?)",
                ((str(uuid4()), f"prior-{n}", "hash", n) for n in range(history)),
            )
            old.db.execute(
                "INSERT INTO environment_jobs(id,kind) SELECT id,'terminal_exec' FROM jobs"
            )
            old.completions.record(
                old.db.execute("SELECT id FROM jobs WHERE request_id='prior-0'").fetchone()[0],
                "prior-0",
                {"status": "succeeded"},
            )
            # Wall-clock ties and a backwards jump cannot determine dispatch order.
            for identity, kind, state, created in (
                (first, "terminal_exec", "queued", 3),
                (peer, "acp_peer", "running", 2),
                (second, "terminal_exec", "queued", 3),
                (third, "terminal_exec", "queued", 1),
                (prompt, "acp_prompt", "running", 3),
                (other, "acp_prompt", "queued", 2),
            ):
                args = {"peer_id": peer} if kind == "acp_prompt" else {}
                old.db.execute(
                    "INSERT INTO jobs VALUES (?,?,?,?,?,'{}',?)",
                    (identity, identity, "hash", json.dumps(args), state, created),
                )
                old.db.execute(
                    "INSERT INTO environment_jobs VALUES (?,?,NULL,?,?)",
                    (identity, kind, "native:original", int(state == "running")),
                )
        prior = old.completions.pending()["events"][0]
        for run in (prompt, other):
            atomic_json(
                old.legacy_acp.root(peer) / "rpc/results" / f"{operation_key(run)}.json",
                {"status": "succeeded", "output": run},
            )
        schema = old.db.execute("PRAGMA schema_version").fetchone()[0]
    finally:
        await old.close()

    foreign = open_manager("other")
    try:
        with pytest.raises(RuntimeError) as refused:
            foreign.claim()
        assert str(refused.value) == "environment_name_in_use"
        assert foreign.db.execute("PRAGMA schema_version").fetchone()[0] == schema
    finally:
        await foreign.close()

    manager = open_manager()
    try:
        manager.claim()
        manager.inspect_container = AsyncMock(
            return_value={
                "Id": "native",
                "State": {"Running": True, "StartedAt": "original"},
                "HostConfig": {"RestartPolicy": {"Name": "no"}},
                "NetworkSettings": {"Networks": {"network": {"IPAddress": "local"}}},
                "Mounts": [{"Destination": path} for path in persistent.ENVIRONMENT_MOUNTS],
            }
        )
        manager.command = AsyncMock(return_value=(0, b""))
        monkeypatch.setattr(
            persistent, "Execd", lambda *_: SimpleNamespace(request=AsyncMock(return_value={}))
        )
        await manager.recover()
        assert [row["id"] for row in manager.active()] == [first, peer, second, third]
        for expected in (first, second, third):
            assert manager.queue.get_nowait() == expected
            manager.queue.task_done()
        assert manager.queue.empty()
        # Status is chronological. A tie keeps the old insertion order across states.
        with manager.db:
            manager.db.execute("UPDATE jobs SET state='running' WHERE id=?", (first,))
            manager.db.execute("UPDATE environment_jobs SET dispatched=1 WHERE id=?", (first,))
        manager.available_memory = lambda: 0
        visible = manager.environment_status()["active_runs"]
        assert [row["run_id"] for row in visible] == [third, first, second]

        manager.legacy_acp.refresh()
        events = manager.completions.pending()["events"]
        assert events[0] == prior
        assert [event["run_id"] for event in events[1:]] == [prompt, other]
        before = [row["id"] for row in manager.active()]
        await manager.control(second, "cancel")
        assert [row["id"] for row in manager.active()] == [first, peer, third]
        events = manager.completions.pending()["events"]
        assert events[-1]["run_id"] == second
        schema = manager.db.execute("PRAGMA schema_version").fetchone()[0]
    finally:
        await manager.close()

    reopened = open_manager()
    try:
        reopened.claim()
        assert reopened.db.execute("PRAGMA schema_version").fetchone()[0] == schema
        assert reopened.completions.pending()["events"] == events
        assert reopened.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == history + 6
        active = observe(reopened.db, reopened.active)
        legacy = observe(reopened.db, reopened.legacy_acp.refresh)
        evidence = {
            "sqlite": sqlite3.sqlite_version,
            "completed_history": history,
            "active_before": len(before),
            "active_after": len(reopened.active()),
            "receipts": len(events),
            "active": active,
            "legacy": legacy,
        }
        ARTIFACT.parent.mkdir(exist_ok=True)
        ARTIFACT.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
        # Even one instruction per historical job would exceed this work.
        assert active["steps"] < history and legacy["steps"] < history
    finally:
        await reopened.close()
