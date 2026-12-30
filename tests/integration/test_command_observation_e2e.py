"""Real Manager records and output segments, with a local PTY transport stand-in.

Failures before implementation:
* Launch reads a command's output to check its state. Waiting reads it repeatedly before
  the first await. A cursor read discards a second page from byte zero.
* Exit code and output offset come from different reads of one atomic Supervisor record.
  Reusing the stored page on subsequent reads would hide pruned logs or a moved cursor.
* Service restoration materializes live logs just to decide whether a process is running.
  Batching decisions across an awaited submission can miss a later service's actual exit.
  Missing history, timing, ordering, disabled services and all restart policies must survive.

Artifacts: test-results/command-observations.json and test-results/service-observations.json.
"""

import asyncio
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from yuki.sandbox.persistent import PersistentManager
from yuki.workspace.store import WorkspaceStore

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Manager uses Unix file descriptors")
ARTIFACTS = Path(__file__).resolve().parents[2] / "test-results"


@pytest.fixture
async def manager(tmp_path):
    manager = PersistentManager(
        tmp_path / "manager",
        WorkspaceStore(tmp_path / "artifacts"),
        "image",
        "network",
        "",
        tmp_path / "home",
        testing=True,
    )
    manager.claim()
    manager.ready = True
    manager.container_id = "fixture"
    try:
        yield manager
    finally:
        await manager.close()


def supervisor(manager, identity, output, *, status="running"):
    state = manager.runtime_root / identity / "state"
    state.mkdir(parents=True, exist_ok=True)
    (state / "output-0.log").write_bytes(output)
    record = {"status": status, "output_offset": len(output)}
    if status == "succeeded":
        record["exit_code"] = 0
    (state / "status.json").write_text(json.dumps(record))
    return state


class Observations:
    def __init__(self, manager):
        self.samples = {}
        self.queries = []
        manager.db.set_trace_callback(self.queries.append)
        self.reads = []
        read = manager.read_state_file

        def observed(identity, name, **options):
            self.reads.append((identity, name))
            return read(identity, name, **options)

        manager.read_state_file = observed

    def record(self, name, *, subjects=None):
        files = [key for job, key in self.reads if subjects is None or job in subjects]
        self.samples[name] = {
            "queries": len(self.queries),
            "status": files.count("status.json"),
            "segments": len(files) - files.count("status.json"),
        }
        self.queries.clear()
        self.reads.clear()

    def write(self, name):
        ARTIFACTS.mkdir(exist_ok=True)
        (ARTIFACTS / name).write_text(json.dumps(self.samples, indent=2) + "\n", encoding="utf-8")


async def test_launch_wait_cursor_and_durable_exit_use_only_the_requested_page(manager):
    manager.execd = SimpleNamespace(
        request=AsyncMock(return_value={"session_id": "existing"}),
        connect=AsyncMock(return_value=AsyncMock()),
    )
    run = await manager.submit(
        "terminal_exec", {"command": "printf hello"}, "original", wait_for_result=False
    )
    identity = run["run_id"]
    counts = Observations(manager)
    await manager.launch(identity)
    counts.record("launch")
    supervisor(manager, identity, b"hello")

    async def read(cursor, seconds=0):
        return await manager.handle(
            {
                "method": "terminal_read",
                "args": {"run_id": identity, "cursor": cursor, "wait_seconds": seconds},
            }
        )

    for name, seconds in (("cursor", 0), ("observation_timeout", 0.001)):
        page = await read(2, seconds)
        assert page["output"] == "llo" and page["next_cursor"] == 5 and page["pending"]
        counts.record(name)
    timed_out = await manager.wait_result(identity, wait_seconds=0)
    assert timed_out["output"] == "hello" and timed_out["pending"]
    counts.record("initial_timeout")

    waiting = asyncio.create_task(manager.wait_result(identity))
    await asyncio.sleep(0)
    assert not waiting.done()
    counts.record("before_wait")
    state = supervisor(manager, identity, b"hello!", status="succeeded")
    await manager.reconcile(manager.active()[0])
    counts.record("exit")
    final = await waiting
    assert final["output"] == "hello!" and final["exit_code"] == 0
    assert manager.completions.pending()["events"][0]["result"] == final
    counts.record("receipt")
    assert (await read(5))["output"] == "!"
    (state / "output-0.log").unlink()
    missing = await read(0)
    assert missing["output_lost"] and missing["output"] == ""
    assert missing["completion"] == final
    assert (await read(-1))["error"] == "invalid_cursor"
    counts.write("command-observations.json")
    for name in ("launch", "before_wait"):
        assert counts.samples[name]["status"] == 0
    for name in ("cursor", "observation_timeout", "initial_timeout", "exit"):
        assert counts.samples[name]["status"] == counts.samples[name]["segments"] == 1


async def test_service_sweep_keeps_live_restart_facts_without_reading_logs(manager):
    prior = {}
    for name, restart, state in (
        ("first", "never", None),
        ("changes", "on-failure", "running"),
        ("active", "always", "running"),
        ("waiting", "always", "queued"),
        ("missing", "on-failure", "missing"),
        ("never", "never", "failed"),
        ("success", "on-failure", "succeeded"),
        ("retry", "on-failure", "failed"),
        ("later", "always", "failed"),
        ("disabled", "always", "failed"),
        ("repeat", "always", "succeeded"),
    ):
        await manager.service(
            {"action": "register", "name": name, "command": "printf ok", "restart": restart}
        )
        run = str(uuid4()) if state else None
        prior[name] = run
        with manager.db:
            if state and state != "missing":
                manager.db.execute(
                    "INSERT INTO jobs VALUES (?,?,?,'{}',?,'{}',?)",
                    (run, name, "hash", state, time.time()),
                )
                manager.db.execute(
                    "INSERT INTO environment_jobs(id,kind) VALUES (?,'service')", (run,)
                )
                if state == "running":
                    supervisor(manager, run, b"x" * 32768)
            manager.db.execute(
                "UPDATE environment_services SET enabled=?,run_id=?,next_start=? WHERE name=?",
                (name != "disabled", run, time.time() + 3600 if name == "later" else 0, name),
            )
    submitted = []
    submit = manager.submit

    async def start(*args, service_name, **kwargs):
        submitted.append(service_name)
        result = await submit(*args, service_name=service_name, **kwargs)
        if service_name == "first":
            await asyncio.sleep(0)
            manager.finish(prior["changes"], "failed", {"exit_code": 1})
        return result

    manager.submit = start
    counts = Observations(manager)
    await manager.restore_services()
    counts.record("start", subjects=set(prior.values()))
    assert submitted == ["first", "changes", "missing", "retry", "repeat"]
    await manager.restore_services()
    counts.record("steady")
    assert len(submitted) == 5
    logs = await manager.service({"action": "logs", "name": "active", "cursor": 32765})
    assert logs["output"] == "xxx"
    status = await manager.service({"action": "status", "name": "active"})
    assert status["run"]["output"] == "x" * 32768
    counts.write("service-observations.json")
    for sample in counts.samples.values():
        assert sample["status"] == sample["segments"] == 0
