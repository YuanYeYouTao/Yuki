"""Real Manager persistence and isolated native Supervisor behavior."""

import asyncio
import json
import os
import shlex
import stat
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from tests.support.sandbox_state import state_path

from yuki.sandbox.persistent import PersistentManager
from yuki.workspace.store import WorkspaceStore

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX environment runtime")
SUPERVISOR_PATH = Path(__file__).resolve().parents[2] / "src/yuki/sandbox/environment_supervisor.py"


def manager_at(tmp_path, *, resolv_conf=None):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    manager = PersistentManager(
        tmp_path / "manager",
        WorkspaceStore(tmp_path / "artifacts"),
        "image",
        "egress",
        "",
        home,
        resolv_conf=resolv_conf,
        testing=True,
    )
    manager.ready = True
    manager.container_id = "original-container"

    async def observe(identity):
        return manager.get(identity)

    manager.wait_result = observe
    return manager


async def test_manager_admits_real_jobs_despite_old_count_memory_and_outbox_limits(
    tmp_path, monkeypatch
):
    manager = manager_at(tmp_path)
    monkeypatch.setattr(manager, "available_memory", lambda: 0)
    try:
        for _ in range(513):
            identity = str(uuid4())
            manager.completions.record(identity, identity, {"status": "succeeded"})
        manager.db.commit()
        runs = []
        for tty in [False] * 3 + [True] * 6:
            result = await manager.submit(
                "terminal_exec", {"command": "printf retained", "tty": tty}, str(uuid4())
            )
            assert result["pending"] and result["status"] == "queued"
            runs.append(result["run_id"])
        assert len(set(runs)) == len(manager.active()) == 9
        assert manager.queue.qsize() == 9
        assert manager.db.execute("SELECT COUNT(*) FROM completion_outbox").fetchone()[0] == 513
        args = {"command": "printf original"}
        original = await manager.submit("terminal_exec", args, "original-request")
        manager.ready = False
        assert await manager.submit("terminal_exec", args, "original-request") == original
        assert (
            await manager.submit("terminal_exec", {"command": "different"}, "original-request")
        )["error"] == "idempotency_conflict"
    finally:
        await manager.close()


async def test_services_keep_real_policy_without_count_or_attempt_caps(tmp_path):
    manager = manager_at(tmp_path)
    try:
        for index in range(6):
            name = f"服务 {index}"
            result = await manager.service(
                {"action": "register", "name": name, "command": "sleep 1"}
            )
            assert result["registered"]
            with manager.db:
                manager.db.execute(
                    "UPDATE environment_services SET enabled=1,attempts=20 WHERE name=?", (name,)
                )
        await manager.restore_services()
        assert len(manager.active()) == 6
        assert all(
            row[0] == 21 for row in manager.db.execute("SELECT attempts FROM environment_services")
        )
        original = manager.db.execute(
            "SELECT run_id FROM environment_services WHERE name='服务 0'"
        ).fetchone()[0]
        updated = await manager.service(
            {"action": "register", "name": "服务 0", "command": "sleep 2"}
        )
        assert updated["registered"]
        assert (
            manager.db.execute(
                "SELECT run_id FROM environment_services WHERE name='服务 0'"
            ).fetchone()[0]
            == original
        )
        await manager.service({"action": "stop", "name": "服务 0"})
        assert (
            manager.db.execute(
                "SELECT enabled FROM environment_services WHERE name='服务 0'"
            ).fetchone()[0]
            == 0
        )
    finally:
        await manager.close()


async def test_retired_methods_never_submit_but_legacy_jobs_keep_original_results(tmp_path):
    manager = manager_at(tmp_path)
    try:
        identity = str(uuid4())
        completion = {
            "artifact_id": str(uuid4()),
            "exit_code": 0,
            "output": "original Python output",
        }
        with manager.db:
            manager.db.execute(
                "INSERT INTO jobs VALUES (?,?,?,?,?,?,?)",
                (identity, "legacy-python", "proof", "{}", "succeeded", json.dumps(completion), 1),
            )
        result = await manager.handle({"method": "terminal_read", "args": {"run_id": identity}})
        assert result["completion"] == {
            **completion,
            "run_id": identity,
            "status": "succeeded",
            "pending": False,
            "external_untrusted": True,
        }
        for method in (
            "run_python",
            "environment_packages",
            "get_code_run",
            "cancel_code_run",
            "terminal_write",
            "workspace_read",
            "workspace_write",
            "workspace_list",
            "workspace_delete",
        ):
            assert await manager.handle(
                {"method": method, "args": {"run_id": identity}, "request_id": method}
            ) == {"error": "unknown_method"}
        assert manager.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    finally:
        await manager.close()


async def test_read_wait_cancellation_leaves_process_and_original_intent_alive(tmp_path):
    manager = manager_at(tmp_path)
    try:
        result = await manager.submit("terminal_exec", {"command": "sleep 100"}, "waiting-original")
        identity = result["run_id"]
        # Use the real observation waiter, not the fixture's nonblocking submit read.
        manager.wait_result = PersistentManager.wait_result.__get__(manager)
        waiting = asyncio.create_task(
            manager.handle(
                {"method": "terminal_read", "args": {"run_id": identity, "wait_seconds": 100}}
            )
        )
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert manager.get(identity)["pending"]
        assert not manager._waiters
        assert (
            manager.db.execute("SELECT request_id FROM jobs WHERE id=?", (identity,)).fetchone()[0]
            == "waiting-original"
        )
        manager.finish(identity, "failed", {"exit_code": 7, "output": "original partial work"})
        read = await manager.handle(
            {"method": "terminal_read", "args": {"run_id": identity, "wait_seconds": 100}}
        )
        assert read["completion"]["exit_code"] == 7 and not read["pending"]
    finally:
        await manager.close()


async def test_new_terminal_uses_one_execd_path_and_no_implicit_lifetime(tmp_path):
    manager = manager_at(tmp_path)
    manager.execd = SimpleNamespace(
        request=AsyncMock(return_value={"session_id": "existing-execd-session"})
    )
    manager.attach = AsyncMock()
    try:
        result = await manager.submit(
            "terminal_exec",
            {
                "command": "printf '中文'; python -V; node -v",
                "cwd": ".",
                "tty": True,
                "timeout_seconds": 172800,
            },
            "terminal-request",
        )
        await manager.launch(result["run_id"])
        spec = json.loads((manager.runtime_root / result["run_id"] / "spec.json").read_text())
        assert spec["timeout_seconds"] == 172800 and spec["cwd"] == "." and spec["tty"]
        manager.attach.assert_awaited_once_with(
            result["run_id"], "existing-execd-session", tty=True
        )
        assert manager.execd.request.await_count == 1
        default = manager.prepare_spec(str(uuid4()), {"command": "sleep 99999"}, "terminal_exec")
        assert default["timeout_seconds"] == 0
        assert manager.get(result["run_id"])["status"] == "running"
    finally:
        await manager.close()


def manager_files(directory):
    return stat.S_IMODE(directory.stat().st_mode), {
        path.name: (stat.S_IMODE(path.lstat().st_mode), path.is_file() and path.read_bytes())
        for path in directory.iterdir()
    }


@pytest.mark.parametrize("planted", ["job_directory", "spec_symlink", "spec_hardlink"])
async def test_launch_never_writes_through_links_the_environment_planted(tmp_path, planted):
    manager = manager_at(tmp_path)
    manager.execd = SimpleNamespace(request=AsyncMock(return_value={"session_id": "session"}))
    manager.attach = AsyncMock()
    # A Manager-side directory the environment cannot reach except through a link.
    private = tmp_path / "manager-private"
    private.mkdir(mode=0o700)
    (private / "spec.json").write_text("manager-owned")
    (private / "spec.json").chmod(0o600)
    try:
        result = await manager.submit("terminal_exec", {"command": "true"}, "planted-request")
        job = manager.runtime_root / result["run_id"]
        if planted == "job_directory":
            job.symlink_to(private, target_is_directory=True)
        else:
            job.mkdir()
            if planted == "spec_symlink":
                (job / "spec.json").symlink_to(private / "spec.json")
            else:
                os.link(private / "spec.json", job / "spec.json")
        before = manager_files(private)
        if planted == "job_directory":
            with pytest.raises(OSError):
                await manager.launch(result["run_id"])
            manager.execd.request.assert_not_awaited()
        else:
            await manager.launch(result["run_id"])
            assert json.loads((job / "spec.json").read_text())["command"] == "true"
            assert stat.S_IMODE((job / "state").lstat().st_mode) == 0o700
        assert manager_files(private) == before
    finally:
        await manager.close()


# Failure cases, written before the fix:
# - a run directory the environment replaced with a symlink to a Manager-side directory
#   sends prune_logs' stat and unlink of output-*.log into that directory;
# - the same through a real run directory whose state is such a symlink;
# - a log that is itself a symlink is unlinked;
# - completed output in a real run directory is no longer reclaimed;
# - a dangling link or a file where a directory belongs stops the Manager's loop.
async def test_prune_logs_never_follows_links_the_environment_planted(tmp_path):
    manager = manager_at(tmp_path)
    old = time.time() - 8 * 86400
    private = tmp_path / "manager-private"
    (private / "state").mkdir(parents=True)
    planted = [private / "state" / "output-0.log", private / "output-1.log"]
    for path in planted:
        path.write_bytes(b"manager-owned")
        os.utime(path, (old, old))
    root = manager.runtime_root
    try:
        (root / "run-link").symlink_to(private, target_is_directory=True)
        (root / "state-link").mkdir()
        (root / "state-link" / "state").symlink_to(private, target_is_directory=True)
        (root / "log-link" / "state").mkdir(parents=True)
        (root / "log-link" / "state" / "output-1.log").symlink_to(planted[1])
        (root / "dangling").symlink_to(tmp_path / "missing", target_is_directory=True)
        (root / "flat").write_bytes(b"not a run")
        (root / "file-state").mkdir()
        (root / "file-state" / "state").write_bytes(b"not a directory")
        completed = root / "completed-run" / "state" / "output-0.log"
        completed.parent.mkdir(parents=True)
        completed.write_bytes(b"completed output")
        os.utime(completed, (old, old))
        manager.prune_logs()
        assert [path.read_bytes() for path in planted] == [b"manager-owned"] * 2
        assert (root / "log-link" / "state" / "output-1.log").is_symlink()
        assert not completed.exists()
    finally:
        await manager.close()


@pytest.mark.parametrize("custom_resolver", [False, True])
async def test_recovery_preserves_installed_image_and_uses_admin_execd(
    tmp_path, monkeypatch, custom_resolver
):
    from yuki.sandbox import persistent

    resolv_conf = tmp_path / "home" / ".config" / "resolv.conf" if custom_resolver else None
    if resolv_conf is not None:
        await asyncio.to_thread(resolv_conf.parent.mkdir, parents=True)
        await asyncio.to_thread(resolv_conf.write_text, "nameserver 198.51.100.53\n")
    manager = manager_at(tmp_path, resolv_conf=".config/resolv.conf" if custom_resolver else None)
    manager.set_setting("checkpoint_image", "saved-rootfs:original-installations")
    current = {
        "Id": "original-environment",
        "State": {"Running": True, "StartedAt": "original-start"},
        "HostConfig": {"RestartPolicy": {"Name": "no"}},
        "NetworkSettings": {"Networks": {"egress": {"IPAddress": "172.30.0.2"}}},
    }
    manager.inspect_container = AsyncMock(side_effect=[None, current])
    manager.command = AsyncMock(return_value=(0, b""))
    monkeypatch.setattr(
        persistent, "Execd", lambda *_: SimpleNamespace(request=AsyncMock(return_value={}))
    )
    try:
        await manager.recover()
        (command,) = (
            call.args for call in manager.command.await_args_list if call.args[1] == "create"
        )
        assert command[command.index("--user") + 1] == "0:0"
        assert command[command.index("--network") + 1] == "egress"
        assert command[-1] == "saved-rootfs:original-installations"
        # Docker volumes by name, never Manager-container paths.
        assert "type=volume,src=yuki-sandbox-home,dst=/home/yuki" in command
        assert (
            "type=volume,src=yuki-sandbox-home,dst=/workspace,"
            "volume-subpath=workspace,volume-nocopy" in command
        )
        assert "type=volume,src=yuki-sandbox-runtime,dst=/var/lib/yuki-runtime" in command
        # What she downloads or builds in /tmp runs there.
        (tmpfs,) = [arg for arg in command if arg.startswith("/tmp:")]
        assert "exec" in tmpfs.split(":")[1].split(",")
        assert "io.yuki.sandbox.project=" in command
        resolver_mounts = [arg for arg in command if "dst=/etc/resolv.conf" in arg]
        assert resolver_mounts == (
            [
                "type=volume,src=yuki-sandbox-home,dst=/etc/resolv.conf,"
                "volume-subpath=.config/resolv.conf,volume-nocopy"
            ]
            if custom_resolver
            else []
        )
        if resolv_conf is not None:
            assert await asyncio.to_thread(resolv_conf.read_text) == "nameserver 198.51.100.53\n"
            await asyncio.to_thread(resolv_conf.write_text, "nameserver 203.0.113.53\n")
        # The Manager's own release of each environment file, mounted read-only in place.
        assert (
            "type=volume,src=yuki-sandbox-code,dst=/opt/yuki-runtime/supervisor.py,"
            "volume-subpath=opt/yuki-runtime/supervisor.py,volume-nocopy,readonly" in command
        )
        published = manager.code_root / "opt/yuki-runtime/supervisor.py"
        assert published.read_bytes() == SUPERVISOR_PATH.read_bytes()
        assert "HOME=/home/yuki" in command and "USER=root" in command and "LOGNAME=root" in command
        for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
            assert f"{name}=" in command
        assert manager.container_id == "original-environment:original-start"
        if resolv_conf is not None:
            assert await asyncio.to_thread(resolv_conf.read_text) == "nameserver 203.0.113.53\n"

        # Updating the Manager alone must leave the existing environment intact.
        manager.inspect_container = AsyncMock(return_value=current)
        manager.command.reset_mock()
        await manager.recover()
        manager.command.assert_not_awaited()
        assert manager.container_id == "original-environment:original-start"
    finally:
        await manager.close()


@pytest.mark.parametrize("native", ["not_started", "unknown", "failed"])
async def test_recovery_observes_legacy_package_intent_without_new_dispatch(
    tmp_path, monkeypatch, native
):
    from yuki.sandbox import persistent

    manager = manager_at(tmp_path)
    identity = str(uuid4())
    with manager.db:
        manager.db.execute(
            "INSERT INTO jobs VALUES (?,?,?,?,?,?,?)",
            (identity, "original-apt-request", "original-proof", "{}", "queued", "{}", 1),
        )
        manager.db.execute(
            "INSERT INTO environment_jobs VALUES (?,?,?,?,?)",
            (identity, "environment_packages", None, "old-container:old-start", 0),
        )
    state = state_path(manager, identity)
    state.mkdir(parents=True)
    if native != "not_started":
        (state / "started").touch()
    if native == "failed":
        (state / "status.json").write_text(json.dumps({"status": "failed", "exit_code": 7}))
    manager.set_setting("execd_token", "original-token")
    manager.inspect_container = AsyncMock(
        return_value={
            "Id": "old-container",
            "State": {"Running": True, "StartedAt": "old-start"},
            "HostConfig": {"RestartPolicy": {"Name": "no"}},
            "NetworkSettings": {"Networks": {"egress": {"IPAddress": "172.30.0.2"}}},
            "Mounts": [{"Destination": path} for path in persistent.ENVIRONMENT_MOUNTS],
        }
    )
    manager.command = AsyncMock(return_value=(1, b""))
    monkeypatch.setattr(
        persistent, "Execd", lambda *_: SimpleNamespace(request=AsyncMock(return_value={}))
    )
    try:
        await manager.recover()
        # Only the look at the workspace mount point; nothing is dispatched.
        assert [call.args[1] for call in manager.command.await_args_list] == ["exec"]
        assert manager.queue.empty()
        result = manager.get(identity)
        if native == "not_started":
            assert result["status"] == "cancelled"
            assert result["error"] == "retired_execution_not_started"
        elif native == "unknown":
            assert result["pending"] and result["status"] == "queued"
            assert not manager.completions.pending()["events"]
        else:
            assert result["status"] == "failed" and result["exit_code"] == 7
            receipt = manager.completions.pending()["events"][0]
            assert receipt["run_id"] == identity
            assert receipt["request_id"] == "original-apt-request"
    finally:
        await manager.close()


class Firewall:
    """iptables as the Manager sees it: rules per chain, and the chains that exist."""

    def __init__(self, backend):
        self.backend = backend
        self.chains = {"INPUT": [], "DOCKER-USER": []} if backend else {"INPUT": []}
        self.calls = []

    async def command(self, binary, wait, seconds, operation, chain, *rule):
        self.calls.append((binary, operation, chain, *rule))
        if binary != self.backend or (chain not in self.chains and operation != "-N"):
            return 1, b""
        rules = self.chains.setdefault(chain, [])
        if operation == "-N":
            return 0, b""
        if operation == "-S":
            return 0, b""
        if operation == "-C":
            return (0 if list(rule) in rules else 1), b""
        if operation == "-D":
            if list(rule) not in rules:
                return 1, b""
            rules.remove(list(rule))
        elif operation == "-I":
            rules.insert(int(rule[0]) - 1, list(rule[1:]))
        elif operation == "-A":
            rules.append(list(rule))
        elif operation == "-F":
            rules.clear()
        return 0, b""


@pytest.mark.parametrize("backend", ["iptables-nft", "iptables-legacy"])
async def test_network_guard_allows_public_protocols_after_private_isolation(backend):
    from yuki.sandbox import network_guard

    firewall = Firewall(backend)
    # An old, wrong order: the drop above the execd reply rule.
    reply = ["-i", "yuki-egress0", "-p", "tcp", "--sport", "44772"]
    reply += ["-m", "conntrack", "--ctstate", "ESTABLISHED", "-j", "ACCEPT"]
    firewall.chains["INPUT"] = [["-i", "yuki-egress0", "-j", "DROP"], reply]
    assert await network_guard.apply(firewall.command) == backend
    assert await network_guard.apply(firewall.command) == backend
    # Rules land only in the backend Docker uses, once each, the reply above the drop.
    assert {call[0] for call in firewall.calls if call[1] != "-S"} == {backend}
    jump = ["-i", "yuki-egress0", "-j", "YUKI-PROXY"]
    assert firewall.chains["INPUT"] == [jump, reply, ["-i", "yuki-egress0", "-j", "DROP"]]
    assert firewall.chains["DOCKER-USER"] == [
        jump,
        ["-i", "yuki-egress0", "-j", "YUKI-EGRESS"],
    ]
    # P1: without a configured proxy nothing on the host or a private network is open.
    assert firewall.chains["YUKI-PROXY"] == []
    public = firewall.chains["YUKI-EGRESS"]
    assert public[-1] == ["-j", "RETURN"]
    assert all(rule[0] == "-d" and rule[-2:] == ["-j", "DROP"] for rule in public[:-1])
    destinations = {rule[1] for rule in public[:-1]}
    assert {"10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16"} <= destinations
    assert not any("--dport" in rule or "-p" in rule for rule in public)


@pytest.mark.parametrize("backend", ["iptables-nft", "iptables-legacy"])
async def test_network_guard_opens_only_the_configured_proxy_endpoint(backend):
    from yuki.sandbox import network_guard

    firewall = Firewall(backend)
    drop = ["-i", "yuki-egress0", "-j", "DROP"]
    jump = ["-i", "yuki-egress0", "-j", "YUKI-PROXY"]
    egress = ["-i", "yuki-egress0", "-j", "YUKI-EGRESS"]

    def opened(address, port):
        return ["-d", f"{address}/32", "-p", "tcp", "--dport", str(port), "-j", "ACCEPT"]

    # P2/P3: one TCP endpoint, reached from the bridge whether it is on this host (INPUT)
    # or beyond it (DOCKER-USER); both jumps sit above the drop and the private ranges.
    await network_guard.apply(firewall.command, proxy=(("172.30.0.1",), 3128))
    assert firewall.chains["YUKI-PROXY"] == [opened("172.30.0.1", 3128)]
    assert firewall.chains["INPUT"][0] == jump and firewall.chains["INPUT"][-1] == drop
    assert firewall.chains["DOCKER-USER"] == [jump, egress]
    # The private ranges themselves are unchanged: every other host port stays dropped.
    assert all(rule[-1] in {"DROP", "RETURN"} for rule in firewall.chains["YUKI-EGRESS"])

    # P7: a Manager start with another proxy replaces the endpoint; jumps are not repeated.
    await network_guard.apply(firewall.command, proxy=(("192.168.5.2", "10.0.0.7"), 7890))
    assert firewall.chains["YUKI-PROXY"] == [
        opened("192.168.5.2", 7890),
        opened("10.0.0.7", 7890),
    ]
    assert firewall.chains["INPUT"].count(jump) == 1
    assert firewall.chains["DOCKER-USER"] == [jump, egress]

    # P13: removing the setting closes it again.
    await network_guard.apply(firewall.command)
    assert firewall.chains["YUKI-PROXY"] == []
    assert firewall.chains["INPUT"].count(jump) == 1


async def test_network_guard_keeps_the_proxy_jump_above_a_reinserted_egress_jump():
    from yuki.sandbox import network_guard

    # An upgrade from a release without the proxy chain: egress jump already first.
    firewall = Firewall("iptables-nft")
    firewall.chains["DOCKER-USER"] = [["-i", "yuki-egress0", "-j", "YUKI-EGRESS"]]
    await network_guard.apply(firewall.command, proxy=(("172.30.0.1",), 3128))
    assert firewall.chains["DOCKER-USER"] == [
        ["-i", "yuki-egress0", "-j", "YUKI-PROXY"],
        ["-i", "yuki-egress0", "-j", "YUKI-EGRESS"],
    ]


async def test_network_guard_refuses_a_docker_without_the_user_chain():
    from yuki.sandbox import network_guard

    # Docker's nftables firewall backend: no DOCKER-USER in either iptables backend.
    firewall = Firewall(None)
    with pytest.raises(RuntimeError, match="network_guard_unsupported"):
        await network_guard.apply(firewall.command)
    assert all(call[1] == "-S" for call in firewall.calls)


async def start_supervisor(tmp_path, command, *, tty=False, deadline=0):
    runtime = tmp_path / "runtime"
    identity = str(uuid4())
    job = runtime / identity
    (job / "state").mkdir(parents=True)
    (job / "spec.json").write_text(
        json.dumps(
            {"cwd": str(tmp_path), "command": command, "tty": tty, "timeout_seconds": deadline}
        )
    )
    wrapper = (
        "import sys, importlib.util; from pathlib import Path; "
        "spec=importlib.util.spec_from_file_location('isolated_supervisor', sys.argv[3]); "
        "s=importlib.util.module_from_spec(spec); spec.loader.exec_module(s); "
        "root, job = Path(sys.argv[1]), sys.argv[2]; "
        "s.Path = lambda value: root if value == '/var/lib/yuki-runtime' else Path(value); "
        "sys.argv=['supervisor', job]; "
        "raise SystemExit(s.main())"
    )
    environment = {**os.environ, "HOME": str(tmp_path), "PYTHONUNBUFFERED": "1"}
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        wrapper,
        str(runtime),
        identity,
        str(SUPERVISOR_PATH),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
        env=environment,
    )
    return process, job


async def output_until(job, marker):
    async with asyncio.timeout(15):
        while True:
            output = b"".join(
                path.read_bytes() for path in sorted((job / "state").glob("output-*.log"))
            )
            if marker in output:
                return output
            await asyncio.sleep(0.02)


async def test_native_pty_keeps_shell_state_and_arbitrary_stdin(tmp_path):
    process, job = await start_supervisor(tmp_path, "exec bash --noprofile --norc", tty=True)
    try:
        assert process.stdin is not None
        process.stdin.write(
            b"export KEPT=retained; function yuki_test(){ printf 'FUNCTION_OK'; }; "
            b"mkdir -p nested; cd nested\n"
        )
        await process.stdin.drain()
        process.stdin.write(
            b'printf \'STATE=%s HOME=%s CWD=%s \' "$KEPT" "$HOME" "$PWD"; '
            b"yuki_test; printf '\\nREADY_MARKER\\n'\n"
        )
        await process.stdin.drain()
        output = await output_until(job, b"FUNCTION_OK\r\nREADY_MARKER")
        assert b"STATE=retained" in output and str(tmp_path / "nested").encode() in output
        process.stdin.write(b"exit\n")
        await process.stdin.drain()
        async with asyncio.timeout(15):
            assert await process.wait() == 0
        assert json.loads((job / "state/status.json").read_text())["status"] == "succeeded"
    finally:
        if process.returncode is None:
            (job / "state/cancel").touch()
            await process.wait()


async def test_native_shell_file_operations_and_detached_child(tmp_path):
    script = (
        "from pathlib import Path; import time; time.sleep(.3); "
        "Path('后台.bin').write_bytes(bytes(range(256)))"
    )
    command = (
        "mkdir -p '中文目录'; printf abc | tr a-z A-Z > '中文目录/原件'; "
        "ln -s 原件 '中文目录/链接'; mv '中文目录/原件' '中文目录/新件'; "
        f"nohup {shlex.quote(sys.executable)} -c {shlex.quote(script)} </dev/null >child.log 2>&1 &"
    )
    process, job = await start_supervisor(tmp_path, command)
    async with asyncio.timeout(15):
        assert await process.wait() == 0
        while True:
            if (tmp_path / "后台.bin").exists():
                break
            await asyncio.sleep(0.02)
    assert (tmp_path / "后台.bin").read_bytes() == bytes(range(256))
    assert (tmp_path / "中文目录/新件").read_text() == "ABC"
    assert (tmp_path / "中文目录/链接").is_symlink()
    assert json.loads((job / "state/status.json").read_text())["status"] == "succeeded"


async def test_native_explicit_timeout_keeps_written_file_and_real_exit(tmp_path):
    process, job = await start_supervisor(
        tmp_path, "printf preserved > result.txt; sleep 300", deadline=1
    )
    async with asyncio.timeout(15):
        assert await process.wait() != 0
    state = json.loads((job / "state/status.json").read_text())
    assert state["status"] == "failed" and state["error"] == "timeout"
    assert (tmp_path / "result.txt").read_text() == "preserved"
