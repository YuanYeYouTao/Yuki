"""Isolated execd transport and real Manager, Supervisor, SQLite. Only local commands.
Check exactly one durable exit per dispatch, no lost output/nonzero status or cleanup delay.
Record whether a PTY close is observed before the first scheduled fallback.
"""

import asyncio
import contextlib
import json
import os
import secrets
import statistics
import time
from pathlib import Path

from yuki.sandbox.execd import Execd
from yuki.sandbox.persistent import PersistentManager
from yuki.workspace.store import WorkspaceStore


async def main():
    root = Path("/tmp/probe")
    manager = PersistentManager(
        root / "manager",
        WorkspaceStore(root / "store"),
        "test",
        "offline",
        "",
        root / "home",
        testing=True,
        project="probe",
    )
    manager.claim()
    token = secrets.token_hex(24)
    daemon = await asyncio.create_subprocess_exec(
        "/tmp/execd",
        "--port=44772",
        "--log-level=4",
        cwd="/tmp",
        env={**os.environ, "EXECD_ACCESS_TOKEN": token},
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    manager.execd = Execd("127.0.0.1", token)
    async with asyncio.timeout(10):
        while True:
            try:
                await manager.execd.request("GET", "/ping")
                break
            except OSError:
                await asyncio.sleep(0.02)
    manager.container_id = "isolated"
    manager.ready = True
    manager.last_layer_check = manager.last_prune = time.time()
    sweeping = asyncio.Event()
    manager.desktop.observe_display = sweeping.set
    exits = set()
    if hasattr(manager, "_collect_closed_sessions"):
        collect = manager._collect_closed_sessions

        async def closed():
            exits.update(manager._closed_sessions)
            await collect()

        manager._collect_closed_sessions = closed
    worker = asyncio.create_task(manager.worker())
    records = []
    try:
        async with asyncio.timeout(30):
            await sweeping.wait()
            for i in range(10):
                await asyncio.sleep(0.03 * i)
                begin = time.time()
                cmd = "printf probe" + ("; exit 7" if i == 9 else "")
                r = await manager.handle(
                    {
                        "method": "terminal_exec",
                        "request_id": str(i),
                        "args": {"command": cmd, "cwd": "/tmp", "tty": bool(i % 2)},
                    }
                )
                end = time.time()
                assert r.get("status") == ("failed" if i == 9 else "succeeded"), (
                    i,
                    r.get("status"),
                    r.get("error"),
                )
                assert r["output"] == "probe" and r["exit_code"] == (7 if i == 9 else 0)
                rec = manager.status_record(r["run_id"])
                records.append(
                    dict(
                        tty=bool(i % 2),
                        notified=r["run_id"] in exits,
                        start=round((rec["started_at"] - begin) * 1000, 2),
                        observe=round((end - rec["finished_at"]) * 1000, 2),
                        total=round((end - begin) * 1000, 2),
                    )
                )
            assert len(manager.completions.pending()["events"]) == len(records)
            print(
                json.dumps(
                    dict(
                        rows=records,
                        notifications=sum(r["notified"] for r in records),
                        median={
                            k: statistics.median(row[k] for row in records)
                            for k in ("total", "observe", "start")
                        },
                    )
                )
            )
    finally:
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker
        await manager.close()
        daemon.terminate()
        await daemon.wait()


asyncio.run(main())
