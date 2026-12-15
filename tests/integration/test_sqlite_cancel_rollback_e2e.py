"""A cancelled statement must not leave its transaction behind the closed connection.

Mechanism: a task cancelled while a row-returning statement runs inside a Database
transaction makes SQLAlchemy invalidate the connection without closing the cursor, and
aiosqlite stops with ``sqlite3.Connection.close()``. The unfinalized statement makes
``sqlite3_close_v2`` leave a zombie handle, so the transaction and its locks live until
the cursor -- referenced from the cancellation traceback -- is collected. Every writer
meanwhile waits out busy_timeout and fails with SQLITE_BUSY: the external Agent
disconnect at Bot shutdown, and a stopped turn's own recovery and release receipts.

The gate is a SQLite function that blocks its worker thread on a ``threading.Event``,
so a cancellation lands exactly while the statement executes. Each case probes while
the cancellation and its traceback are still alive, as they are during the stopped
task's own cleanup, so a garbage collection cannot remove the zombie first.

Failure cases, written before the fix:

F1  a row-returning SELECT inside a writer is cancelled: another connection takes the
    write lock at once (busy_timeout 0), the next Database write commits without
    SQLITE_BUSY, the cancelled transaction's earlier INSERT is not visible, and the
    cancelled statement keeps no read snapshot (TRUNCATE checkpoint busy=0; rolling back
    alone leaves the still-active statement's read transaction open);
F2  the same for ``INSERT … RETURNING`` and ``UPDATE … RETURNING`` read with scalars;
F3  the cancelled task writes its own stop receipt in ``except`` while its
    cancellation is still alive: the receipt commits, the cancellation still
    propagates, and the cancelled transaction's INSERT is not visible;
F4  a read_session cancelled in its SELECT leaves no read snapshot: a TRUNCATE
    checkpoint after a later commit reports busy=0;
F5  an ordinary commit is unaffected: its rows survive closing the Database;
F6  closing an idle connection executes no statement (no ROLLBACK).

E2E (real App, Main, Work, HTTP and connector transport; the same gate):

E1  Bot shutdown while the native Connector's offline bookkeeping runs: the Connector
    disconnects, the device_offline writer holds the gated SELECT after its own writes,
    and only then the Bot shuts down, so uvicorn's graceful timeout cancels the
    WebSocket task while that statement is held. serve() ends normally (it asserts
    every lifecycle close hook succeeded), no writer meets SQLITE_BUSY, no
    ``work_cleanup_deferred`` is logged, and the cancelled offline transaction is
    rolled back: the delegation keeps its reason and the parent has no device_offline
    input;
E2  a turn is stopped from outside (``task.cancel()``, as ``/ai stop``) while its tool
    receipt's ``UPDATE … RETURNING`` holds the gate, in a serial and a parallel batch:
    the turn ends cancelled with the recovery and Work state of an ordinary outer
    cancel (retry / activation_cancelled), no writer meets SQLITE_BUSY, no
    ``work_cleanup_deferred`` is logged, the cancelled receipt write is not visible and
    the write lock is free afterwards.

Every case writes test-results/sqlite-cancel-rollback/<case>.json with the next
writer's seconds, the SQLITE_BUSY count, the sqlite_diagnostics snapshot and the
source revision, also when its assertions fail.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
import subprocess
import threading
import time
from contextlib import closing
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import event, text
from tests.conftest import MemorySender
from tests.integration.test_desktop_native_work_fixture import eventually
from tests.integration.test_desktop_native_work_fixture import native_app as native_app
from tests.integration.test_watchdog_capacity_incident_e2e import _scene, _tool_results

from yuki.domain.messages import ChatResponse, ToolCall, ToolFunction
from yuki.external_agents.delegation import Delegations
from yuki.persistence.database import Database
from yuki.runtime.work_recovery_schema import recovery
from yuki.runtime.work_schema_v1 import effects, work
from yuki.services.main_agent_backend import MainAgentBackend

ROOT = Path(__file__).resolve().parents[2]
ARTIFACTS = ROOT / "test-results" / "sqlite-cancel-rollback"
CODE_UNDER_TEST = ("src/yuki/persistence/sqlite_connection.py", "src/yuki/persistence/database.py")
GATE = "yuki_test_gate"
TOOLS = ("get_environment", "get_schedules", "get_members")


class Gate:
    """A SQLite function that holds its worker thread until released."""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.release = threading.Event()

    def __call__(self) -> int:
        self.entered.set()
        assert self.release.wait(10), "gate was never released"
        return 1

    async def install(self, session) -> None:
        driver = (await (await session.connection()).get_raw_connection()).driver_connection
        await driver.create_function(GATE, 0, self)

    async def cancel(self, task: asyncio.Task[Any]) -> None:
        """Cancel ``task`` while its statement runs; the statement then finishes unseen.

        The cancellation is queued before release lets the worker post the result.
        """
        try:
            assert await asyncio.to_thread(self.entered.wait, 10), "the statement never ran"
            task.cancel()
        finally:
            self.release.set()


def write_lock(path: Path) -> str | None:
    """Take and drop the write lock without waiting; the SQLite error name if refused."""
    with closing(sqlite3.connect(path, timeout=0)) as probe:
        try:
            probe.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as error:
            return error.sqlite_errorname
        probe.rollback()
    return None


def checkpoint(path: Path) -> list[int]:
    with closing(sqlite3.connect(path, timeout=0)) as probe:
        return list(probe.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone())


async def timed_write(database: Database, evidence: dict[str, Any], statement: str) -> None:
    started = time.monotonic()
    try:
        async with database.immediate_session() as writer:
            await writer.execute(text(statement))
    finally:
        evidence["next_writer_seconds"] = round(time.monotonic() - started, 4)
        assert database.sqlite_diagnostics is not None
        evidence["sqlite_diagnostics"] = database.sqlite_diagnostics.snapshot()


async def values(database: Database, table: str) -> list[str]:
    async with database.read_session() as reader:
        return list(await reader.scalars(text(f"SELECT x FROM {table} ORDER BY rowid")))


@pytest.fixture
def evidence(request, caplog):
    caplog.set_level(logging.WARNING)
    facts: dict[str, Any] = {}
    try:
        yield facts
    finally:
        records = caplog.get_records("call")
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        name = re.sub(r"[^\w.-]+", "-", request.node.name).strip("-")
        (ARTIFACTS / f"{name}.json").write_text(
            json.dumps(
                {
                    "nodeid": request.node.nodeid,
                    "source_revision": subprocess.check_output(
                        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
                    ).strip(),
                    "code_sha256": {
                        path: hashlib.sha256((ROOT / path).read_bytes()).hexdigest()
                        for path in CODE_UNDER_TEST
                    },
                    "sqlite_busy": sum(
                        "sqlite_errorcode=5" in record.getMessage() for record in records
                    ),
                    "work_cleanup_deferred": sum(
                        "work_cleanup_deferred" in record.getMessage() for record in records
                    ),
                    **facts,
                },
                indent=2,
                sort_keys=True,
                default=str,
            )
            + "\n",
            encoding="utf-8",
        )


@pytest.fixture
async def scratch(tmp_path):
    path = tmp_path / "cancel.db"
    database = Database(f"sqlite+aiosqlite:///{path}")
    async with database.immediate_session() as writer:
        await writer.execute(text("CREATE TABLE t(x TEXT)"))
        await writer.execute(text("CREATE TABLE receipts(x TEXT)"))
        await writer.execute(text("INSERT INTO t VALUES ('before')"))
    try:
        yield database, path
    finally:
        await database.close()


async def test_f1_cancelled_select_in_writer_leaves_no_transaction(scratch, evidence):
    database, path = scratch
    gate = Gate()

    async def cancelled():
        async with database.immediate_session() as writer:
            await writer.execute(text("INSERT INTO t VALUES ('cancelled')"))
            await gate.install(writer)
            await writer.execute(text(f"SELECT x FROM t WHERE {GATE}()"))

    task = asyncio.create_task(cancelled())
    await gate.cancel(task)
    with pytest.raises(asyncio.CancelledError) as stopped:
        await task
    evidence["write_lock_after_cancel"] = write_lock(path)
    await timed_write(database, evidence, "INSERT INTO t VALUES ('next')")
    evidence["checkpoint_busy_log_checkpointed"] = checkpoint(path)
    assert evidence["write_lock_after_cancel"] is None
    assert await values(database, "t") == ["before", "next"]
    assert evidence["checkpoint_busy_log_checkpointed"][0] == 0
    del stopped  # alive through every probe


@pytest.mark.parametrize(
    "statement",
    [
        pytest.param(f"INSERT INTO t SELECT 'returned' WHERE {GATE}() RETURNING x", id="insert"),
        pytest.param(f"UPDATE t SET x = 'updated' WHERE {GATE}() RETURNING x", id="update"),
    ],
)
async def test_f2_cancelled_returning_write_leaves_no_transaction(scratch, evidence, statement):
    database, path = scratch
    gate = Gate()

    async def cancelled():
        async with database.immediate_session() as writer:
            await writer.execute(text("INSERT INTO t VALUES ('cancelled')"))
            await gate.install(writer)
            (await writer.scalars(text(statement))).all()

    task = asyncio.create_task(cancelled())
    await gate.cancel(task)
    with pytest.raises(asyncio.CancelledError) as stopped:
        await task
    evidence["write_lock_after_cancel"] = write_lock(path)
    await timed_write(database, evidence, "INSERT INTO t VALUES ('next')")
    evidence["checkpoint_busy_log_checkpointed"] = checkpoint(path)
    assert evidence["write_lock_after_cancel"] is None
    assert await values(database, "t") == ["before", "next"]
    assert evidence["checkpoint_busy_log_checkpointed"][0] == 0
    del stopped  # alive through every probe


async def test_f3_cancelled_task_commits_its_own_stop_receipt(scratch, evidence):
    database, _ = scratch
    gate = Gate()

    async def activation():
        try:
            async with database.immediate_session() as writer:
                await writer.execute(text("INSERT INTO t VALUES ('cancelled')"))
                await gate.install(writer)
                await writer.execute(text(f"SELECT x FROM t WHERE {GATE}()"))
        except asyncio.CancelledError:
            # Recovery and release receipts are written while this cancellation lives.
            await timed_write(database, evidence, "INSERT INTO receipts VALUES ('stopped')")
            raise

    task = asyncio.create_task(activation())
    await gate.cancel(task)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await values(database, "receipts") == ["stopped"]
    assert await values(database, "t") == ["before"]


async def test_f4_cancelled_reader_leaves_no_snapshot(scratch, evidence):
    database, path = scratch
    gate = Gate()

    async def reading():
        async with database.read_session() as reader:
            await gate.install(reader)
            await reader.execute(text(f"SELECT x FROM t WHERE {GATE}()"))

    task = asyncio.create_task(reading())
    await gate.cancel(task)
    with pytest.raises(asyncio.CancelledError) as stopped:
        await task
    await timed_write(database, evidence, "INSERT INTO t VALUES ('after')")
    evidence["checkpoint_busy_log_checkpointed"] = checkpoint(path)
    assert evidence["checkpoint_busy_log_checkpointed"][0] == 0
    del stopped  # alive through every probe


async def test_f5_commit_survives_closing_the_database(scratch, evidence):
    database, path = scratch
    await timed_write(database, evidence, "INSERT INTO t VALUES ('committed')")
    await database.close()
    with closing(sqlite3.connect(path)) as reader:
        rows = [row[0] for row in reader.execute("SELECT x FROM t ORDER BY rowid")]
    assert rows == ["before", "committed"]


async def test_f6_closing_an_idle_connection_executes_nothing(scratch, evidence):
    database, _ = scratch
    statements: list[str] = []
    async with database.immediate_session() as writer:
        driver = (await (await writer.connection()).get_raw_connection()).driver_connection
        await driver.set_trace_callback(statements.append)
        await writer.execute(text("INSERT INTO t VALUES ('committed')"))
    committed = len(statements)
    assert database.sqlite_diagnostics is not None
    evidence["sqlite_diagnostics"] = database.sqlite_diagnostics.snapshot()
    await database.close()
    evidence["statements_after_commit"] = statements[committed:]
    assert statements[committed:] == []
    assert "COMMIT" in statements


async def test_e1_shutdown_rolls_back_the_cancelled_offline_writer(
    native_app, tmp_path, monkeypatch, caplog, evidence
):
    f = native_app
    marker = "sqlite-cancel-" + uuid4().hex
    assert (
        await f.client.post("__test/native-scenario", json={"marker": marker})
    ).status_code == 200
    catalog = (await f.client.get("agents/v1/devices", headers=f.headers)).json()
    sent = await f.client.post(
        "client/v1/messages",
        headers=f.headers,
        json={
            "request_id": str(uuid4()),
            "text": marker,
            "agent_target": {
                "intent": "prompt",
                "device_id": f.device["device_id"],
                "instance_id": catalog["instances"][0]["id"],
                "cwd": "/isolated/native-project",
            },
        },
    )
    assert sent.status_code == 200, sent.text

    async def facts():
        result = await f.client.get("__test/native-facts")
        assert result.status_code == 200, result.text
        return result.json()

    waiting = await eventually(
        facts, lambda v: v["work"] and v["work"]["state"] == "waiting_external"
    )
    delegation = waiting["delegation"]
    gate = Gate()
    offline: dict[str, Any] = {}
    device_offline = Delegations.device_offline

    async def gated_device_offline(self, session, operation, event_id, card):
        await device_offline(self, session, operation, event_id, card)
        task = asyncio.current_task()
        assert task is not None
        # Shutdown's cancel request is the next one after those the task carries now.
        offline.setdefault("requests", task.cancelling())
        offline.setdefault("task", task)
        offline.setdefault("diagnostics", self.database.sqlite_diagnostics)
        await gate.install(session)
        try:
            await session.execute(text(f"SELECT id FROM runtime_work WHERE {GATE}()"))
        except asyncio.CancelledError as cancelled:
            # uvicorn swallows the cancellation, so the task does not keep it; holding it
            # keeps its traceback, and the cancelled cursor, through the close hooks.
            offline["cancelled"] = cancelled
            raise

    async def cancel_requests():
        return offline["task"].cancelling()

    monkeypatch.setattr(Delegations, "device_offline", gated_device_offline)
    try:
        await f.peer.close()
        assert await asyncio.to_thread(gate.entered.wait, 10), "device_offline never ran"
        # Shutdown starts only while the statement is held, and the gate opens only
        # after the cancel: uvicorn's graceful timeout can fire at no other point.
        assert (await f.client.post("__test/shutdown")).status_code == 200
        started = time.monotonic()
        await eventually(cancel_requests, lambda requests: requests > offline["requests"])
        evidence["seconds_until_shutdown_cancel"] = round(time.monotonic() - started, 4)
    finally:
        gate.release.set()
    stopped = time.monotonic()
    try:
        # serve() asserts that every lifecycle close hook succeeded.
        await asyncio.wait_for(f.serving, 30)
    finally:
        evidence["serve_exit_seconds"] = round(time.monotonic() - stopped, 4)
        evidence["sqlite_diagnostics"] = offline["diagnostics"].snapshot()
    database = tmp_path / "server" / "yuki.sqlite3"
    with closing(sqlite3.connect(database)) as reader:
        reason = reader.execute(
            "SELECT reason FROM runtime_work WHERE id = ?", (delegation["id"],)
        ).fetchone()[0]
        offline_inputs = reader.execute(
            "SELECT count(*) FROM runtime_work_inputs WHERE source_key LIKE '%device_offline%'"
        ).fetchone()[0]
    evidence["delegation_reason"] = {"before": delegation["reason"], "after": reason}
    evidence["device_offline_inputs"] = offline_inputs
    assert not [r for r in caplog.records if "work_cleanup_deferred" in r.getMessage()]
    assert not [r for r in caplog.records if "sqlite_errorcode=5" in r.getMessage()]
    assert reason == delegation["reason"] != "device_offline"
    assert offline_inputs == 0


@pytest.mark.parametrize("mode", ["serial", "parallel"])
async def test_e2_stopped_turn_commits_its_recovery_while_its_receipt_write_is_cancelled(
    database, tmp_path, monkeypatch, caplog, evidence, mode
):
    scene = await _scene(database, tmp_path)
    gate = Gate()
    event.listen(
        database.engine.sync_engine,
        "checkout",
        lambda connection, _record, _proxy: connection.create_function(GATE, 0, gate),
    )
    async with database.immediate_session() as writer:
        # Hold the actual receipt UPDATE … RETURNING of the first accepted tool result.
        await writer.execute(
            text(
                "CREATE TRIGGER yuki_test_receipt_gate BEFORE UPDATE OF state "
                "ON runtime_work_effects WHEN NEW.state = 'accepted' "
                f"BEGIN SELECT {GATE}(); END"
            )
        )

    def ordinary(request):
        if _tool_results(request):
            return "好"
        return ChatResponse(
            "",
            0,
            tool_calls=tuple(ToolCall(f"r-{name}", ToolFunction(name, "{}")) for name in TOOLS),
        )

    scene.ordinary = ordinary
    parallel_safe = MainAgentBackend.parallel_safe
    monkeypatch.setattr(
        MainAgentBackend,
        "parallel_safe",
        lambda self, name, runtime: mode == "parallel" and parallel_safe(self, name, runtime),
    )
    caplog.clear()
    turn = asyncio.ensure_future(
        scene.harness.processor.handle(
            scene.message("帮我看看环境", f"turn-stop-{mode}"), MemorySender()
        )
    )
    # The receipt statement always sees the cancel. Serial: the turn task awaits it, so
    # cancel() cancels its future at once. Parallel: _execute_stretch's TaskGroup is the
    # only task boundary; the turn's wakeup, queued before release lets the worker post
    # the result, aborts every child in one step.
    await gate.cancel(turn)
    started = time.monotonic()
    try:
        with pytest.raises(asyncio.CancelledError) as stopped:
            await turn
    finally:
        evidence["turn_exit_seconds"] = round(time.monotonic() - started, 4)
        assert database.sqlite_diagnostics is not None
        evidence["sqlite_diagnostics"] = database.sqlite_diagnostics.snapshot()
    evidence["write_lock_after_stop"] = write_lock(
        Path(database.url.removeprefix("sqlite+aiosqlite:///"))
    )
    works = sorted((row["state"], row["reason"] or "") for row in await scene.rows(work))
    recoveries = sorted(
        (row["exit_reason"], json.loads(row["failure_json"]).get("code"))
        for row in await scene.rows(recovery)
    )
    receipts = sorted(row["state"] for row in await scene.rows(effects))
    evidence.update(works=works, recoveries=recoveries, receipt_states=receipts)
    assert not [r for r in caplog.records if "work_cleanup_deferred" in r.getMessage()]
    assert not [r for r in caplog.records if "sqlite_errorcode=5" in r.getMessage()]
    assert works == [("queued", "activation_cancelled")]
    assert recoveries == [("retry", "activation_cancelled")]
    assert "accepted" not in receipts
    assert evidence["write_lock_after_stop"] is None
    del stopped  # alive through every probe
