"""Whole-computer snapshots, rotation, restore and recovery (task book §11 S1–S19).

The cases are the task book's numbered failure list, written before the Manager code.
Docker and rsync are the modelled engine of ``tests.support.fake_docker``; the Manager's
own records, decisions and recover() are real. The real engine path (runc and runsc)
is ``scripts/sandbox_snapshot_e2e.py``.
"""

import asyncio
import contextlib
import json
import os
import shutil
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from tests.support.fake_docker import Crash, FakeDocker

from yuki.sandbox import persistent
from yuki.sandbox.environment_snapshots import home_changed
from yuki.sandbox.persistent import PersistentManager
from yuki.workspace.store import WorkspaceStore

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX environment runtime")


@pytest.fixture(autouse=True)
def no_execd(monkeypatch):
    monkeypatch.setattr(
        persistent, "Execd", lambda *_: SimpleNamespace(request=AsyncMock(return_value={}))
    )


def manager_at(tmp_path, docker, **options):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    manager = PersistentManager(
        tmp_path / "manager",
        WorkspaceStore(tmp_path / "artifacts"),
        "base",
        "egress",
        "",
        home,
        testing=True,
        snapshots=tmp_path / "snapshots",
        **options,
    )
    manager.command = docker.command
    manager.available_memory = lambda: 0
    return manager


async def started(tmp_path, docker=None, **options):
    docker = docker or FakeDocker(running=False)
    manager = manager_at(tmp_path, docker, **options)
    await manager.recover()
    return manager, docker


async def snapshot(manager, key=None, source="yuki"):
    key = key or str(uuid4())
    accepted = manager.snapshots.request_snapshot(key, source, {"request_id": key}, None)
    assert "snapshot" in accepted, accepted
    await manager.snapshots.step()
    return manager.snapshots.find(key)["snapshot"]


async def restore(manager, snapshot_id, key=None):
    key = key or str(uuid4())
    accepted = manager.snapshots.request_restore(key, snapshot_id, {"request_id": key})
    assert "restore" in accepted, accepted
    await manager.snapshots.step()
    return manager.snapshots.find(key)["restore"]


async def test_s1_same_request_answers_the_original_snapshot_and_restore(tmp_path):
    manager, docker = await started(tmp_path)
    try:
        first = await snapshot(manager, "same-key")
        again = manager.snapshots.request_snapshot("same-key", "yuki", {}, None)
        assert again["snapshot"]["id"] == first["id"] and first["state"] == "ready"
        assert len(docker.snapshot_tags()) == 1
        done = await restore(manager, first["id"], "restore-key")
        generation = manager.container_id
        assert done["state"] == "done"
        repeated = manager.snapshots.request_restore("restore-key", first["id"], {})
        await manager.snapshots.step()
        assert repeated["restore"]["state"] == "done" and manager.container_id == generation
        # A restore key is not a second snapshot request, and a different target conflicts.
        assert manager.snapshots.request_snapshot("restore-key", "yuki", {}, None) == {
            "error": "idempotency_conflict"
        }
        assert manager.snapshots.request_restore("restore-key", str(uuid4()), {}) == {
            "error": "idempotency_conflict"
        }
    finally:
        await manager.close()


async def test_s2_one_snapshot_or_restore_at_a_time(tmp_path):
    # Restores an earlier snapshot after taking a newer one: keep both.
    manager, _ = await started(tmp_path, snapshot_keep=3)
    try:
        ready = await snapshot(manager)
        manager.snapshots.request_snapshot("first", "yuki", {}, None)
        assert manager.snapshots.request_snapshot("second", "person", {}, None) == {
            "error": "snapshot_in_progress",
            "request_id": "first",
        }
        assert manager.snapshots.request_restore("restore", ready["id"], {}) == {
            "error": "snapshot_in_progress",
            "request_id": "first",
        }
        await manager.snapshots.step()
        manager.snapshots.request_restore("restore", ready["id"], {})
        assert manager.snapshots.request_snapshot("third", "yuki", {}, None) == {
            "error": "restore_in_progress",
            "request_id": "restore",
        }
    finally:
        await manager.close()


async def test_s4_manager_ending_during_the_pause_is_finished_on_recovery(tmp_path):
    manager, docker = await started(tmp_path)
    kept = await snapshot(manager)
    # HOME is copied once before the pause; the commit happens inside it.
    docker.crash = ("docker", "commit")
    manager.snapshots.request_snapshot("interrupted", "yuki", {}, None)
    with pytest.raises(Crash):
        await manager.snapshots.step()
    assert docker.container["Paused"]
    await manager.close()
    docker.crash = None
    again = manager_at(tmp_path, docker)
    try:
        await again.recover()
        assert not docker.container["Paused"] and again.ready
        failed = again.snapshots.find("interrupted")["snapshot"]
        assert failed["state"] == "failed" and failed["error"] == "interrupted"
        assert not list((tmp_path / "snapshots").glob("*.partial"))
        assert docker.snapshot_tags() == [kept["image"]]
        assert again.snapshots.find(kept["request_id"])["snapshot"]["state"] == "ready"
    finally:
        await again.close()


async def test_s5_restore_interrupted_by_the_manager_converges_on_recovery(tmp_path):
    manager, docker = await started(tmp_path)
    (manager.home / "kept.txt").write_text("at snapshot")
    target = await snapshot(manager)
    (manager.home / "kept.txt").write_text("after snapshot")
    (manager.home / "later.txt").write_text("new")
    docker.crash = ("rsync",)
    manager.snapshots.request_restore("restore", target["id"], {})
    with pytest.raises(Crash):
        await manager.snapshots.step()
    # The environment is gone and HOME is half way: nothing may start in it.
    assert docker.container is None
    await manager.close()
    docker.crash = None
    again = manager_at(tmp_path, docker)
    try:
        await again.recover()
        assert (again.home / "kept.txt").read_text() == "at snapshot"
        assert not (again.home / "later.txt").exists()
        assert docker.container["image"] == target["image"]
        done = again.snapshots.find("restore")["restore"]
        assert done["state"] == "done" and done["generation"] == again.container_id
    finally:
        await again.close()


async def test_s6_s7_rotation_keeps_three_and_defers_the_image_in_use(tmp_path):
    manager, docker = await started(tmp_path, snapshot_keep=3)
    try:
        first = await snapshot(manager)
        # The container is recreated from the first snapshot, so its tag stays in use.
        await restore(manager, first["id"])
        assert docker.container["image"] == first["image"]
        later = [await snapshot(manager) for _ in range(3)]
        assert [row["id"] for row in manager.snapshots.ready()] == [
            row["id"] for row in reversed(later)
        ]
        rotated = manager.snapshots.find(first["request_id"])["snapshot"]
        assert rotated["state"] == "rotated"
        assert later[-1]["rotated"] == [first["id"]]
        assert not (tmp_path / "snapshots" / first["id"]).exists()
        assert first["image"] in docker.snapshot_tags()  # S7: still the container's base
        # Next recreation: the tag is removed once nothing uses it.
        await restore(manager, later[0]["id"])
        assert first["image"] not in docker.snapshot_tags()
        assert len(docker.snapshot_tags()) == 3
        # S6 with no image in use: the oldest tag and directory go at once.
        newest = await snapshot(manager)
        assert later[0]["image"] in docker.snapshot_tags()  # base of the current container
        assert later[1]["image"] in docker.snapshot_tags()
        assert newest["rotated"] == [later[0]["id"]]
        assert len(manager.snapshots.ready()) == 3
    finally:
        await manager.close()


async def test_s8_a_failed_snapshot_removes_its_parts_and_no_older_one(tmp_path):
    manager, docker = await started(tmp_path, snapshot_keep=1)
    try:
        kept = await snapshot(manager)
        docker.fail[("docker", "commit")] = (1, b"write /var/lib/docker: no space left on device")
        failed = await snapshot(manager)
        assert failed["state"] == "failed" and "no space left on device" in failed["error"]
        assert not docker.container["Paused"]
        assert docker.snapshot_tags() == [kept["image"]]
        assert manager.snapshots.find(kept["request_id"])["snapshot"]["state"] == "ready"
        assert manager.setting("checkpoint_image") == kept["image"]
        del docker.fail[("docker", "commit")]
        docker.fail[("rsync",)] = (11, b"rsync: write failed: No space left on device (28)")
        failed = await snapshot(manager)
        assert failed["state"] == "failed" and "No space left" in failed["error"]
        assert docker.snapshot_tags() == [kept["image"]]
        assert sorted(path.name for path in (tmp_path / "snapshots").iterdir()) == [
            kept["id"],
            f"{kept['id']}.complete",
        ]
    finally:
        await manager.close()


async def test_s9_s10_daily_snapshot_only_after_a_real_change_and_not_under_human_control(
    tmp_path,
):
    # The interval is a product setting; a short one keeps the test real-time.
    manager, docker = await started(tmp_path, snapshot_interval_hours=0.0002, snapshot_keep=3)
    try:
        # No snapshot yet: the first daily check takes one.
        await manager.snapshots.step()
        (first,) = manager.snapshots.ready()
        assert first["source"] == "daily"
        # An interval later, nothing changed since that point: no snapshot, no slot taken.
        await asyncio.sleep(0.8)
        await manager.snapshots.step()
        assert len(manager.snapshots.ready()) == 1
        checked = float(manager.setting("snapshot_daily_checked_at"))
        assert checked > first["point_at"]
        # A manual snapshot is always taken.
        assert (await snapshot(manager))["state"] == "ready"
        # S10: due again after a real change, but the person holds the screen.
        await asyncio.sleep(0.8)
        docker.write_rootfs("/etc/changed", "yes")
        manager.set_setting("computer_control", json.dumps({"holder": "human"}))
        await manager.snapshots.step()
        assert len(manager.snapshots.ready()) == 2
        manager.set_setting("computer_control", json.dumps({"holder": "none"}))
        await manager.snapshots.step()
        (newest, *_) = manager.snapshots.ready()
        assert len(manager.snapshots.ready()) == 3 and newest["source"] == "daily"
    finally:
        await manager.close()


async def test_s11_yuki_does_not_snapshot_restore_or_sleep_under_human_control(tmp_path):
    manager, _ = await started(tmp_path)
    try:
        ready = await snapshot(manager)
        manager.set_setting("computer_control", json.dumps({"holder": "human", "since": "now"}))
        for args in (
            {"action": "snapshot"},
            {"action": "restore", "snapshot": ready["id"]},
            {"action": "sleep"},
        ):
            result = await manager.desktop.action("computer_action", args, str(uuid4()))
            assert result["error"] == "control_held", args
        assert len(manager.snapshots.ready()) == 1
        assert manager.snapshots.status()["last_restore"] is None
    finally:
        await manager.close()


async def test_s12_a_removed_snapshot_image_is_reported_not_replaced(tmp_path):
    manager, docker = await started(tmp_path)
    try:
        ready = await snapshot(manager)
        generation = manager.container_id
        del docker.images[ready["image"]]
        failed = await restore(manager, ready["id"])
        assert failed["state"] == "failed" and failed["error"] == "snapshot_image_missing"
        assert manager.container_id == generation and docker.container is not None
        # Recreating a lost container from it is a real creation failure, never the base.
        docker.container = None
        with pytest.raises(RuntimeError, match="environment_create_failed"):
            await manager.recover()
        assert docker.container is None
    finally:
        await manager.close()


async def test_s13_a_lost_container_is_rebuilt_from_the_latest_snapshot_keeping_home(tmp_path):
    manager, docker = await started(tmp_path)
    try:
        docker.write_rootfs("/usr/bin/installed", "binary")
        ready = await snapshot(manager)
        (manager.home / "current.txt").write_text("written after the snapshot")
        docker.container = None
        await manager.recover()
        assert docker.container["image"] == ready["image"]
        assert docker.container["rootfs"]["/usr/bin/installed"] == "binary"
        assert (manager.home / "current.txt").read_text() == "written after the snapshot"
        recreated = manager.environment_status()["recreated_from"]
        assert recreated["snapshot_id"] == ready["id"]
        assert recreated["point_at"] == ready["point_at"]
    finally:
        await manager.close()


async def test_s14_restore_interrupts_running_commands_with_a_real_receipt(tmp_path):
    manager, _ = await started(tmp_path)
    try:
        ready = await snapshot(manager)
        identity, queued = str(uuid4()), str(uuid4())
        with manager.db:
            for job, dispatched in ((identity, 1), (queued, 0)):
                manager.db.execute(
                    "INSERT INTO jobs VALUES (?,?,?,?,?,?,?)",
                    (job, f"call-{job}", "digest", "{}", "running", "{}", time.time()),
                )
                manager.db.execute(
                    "INSERT INTO environment_jobs VALUES (?,?,?,?,?)",
                    (job, "terminal_exec", "session", manager.container_id, dispatched),
                )
        await restore(manager, ready["id"])
        result = manager.get(identity)
        assert result["status"] == "failed" and result["error"] == "environment_restored"
        assert result["interrupted"] is True and result["snapshot_id"] == ready["id"]
        (event,) = manager.completions.pending()["events"]
        assert event["run_id"] == identity and event["request_id"] == f"call-{identity}"
        # A run that never started is not interrupted: it starts in the restored computer.
        assert manager.get(queued)["status"] == "running" and queued in manager.queue._queue
    finally:
        await manager.close()


async def test_s18_nothing_inside_the_environment_reaches_the_snapshots(tmp_path):
    manager, docker = await started(tmp_path)
    try:
        (create,) = (call for call in docker.calls if call[:2] == ("docker", "create"))
        assert not any("snapshot" in argument for argument in create)
        assert str(tmp_path / "snapshots") not in json.dumps(create)
    finally:
        await manager.close()


async def test_s19_the_environment_ending_during_the_pause_fails_only_that_snapshot(tmp_path):
    manager, docker = await started(tmp_path)
    try:
        kept = await snapshot(manager)
        original = docker.command

        async def oom_during_copy(*args, deadline_seconds=30):
            if args[0] == "rsync":
                docker.stop(oom=True)
            return await original(*args, deadline_seconds=deadline_seconds)

        manager.command = oom_during_copy
        failed = await snapshot(manager)
        assert failed["state"] == "failed"
        assert docker.snapshot_tags() == [kept["image"]]
        assert manager.setting("checkpoint_image") == kept["image"]
    finally:
        await manager.close()


def test_home_change_follows_ctime_and_skips_the_media_cache(tmp_path):
    home = tmp_path / "home"
    (home / "inputs/media-cache").mkdir(parents=True)
    profile = home / ".local/share/yuki-computer/chromium/Default"
    (profile / "Cache").mkdir(parents=True)
    time.sleep(0.01)
    assert home_changed(home, time.time()) is None
    marker = time.time()
    time.sleep(0.05)
    (home / "inputs/media-cache/new.jpg").write_text("cache")
    (profile / "Cache/data_0").write_text("cache")
    assert home_changed(home, marker) is None
    (home / "note.txt").write_text("hers")
    assert home_changed(home, marker) in {"/", "note.txt"}


# ---- Review cases S25–S33 (task book §11), written before their fixes ----------------


def corrupt(tmp_path, snapshot_id, how):
    copy = tmp_path / "snapshots" / snapshot_id
    if how == "directory":
        shutil.rmtree(copy)
    elif how == "marker":
        (tmp_path / "snapshots" / f"{snapshot_id}.complete").unlink()
    else:  # half a copy left by an interrupted removal: no marker, some files
        (tmp_path / "snapshots" / f"{snapshot_id}.complete").unlink()
        for path in copy.rglob("*"):
            if path.is_file():
                path.unlink()
                break


@pytest.mark.parametrize("how", ["directory", "marker", "half"])
async def test_s25_an_incomplete_home_copy_is_refused_before_the_computer_is_touched(tmp_path, how):
    manager, docker = await started(tmp_path)
    try:
        (manager.home / "kept.txt").write_text("current")
        target = await snapshot(manager)
        (manager.home / "kept.txt").write_text("after")
        corrupt(tmp_path, target["id"], how)
        generation = manager.container_id
        refused = manager.snapshots.request_restore("r", target["id"], {})
        if "error" in refused:
            assert refused["error"] == "snapshot_incomplete"
        else:
            await manager.snapshots.step()
            done = manager.snapshots.find("r")["restore"]
            assert done["state"] == "failed" and done["error"] == "snapshot_incomplete"
        assert manager.container_id == generation and docker.container is not None
        assert (manager.home / "kept.txt").read_text() == "after"
        assert manager.snapshots.busy() is None
        assert (await snapshot(manager))["state"] == "ready"
    finally:
        await manager.close()


async def test_s25_a_copy_broken_after_acceptance_is_checked_again_before_stopping(tmp_path):
    manager, _ = await started(tmp_path)
    try:
        target = await snapshot(manager)
        generation = manager.container_id
        manager.snapshots.request_restore("r", target["id"], {})
        corrupt(tmp_path, target["id"], "half")
        await manager.snapshots.step()
        assert manager.snapshots.find("r")["restore"]["state"] == "failed"
        assert manager.container_id == generation and manager.ready
    finally:
        await manager.close()


async def test_s26_a_restore_failing_after_the_container_is_gone_ends_and_unblocks(tmp_path):
    manager, docker = await started(tmp_path)
    try:
        target = await snapshot(manager)
        docker.fail[("rsync",)] = (11, b"rsync: write failed: No space left on device (28)")
        manager.snapshots.request_restore("r", target["id"], {})
        await manager.snapshots.step()
        failed = manager.snapshots.find("r")["restore"]
        assert failed["state"] == "failed" and "No space left" in failed["error"]
        assert "partly" in failed["error"]
        # The computer runs again, on the snapshot's rootFS, and can be restored again.
        assert manager.ready and docker.container["image"] == target["image"]
        assert manager.snapshots.busy() is None
        del docker.fail[("rsync",)]
        assert (await restore(manager, target["id"]))["state"] == "done"
    finally:
        await manager.close()


async def test_s27_a_manager_killed_while_removing_a_rotated_copy(tmp_path, monkeypatch):
    from yuki.sandbox import environment_snapshots

    manager, docker = await started(tmp_path, snapshot_keep=1)
    oldest = await snapshot(manager)
    original = shutil.rmtree

    def killed(path, *args, **kwargs):
        if oldest["id"] in str(path):
            raise Crash(str(path))
        return original(path, *args, **kwargs)

    monkeypatch.setattr(environment_snapshots.shutil, "rmtree", killed)
    manager.snapshots.request_snapshot("newer", "yuki", {}, None)
    with pytest.raises(Crash):
        await manager.snapshots.step()
    await manager.close()
    monkeypatch.setattr(environment_snapshots.shutil, "rmtree", original)
    again = manager_at(tmp_path, docker)
    try:
        await again.recover()
        assert again.snapshots.find(oldest["request_id"])["snapshot"]["state"] == "rotated"
        assert not (tmp_path / "snapshots" / oldest["id"]).exists()
        assert not list((tmp_path / "snapshots").glob("*.removing"))
        for row in again.snapshots.ready():
            assert again.snapshots.complete(row["id"])
    finally:
        await again.close()


async def test_s28_a_snapshot_being_rotated_is_never_accepted_for_restore(tmp_path):
    manager, docker = await started(tmp_path, snapshot_keep=1)
    try:
        oldest = await snapshot(manager)
        answers = []
        original = docker.command

        async def during_rotation(*args, deadline_seconds=30):
            if args[1:3] == ("image", "rm"):
                answers.append(manager.snapshots.request_restore("late", oldest["id"], {}))
            return await original(*args, deadline_seconds=deadline_seconds)

        manager.command = during_rotation
        await snapshot(manager)
        assert answers and all(answer == {"error": "snapshot_not_found"} for answer in answers)
    finally:
        await manager.close()


async def test_s29_rotation_never_removes_the_snapshot_a_rebuild_needs(tmp_path):
    manager, docker = await started(tmp_path, snapshot_keep=0)
    try:
        newest = await snapshot(manager)
        assert manager.setting("checkpoint_image") == newest["image"]
        assert manager.snapshots.find(newest["request_id"])["snapshot"]["state"] == "ready"
        assert newest["image"] in docker.snapshot_tags()
        docker.container = None
        await manager.recover()
        assert docker.container["image"] == newest["image"]
    finally:
        await manager.close()


async def test_s30_a_failed_unpause_is_retried_and_a_stale_pause_is_lifted(tmp_path):
    manager, docker = await started(tmp_path)
    try:
        calls = []
        original = docker.command

        async def unpause_fails(*args, deadline_seconds=30):
            if args[1:2] == ("unpause",):
                calls.append(args)
                if len(calls) <= 2:
                    return 1, b"Error response from daemon: transient"
            return await original(*args, deadline_seconds=deadline_seconds)

        manager.command = unpause_fails
        failed = await snapshot(manager)
        assert failed["state"] == "failed"
        assert docker.container["Paused"] and len(calls) == 2
        # The worker's environment check, with no snapshot in progress, lifts it.
        await manager.check_environment()
        assert not docker.container["Paused"] and manager.ready
    finally:
        await manager.close()


async def test_s31_a_transient_inspect_error_is_not_a_missing_container(tmp_path):
    manager, docker = await started(tmp_path)
    try:
        (manager.home / "kept.txt").write_text("current")
        target = await snapshot(manager)
        (manager.home / "kept.txt").write_text("after")
        manager.snapshots.request_restore("r", target["id"], {})
        docker.fail[("docker", "inspect")] = (1, b"Cannot connect to the Docker daemon")
        await manager.snapshots.step()
        assert docker.container is not None
        assert (manager.home / "kept.txt").read_text() == "after"
        assert manager.snapshots.find("r")["restore"]["state"] == "accepted"
        del docker.fail[("docker", "inspect")]
        manager.snapshots._restore_retry = 0
        await manager.snapshots.step()
        done = manager.snapshots.find("r")["restore"]
        assert done["state"] == "done" and (manager.home / "kept.txt").read_text() == "current"
    finally:
        await manager.close()


async def test_s32_a_rotated_snapshot_is_a_valid_client_view(tmp_path):
    from yuki.client_api.computer_commands import public_result
    from yuki.client_api.models import ComputerResult

    manager, _ = await started(tmp_path, snapshot_keep=1)
    try:
        first = await snapshot(manager, "first")
        await snapshot(manager)
        again = manager.snapshots.request_snapshot("first", "person", {}, None)
        assert again["snapshot"]["id"] == first["id"] and again["snapshot"]["state"] == "rotated"
        ComputerResult.model_validate(public_result(again))
    finally:
        await manager.close()


async def test_s33_restore_keeps_the_operators_resolver_file(tmp_path):
    manager, _ = await started(tmp_path, resolv_conf=".config/resolv.conf")
    try:
        resolver = manager.home / ".config/resolv.conf"
        resolver.parent.mkdir(parents=True, exist_ok=True)
        resolver.write_text("nameserver 192.0.2.1\n")
        target = await snapshot(manager)
        assert not (tmp_path / "snapshots" / target["id"] / ".config/resolv.conf").exists()
        resolver.write_text("nameserver 192.0.2.2\n")
        await restore(manager, target["id"])
        assert resolver.read_text() == "nameserver 192.0.2.2\n"
    finally:
        await manager.close()


# Environment files added by a release (Computer Use task book §11 U1–U7) -------------

ADDED = {
    "/opt/yuki-runtime/yuki_agent_connector/actions.py",
    "/opt/yuki-runtime/yuki_accessibility.py",
}


async def older_environment(tmp_path, *, holder=None, job=False):
    """A Manager restarted after an upgrade, over a container an older release created."""
    manager, docker = await started(tmp_path)
    docker.container["mounts"] = [path for path in docker.container["mounts"] if path not in ADDED]
    docker.write_rootfs("/usr/bin/installed-by-her", "binary")
    (manager.home / "notes.txt").write_text("hers")
    running = str(uuid4())
    # A dispatched run only where the container is replaced: a kept container would
    # reattach to it through execd, which this model does not have.
    with manager.db if job else contextlib.nullcontext():
        if job:
            manager.db.execute(
                "INSERT INTO jobs VALUES (?,?,?,?,?,?,?)",
                (running, f"call-{running}", "digest", "{}", "running", "{}", time.time()),
            )
            manager.db.execute(
                "INSERT INTO environment_jobs VALUES (?,?,?,?,?)",
                (running, "terminal_exec", "session", manager.container_id, 1),
            )
    if holder == "human":
        taken = manager.computer.set(
            str(uuid4()),
            {
                "action": "take",
                "actor": {
                    "person_id": str(uuid4()),
                    "device_id": str(uuid4()),
                    "device_label": "desk",
                },
            },
        )
        assert taken["control"]["holder"] == "human", taken
    await manager.close()
    return manager_at(tmp_path, docker), docker, running


def snapshots_of(manager):
    return manager.db.execute("SELECT * FROM environment_snapshots ORDER BY created").fetchall()


async def test_u1_missing_environment_file_mounts_snapshot_then_rebuild_once(tmp_path):
    manager, docker, running = await older_environment(tmp_path, job=True)
    old = docker.container["Id"]
    try:
        await manager.recover()
        (taken,) = snapshots_of(manager)
        assert taken["state"] == "ready"
        assert json.loads(taken["actor"]) == {"system": "environment_files"}
        assert all(path in taken["note"] for path in ADDED)
        # Rebuilt from that snapshot with every current mount; HOME untouched.
        assert docker.container["Id"] != old and docker.container["image"] == taken["image"]
        assert set(docker.container["mounts"]) >= set(persistent.ENVIRONMENT_MOUNTS)
        assert docker.container["rootfs"]["/usr/bin/installed-by-her"] == "binary"
        assert (manager.home / "notes.txt").read_text() == "hers"
        assert manager.environment_status()["recreated_from"]["snapshot_id"] == taken["id"]
        assert "environment_files" not in manager.environment_status()["recreate_required"]
        result = manager.get(running)
        assert result["status"] == "failed" and result["error"] == "environment_restored"
        assert result["snapshot_id"] == taken["id"] and result["interrupted"] is True
        # Converged: the next start does nothing more (U4).
        await manager.recover()
        assert len(snapshots_of(manager)) == 1
    finally:
        await manager.close()


async def test_u2_a_failed_snapshot_keeps_the_old_container(tmp_path):
    manager, docker, _ = await older_environment(tmp_path)
    old = docker.container["Id"]
    docker.fail[("docker", "commit")] = (1, b"no space left on device")
    try:
        await manager.recover()
        assert manager.ready and docker.container["Id"] == old
        (failed,) = snapshots_of(manager)
        assert failed["state"] == "failed" and "no space left" in failed["error"]
        assert "environment_files" in manager.environment_status()["recreate_required"]
        # Not tried again and again in this process.
        await manager.snapshots.step()
        assert len(snapshots_of(manager)) == 1 and docker.container["Id"] == old
    finally:
        await manager.close()


async def test_u3_a_failed_rebuild_is_recovered_from_that_snapshot(tmp_path):
    manager, docker, _ = await older_environment(tmp_path)
    docker.fail[("docker", "create")] = (1, b"create failed")
    try:
        with pytest.raises(RuntimeError, match="environment_create_failed"):
            await manager.recover()
        assert docker.container is None
        (taken,) = snapshots_of(manager)
        del docker.fail[("docker", "create")]
        # The worker's recovery: no container, so it is created from checkpoint_image.
        await manager.recover()
        assert docker.container["image"] == taken["image"]
        assert set(docker.container["mounts"]) >= set(persistent.ENVIRONMENT_MOUNTS)
        assert len(snapshots_of(manager)) == 1
    finally:
        await manager.close()


async def test_u4_matching_mounts_do_nothing(tmp_path):
    manager, docker = await started(tmp_path)
    old = docker.container["Id"]
    await manager.close()
    again = manager_at(tmp_path, docker)
    try:
        await again.recover()
        assert docker.container["Id"] == old and snapshots_of(again) == []
    finally:
        await again.close()


async def test_u5_the_person_holding_the_computer_defers_until_returned(tmp_path):
    manager, docker, _ = await older_environment(tmp_path, holder="human")
    old = docker.container["Id"]
    try:
        await manager.recover()
        assert docker.container["Id"] == old and snapshots_of(manager) == []
        assert "environment_files" in manager.environment_status()["recreate_required"]
        control = manager.computer.control()
        manager.computer.set(
            str(uuid4()),
            {
                "action": "return",
                "lease_id": control["lease_id"],
                "actor": control | {"system": False},
            },
        )
        await manager.snapshots.step()
        assert docker.container["Id"] != old and len(snapshots_of(manager)) == 1
    finally:
        await manager.close()


async def test_u6_an_action_in_progress_is_not_interrupted(tmp_path):
    manager, docker, _ = await older_environment(tmp_path, holder="human")
    old = docker.container["Id"]
    try:
        await manager.recover()
        control = manager.computer.control()
        manager.computer.set(
            str(uuid4()),
            {
                "action": "return",
                "lease_id": control["lease_id"],
                "actor": control | {"system": False},
            },
        )
        async with manager.desktop.lock:
            await manager.snapshots.step()
            assert docker.container["Id"] == old and snapshots_of(manager) == []
        await manager.snapshots.step()
        assert docker.container["Id"] != old
    finally:
        await manager.close()


def test_u7_the_headed_profile_installs_dbus():
    from yuki.sandbox.environment_programs import wanted

    assert "dbus" in wanted("headed")


# /workspace as a real directory. Failure cases, written before the code:
# - W1 a container of an older release has /workspace as a symlink and no mount there: it is
#   rebuilt once from its own snapshot, whose image still carries the symlink, so the mount
#   lands on the symlink's target and `find /workspace` keeps finding nothing;
# - W2 a workspace file, installed software or a run's receipt is lost on that way;
# - W3 the Manager ends after removing the symlink and before the restart: the next start
#   finds neither the symlink nor the mount and must still finish;
# - W4 restoring a snapshot taken by an older release brings the symlink back;
# - W5 the snapshot for the rebuild fails: the old container keeps its symlink, which is
#   then the only way to the files;
# - W6 on a fresh volume the mounted subdirectory does not exist when Docker creates the
#   container, which refuses it;
# - W7 every Manager start restarts an environment that is already right.


async def linked_environment(tmp_path):
    """A container an older release created: /workspace is a symlink into HOME."""
    docker = FakeDocker(running=False)
    docker.images["base"]["rootfs"]["/workspace"] = "link"
    docker.mounts.remove("/workspace")
    docker.create("base")
    docker.start()
    manager = manager_at(tmp_path, docker)
    manager.set_setting("execd_token", "token")
    (manager.home / "workspace").mkdir()
    (manager.home / "workspace" / "report.txt").write_text("hers")
    docker.write_rootfs("/usr/bin/installed-by-her", "binary")
    return manager, docker


def restarts(docker):
    return sum(call[:2] == ("docker", "restart") for call in docker.calls)


async def test_w1_w2_w7_an_older_environment_gets_a_real_workspace_directory_once(tmp_path):
    manager, docker = await linked_environment(tmp_path)
    old = docker.container["Id"]
    try:
        await manager.recover()
        (taken,) = snapshots_of(manager)
        assert taken["state"] == "ready" and "/workspace" in taken["note"]
        assert docker.container["Id"] != old and docker.container["image"] == taken["image"]
        assert docker.container["workspace_mounted"] and restarts(docker) == 1
        assert docker.container["rootfs"] == {"/usr/bin/installed-by-her": "binary"}
        assert (manager.home / "workspace" / "report.txt").read_text() == "hers"
        # The generation is the one after that restart, before anything ran in it.
        assert manager.container_id == (
            docker.container["Id"] + ":" + docker.container["StartedAt"]
        )
        assert manager.ready
        assert "environment_files" not in manager.environment_status()["recreate_required"]
        await manager.recover()
        assert restarts(docker) == 1 and len(snapshots_of(manager)) == 1
    finally:
        await manager.close()


async def test_w3_a_manager_that_ended_before_the_restart_finishes_it(tmp_path):
    manager, docker = await linked_environment(tmp_path)
    docker.crash = ("docker", "restart")
    with pytest.raises(Crash):
        await manager.recover()
    assert "/workspace" not in docker.container["rootfs"]
    assert not docker.container["workspace_mounted"]
    await manager.close()
    docker.crash = None
    again = manager_at(tmp_path, docker)
    try:
        await again.recover()
        assert docker.container["workspace_mounted"] and again.ready
        assert len(snapshots_of(again)) == 1
    finally:
        await again.close()


async def test_w4_restoring_an_older_snapshot_replaces_its_symlink(tmp_path):
    manager, docker = await started(tmp_path)
    try:
        (manager.home / "workspace" / "report.txt").write_text("hers")
        taken = await snapshot(manager)
        docker.images[manager.snapshots._snapshot(id=taken["id"])["image"]]["rootfs"][
            "/workspace"
        ] = "link"
        await restore(manager, taken["id"])
        assert docker.container["workspace_mounted"]
        assert "/workspace" not in docker.container["rootfs"]
        assert (manager.home / "workspace" / "report.txt").read_text() == "hers"
    finally:
        await manager.close()


async def test_w5_a_failed_rebuild_snapshot_keeps_the_symlink(tmp_path):
    manager, docker = await linked_environment(tmp_path)
    old = docker.container["Id"]
    docker.fail[("docker", "commit")] = (1, b"no space left on device")
    try:
        await manager.recover()
        assert manager.ready and docker.container["Id"] == old
        assert docker.container["rootfs"]["/workspace"] == "link" and not restarts(docker)
    finally:
        await manager.close()


async def test_w6_a_fresh_volume_has_the_mounted_directory_before_the_container(tmp_path):
    docker = FakeDocker(running=False)
    manager = manager_at(tmp_path, docker)
    answer, present = docker.command, []

    async def command(*args, **options):
        if args[:2] == ("docker", "create"):
            present.append((manager.home / "workspace").is_dir())
        return await answer(*args, **options)

    manager.command = command
    try:
        await manager.recover()
        (create,) = [call for call in docker.calls if call[:2] == ("docker", "create")]
        assert (
            "type=volume,src=yuki-sandbox-home,dst=/workspace,"
            "volume-subpath=workspace,volume-nocopy" in create
        )
        assert present == [True] and docker.container["workspace_mounted"]
        assert not restarts(docker) and manager.ready
    finally:
        await manager.close()
