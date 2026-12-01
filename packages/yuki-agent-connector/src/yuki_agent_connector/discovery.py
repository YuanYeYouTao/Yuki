"""Installed native agent locations, not credentials or a second runtime."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import replace
from importlib import resources
from pathlib import Path
from typing import Any

from websockets.exceptions import InvalidHandshake

from .config import Instance

if sys.platform != "win32":
    creation_flags = 0
else:
    creation_flags = subprocess.CREATE_NO_WINDOW


NPM_WINDOWS_TARGETS = {
    "x86_64-pc-windows-msvc": "@openai/codex-win32-x64",
    "aarch64-pc-windows-msvc": "@openai/codex-win32-arm64",
}


def installed_executable(path: Path) -> bool:
    return (
        path.is_absolute()
        and path.is_file()
        and (path.suffix.lower() == ".exe" if sys.platform == "win32" else os.access(path, os.X_OK))
    )


def profile_environment(spec: Instance, variable: str) -> dict[str, str]:
    environment = spec.environment()
    value = environment.get(variable)
    if value and not Path(value).is_absolute():
        environment[variable] = str((Path(spec.cwd) / value).resolve())
    return environment


def npm_codex(package: Path, target: str) -> Path | None:
    """Resolve the active npm package, never sibling update leftovers."""
    if not (package / "package.json").is_file():
        return None
    dependency = NPM_WINDOWS_TARGETS[target]
    # npm can nest the optional native package or hoist it beside @openai/codex.
    for modules in (package / "node_modules", package.parent.parent):
        native = modules / dependency
        if (native / "package.json").is_file():
            vendor = native / "vendor"
            break
    else:
        # The original npm distribution shipped vendor within the main package.
        vendor = package / "vendor"
    for relative in ("bin/codex.exe", "codex/codex.exe"):
        executable = vendor / target / relative
        if executable.is_file():
            return executable
    return None


def codex_package(manifest: Path) -> Path | None:
    """The selected native package owns its entrypoint and current-version link."""
    if not manifest.is_file():
        return None
    metadata = json.loads(manifest.read_text(encoding="utf-8"))
    entrypoint: str = metadata["entrypoint"]
    return manifest.parent / entrypoint


def npm_claude(package: Path) -> Path | None:
    """The current npm package declares its executable, including native bins."""
    return npm_bin(package, "claude")


def acp_catalog() -> list[dict[str, Any]]:
    """Common ACP agents: executable names and the arguments that start their ACP server."""
    text = resources.files("yuki_agent_connector").joinpath("acp_agents.json").read_text("utf-8")
    catalog: list[dict[str, Any]] = json.loads(text)
    return catalog


def expand(value: str) -> Path | None:
    """``~`` and ``%NAME%`` as install scripts write them; None when a variable is unset."""
    missing = False

    def variable(match: re.Match[str]) -> str:
        nonlocal missing
        found = os.environ.get(match.group(1))
        missing = missing or found is None
        return found or ""

    text = re.sub(r"%([^%]+)%", variable, value)
    if missing:
        return None
    if text == "~" or text.startswith(("~/", "~\\")):
        return Path.home() / text[2:]
    path = Path(text)
    return path if path.is_absolute() else None


def npm_prefix() -> Path | None:
    """The configured npm global prefix, read without running npm."""
    value = os.environ.get("NPM_CONFIG_PREFIX") or os.environ.get("npm_config_prefix")
    npmrc = Path.home() / ".npmrc"
    if not value and npmrc.is_file():
        for line in npmrc.read_text(encoding="utf-8", errors="replace").splitlines():
            name, _, setting = line.partition("=")
            if name.strip() == "prefix":
                value = setting.strip()
    return expand(value) if value else None


def versions(root: Path | None, relative: str) -> list[Path]:
    """Each installed runtime version's bin directory, newest first."""
    if root is None or not root.is_dir():
        return []

    def number(path: Path) -> tuple[int, ...]:
        return tuple(int(part) for part in re.findall(r"\d+", path.name))

    return [item / relative for item in sorted(root.iterdir(), key=number, reverse=True)]


def search_dirs(extra: list[str] | None = None) -> list[Path]:
    """Where npm, Homebrew, Node version managers and install scripts put executables."""
    home = Path.home()
    windows = sys.platform == "win32"
    found: list[Path | None] = [
        Path(item) for item in os.environ.get("PATH", "").split(os.pathsep) if item
    ]
    found += [home / ".local/bin", home / ".cargo/bin", home / ".bun/bin", home / ".yarn/bin"]
    found.append(home / ".volta/bin")
    if not windows:
        found += [Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
        found.append(Path("/home/linuxbrew/.linuxbrew/bin"))
    prefix = npm_prefix()
    if prefix is not None:
        found.append(prefix if windows else prefix / "bin")
    fnm = os.environ.get("FNM_DIR")
    fnm_root = (
        expand(fnm)
        if fnm
        else expand("%APPDATA%/fnm")
        if windows
        else home / "Library/Application Support/fnm"
        if sys.platform == "darwin"
        else home / ".local/share/fnm"
    )
    found += versions(home / ".nvm/versions/node", "bin")
    if fnm_root is not None:
        node = "installation" if windows else "installation/bin"
        found += versions(fnm_root / "node-versions", node)
    found += versions(home / ".local/share/mise/installs/node", "bin")
    found += versions(home / ".asdf/installs/nodejs", "bin")
    pnpm = os.environ.get("PNPM_HOME")
    found.append(
        expand(pnpm)
        if pnpm
        else expand("%LOCALAPPDATA%/pnpm")
        if windows
        else home / "Library/pnpm"
        if sys.platform == "darwin"
        else home / ".local/share/pnpm"
    )
    if windows:
        found += [expand("%APPDATA%/npm"), expand("%LOCALAPPDATA%/Microsoft/WinGet/Links")]
        found.append(home / "scoop/shims")
    found += [expand(item) for item in extra or []]
    unique: dict[str, Path] = {}
    for directory in found:
        if directory is not None and directory.is_absolute():
            unique.setdefault(str(directory), directory)
    return list(unique.values())


MANAGERS = {
    ".nvm": "nvm",
    "fnm": "fnm",
    ".volta": "volta",
    "mise": "mise",
    ".asdf": "asdf",
    "pnpm": "pnpm",
    ".bun": "bun",
}
CHANNEL_LABELS = {"homebrew": "Homebrew", "user": "使用者目錄", "app": "應用程式", "path": "PATH"}


def channel(path: Path, directory: Path) -> str:
    """How an executable was installed, for display only."""
    target = path.resolve().parts
    if "Cellar" in target or "Caskroom" in target:
        return "homebrew"
    manager = next((MANAGERS[part] for part in directory.parts if part in MANAGERS), None)
    if manager:
        return manager
    prefix = npm_prefix()
    if "node_modules" in target or (prefix is not None and directory in {prefix, prefix / "bin"}):
        return "npm"
    if directory == Path.home() / ".local/bin":
        return "user"
    if any(part.endswith(".app") for part in directory.parts):
        return "app"
    return "path"


def npm_bin(package: Path, name: str) -> Path | None:
    """The script an npm package declares for one of its commands."""
    manifest = package / "package.json"
    if not manifest.is_file():
        return None
    entrypoint = json.loads(manifest.read_text(encoding="utf-8")).get("bin")
    if isinstance(entrypoint, dict):
        entrypoint = entrypoint.get(name)
    return package / entrypoint if isinstance(entrypoint, str) else None


def windows_node() -> Path | None:
    return next(
        (path for item in search_dirs() if installed_executable(path := item / "node.exe")),
        None,
    )


def candidates(driver: str = "codex") -> list[dict[str, Any]]:
    found: dict[tuple[str, ...], dict[str, Any]] = {}
    claude_packages: list[Path] = []

    def add(
        path: Path, source: str, label: str, args: list[str] | None = None, **fields: Any
    ) -> None:
        if not installed_executable(path):
            return
        key = hashlib.sha256(source.encode()).hexdigest()
        found.setdefault(
            (str(path.resolve()), *(args or [])),
            {
                "id": key,
                "label": label,
                "command": str(path),
                "source": source,
                "driver": driver,
                **({} if args is None else {"args": args}),
                **fields,
            },
        )

    if driver == "acp":
        acp_candidates(add)
        return list(found.values())
    # Registered app locations survive an application version directory change.
    if driver == "codex" and sys.platform == "win32":
        result = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); "
                "Get-AppxPackage -Name '*Codex*' | Select-Object Name,InstallLocation | "
                "ConvertTo-Json -Compress",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            creationflags=subprocess.CREATE_NO_WINDOW,
            check=False,
        )
        packages = (
            json.loads(result.stdout) if result.returncode == 0 and result.stdout.strip() else []
        )
        if isinstance(packages, dict):
            packages = [packages]
        for package in packages:
            location = Path(package["InstallLocation"])
            for relative in ("app/resources/codex.exe", "resources/codex.exe"):
                add(location / relative, f"appx:{package['Name']}:{relative}", "Codex（桌面應用）")
    elif driver == "codex" and sys.platform == "darwin":
        for applications in (Path("/Applications"), Path.home() / "Applications"):
            app = applications / "Codex.app"
            add(app / "Contents/Resources/codex", f"app:{app}", "Codex（桌面應用）")
    executable = driver + (".exe" if sys.platform == "win32" else "")
    label = "Claude Code" if driver == "claude" else "Codex CLI"
    if driver == "codex":
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().absolute()
        manifest = home / "packages/app-server-daemon/current/codex-package.json"
        command = codex_package(manifest)
        if command is not None:
            add(command, f"codex-package:{manifest}", "Codex（背景服務安裝包）")
    for path in search_dirs():
        add(path / executable, f"path:{path / executable}", label)
        if driver == "claude":
            claude_packages.append(path / "node_modules/@anthropic-ai/claude-code")
            if sys.platform != "win32":
                claude_packages.append(path.parent / "lib/node_modules/@anthropic-ai/claude-code")
        if driver == "codex" and sys.platform == "win32":
            package = path / "node_modules/@openai/codex"
            for target in NPM_WINDOWS_TARGETS:
                command = npm_codex(package, target)
                if command is not None:
                    add(command, f"npm:{target}:{package}", "Codex（npm）")
    for package in claude_packages:
        command = npm_claude(package)
        if command is not None:
            add(command, f"claude-npm:{package}", "Claude Code（npm）")
    return list(found.values())


def acp_candidates(add: Callable[..., None]) -> None:
    """Catalog agents found where common install methods put them; nothing is started."""
    windows = sys.platform == "win32"
    catalog = acp_catalog()
    extra = [
        directory
        for entry in catalog
        for scope in ("all", sys.platform)
        for directory in entry.get("dirs", {}).get(scope, [])
    ]
    directories = search_dirs(extra)
    node = windows_node() if windows else None
    for entry in catalog:

        def found(
            path: Path,
            source: str,
            args: list[str],
            kind: str | None = None,
            entry: dict[str, Any] = entry,
        ) -> None:
            if installed_executable(path):
                kind = kind or channel(path, path.parent)
                label = f"{entry['name']}（{CHANNEL_LABELS.get(kind, kind)}）"
                add(path, source, label, args, channel=kind, agent=entry["id"], name=entry["name"])

        for directory in directories:
            for name in entry["executables"]:
                path = directory / (name + (".exe" if windows else ""))
                found(path, f"path:{path}", list(entry["args"]))
            if node is not None and entry.get("npm"):
                name = entry["executables"][0]
                package = directory / "node_modules" / entry["npm"]
                script = npm_bin(package, name)
                if script is not None and script.is_file():
                    arguments = [str(script), *entry["args"]]
                    found(node, f"npm-node:{name}:{package}", arguments, "npm")
        if sys.platform == "darwin":
            for applications in (Path("/Applications"), Path.home() / "Applications"):
                for relative in entry.get("apps", []):
                    path = applications / relative
                    found(path, f"path:{path}", list(entry["args"]), "app")


def refresh(spec: Instance) -> Instance:
    if not spec.installation:
        return spec
    command = None
    if spec.installation.startswith("path:"):
        command = Path(spec.installation.removeprefix("path:"))
    elif spec.driver == "codex" and spec.installation.startswith("codex-package:"):
        command = codex_package(Path(spec.installation.removeprefix("codex-package:")))
    elif spec.driver == "codex" and spec.installation.startswith("npm:"):
        _, target, package = spec.installation.split(":", 2)
        command = npm_codex(Path(package), target)
    elif spec.driver == "claude" and spec.installation.startswith("claude-npm:"):
        command = npm_claude(Path(spec.installation.removeprefix("claude-npm:")))
    elif spec.driver == "acp" and spec.installation.startswith("npm-node:"):
        # node.exe runs the package's current script; the rest are the user's arguments.
        _, name, package = spec.installation.split(":", 2)
        script = npm_bin(Path(package), name)
        command = windows_node()
        if script is None or not script.is_file() or command is None:
            raise FileNotFoundError("The selected native installation is no longer available")
        return replace(spec, command=str(command), args=[str(script), *spec.args[1:]])
    else:
        for candidate in candidates() if spec.driver == "codex" else candidates(spec.driver):
            if candidate["source"] == spec.installation:
                return replace(spec, command=candidate["command"])
    if command is not None and installed_executable(command):
        return replace(spec, command=str(command))
    raise FileNotFoundError("The selected native installation is no longer available")


async def diagnose(spec: Instance) -> dict[str, object]:
    from .drivers import DriverError
    from .drivers.codex import CodexRPC

    async def discard(message: Any) -> None:
        pass

    if spec.driver == "claude":
        try:
            spec = refresh(spec)
            environment = profile_environment(spec, "CLAUDE_CONFIG_DIR")
            process = await asyncio.create_subprocess_exec(
                spec.command,
                *spec.args,
                "auth",
                "status",
                env=environment,
                cwd=str(Path.home()),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                creationflags=creation_flags,
            )
            # The native command reports login state without creating a session.
            # Keep its account information and all native output out of IPC/logs.
            output, _ = await process.communicate()
            account = json.loads(output)
            if process.returncode not in (0, 1) or not isinstance(account.get("loggedIn"), bool):
                return {"id": spec.id, "available": False, "problem": "native_diagnostic_failed"}
            available = process.returncode == 0 and account["loggedIn"]
            return {
                "id": spec.id,
                "available": available,
                **({"problem": "native_login_required"} if not available else {}),
            }
        except FileNotFoundError:
            return {"id": spec.id, "available": False, "problem": "native_not_installed"}
        except (OSError, ValueError, AttributeError):
            return {"id": spec.id, "available": False, "problem": "native_diagnostic_failed"}
    if spec.driver == "acp":
        from acp.exceptions import RequestError

        from .drivers.acp import handshake

        try:
            return {"id": spec.id, "available": True, **(await handshake(refresh(spec)))}
        except FileNotFoundError:
            return {"id": spec.id, "available": False, "problem": "native_not_installed"}
        except DriverError as error:
            return {"id": spec.id, "available": False, "problem": error.code}
        except (OSError, ValueError, RequestError) as error:
            # Exited, timed out, or not an ACP server: the handshake never completed.
            return {
                "id": spec.id,
                "available": False,
                "problem": "native_diagnostic_failed",
                "error_type": type(error).__name__,
            }
    if spec.driver != "codex":
        return {"id": spec.id, "available": False, "problem": "diagnostic_not_supported"}
    rpc = CodexRPC(spec, discard)
    try:
        await rpc.start()
        account = await rpc.call("account/read", {"refreshToken": False})
        needs_login = account.get("requiresOpenaiAuth", False) and not account.get("account")
        return {
            "id": spec.id,
            "available": not needs_login,
            **({"problem": "native_login_required"} if needs_login else {}),
        }
    except FileNotFoundError:
        return {"id": spec.id, "available": False, "problem": "native_not_installed"}
    except (ConnectionError, OSError, InvalidHandshake):
        return {"id": spec.id, "available": False, "problem": "native_owner_unavailable"}
    except DriverError as error:
        return {"id": spec.id, "available": False, "problem": error.code}
    finally:
        await rpc.stop()
