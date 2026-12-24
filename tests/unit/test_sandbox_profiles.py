"""The Compose Manager's own checks, profile programs and live limits (task book F1–F20).

Docker is replaced by a recorder that answers like the engine; the Manager code is real.
"""

import json
import os
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from yuki.sandbox import environment_programs, persistent
from yuki.sandbox.environment_programs import MODE_PACKAGES
from yuki.sandbox.persistent import PersistentManager
from yuki.workspace.store import WorkspaceStore

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX environment runtime")
RUNNING = {
    "Id": "environment",
    "State": {"Running": True, "StartedAt": "start"},
    "HostConfig": {"RestartPolicy": {"Name": "no"}},
    "NetworkSettings": {"Networks": {"egress": {"IPAddress": "172.30.0.2"}}},
}


def manager_at(tmp_path, **options):
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    return PersistentManager(
        tmp_path / "manager",
        WorkspaceStore(tmp_path / "artifacts"),
        "image",
        "egress",
        "",
        home,
        **options,
    )


class Engine:
    """docker CLI answers: runtimes, the manifest, installs and updates."""

    def __init__(self, *, runtimes=None, manifest=(), install_code=0, update_code=0):
        self.runtimes = runtimes or {"runc": {"path": "runc"}}
        self.manifest = list(manifest)
        self.install_code, self.update_code = install_code, update_code
        self.calls = []

    async def command(self, *args, deadline_seconds=30):
        self.calls.append(args)
        if args[:2] == ("docker", "info"):
            return 0, json.dumps(self.runtimes).encode()
        if args[:2] == ("docker", "exec") and args[-1] == "/opt/yuki-runtime/manifest.json":
            return 0, json.dumps({"tools": self.manifest}).encode()
        if "/opt/yuki-runtime/environment_programs.py" in args:
            if self.install_code:
                return self.install_code, b"E: Unable to locate package chromium"
            offset = args.index("/opt/yuki-runtime/environment_programs.py") + 1
            mode, *extra = args[offset:]
            installed = {tool["name"] for tool in self.manifest}
            self.manifest += [
                {"name": name, "version": "1"}
                for name in (*MODE_PACKAGES[mode], *extra)
                if name not in installed
            ]
            return 0, b""
        if args[:2] == ("docker", "update"):
            return self.update_code, b"Cannot update: memory limit below current usage"
        return 0, b""


async def test_a_lost_manager_state_never_mints_a_token_over_a_live_environment(tmp_path):
    # F11: the environment and HOME survived, jobs.sqlite3 did not.
    manager = manager_at(tmp_path, testing=True)
    manager.inspect_container = AsyncMock(return_value=RUNNING)
    manager.command = AsyncMock(return_value=(0, b""))
    try:
        with pytest.raises(RuntimeError, match="manager_state_missing"):
            await manager.recover()
        assert manager.setting("execd_token") == ""
        manager.command.assert_not_awaited()
        assert not manager.ready
    finally:
        await manager.close()


@pytest.mark.parametrize(
    ("labels", "adopted"),
    [
        ({"io.yuki.sandbox": "persistent-v1", "io.yuki.sandbox.project": "yuki"}, True),
        # F12: another Compose project's environment on the same engine.
        ({"io.yuki.sandbox": "persistent-v1", "io.yuki.sandbox.project": "other"}, False),
        # F13: the retired host Manager's environment carries no project label.
        ({"io.yuki.sandbox": "persistent-v1"}, False),
        ({"unrelated": "container"}, False),
    ],
)
async def test_only_this_projects_environment_is_adopted(tmp_path, labels, adopted):
    manager = manager_at(tmp_path, testing=True, project="yuki")
    raw = json.dumps([{**RUNNING, "Config": {"Labels": labels}}]).encode()
    manager.command = AsyncMock(return_value=(0, raw))
    try:
        if adopted:
            assert (await manager.inspect_container())["Id"] == "environment"
        else:
            with pytest.raises(RuntimeError, match="environment_name_in_use"):
                await manager.inspect_container()
    finally:
        await manager.close()


async def test_a_second_project_never_writes_the_shared_state(tmp_path):
    # F12: the volumes have fixed names; another project's Manager mounts the same state.
    owner = manager_at(tmp_path, project="yuki")
    owner.claim()
    owner.set_setting("resource_memory_mib", "3072")
    await owner.close()
    other = manager_at(tmp_path, project="yuki-desktop-0123")
    try:
        with pytest.raises(RuntimeError, match="environment_name_in_use"):
            other.claim()
        assert other.setting("project") == "yuki"
        assert other.setting("resource_memory_mib") == "3072"
    finally:
        await other.close()
    again = manager_at(tmp_path, project="yuki")
    try:
        again.claim()
    finally:
        await again.close()


@pytest.mark.parametrize(
    ("runtime", "runtimes", "error"),
    [
        ("runc", {"runc": {}}, None),
        ("runsc", {"runc": {}, "runsc": {"runtimeArgs": ["--overlay2=none"]}}, None),
        # F1: configured gVisor that this engine does not have; never a silent runc.
        ("runsc", {"runc": {}}, "gvisor_unavailable"),
        # F3: gVisor's own overlay keeps installs out of committed checkpoints.
        ("runsc", {"runc": {}, "runsc": {"runtimeArgs": []}}, "gvisor_overlay_unsupported"),
    ],
)
async def test_runtime_is_the_configured_one_or_a_named_failure(tmp_path, runtime, runtimes, error):
    manager = manager_at(tmp_path, runtime=runtime)
    manager.command = Engine(runtimes=runtimes).command
    try:
        if error is None:
            await manager.check_runtime()
        else:
            with pytest.raises(RuntimeError, match=error):
                await manager.check_runtime()
    finally:
        await manager.close()


async def test_a_larger_profile_installs_in_place_and_a_smaller_one_keeps_software(tmp_path):
    engine = Engine(manifest=[])
    manager = manager_at(tmp_path, browser_mode="headless")
    manager.command = engine.command
    try:
        await manager.apply_programs()
        assert manager.programs["installed"]
        assert set(MODE_PACKAGES["headless"]) <= set(manager.programs["missing"])
        # F20: the shared -desktop image never makes headless report a desktop.
        assert manager.desktop_manifest["browser_mode"] == "headless"
        assert manager.desktop_manifest["desktop"] is False
        mode = manager.runtime_root / "computer" / "browser-mode"
        assert mode.read_text() == "headless"

        # F18: back to lite: nothing is removed or reinstalled; the mode follows.
        engine.calls.clear()
        manager.browser_mode = "none"
        await manager.apply_programs()
        assert not [call for call in engine.calls if "--user" in call]
        assert {tool["name"] for tool in manager.desktop_manifest["tools"]} >= set(
            MODE_PACKAGES["headless"]
        )
        assert manager.desktop_manifest["browser_mode"] == "none"
        assert mode.read_text() == "none"
    finally:
        await manager.close()


async def test_a_failed_install_reports_why_and_keeps_what_is_installed(tmp_path):
    # F17: the apt failure is reported; the capability is what is actually installed.
    engine = Engine(manifest=[{"name": "chromium", "version": "1"}], install_code=100)
    manager = manager_at(tmp_path, browser_mode="headed")
    manager.command = engine.command
    try:
        await manager.apply_programs()
        assert manager.programs["installed"] is False
        assert "Unable to locate package" in manager.programs["output"]
        assert manager.desktop_manifest["browser_mode"] == "none"
        assert manager.desktop_manifest["desktop"] is False
    finally:
        await manager.close()


async def test_limits_change_in_place_and_a_refusal_is_reported(tmp_path, monkeypatch):
    engine = Engine(update_code=1)
    manager = manager_at(tmp_path)
    manager.command = engine.command
    for option, value in {
        "memory_mib": "1024",
        "swap_mib": "256",
        "cpus": "1.5",
        "pids": "1024",
    }.items():
        manager.set_setting("resource_" + option, value)
    manager.inspect_container = AsyncMock(return_value=RUNNING)
    try:
        await manager.apply_limits(
            {**RUNNING, "HostConfig": {"Memory": 512 * 1024 * 1024, "NanoCpus": 10**9}}
        )
        (update,) = [call for call in engine.calls if call[:2] == ("docker", "update")]
        assert update[update.index("--memory") + 1] == "1024m"
        assert update[update.index("--memory-swap") + 1] == "1280m"
        assert update[update.index("--cpus") + 1] == "1.5"
        assert update[update.index("--pids-limit") + 1] == "1024"
        # F18: Docker's own refusal, as it said it.
        assert "below current usage" in manager.limits_error
        # Already applied: no second update.
        engine.calls.clear()
        manager.limits_error = ""
        applied = {
            "Memory": 1024 * 1024 * 1024,
            "MemorySwap": 1280 * 1024 * 1024,
            "NanoCpus": 1_500_000_000,
            "PidsLimit": 1024,
            "CpuShares": 1024,
        }
        await manager.apply_limits({**RUNNING, "HostConfig": applied})
        assert not engine.calls and not manager.limits_error
    finally:
        await manager.close()


async def test_creation_only_limits_are_reported_not_applied(tmp_path, monkeypatch):
    # F19: /tmp and /dev/shm differ from configuration only until an explicit recreate.
    manager = manager_at(tmp_path, testing=True)
    manager.set_setting("resource_tmp_mib", "512")
    manager.set_setting("resource_shm_mib", "256")
    manager.observed_container = {
        "tmpfs": "rw,nosuid,nodev,exec,size=128m,mode=1777",
        "shm_bytes": 256 * 1024 * 1024,
    }
    monkeypatch.setattr(PersistentManager, "available_memory", staticmethod(lambda: 0))
    monkeypatch.setattr(
        persistent.shutil,
        "disk_usage",
        lambda path: SimpleNamespace(total=1, used=0, free=1),
    )
    try:
        status = manager.environment_status()
        assert status["recreate_required"] == ["tmp_mib"]
        assert status["storage"]["shared_disk"] is True
    finally:
        await manager.close()


@pytest.mark.parametrize("mode", ["none", "headless", "headed"])
async def test_older_environments_add_pdf_tools_once_without_changing_mode(tmp_path, mode):
    from yuki.sandbox.environment_programs import wanted

    old_tools = [{"name": name, "version": "1"} for name in wanted(mode) if name != "poppler-utils"]
    engine = Engine(manifest=old_tools, install_code=100)
    manager = manager_at(tmp_path, browser_mode=mode)
    manager.command = engine.command
    try:
        await manager.apply_programs()
        assert manager.programs["missing"] == ["poppler-utils"]
        assert not manager.programs["installed"]
        assert manager.desktop_manifest["browser_mode"] == mode
        engine.install_code = 0
        await manager.apply_programs()
        assert "poppler-utils" in {tool["name"] for tool in engine.manifest}
        engine.calls.clear()
        await manager.apply_programs()
        assert not [call for call in engine.calls if "--user" in call]
    finally:
        await manager.close()


@pytest.fixture
def installer(tmp_path, monkeypatch):
    """Run the environment entry point with an isolated rootFS and a controllable apt."""
    lists = tmp_path / "lists"
    lists.mkdir()
    monkeypatch.setattr(environment_programs, "MANIFEST", tmp_path / "manifest.json")
    monkeypatch.setattr(environment_programs, "Path", lambda path: lists)
    commands = SimpleNamespace(run=None, check_output=lambda command, text: "2")
    monkeypatch.setattr(environment_programs, "subprocess", commands)
    return commands


@pytest.mark.parametrize("mode", ["headless", "headed"])
async def test_missing_pdf_package_does_not_block_a_profile_upgrade(tmp_path, installer, mode):
    manifest = environment_programs.MANIFEST
    manifest.write_text('{"tools":[{"name":"chromium","version":"1"}]}')
    attempts = []

    def run(command, **kwargs):
        if "install" in command:
            attempts.extend(command[command.index("--") + 1 :])
            if "poppler-utils" in command:
                raise subprocess.CalledProcessError(100, command)

    async def execute(*args, **kwargs):
        if args[-1] == "/opt/yuki-runtime/manifest.json":
            return 0, manifest.read_bytes()
        offset = args.index("/opt/yuki-runtime/environment_programs.py") + 1
        try:
            return environment_programs.main(list(args[offset:])), b""
        except subprocess.CalledProcessError as error:
            return error.returncode, str(error).encode()

    installer.run = run
    manager = manager_at(tmp_path, browser_mode=mode)
    manager.command = execute
    try:
        await manager.apply_programs()
        assert not manager.programs["installed"] and "poppler-utils" in manager.programs["output"]
        assert manager.desktop_manifest["browser_mode"] == mode
        assert "chromium" not in attempts
        attempts.clear()
        await manager.apply_programs()
        assert attempts == ["poppler-utils"]
    finally:
        await manager.close()


def test_overlapping_installers_keep_both_package_sets(installer):
    """A Manager restart can leave the previous docker exec inside the same rootFS."""
    first_started, second_done = Event(), Event()

    def run(command, **kwargs):
        if "first" in command:
            first_started.set()
            second_done.wait(1)

    installer.run = run
    with ThreadPoolExecutor() as worker:
        first = worker.submit(environment_programs.main, ["none", "first"])
        assert first_started.wait(5)
        environment_programs.main(["none", "second"])
        second_done.set()
        first.result()
    tools = json.loads(environment_programs.MANIFEST.read_text())["tools"]
    assert {"first", "second", "poppler-utils"} <= {tool["name"] for tool in tools}


def test_interrupted_manifest_write_preserves_the_previous_record(installer, monkeypatch):
    manifest = environment_programs.MANIFEST
    before = '{"tools":[{"name":"chromium","version":"1"}]}'
    manifest.write_text(before)
    installer.run = lambda command, **kwargs: None

    def interrupted(path, data, **kwargs):
        path.write_bytes(data[:5].encode())
        raise OSError("interrupted")

    monkeypatch.setattr(type(manifest), "write_text", interrupted)
    with pytest.raises(OSError, match="interrupted"):
        environment_programs.main(["none"])
    assert manifest.read_text() == before


async def test_u8_feature_packages_that_fail_to_install_keep_the_desktop(tmp_path):
    """Computer Use task book §11 U8, written before the code: dbus, at-spi2-core and xclip
    serve elements and paste; a failed install of them must not take the desktop away."""
    from yuki.sandbox.environment_programs import FEATURE_PACKAGES

    essentials = [{"name": name, "version": "1"} for name in MODE_PACKAGES["headed"]]
    engine = Engine(manifest=essentials, install_code=100)
    manager = manager_at(tmp_path, browser_mode="headed")
    manager.command = engine.command
    try:
        await manager.apply_programs()
        assert manager.programs["installed"] is False
        assert manager.programs["missing"] == list(FEATURE_PACKAGES["headed"])
        assert manager.desktop_manifest["browser_mode"] == "headed"
        assert manager.desktop_manifest["desktop"] is True
    finally:
        await manager.close()


# Programs after the environment's services (Computer Use task book §11 U10–U14) ------


def with_services(manager, *states):
    """Enabled services whose current runs are in the given job states."""
    from uuid import uuid4

    for index, state in enumerate(states):
        run = str(uuid4())
        with manager.db:
            manager.db.execute(
                "INSERT INTO jobs VALUES (?,?,?,?,?,?,?)",
                (run, f"service:{run}", "digest", "{}", state, "{}", 0.0),
            )
            manager.db.execute(
                "INSERT INTO environment_services(name,spec,enabled,run_id) VALUES (?,?,1,?)",
                (f"service-{index}", json.dumps({"restart": "on-failure"}), run),
            )


async def test_u10_recover_observes_and_installs_nothing(tmp_path):
    """The DNS service is not back yet when recover() ends: no install happens there."""
    essentials = [{"name": name, "version": "1"} for name in MODE_PACKAGES["headed"]]
    engine = Engine(manifest=essentials)
    manager = manager_at(tmp_path, browser_mode="headed")
    manager.command = engine.command
    try:
        await manager.observe_programs()
        assert not [
            call for call in engine.calls if "/opt/yuki-runtime/environment_programs.py" in call
        ]
        assert manager.desktop_manifest["browser_mode"] == "headed"
    finally:
        await manager.close()


async def test_u11_programs_wait_for_started_services_once_per_generation(tmp_path):
    engine = Engine(manifest=[{"name": name, "version": "1"} for name in MODE_PACKAGES["headed"]])
    manager = manager_at(tmp_path, browser_mode="headed")
    manager.command = engine.command
    manager.container_id = "environment:start"
    try:
        with_services(manager, "queued", "failed")
        # One service was submitted and has not started: wait for it.
        assert not manager.programs_due()
        with manager.db:
            manager.db.execute("UPDATE jobs SET state='running' WHERE state='queued'")
        assert manager.programs_due()
        await manager.install_programs()
        installs = [c for c in engine.calls if "/opt/yuki-runtime/environment_programs.py" in c]
        assert len(installs) == 1 and manager.programs["installed"] is True
        # Once per generation, whatever the outcome (U14); a new generation installs again.
        assert not manager.programs_due()
        manager.container_id = "environment:restart"
        assert manager.programs_due()
    finally:
        await manager.close()


async def test_u13_u14_a_changed_mode_restarts_the_desktop_and_a_failure_waits(tmp_path):
    engine = Engine(manifest=[], install_code=100)
    manager = manager_at(tmp_path, browser_mode="headless")
    manager.command = engine.command
    manager.container_id = "environment:start"
    try:
        await manager.observe_programs()
        assert manager.desktop_manifest["browser_mode"] == "none"
        await manager.install_programs()
        assert manager.programs["installed"] is False and not manager.programs_due()
        assert manager.desktop_manifest["browser_mode"] == "none"
        # The next generation installs; the mode follows and the desktop service restarts.
        engine.install_code = 0
        manager.container_id = "environment:rebuilt"
        manager.control = AsyncMock()
        run = "11111111-1111-1111-1111-111111111111"
        with manager.db:
            manager.db.execute(
                "INSERT INTO jobs VALUES (?,?,?,?,?,?,?)",
                (run, "service:desktop", "digest", "{}", "running", "{}", 0.0),
            )
            manager.db.execute(
                "INSERT INTO environment_services(name,spec,enabled,run_id) VALUES (?,?,1,?)",
                ("yuki-desktop", json.dumps({"restart": "on-failure"}), run),
            )
        await manager.install_programs()
        assert manager.desktop_manifest["browser_mode"] == "headless"
        manager.control.assert_awaited_once_with(run, "cancel")
    finally:
        await manager.close()


def test_u12_apt_waits_for_the_dpkg_lock():
    """The Manager is ready while it installs: her own apt may hold the lock meanwhile."""
    from yuki.sandbox.environment_programs import apt

    for command in (apt("update", "-qq"), apt("install", "-y", "xclip")):
        assert command[0] == "apt-get"
        assert "DPkg::Lock::Timeout=600" in command


SECRET = "s3cret-proxy-password"
PROXY = f"http://yuki:{SECRET}@172.30.0.1:3128"


@pytest.mark.parametrize(
    ("proxied", "facts", "stage"),
    [
        (True, {"exitcode": 0, "http_connect": 200, "http_code": 200}, "ok"),
        (False, {"exitcode": 0, "http_connect": 0, "http_code": 301}, "ok"),
        # P4: the proxy's name does not resolve inside the environment.
        (True, {"exitcode": 5, "http_connect": 0, "http_code": 0}, "proxy_unresolved"),
        # P8: nothing listens (refused); P9: the firewall drops it (timeout).
        (True, {"exitcode": 7, "http_connect": 0, "http_code": 0}, "proxy_unreachable"),
        (True, {"exitcode": 28, "http_connect": 0, "http_code": 0}, "proxy_unreachable"),
        # P10: the proxy wants credentials.
        (True, {"exitcode": 56, "http_connect": 407, "http_code": 0}, "proxy_refused"),
        # P11: the proxy cannot reach the target or its upstream.
        (True, {"exitcode": 56, "http_connect": 502, "http_code": 0}, "proxy_upstream_failed"),
        # P12: the tunnel stands, the target or TLS fails.
        (True, {"exitcode": 35, "http_connect": 200, "http_code": 0}, "remote_failed"),
        (True, {"exitcode": 28, "http_connect": 200, "http_code": 0}, "remote_failed"),
        (True, {"exitcode": 56, "http_connect": 0, "http_code": 0}, "proxy_failed"),
        (False, {"exitcode": 6, "http_connect": 0, "http_code": 0}, "dns_failed"),
        (False, {"exitcode": 7, "http_connect": 0, "http_code": 0}, "direct_failed"),
    ],
)
def test_a_network_check_names_the_leg_that_failed(proxied, facts, stage):
    from yuki.sandbox import network_guard

    assert network_guard.check_stage(proxied, facts) == stage


@pytest.mark.parametrize(
    ("proxy", "endpoint", "error"),
    [
        ("", None, None),
        (PROXY, (("172.30.0.1",), 3128), None),
        ("http://172.30.0.1", (("172.30.0.1",), 80), None),
        # P4: an unresolvable name never stops the Manager; it is reported.
        (f"http://yuki:{SECRET}@proxy.invalid:3128", None, "proxy_unresolved"),
    ],
)
async def test_the_proxy_endpoint_is_resolved_for_the_firewall(
    tmp_path, monkeypatch, proxy, endpoint, error
):
    if error:
        # Hosts behind a fake-ip resolver answer every name; this one answers none.
        def unresolved(*args, **kwargs):
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")

        monkeypatch.setattr(socket, "getaddrinfo", unresolved)
    manager = PersistentManager(
        tmp_path / "manager",
        WorkspaceStore(tmp_path / "artifacts"),
        "image",
        "egress",
        proxy,
        tmp_path / "home",
        testing=True,
    )
    try:
        assert await manager.resolve_proxy() == endpoint
        assert manager.proxy_error == (error or "")
        assert manager.proxy_allowed == (
            [f"{address}:{endpoint[1]}" for address in endpoint[0]] if endpoint else []
        )
    finally:
        await manager.close()


def proxied_manager(tmp_path, monkeypatch, proxy=PROXY):
    manager = PersistentManager(
        tmp_path / "manager",
        WorkspaceStore(tmp_path / "artifacts"),
        "image",
        "egress",
        proxy,
        tmp_path / "home",
        testing=True,
    )
    manager.observed_container = {
        "tmpfs": "rw,nosuid,nodev,exec,size=512m,mode=1777",
        "shm_bytes": 0,
    }
    manager.set_setting("resource_tmp_mib", "512")
    monkeypatch.setattr(PersistentManager, "available_memory", staticmethod(lambda: 0))
    monkeypatch.setattr(
        persistent.shutil, "disk_usage", lambda path: SimpleNamespace(total=1, used=0, free=1)
    )
    return manager


async def test_a_changed_proxy_is_reported_until_the_environment_is_recreated(
    tmp_path, monkeypatch
):
    # P5: the saved setting and what the running environment has are told apart.
    manager = proxied_manager(tmp_path, monkeypatch)
    manager.observe_proxy({"Config": {"Env": ["HTTP_PROXY=", "PATH=/usr/bin"]}})
    try:
        status = manager.environment_status()
        assert status["proxy"]["configured"] == "http://172.30.0.1:3128"
        assert status["proxy"]["environment"] is None
        assert "proxy" in status["recreate_required"]
        # P14: credentials never leave the environment's own variables.
        assert SECRET not in json.dumps(status)
        # P6: a recreated environment carries the setting.
        manager.observe_proxy({"Config": {"Env": [f"HTTP_PROXY={PROXY}"]}})
        status = manager.environment_status()
        assert status["proxy"]["environment"] == "http://172.30.0.1:3128"
        assert "proxy" not in status["recreate_required"]
    finally:
        await manager.close()


async def test_p13_a_removed_proxy_is_reported_while_the_environment_still_has_it(
    tmp_path, monkeypatch
):
    manager = proxied_manager(tmp_path, monkeypatch, proxy="")
    manager.observe_proxy({"Config": {"Env": [f"HTTP_PROXY={PROXY}"]}})
    try:
        status = manager.environment_status()
        assert status["proxy"]["configured"] is None
        assert "proxy" in status["recreate_required"]
        assert SECRET not in json.dumps(status)
    finally:
        await manager.close()


async def test_the_network_check_runs_inside_the_environment_and_is_kept(tmp_path, monkeypatch):
    manager = proxied_manager(tmp_path, monkeypatch)
    manager.observe_proxy({"Config": {"Env": [f"HTTP_PROXY={PROXY}"]}})
    calls = []

    async def command(*args, deadline_seconds=30):
        calls.append(args)
        facts = {
            "exitcode": 56,
            "errormsg": "CONNECT tunnel failed, response 502",
            "http_connect": 502,
            "http_code": 0,
            "remote_ip": "172.30.0.1",
            "remote_port": 3128,
        }
        return 56, json.dumps(facts).encode()

    manager.command = command
    try:
        # P15: nothing runs while the environment is not ready, and nothing is kept.
        assert await manager.handle({"method": "environment_network_check", "args": {}}) == {
            "error": "environment_unavailable"
        }
        assert calls == [] and manager.environment_status()["proxy"]["check"] is None
        manager.ready = True
        result = await manager.handle(
            {"method": "environment_network_check", "args": {"url": "https://example.com/"}}
        )
        # The check uses the environment's own variables: no proxy is passed in.
        (args,) = calls
        assert args[:3] == ("docker", "exec", manager.name) and "curl" in args
        assert args[-1] == "https://example.com/" and not any("proxy" in a for a in args)
        assert result["stage"] == "proxy_upstream_failed"
        assert result["http_connect"] == 502 and result["exit_code"] == 56
        assert result["proxy"] == "http://172.30.0.1:3128"
        assert result["remote"] == "172.30.0.1:3128"
        assert manager.environment_status()["proxy"]["check"] == result
        assert SECRET not in json.dumps(manager.environment_status())
    finally:
        await manager.close()
