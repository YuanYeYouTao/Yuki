"""Manager FIFO, real local Supervisors and SQLite, with process exit in place of execd.

Failures to reproduce before implementation:
* Each admission and each exit needs a full maintenance pass, even with a known run ID.
* Draining a backlog skips the lifecycle check, starts a cancelled command or reorders runs.
* A disconnect becomes a fabricated exit, a reconnect loop or a duplicate launch.
* A cancelled observer or short read consumes another observer's output or completion.
* The worker leaks unfinished queue entries or acknowledges before the durable receipt.

Artifact: test-results/command-dispatch.json. Durations are measurements, not deadlines.
"""

import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest
from tests.support.fake_docker import FakeDocker
from tests.support.native_computer_manager import SUPERVISOR, WRAPPER

from yuki.sandbox import persistent
from yuki.sandbox.persistent import PersistentManager
from yuki.workspace.store import WorkspaceStore

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Supervisor uses fork and Bash")
ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "command-dispatch.json"


class NativePTY:
    """Drop one connection before its process exits, without losing the process."""

    def __init__(self, process, disconnected):
        self.process = process
        self.disconnected = disconnected

    async def __aiter__(self):
        if self.disconnected:
            raise ConnectionError
        yield await self.process.wait()

    async def close(self):
        pass


class LocalExecd:
    def __init__(self, manager):
        self.manager = manager
        self.processes = {}
        self.starts = {}
        self.deleted = []
        self.disconnect = False
        self.maintenance = 0
        self.first_pass = asyncio.Event()

    def observe(self):
        self.maintenance += 1
        self.first_pass.set()

    async def request(self, method, path, params=None):
        if (method, path) == ("GET", "/ping"):
            return {}
        if method == "DELETE":
            self.deleted.append(path.removeprefix("/pty/"))
            return {}
        assert (method, path) == ("POST", "/pty")
        identity = params["command"].split()[-1]
        assert identity not in self.starts
        self.starts[identity] = time.time(), self.maintenance
        return {"session_id": identity}

    async def connect(self, session, *, tty):
        assert not tty
        if session not in self.processes:
            self.processes[session] = await asyncio.create_subprocess_exec(
                sys.executable,
                "-B",
                "-c",
                WRAPPER,
                str(self.manager.runtime_root),
                session,
                str(SUPERVISOR),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                env={"HOME": str(self.manager.home), "PATH": "/bin:/usr/bin"},
            )
        return NativePTY(self.processes[session], self.disconnect)


async def test_commands_progress_between_maintenance_passes(tmp_path):
    manager = PersistentManager(
        tmp_path / "manager",
        WorkspaceStore(tmp_path / "artifacts"),
        "local",
        "network",
        "",
        tmp_path,
        testing=True,
    )
    manager.ready = True
    manager.container_id = "native"
    manager.last_layer_check = manager.last_prune = time.time()
    manager.execd = transport = LocalExecd(manager)
    manager.desktop.observe_display = transport.observe
    history = []
    step, sleep = manager.snapshots.step, manager.desktop.idle_sleep

    async def snapshot():
        await step()
        history.append("snapshot")

    async def desktop():
        await sleep()
        history.append("desktop")

    manager.snapshots.step, manager.desktop.idle_sleep = snapshot, desktop
    launch = manager.launch

    async def dispatch(identity):
        assert history[-2:] == ["snapshot", "desktop"]
        history.append("dispatch")
        await launch(identity)

    manager.launch = dispatch

    async def run(name, command="printf ok", *, wait=True):
        return await manager.handle(
            {
                "method": "terminal_exec",
                "request_id": name,
                "args": {"command": command, "cwd": str(tmp_path)},
                "wait_for_result": wait,
            }
        )

    async def read(identity, seconds=4.5, cursor=0):
        return await manager.handle(
            {
                "method": "terminal_read",
                "args": {"run_id": identity, "wait_seconds": seconds, "cursor": cursor},
            }
        )

    def sample(result, submit):
        returned = time.time()
        identity = result["run_id"]
        assert result["status"] == "succeeded" and result["output"] == "ok"
        assert any(e["run_id"] == identity for e in manager.completions.pending()["events"])
        dispatched, passes = transport.starts[identity]
        status = manager.status_record(identity)
        return {
            "dispatch_pass": passes,
            "return_pass": transport.maintenance,
            "queue_ms": round((dispatched - submit) * 1000, 2),
            "start_ms": round((status["started_at"] - dispatched) * 1000, 2),
            "execution_ms": round((status["finished_at"] - status["started_at"]) * 1000, 2),
            "observation_ms": round((returned - status["finished_at"]) * 1000, 2),
            "total_ms": round((returned - submit) * 1000, 2),
        }

    worker = asyncio.create_task(manager.worker())
    try:
        async with asyncio.timeout(15):
            await transport.first_pass.wait()
            # An ordinary exit must work even when periodic reconciliation is unavailable.
            # Count elapsed sweeps for diagnostics only, independent of machine speed.
            sweep = manager._sweep

            async def count_only():
                transport.observe()

            manager._sweep = count_only
            submit = time.time()
            first = await run("first")
            idle = sample(first, submit)

            submit = time.time()
            jobs = [await run(f"batch-{i}", wait=False) for i in range(4)]
            assert all(job["status"] == "queued" for job in jobs)
            ids = [job["run_id"] for job in jobs]
            assert (await run("batch-0", wait=False))["run_id"] == ids[0]
            cancelled = await run("cancelled", wait=False)
            assert (await manager.control(cancelled["run_id"], "cancel"))["status"] == "cancelled"

            async def observe(identity):
                return sample(await read(identity), submit)

            batch = await asyncio.gather(*(observe(identity) for identity in ids))
            assert list(transport.starts) == [first["run_id"], *ids]

            # No reliable exit notification: the regular sweep must still collect the result.
            manager._sweep = sweep
            transport.disconnect = True
            job = await run("disconnect", "sleep 0.1; printf ok; exit 3", wait=False)
            identity = job["run_id"]
            assert (await read(identity, 0))["pending"]
            observer = asyncio.create_task(read(identity))
            other = asyncio.create_task(read(identity, cursor=1))
            await asyncio.sleep(0)
            observer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await observer
            result = await other
            assert result["status"] == "failed" and result["exit_code"] == 3
            assert result["output"] == "k" and result["completion"]["output"] == "ok"
            await manager.queue.join()
            assert not manager._waiters
            assert sorted(transport.starts) == sorted(transport.deleted)
            assert len(manager.completions.pending()["events"]) == len(transport.starts) + 1

            evidence = {"first": idle, "batch": batch, "fallback": result["status"]}
            ARTIFACT.parent.mkdir(exist_ok=True)
            ARTIFACT.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        await asyncio.gather(*(proc.wait() for proc in transport.processes.values()))
        await manager.close()


async def test_restore_backoff_keeps_unstarted_commands_on_the_original_fifo(tmp_path, monkeypatch):
    """Failed recreation must neither empty the queue nor use the removed environment."""
    docker = FakeDocker(running=False)
    manager = PersistentManager(
        tmp_path / "manager",
        WorkspaceStore(tmp_path / "artifacts"),
        "base",
        "egress",
        "",
        tmp_path / "home",
        snapshots=tmp_path / "snapshots",
        testing=True,
    )
    manager.command = docker.command
    manager.available_memory = lambda: 0
    manager.claim()
    transports = []

    def connect(*_):
        transports.append(LocalExecd(manager))
        return transports[-1]

    monkeypatch.setattr(persistent, "Execd", connect)
    await manager.recover()
    old = manager.container_id
    manager.snapshots.request_snapshot("point", "yuki", {}, None)
    await manager.snapshots.step()
    target = manager.snapshots.find("point")["snapshot"]
    ids = []
    for name in ("first", "second", "third"):
        accepted = await manager.submit(
            "terminal_exec",
            {"command": "printf ok", "cwd": str(manager.home)},
            name,
            wait_for_result=False,
        )
        ids.append(accepted["run_id"])
    manager.snapshots.request_restore("restore", target["id"], {})
    docker.fail[("docker", "create")] = (1, b"unavailable")
    before_restore = len(docker.calls)
    # Make a container check due on the very sweep that loses the old container.
    manager.last_layer_check = 0
    passes = asyncio.Queue()
    sweep = manager._sweep

    async def watched_sweep():
        await sweep()
        passes.put_nowait(manager.queue.qsize())

    manager._sweep = watched_sweep
    checked = []
    joined = asyncio.create_task(manager.queue.join())
    launch = manager.launch

    async def record_dispatch(identity):
        checked.append(identity)
        await asyncio.sleep(0)  # Let a prematurely released join observer resume.
        assert not joined.done()
        await launch(identity)

    manager.launch = record_dispatch
    worker = asyncio.create_task(manager.worker())
    artifact = ARTIFACT.with_name("command-recovery.json")
    evidence = {}
    try:
        async with asyncio.timeout(15):
            sizes = [await passes.get(), await passes.get()]
            evidence.update(
                queue_during_backoff=sizes,
                old_dispatches=len(transports[0].starts),
                states=[manager.get(identity)["status"] for identity in ids],
                create_calls=sum(
                    call[:2] == ("docker", "create") for call in docker.calls[before_restore:]
                ),
            )
            assert not manager.ready and docker.container is None
            assert manager.snapshots.find("restore")["restore"]["state"] == "accepted"
            assert not transports[0].starts and sizes == [len(ids), len(ids)]
            assert evidence["states"] == ["queued"] * len(ids)
            assert evidence["create_calls"] == 1
            assert not manager.completions.pending()["events"]

            await manager.control(ids[1], "cancel")
            del docker.fail[("docker", "create")]
            manager.snapshots._restore_retry = 0
            results = await asyncio.gather(*(manager.wait_result(job) for job in ids))
            await joined
            evidence["dispatch_checks"] = len(checked)
            assert checked == [ids[0], ids[2]]
            assert manager.ready and manager.container_id != old
            assert manager.snapshots.find("restore")["restore"]["state"] == "done"
            assert list(transports[-1].starts) == [ids[0], ids[2]]
            assert sorted(e["run_id"] for e in manager.completions.pending()["events"]) == sorted(
                ids
            )
            evidence["after_recovery"] = [r["status"] for r in results]
            assert evidence["after_recovery"] == ["succeeded", "cancelled", "succeeded"]
    finally:
        worker.cancel()
        joined.cancel()
        await asyncio.gather(worker, joined, return_exceptions=True)
        await asyncio.gather(*(p.wait() for t in transports for p in t.processes.values()))
        await manager.close()
        artifact.parent.mkdir(exist_ok=True)
        artifact.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
