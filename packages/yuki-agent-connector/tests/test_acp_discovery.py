"""ACP 本机 Agent 扫描、启动环境与握手诊断。

任务书：docs/history/2026-12/Yuki-ACP本机Agent扫描与Antigravity接入任务书-2026-12-01.md §8
S1–S11（扫描）与 R1–R4（启动与诊断）。扫描只看文件，不启动任何程序；诊断只做
``initialize``，不建会话。

Artifact: test-results/acp-discovery/<platform>.json
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from yuki_agent_connector import cli, discovery
from yuki_agent_connector.config import Config, Instance
from yuki_agent_connector.drivers import acp

ROOT = Path(__file__).resolve().parents[3]
ARTIFACTS = ROOT / "test-results" / "acp-discovery"
FAKE_AGENT = Path(__file__).with_name("fakes") / "acp_agent.py"
EVIDENCE: dict[str, Any] = {}


@pytest.fixture(scope="module", autouse=True)
def artifact() -> Any:
    yield
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    (ARTIFACTS / f"{sys.platform}.json").write_text(
        json.dumps(EVIDENCE, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A fake user home; real host installs outside tmp_path never become candidates."""
    installed = discovery.installed_executable
    monkeypatch.setattr(
        discovery,
        "installed_executable",
        lambda path: path.is_relative_to(tmp_path) and installed(path),
    )
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(discovery.Path, "home", lambda: home)
    monkeypatch.setenv("PATH", "")
    for variable in (
        "NPM_CONFIG_PREFIX",
        "npm_config_prefix",
        "FNM_DIR",
        "PNPM_HOME",
        "APPDATA",
        "LOCALAPPDATA",
    ):
        monkeypatch.delenv(variable, raising=False)
    return home


def executable(path: Path, content: str = "#!/bin/sh\nexit 0\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)
    return path


def relative(found: list[dict[str, Any]], tmp_path: Path) -> list[dict[str, Any]]:
    """Evidence without this machine's absolute temporary directory."""
    text = json.dumps(found).replace(str(tmp_path), "<tmp>")
    return list(json.loads(text))


posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX install layouts")


def test_catalog_entries_are_complete_and_unique() -> None:
    catalog = discovery.acp_catalog()
    assert len({entry["id"] for entry in catalog}) == len(catalog)
    for entry in catalog:
        assert entry["name"] and entry["executables"]
        assert all(isinstance(argument, str) for argument in entry["args"])
    agy = next(entry for entry in catalog if entry["id"] == "antigravity")
    assert agy["executables"] == ["agy"] and agy["args"] == ["acp"]
    EVIDENCE["catalog"] = [
        {"id": entry["id"], "executables": entry["executables"], "args": entry["args"]}
        for entry in catalog
    ]


@posix_only
def test_s1_s2_homebrew_wrapper_keeps_stable_path_across_upgrade(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    caskroom = tmp_path / "brew/Caskroom/antigravity-cli"
    wrapper = executable(caskroom / "1.5.14,1/.homebrew-command-wrappers/agy")
    bin_path = tmp_path / "brew/bin"
    bin_path.mkdir(parents=True)
    (bin_path / "agy").symlink_to(wrapper)
    user = executable(home / ".local/bin/agy")
    monkeypatch.setenv("PATH", str(bin_path))

    found = discovery.candidates("acp")

    assert [item["command"] for item in found] == [str(bin_path / "agy"), str(user)]
    assert [item["channel"] for item in found] == ["homebrew", "user"]
    assert all(item["args"] == ["acp"] and item["agent"] == "antigravity" for item in found)
    assert all(item["driver"] == "acp" and item["name"] == "Antigravity" for item in found)

    # brew upgrade: a new version directory, the link moves, the old one is deleted.
    upgraded = executable(caskroom / "1.5.20,2/.homebrew-command-wrappers/agy")
    (bin_path / "agy").unlink()
    (bin_path / "agy").symlink_to(upgraded)
    wrapper.unlink()
    original = Instance(
        "agy", "acp", "Antigravity", found[0]["command"], ["acp"], installation=found[0]["source"]
    )
    assert discovery.refresh(original) == original
    EVIDENCE["s1_homebrew_and_user"] = relative(found, tmp_path)


@posix_only
def test_s3_same_file_through_two_directories_is_one_candidate(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bin_path = tmp_path / "bin"
    executable(bin_path / "opencode")
    alias = tmp_path / "alias"
    alias.symlink_to(bin_path, target_is_directory=True)
    monkeypatch.setenv("PATH", os.pathsep.join([str(bin_path), str(alias), str(bin_path)]))

    found = discovery.candidates("acp")

    assert [(item["command"], item["args"]) for item in found] == [
        (str(bin_path / "opencode"), ["acp"])
    ]


@posix_only
def test_s4_every_nvm_version_is_listed_newest_first(home: Path, tmp_path: Path) -> None:
    versions = home / ".nvm/versions/node"
    old = executable(versions / "v9.11.2/bin/gemini")
    new = executable(versions / "v22.11.0/bin/gemini")
    executable(versions / "v22.11.0/bin/node")

    found = discovery.candidates("acp")

    assert [item["command"] for item in found] == [str(new), str(old)]
    assert all(item["channel"] == "nvm" and item["args"] == ["--acp"] for item in found)
    EVIDENCE["s4_nvm"] = relative(found, tmp_path)


@posix_only
@pytest.mark.parametrize("configured", ["npmrc", "environment"])
def test_s5_custom_npm_prefix_is_searched(
    home: Path, monkeypatch: pytest.MonkeyPatch, configured: str
) -> None:
    prefix = home / ".npm-global"
    package = prefix / "lib/node_modules/@qwen-code/qwen-code"
    script = executable(package / "cli.js", "#!/usr/bin/env node\n")
    (prefix / "bin").mkdir(parents=True)
    (prefix / "bin/qwen").symlink_to(script)
    if configured == "npmrc":
        (home / ".npmrc").write_text("registry=https://example.test/\nprefix=~/.npm-global\n")
    else:
        monkeypatch.setenv("NPM_CONFIG_PREFIX", str(prefix))

    found = discovery.candidates("acp")

    assert [(item["command"], item["channel"]) for item in found] == [
        (str(prefix / "bin/qwen"), "npm")
    ]


@posix_only
def test_s6_s7_non_executables_are_not_candidates(home: Path) -> None:
    assert discovery.candidates("acp") == []
    bin_path = home / ".local/bin"
    bin_path.mkdir(parents=True)
    (bin_path / "agy").write_text("not executable")
    (bin_path / "goose").mkdir()
    (bin_path / "kimi").symlink_to(bin_path / "missing")
    assert discovery.candidates("acp") == []


def test_s8_scanning_starts_no_process(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_arguments: Any, **_keywords: Any) -> Any:
        pytest.fail("Discovery must not start a process")

    monkeypatch.setattr(subprocess, "run", refuse)
    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", refuse)
    executable(home / ".local/bin/agy")
    for platform in ("darwin", "linux", "win32"):
        monkeypatch.setattr(discovery.sys, "platform", platform)
        discovery.candidates("acp")
    EVIDENCE["s8_processes_started"] = 0


def windows_npm(appdata: Path, script: str) -> Path:
    package = appdata / "npm/node_modules/@google/gemini-cli"
    package.mkdir(parents=True, exist_ok=True)
    (package / "package.json").write_text(json.dumps({"bin": {"gemini": script}}))
    (package / script).parent.mkdir(parents=True, exist_ok=True)
    (package / script).write_text("// gemini")
    (appdata / "npm/gemini.cmd").write_text("@node gemini.js %*")
    return package


def test_s9_windows_npm_agent_runs_through_node_exe(
    tmp_path: Path, home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(discovery.sys, "platform", "win32")
    appdata, local = tmp_path / "AppData/Roaming", tmp_path / "AppData/Local"
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    package = windows_npm(appdata, "bundle/gemini.js")
    agy = executable(local / "agy/bin/agy.exe")

    # Without node.exe the npm package has no candidate; the .cmd is never one.
    assert [item["command"] for item in discovery.candidates("acp")] == [str(agy)]

    node = executable(tmp_path / "nodejs/node.exe")
    monkeypatch.setenv("PATH", str(node.parent))
    found = discovery.candidates("acp")

    gemini = next(item for item in found if item["agent"] == "gemini")
    assert gemini["command"] == str(node)
    assert gemini["args"] == [str(package / "bundle/gemini.js"), "--acp"]
    assert gemini["source"] == f"npm-node:gemini:{package}"
    assert next(item for item in found if item["agent"] == "antigravity")["args"] == ["acp"]

    original = Instance(
        "gemini", "acp", "Gemini", gemini["command"], gemini["args"], installation=gemini["source"]
    )
    (package / "package.json").write_text(json.dumps({"bin": {"gemini": "dist/gemini.js"}}))
    (package / "dist").mkdir()
    (package / "dist/gemini.js").write_text("// updated")
    assert discovery.refresh(original) == replace(
        original, args=[str(package / "dist/gemini.js"), "--acp"]
    )
    EVIDENCE["s9_windows_npm"] = relative(found, tmp_path)


@posix_only
def test_s10_claude_in_nvm_is_found_without_path(home: Path) -> None:
    prefix = home / ".nvm/versions/node/v22.11.0"
    package = prefix / "lib/node_modules/@anthropic-ai/claude-code"
    package.mkdir(parents=True)
    (package / "package.json").write_text(json.dumps({"bin": {"claude": "bin/claude"}}))
    native = executable(package / "bin/claude")
    (prefix / "bin").mkdir()
    (prefix / "bin/claude").symlink_to(native)

    commands = [item["command"] for item in discovery.candidates("claude")]

    assert str(prefix / "bin/claude") in commands


def configure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: dict[str, Any]) -> Instance:
    monkeypatch.setattr(
        sys, "stdin", io.TextIOWrapper(io.BytesIO(json.dumps(value).encode()), encoding="utf-8")
    )
    assert cli.main(["--data-dir", str(tmp_path / "data"), "instance", "configure"]) == 0
    instances = Config.load(tmp_path / "data/config.json").instances
    return next(item for item in instances if item.id == value["id"])


@posix_only
@pytest.mark.parametrize("explicit", [None, ["acp", "--sandbox"]])
def test_s11_configure_takes_candidate_arguments_unless_given(
    tmp_path: Path,
    home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    explicit: list[str] | None,
) -> None:
    Config("wss://example.test/agents/v1/connect", "device", "secret").save(
        tmp_path / "data/config.json"
    )
    command = executable(home / ".local/bin/agy")
    candidate = discovery.candidates("acp")[0]
    value: dict[str, Any] = {
        "id": "antigravity",
        "create": True,
        "driver": "acp",
        "candidateId": candidate["id"],
        "label": "Antigravity",
    }
    if explicit is not None:
        value["args"] = explicit

    instance = configure(tmp_path, monkeypatch, value)

    assert instance.command == str(command)
    assert instance.args == (explicit or ["acp"])
    assert instance.installation == candidate["source"]
    capsys.readouterr()
    assert cli.main(["--data-dir", str(tmp_path / "data"), "discover", "--driver", "acp"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["args"] == ["acp"]


def node_shim(tmp_path: Path) -> Path:
    """An npm-style ``#!/usr/bin/env <interpreter>`` agent whose interpreter sits beside it."""
    bin_path = tmp_path / "node prefix/bin"
    bin_path.mkdir(parents=True)
    (bin_path / "fakenode").symlink_to(Path(sys._base_executable).resolve())
    return executable(
        bin_path / "fake-acp",
        "#!/usr/bin/env fakenode\nimport runpy\n"
        f"runpy.run_path({str(FAKE_AGENT)!r}, run_name='__main__')\n",
    )


@posix_only
async def test_r1_interpreter_beside_the_command_is_found_with_minimal_path(
    tmp_path: Path,
) -> None:
    spec = Instance(
        "shim",
        "acp",
        "Shim",
        str(node_shim(tmp_path)),
        cwd=str(tmp_path),
        env={"PATH": "/usr/bin:/bin"},
    )

    async def emit(_kind: str, _payload: dict[str, Any]) -> None:
        pass

    driver = acp.ACPDriver(spec, emit)
    try:
        await asyncio.wait_for(driver.start(), 20)
        assert driver.native_capabilities.get("loadSession") is True
    finally:
        await driver.stop()
    assert (await discovery.diagnose(spec))["available"] is True
    EVIDENCE["r1_minimal_path"] = {"PATH": "/usr/bin:/bin", "handshake": "ok"}


async def test_r2_diagnose_handshakes_without_creating_a_session(tmp_path: Path) -> None:
    trace = tmp_path / "trace.txt"
    spec = Instance(
        "fake",
        "acp",
        "Fake",
        sys.executable,
        [str(FAKE_AGENT)],
        cwd=str(tmp_path),
        env={"FAKE_ACP_TRACE": str(trace)},
    )

    result = await discovery.diagnose(spec)

    assert result["available"] is True and result["protocol"] == 1
    assert "problem" not in result
    assert trace.read_text().split() == ["initialize"]
    EVIDENCE["r2_diagnose"] = result


@pytest.mark.parametrize(
    ("case", "program", "problem"),
    [
        ("exits", "import sys; sys.exit(0)", "native_diagnostic_failed"),
        ("silent", "import time; time.sleep(60)", "native_diagnostic_failed"),
        ("version", None, "native_protocol_unsupported"),
        ("missing", "", "native_not_installed"),
    ],
)
async def test_r3_r4_failed_handshakes_report_a_problem_and_leave_no_process(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    program: str | None,
    problem: str,
) -> None:
    monkeypatch.setattr(acp, "HANDSHAKE_SECONDS", 2)
    if program is None:
        spec = Instance(
            case,
            "acp",
            case,
            sys.executable,
            [str(FAKE_AGENT)],
            cwd=str(tmp_path),
            env={"FAKE_ACP_VERSION": "2"},
        )
    elif program:
        spec = Instance(case, "acp", case, sys.executable, ["-c", program], cwd=str(tmp_path))
    else:
        spec = Instance(case, "acp", case, str(tmp_path / "missing-agent"), cwd=str(tmp_path))

    started = time.monotonic()
    result = await discovery.diagnose(spec)

    assert result["available"] is False and result["problem"] == problem
    assert time.monotonic() - started < 15
    EVIDENCE.setdefault("r3_r4_failures", {})[case] = result
