"""A restore survives a break between successful create and successful start.

Failures include a stuck accepted request on retry or restart, using the previous
image receipt instead of the actual container, replaying HOME or image cleanup,
and sharing an old cleanup error or backoff with the next restore.
"""

import asyncio
import json
import os
from pathlib import Path

import pytest
from tests.integration.test_command_dispatch_e2e import LocalExecd
from tests.unit.test_environment_snapshots import (
    manager_at,
    restore,
    snapshot,
    started,
)
from tests.unit.test_environment_snapshots import no_execd as no_execd

from yuki.sandbox import persistent
from yuki.sandbox.environment_snapshots import SnapshotError

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX environment runtime")


def save(case, **results):
    path = Path("test-results/turn-latency/restore") / f"{case}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(results, indent=2) + "\n")


@pytest.mark.parametrize("case", ["retry", "restart", "different_image"])
async def test_recover_already_created_container(tmp_path, case):
    manager, docker = await started(tmp_path)
    try:
        target = await snapshot(manager, "point")
        original = manager.container_id
        docker.fail[("docker", "start")] = (1, b"engine temporarily unavailable")
        pending = await restore(manager, target["id"], "restore")
        assert pending["state"] == "accepted" and pending["error"]
        assert docker.container["image"] == target["image"]
        assert not docker.container["Running"]
        del docker.fail[("docker", "start")]
        if case == "different_image":
            # Leave the recorded image and request intact but present a different container.
            await docker.command("docker", "rm", manager.name)
            docker.create("base")
        before = len(docker.calls)
        if case == "retry":
            manager.snapshots._restore_retry = 0
            await manager.snapshots.step()
        else:
            await manager.close()
            manager = manager_at(tmp_path, docker)
            if case == "different_image":
                with pytest.raises(SnapshotError):
                    await manager.recover()
                assert not manager.ready and not docker.container["Running"]
            else:
                await manager.recover()
        current = manager.snapshots.find("restore")["restore"]
        calls = docker.calls[before:]
        assert not any(call[:2] == ("docker", "create") or call[0] == "rsync" for call in calls)
        assert not any(call[:3] == ("docker", "image", "ls") for call in calls)
        save(
            case,
            original=pending["state"],
            recovered=current["state"],
            matched_image=docker.container["image"] == target["image"],
            current_generation=current["generation"] == manager.container_id,
            replayed_home=False,
            repeated_cleanup=False,
        )
        if case == "different_image":
            assert current["state"] != "done" and current["generation"] is None
            await docker.command("docker", "rm", manager.name)
            await manager.recover()
            current = manager.snapshots.find("restore")["restore"]
        assert current["state"] == "done" and current["error"] is None
        assert current["generation"] == manager.container_id != original
        assert manager.snapshots.busy() is None
        assert manager.snapshots.request_restore("restore", target["id"], {})["restore"] == current
    finally:
        await manager.close()


async def test_cleanup_after_done_does_not_defer_the_next_restore(tmp_path):
    manager, docker = await started(tmp_path)

    async def cleanup_fails(*args, **kwargs):
        if args[:3] == ("docker", "image", "ls"):
            # A new request can arrive while the previous cleanup awaits Docker.
            accepted = manager.snapshots.request_restore("second", target["id"], {})
            assert accepted["restore"]["state"] == "accepted"
            raise OSError("image inventory unavailable")
        return await docker.command(*args, **kwargs)

    try:
        target = await snapshot(manager, "point")
        manager.command = cleanup_fails
        first = await restore(manager, target["id"], "first")
        assert first["state"] == "done" and first["error"] is None
        manager.command = docker.command
        before = len(docker.calls)
        second = await restore(manager, target["id"], "second")
        calls = docker.calls[before:]
        home_writes = sum(call[0] == "rsync" for call in calls)
        save("cleanup", first=first["state"], second=second["state"], home_writes=home_writes)
        assert second["state"] == "done" and second["error"] is None
        assert home_writes == 1 and first["generation"] != second["generation"]
        assert manager.snapshots.find("first")["restore"] == first
    finally:
        await manager.close()


async def test_wrong_image_keeps_dispatch_on_the_original_queue(tmp_path, monkeypatch):
    """A postponed restore cannot run a waiting command on a different image."""
    manager, docker = await started(tmp_path)
    transport = LocalExecd(manager)
    monkeypatch.setattr(persistent, "Execd", lambda *_: transport)
    passes = asyncio.Queue()
    sweep = manager._sweep

    async def observed_sweep():
        await sweep()
        passes.put_nowait(manager.queue.qsize())

    manager._sweep = observed_sweep
    worker = None
    try:
        target = await snapshot(manager)
        job = await manager.submit(
            "terminal_exec",
            {"command": "printf ok", "cwd": str(manager.home)},
            "waiting",
            wait_for_result=False,
        )
        docker.fail[("docker", "start")] = (1, b"engine temporarily unavailable")
        await restore(manager, target["id"], "restore")
        del docker.fail[("docker", "start")]
        await docker.command("docker", "rm", manager.name)
        docker.create("base")
        docker.start()
        await docker.command("docker", "pause", manager.name)
        before = len(docker.calls)
        manager.snapshots._restore_retry = 0
        worker = asyncio.create_task(manager.worker())
        async with asyncio.timeout(10):
            sizes = [await passes.get(), await passes.get()]
            progress = manager.snapshots.find("restore")["restore"]
            inspections = sum(call[:2] == ("docker", "inspect") for call in docker.calls[before:])
            save(
                "wrong-image-queue",
                ready=manager.ready,
                queue=sizes,
                inspections=inspections,
                dispatches=len(transport.starts),
                state=progress["state"],
                paused=docker.container["Paused"],
            )
            assert not manager.ready and sizes == [1, 1] and inspections == 1
            assert progress["state"] == "accepted" and progress["error"]
            assert not transport.starts and docker.container["Paused"]
            assert manager.get(job["run_id"])["status"] == "queued"
            assert not manager.completions.pending()["events"]
            await docker.command("docker", "rm", manager.name)
            manager.snapshots._restore_retry = 0
            result = await manager.wait_result(job["run_id"])
            assert result["status"] == "succeeded" and result["output"] == "ok"
            assert list(transport.starts) == [job["run_id"]]
            assert manager.snapshots.find("restore")["restore"]["state"] == "done"
    finally:
        if worker is not None:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)
        await asyncio.gather(*(process.wait() for process in transport.processes.values()))
        await manager.close()
