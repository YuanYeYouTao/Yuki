"""Materialize read-only SnowLuma container lifecycle scripts into the shared runtime volume."""

from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

ENTRYPOINT_SH = """#!/bin/sh
set -eu

RUNTIME_DIR="/usr/local/lib/yuki-snowluma"

# The upstream setup starts a web viewer unconditionally. Desktop talks to x11vnc.
if [ -f /opt/noVNC/utils/novnc_proxy ]; then
  ln -sf /bin/true /opt/noVNC/utils/novnc_proxy
fi

# Intercept `qq` ahead of /usr/bin/qq -> /opt/QQ/qq with the Linux child-subreaper wrapper.
# Electron's app.relaunch() execs /proc/self/exe (/opt/QQ/qq) directly, so it never recurses.
if [ -x "${RUNTIME_DIR}/qq_supervise.py" ]; then
  ln -sf "${RUNTIME_DIR}/qq_supervise.py" /usr/local/bin/qq
fi

mkdir -p /etc/supervisor/conf.d
cat > /etc/supervisor/conf.d/yuki-lifecycle.conf <<'EOF'
[program:yuki-lifecycle]
command=/usr/bin/python3 /usr/local/lib/yuki-snowluma/lifecycle_watchdog.py
directory=/app
user=root
priority=30
autostart=true
autorestart=true
startsecs=2
stopwaitsecs=8
stdout_logfile=/dev/stdout
stdout_logfile_maxbytes=0
stderr_logfile=/dev/stderr
stderr_logfile_maxbytes=0
EOF

exec /root/start.sh
"""

QQ_SUPERVISE_PY = r'''#!/usr/bin/env python3
"""Linux PR_SET_CHILD_SUBREAPER wrapper for QQ under supervisord.

Prevents Electron app.relaunch() + setsid() from causing supervisor dual-process
fights or FATAL states, cleans stale Chromium Singleton* locks per HOME, and
guarantees full descendant shutdown within supervisord's 10s stopwaitsecs.
"""

from __future__ import annotations

import ctypes
import errno
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

PR_SET_CHILD_SUBREAPER = 36
RELAUNCH_GRACE_CLEAN_SECONDS = 2.0
RELAUNCH_GRACE_CRASH_SECONDS = 0.5
STOP_SIGTERM_WAIT_SECONDS = 6.0
STOP_SIGKILL_WAIT_SECONDS = 2.0
POLL_INTERVAL_SECONDS = 0.1
SINGLETON_FILES = ("SingletonLock", "SingletonCookie", "SingletonSocket")


def _log(message: str) -> None:
    sys.stderr.write(f"[yuki-qq-supervise] {message}\n")
    sys.stderr.flush()


def _resolve_real_qq() -> str:
    self_real = os.path.realpath(__file__)
    candidates: list[str] = []
    override = os.environ.get("SNOWLUMA_REAL_QQ_BIN", "").strip()
    if override:
        candidates.append(override)
    candidates.extend(("/opt/QQ/qq", "/usr/bin/qq"))
    for candidate in candidates:
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            if os.path.realpath(candidate) != self_real:
                return candidate
    raise RuntimeError("real qq executable not found")


def _proc_entries() -> dict[int, tuple[int, str]]:
    """Return {pid: (ppid, state)} for all numeric /proc entries."""
    result: dict[int, tuple[int, str]] = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return result
    for name in names:
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        rparen = raw.rfind(")")
        if rparen < 0:
            continue
        fields = raw[rparen + 2 :].split()
        if len(fields) < 2:
            continue
        state = fields[0]
        try:
            ppid = int(fields[1])
        except ValueError:
            continue
        result[pid] = (ppid, state)
    return result


def _descendants(root_pid: int) -> list[int]:
    """Return all live (non-zombie) descendant PIDs of root_pid via full tree walk."""
    table = _proc_entries()
    children_by_parent: dict[int, list[int]] = {}
    for pid, (ppid, _state) in table.items():
        children_by_parent.setdefault(ppid, []).append(pid)
    found: list[int] = []
    stack = list(children_by_parent.get(root_pid, ()))
    seen: set[int] = set()
    while stack:
        pid = stack.pop()
        if pid in seen or pid == root_pid:
            continue
        seen.add(pid)
        entry = table.get(pid)
        if entry is None:
            continue
        _ppid, state = entry
        if state != "Z":
            found.append(pid)
        stack.extend(children_by_parent.get(pid, ()))
    return found


def _read_cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    if not raw:
        return []
    return [part.decode("utf-8", errors="replace") for part in raw.split(b"\x00") if part]


def _read_exe(pid: int) -> str:
    try:
        return os.path.realpath(f"/proc/{pid}/exe")
    except OSError:
        return ""


def _read_home(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return ""
    for item in raw.split(b"\x00"):
        if item.startswith(b"HOME="):
            return item[5:].decode("utf-8", errors="replace")
    return ""


def _is_main_qq_process(pid: int, real_qq_real: str, real_qq_name: str) -> bool:
    cmdline = _read_cmdline(pid)
    if not cmdline:
        return False
    if any(arg.startswith("--type=") for arg in cmdline[1:]):
        return False
    exe = _read_exe(pid)
    if exe and exe == real_qq_real:
        return True
    # Support script-based executables (e.g. isolated test harnesses) where /proc/pid/exe
    # is the interpreter while argv[0] or argv[1] is the target script.
    for token in cmdline[:2]:
        if token == real_qq_real or os.path.basename(token) == real_qq_name:
            if os.path.realpath(token) == real_qq_real:
                return True
    return False


def _same_home_external_main_qqs(
    my_pid: int, home: str, real_qq_real: str, real_qq_name: str
) -> list[int]:
    if not home:
        return []
    table = _proc_entries()
    matches: list[int] = []
    for pid, (_ppid, state) in table.items():
        if pid == my_pid or state == "Z":
            continue
        if _is_main_qq_process(pid, real_qq_real, real_qq_name) and _read_home(pid) == home:
            matches.append(pid)
    return matches


def _clean_singleton_locks(home: str) -> None:
    if not home:
        return
    qq_config = Path(home) / ".config" / "QQ"
    for name in SINGLETON_FILES:
        target = qq_config / name
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass


def _clean_dead_hook_sockets(dead_pids: set[int]) -> None:
    runtime_dir = os.environ.get("SNOWLUMA_HOOK_RUNTIME_DIR") or os.environ.get(
        "XDG_RUNTIME_DIR", ""
    )
    if not runtime_dir or not dead_pids:
        return
    root = Path(runtime_dir)
    if not root.is_dir():
        return
    for pid in dead_pids:
        for sock in root.glob(f"mojo.{pid}.*.sock"):
            try:
                sock.unlink(missing_ok=True)
            except OSError:
                pass


def _reap_children(dead_pids: set[int]) -> dict[int, int]:
    exited: dict[int, int] = {}
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            break
        except OSError as exc:
            if exc.errno == errno.ECHILD:
                break
            break
        if pid <= 0:
            break
        dead_pids.add(pid)
        if os.WIFEXITED(status):
            exited[pid] = os.WEXITSTATUS(status)
        elif os.WIFSIGNALED(status):
            exited[pid] = 128 + os.WTERMSIG(status)
        else:
            exited[pid] = 1
    return exited


def _signal_pids(pids: list[int], sig: int) -> None:
    for pid in pids:
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            continue
        except PermissionError:
            continue


def _terminate_subtree(
    my_pid: int, dead_pids: set[int], *, term_wait: float, kill_wait: float
) -> None:
    live = _descendants(my_pid)
    if not live:
        return
    _signal_pids(live, signal.SIGTERM)
    deadline = time.monotonic() + term_wait
    while time.monotonic() < deadline:
        _reap_children(dead_pids)
        live = _descendants(my_pid)
        if not live:
            return
        time.sleep(POLL_INTERVAL_SECONDS)
    live = _descendants(my_pid)
    if live:
        _signal_pids(live, signal.SIGKILL)
        kill_deadline = time.monotonic() + kill_wait
        while time.monotonic() < kill_deadline:
            _reap_children(dead_pids)
            if not _descendants(my_pid):
                return
            time.sleep(POLL_INTERVAL_SECONDS)


def _enable_subreaper() -> None:
    try:
        try:
            libc = ctypes.CDLL("libc.so.6")
        except OSError:
            libc = ctypes.CDLL(None)
        libc.prctl.argtypes = [
            ctypes.c_int,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
        ]
        libc.prctl.restype = ctypes.c_int
        rc = libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0)
        if rc != 0:
            _log(f"warning: prctl(PR_SET_CHILD_SUBREAPER) returned {rc}")
    except (OSError, AttributeError) as exc:
        _log(f"warning: cannot enable child subreaper: {exc}")


def main() -> int:
    real_qq = _resolve_real_qq()
    real_qq_real = os.path.realpath(real_qq)
    real_qq_name = os.path.basename(real_qq_real)
    home = os.environ.get("HOME", "")
    my_pid = os.getpid()

    # Clear any stale same-HOME orphan left over from a prior SIGKILL before launching.
    orphans = _same_home_external_main_qqs(my_pid, home, real_qq_real, real_qq_name)
    if orphans:
        _log(f"clearing stale same-HOME qq orphan(s) home={home} pids={orphans}")
        _signal_pids(orphans, signal.SIGTERM)
        orphan_deadline = time.monotonic() + 3.0
        while time.monotonic() < orphan_deadline:
            if not _same_home_external_main_qqs(my_pid, home, real_qq_real, real_qq_name):
                break
            time.sleep(POLL_INTERVAL_SECONDS)
        remaining = _same_home_external_main_qqs(my_pid, home, real_qq_real, real_qq_name)
        if remaining:
            _signal_pids(remaining, signal.SIGKILL)
            time.sleep(0.2)

    _clean_singleton_locks(home)
    _enable_subreaper()

    stop_requested = False

    def _on_stop(_signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    signal.signal(signal.SIGTERM, _on_stop)
    signal.signal(signal.SIGINT, _on_stop)

    dead_pids: set[int] = set()
    proc = subprocess.Popen([real_qq, *sys.argv[1:]])
    tracked_main_pid = proc.pid
    _log(f"started home={home} pid={tracked_main_pid} bin={real_qq}")

    last_main_exit_code = 0
    relaunch_deadline: float | None = None

    while True:
        if stop_requested:
            _log(f"stopping home={home} main_pid={tracked_main_pid}")
            _terminate_subtree(
                my_pid,
                dead_pids,
                term_wait=STOP_SIGTERM_WAIT_SECONDS,
                kill_wait=STOP_SIGKILL_WAIT_SECONDS,
            )
            _clean_dead_hook_sockets(dead_pids)
            _clean_singleton_locks(home)
            return 0

        exited = _reap_children(dead_pids)
        if tracked_main_pid in exited:
            last_main_exit_code = exited[tracked_main_pid]
            dead_pids.add(tracked_main_pid)

        live_descendants = _descendants(my_pid)
        live_mains = [
            pid
            for pid in live_descendants
            if _is_main_qq_process(pid, real_qq_real, real_qq_name)
        ]

        if live_mains:
            if tracked_main_pid not in live_mains:
                new_main = min(live_mains)
                _log(
                    f"qq_relaunch_adopted home={home} old_pid={tracked_main_pid} new_pid={new_main}"
                )
                tracked_main_pid = new_main
            relaunch_deadline = None
        else:
            now = time.monotonic()
            if relaunch_deadline is None:
                grace = (
                    RELAUNCH_GRACE_CLEAN_SECONDS
                    if last_main_exit_code == 0
                    else RELAUNCH_GRACE_CRASH_SECONDS
                )
                relaunch_deadline = now + grace
            elif now >= relaunch_deadline:
                _log(
                    f"qq_exited home={home} last_pid={tracked_main_pid} code={last_main_exit_code}"
                )
                _terminate_subtree(my_pid, dead_pids, term_wait=1.5, kill_wait=0.5)
                _clean_dead_hook_sockets(dead_pids)
                _clean_singleton_locks(home)
                return last_main_exit_code

        if dead_pids:
            _clean_dead_hook_sockets(dead_pids)
            dead_pids.clear()

        time.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    raise SystemExit(main())
'''

HEALTHCHECK_PY = r'''#!/usr/bin/env python3
"""Read-only healthcheck and lifecycle status probe for the SnowLuma container."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

SUPERVISOR_CONF = "/etc/supervisord.conf"
LIFECYCLE_STATE_PATH = Path("/tmp/yuki-snowluma-lifecycle.json")


def _no_proxy_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _supervisor_programs() -> tuple[bool, dict[str, str]]:
    try:
        completed = subprocess.run(
            ["supervisorctl", "-c", SUPERVISOR_CONF, "status"],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False, {}
    statuses: dict[str, str] = {}
    for line in completed.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            statuses[parts[0]] = parts[1]
    return bool(statuses), statuses


def _tcp_port_states(port: int) -> tuple[bool, int]:
    """Return (listening, established_count) for IPv4+IPv6 TCP port from /proc/net/tcp*."""
    target_hex = f"{port:04X}"
    listening = False
    established = 0
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 4:
                continue
            local = fields[1]
            state = fields[3]
            if ":" not in local:
                continue
            local_port = local.rsplit(":", 1)[1].upper()
            if local_port != target_hex:
                continue
            if state == "0A":
                listening = True
            elif state == "01":
                established += 1
    return listening, established


def _x11_socket_ready() -> bool:
    display = os.environ.get("DISPLAY", ":1")
    num = display.lstrip(":").split(".", 1)[0] or "1"
    return Path(f"/tmp/.X11-unix/X{num}").is_socket()


def _webui_ok(port: int) -> bool:
    opener = _no_proxy_opener()
    for path in ("/api/auth/state", "/robots.txt", "/"):
        url = f"http://127.0.0.1:{port}{path}"
        try:
            with opener.open(url, timeout=2.5) as response:
                if 200 <= int(getattr(response, "status", 200)) < 400:
                    return True
        except urllib.error.HTTPError as exc:
            if 200 <= exc.code < 400:
                return True
        except (OSError, urllib.error.URLError):
            continue
    return False


def _resolve_real_qq() -> str:
    override = os.environ.get("SNOWLUMA_REAL_QQ_BIN", "").strip()
    for candidate in ([override] if override else []) + ["/opt/QQ/qq", "/usr/bin/qq"]:
        if os.path.isfile(candidate):
            return os.path.realpath(candidate)
    return "/opt/QQ/qq"


def _qq_mains_by_home() -> dict[str, list[int]]:
    real_qq = _resolve_real_qq()
    real_qq_name = os.path.basename(real_qq)
    by_home: dict[str, list[int]] = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return by_home
    for name in names:
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            rparen = stat_text.rfind(")")
            if rparen < 0:
                continue
            state = stat_text[rparen + 2 :].split()[0]
            if state == "Z":
                continue
            raw_cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
            if not raw_cmd:
                continue
            cmd = [p.decode("utf-8", errors="replace") for p in raw_cmd.split(b"\x00") if p]
            if not cmd or any(arg.startswith("--type=") for arg in cmd[1:]):
                continue
            exe = os.path.realpath(f"/proc/{pid}/exe")
            is_qq = exe == real_qq
            if not is_qq:
                for token in cmd[:2]:
                    if (
                        os.path.basename(token) == real_qq_name
                        and os.path.realpath(token) == real_qq
                    ):
                        is_qq = True
                        break
            if not is_qq:
                continue
            raw_env = Path(f"/proc/{pid}/environ").read_bytes()
            home = "/app"
            for item in raw_env.split(b"\x00"):
                if item.startswith(b"HOME="):
                    home = item[5:].decode("utf-8", errors="replace") or "/app"
                    break
            by_home.setdefault(home, []).append(pid)
        except OSError:
            continue
    return by_home


def _managed_rss_mib() -> float:
    total_kb = 0
    markers = ["/opt/qq/qq", "/usr/bin/qq", "/app/runtime/index.mjs"]
    override_qq = os.environ.get("SNOWLUMA_REAL_QQ_BIN", "").strip().lower()
    if override_qq:
        markers.append(override_qq)
    try:
        names = os.listdir("/proc")
    except OSError:
        return 0.0
    for name in names:
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            raw_cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
            if not raw_cmd:
                continue
            cmd_text = raw_cmd.decode("utf-8", errors="replace").lower()
            if not any(marker in cmd_text for marker in markers):
                continue
            for line in Path(f"/proc/{pid}/status").read_text(
                encoding="utf-8", errors="replace"
            ).splitlines():
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        total_kb += int(parts[1])
                    break
        except OSError:
            continue
    return round(total_kb / 1024.0, 2)


def collect() -> dict[str, object]:
    sup_ok, programs = _supervisor_programs()
    required_programs = ["qq", "snowluma"] + sorted(
        name for name in programs if name.startswith("qq-extra-")
    )
    missing_or_down = [
        name for name in required_programs if programs.get(name) != "RUNNING"
    ]
    x11_ok = _x11_socket_ready()
    vnc_listening, vnc_clients = _tcp_port_states(5900)
    webui_port = int(os.environ.get("SNOWLUMA_WEBUI_PORT", "5099") or 5099)
    webui_ok = _webui_ok(webui_port)
    qq_by_home = _qq_mains_by_home()
    duplicate_homes = {home: pids for home, pids in qq_by_home.items() if len(pids) > 1}
    lifecycle_state: dict[str, object] = {}
    if LIFECYCLE_STATE_PATH.is_file():
        try:
            loaded = json.loads(LIFECYCLE_STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                lifecycle_state = loaded
        except (OSError, json.JSONDecodeError):
            pass
    reasons: list[str] = []
    if not sup_ok:
        reasons.append("supervisord_unavailable")
    if missing_or_down:
        reasons.append("programs_not_running:" + ",".join(missing_or_down))
    if not x11_ok:
        reasons.append("xvfb_socket_missing")
    if not vnc_listening:
        reasons.append("x11vnc_not_listening")
    if not webui_ok:
        reasons.append("webui_unreachable")
    if duplicate_homes:
        reasons.append("duplicate_qq_process")
    return {
        "healthy": not reasons,
        "reasons": reasons,
        "supervisor_programs": programs,
        "x11_socket": x11_ok,
        "vnc_listening": vnc_listening,
        "vnc_clients": vnc_clients,
        "webui_port": webui_port,
        "webui_ok": webui_ok,
        "qq_mains_by_home": qq_by_home,
        "managed_rss_mib": _managed_rss_mib(),
        "lifecycle": lifecycle_state,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    snapshot = collect()
    if args.json:
        print(json.dumps(snapshot, ensure_ascii=False))
    elif not snapshot["healthy"]:
        sys.stderr.write("unhealthy: " + "; ".join(snapshot["reasons"]) + "\n")
    return 0 if snapshot["healthy"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
'''

LIFECYCLE_WATCHDOG_PY = r'''#!/usr/bin/env python3
"""SnowLuma container lifecycle watchdog: display recovery, RSS limit, safe periodic restart."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

SUPERVISOR_CONF = "/etc/supervisord.conf"
STATE_PATH = Path("/tmp/yuki-snowluma-lifecycle.json")


def _log(message: str) -> None:
    sys.stderr.write(f"[yuki-snowluma-lifecycle] {message}\n")
    sys.stderr.flush()


def _int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def _float_env(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(0.0, float(raw))
    except ValueError:
        return default


def _no_proxy_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _supervisorctl(*args: str, timeout: float = 20.0) -> subprocess.CompletedProcess[str]:
    cmd = ["supervisorctl", "-c", SUPERVISOR_CONF, *args]
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        _log(f"supervisorctl_failed args={args} error={type(exc).__name__}")
        return subprocess.CompletedProcess(cmd, 1, "", str(exc))


def _reap_children() -> None:
    while True:
        try:
            pid, _status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            break
        except OSError:
            break
        if pid <= 0:
            break


def _tcp_port_states(port: int) -> tuple[bool, int]:
    target_hex = f"{port:04X}"
    listening = False
    established = 0
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            lines = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 4 or ":" not in fields[1]:
                continue
            if fields[1].rsplit(":", 1)[1].upper() != target_hex:
                continue
            if fields[3] == "0A":
                listening = True
            elif fields[3] == "01":
                established += 1
    return listening, established


def _find_process_cmdline(name_substr: str) -> list[str] | None:
    try:
        entries = os.listdir("/proc")
    except OSError:
        return None
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            stat_text = Path(f"/proc/{entry}/stat").read_text(encoding="utf-8", errors="replace")
            rparen = stat_text.rfind(")")
            if rparen < 0 or stat_text[rparen + 2 :].split()[0] == "Z":
                continue
            raw = Path(f"/proc/{entry}/cmdline").read_bytes()
            if not raw:
                continue
            cmd = [part.decode("utf-8", errors="replace") for part in raw.split(b"\x00") if part]
            if cmd and name_substr in os.path.basename(cmd[0]):
                return cmd
        except OSError:
            continue
    return None


def _x11_socket_ready() -> bool:
    display = os.environ.get("DISPLAY", ":1")
    num = display.lstrip(":").split(".", 1)[0] or "1"
    return Path(f"/tmp/.X11-unix/X{num}").is_socket()


def _managed_rss_mib() -> float:
    total_kb = 0
    markers = ["/opt/qq/qq", "/usr/bin/qq", "/app/runtime/index.mjs"]
    override_qq = os.environ.get("SNOWLUMA_REAL_QQ_BIN", "").strip().lower()
    if override_qq:
        markers.append(override_qq)
    try:
        entries = os.listdir("/proc")
    except OSError:
        return 0.0
    for entry in entries:
        if not entry.isdigit():
            continue
        try:
            raw_cmd = Path(f"/proc/{entry}/cmdline").read_bytes()
            if not raw_cmd:
                continue
            cmd_text = raw_cmd.decode("utf-8", errors="replace").lower()
            if not any(marker in cmd_text for marker in markers):
                continue
            for line in Path(f"/proc/{entry}/status").read_text(
                encoding="utf-8", errors="replace"
            ).splitlines():
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        total_kb += int(parts[1])
                    break
        except OSError:
            continue
    return round(total_kb / 1024.0, 2)


def _bot_lifecycle_endpoint() -> tuple[str, str] | None:
    data_dir = Path(os.environ.get("SNOWLUMA_DATA", "/app/data"))
    config_path = data_dir / "config" / "onebot.json"
    if not config_path.is_file():
        return None
    try:
        payload = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    clients = (payload.get("networks") or {}).get("wsClients") or []
    for item in clients:
        if not isinstance(item, dict) or item.get("name") != "yuki":
            continue
        ws_url = str(item.get("url", "")).strip()
        token = str(item.get("accessToken", "")).strip()
        if not ws_url or not token:
            return None
        parsed = urllib.parse.urlsplit(ws_url)
        scheme = "https" if parsed.scheme == "wss" else "http"
        base_path = parsed.path.rstrip("/")
        if base_path.endswith("/ws"):
            state_path = base_path[:-3] + "/lifecycle-state"
        else:
            state_path = "/onebot/v11/snowluma/lifecycle-state"
        url = urllib.parse.urlunsplit((scheme, parsed.netloc, state_path, "", ""))
        return url, token
    return None


def _query_bot_state() -> dict[str, object] | None:
    endpoint = _bot_lifecycle_endpoint()
    if endpoint is None:
        return None
    url, token = endpoint
    request = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        method="GET",
    )
    try:
        with _no_proxy_opener().open(request, timeout=3.0) as response:
            if int(getattr(response, "status", 200)) != 200:
                return None
            payload = json.loads(response.read().decode("utf-8"))
            return payload if isinstance(payload, dict) else None
    except (OSError, urllib.error.URLError, json.JSONDecodeError):
        return None


def _qq_program_names() -> list[str]:
    completed = _supervisorctl("status", timeout=5.0)
    names = ["qq"]
    for line in completed.stdout.splitlines():
        parts = line.split()
        if parts and parts[0].startswith("qq-extra-"):
            names.append(parts[0])
    return names


def _clean_stale_hook_sockets() -> None:
    uid = os.environ.get("SNOWLUMA_UID", "1000").strip() or "1000"
    runtime_dir = (
        os.environ.get("SNOWLUMA_HOOK_RUNTIME_DIR")
        or os.environ.get("XDG_RUNTIME_DIR")
        or f"/tmp/runtime-{uid}"
    )
    if not runtime_dir:
        return
    root = Path(runtime_dir)
    if not root.is_dir():
        return
    for sock in root.glob("mojo.*.*.sock"):
        parts = sock.name.split(".")
        if len(parts) >= 3 and parts[1].isdigit():
            if not Path(f"/proc/{parts[1]}").exists():
                try:
                    sock.unlink(missing_ok=True)
                except OSError:
                    pass


def _write_state(state: dict[str, object]) -> None:
    tmp = STATE_PATH.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(STATE_PATH)
    except OSError:
        pass


def _perform_ordered_restart(reason: str, state: dict[str, object]) -> None:
    _log(f"safe_restart_begin reason={reason}")
    state["status"] = "restarting"
    state["pending_reason"] = reason
    _write_state(state)

    qq_programs = _qq_program_names()
    try:
        _supervisorctl("stop", "snowluma", timeout=25.0)
        for prog in qq_programs:
            _supervisorctl("stop", prog, timeout=20.0)
        _clean_stale_hook_sockets()
    finally:
        for prog in qq_programs:
            _supervisorctl("start", prog, timeout=20.0)
        time.sleep(2.0)
        _supervisorctl("start", "snowluma", timeout=20.0)
        now_iso = datetime.now(UTC).isoformat()
        state["status"] = "running"
        state["pending_reason"] = None
        state["last_restart_at"] = now_iso
        state["last_restart_reason"] = reason
        state["restart_count"] = int(state.get("restart_count", 0)) + 1
        _write_state(state)
    _log(f"safe_restart_complete reason={reason} count={state['restart_count']}")


def main() -> int:
    tick_seconds = max(0.5, _float_env("SNOWLUMA_LIFECYCLE_TICK_SECONDS", 15.0))
    soft_limit_mib = _int_env("SNOWLUMA_MEMORY_SOFT_LIMIT_MIB", 2048)
    interval_hours = _float_env("SNOWLUMA_RESTART_INTERVAL_HOURS", 24.0)
    interval_seconds = interval_hours * 3600.0
    quiet_seconds_required = _int_env("SNOWLUMA_RESTART_QUIET_SECONDS", 120)
    max_defer_seconds = _int_env("SNOWLUMA_RESTART_MAX_DEFER_SECONDS", 1800)
    cooldown_seconds = _int_env("SNOWLUMA_RESTART_COOLDOWN_SECONDS", 600)
    breach_samples_required = max(1, _int_env("SNOWLUMA_MEMORY_BREACH_SAMPLES", 3))

    running = True

    def _on_stop(_signum: int, _frame: object) -> None:
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, _on_stop)
    signal.signal(signal.SIGINT, _on_stop)

    started_mono = time.monotonic()
    last_restart_mono: float | None = None
    pending_reason: str | None = None
    pending_since_mono: float | None = None
    memory_breaches = 0
    saved_x11vnc_cmd: list[str] | None = None
    xvfb_seen = False

    state: dict[str, object] = {
        "status": "running",
        "started_at": datetime.now(UTC).isoformat(),
        "last_restart_at": None,
        "last_restart_reason": None,
        "restart_count": 0,
        "pending_reason": None,
        "deferred_reason": None,
        "managed_rss_mib": 0.0,
        "soft_limit_mib": soft_limit_mib,
        "restart_interval_hours": interval_hours,
        "x11vnc_recoveries": 0,
    }
    _write_state(state)

    while running:
        _reap_children()
        now = time.monotonic()

        # 1. Display infrastructure liveness (Xvfb + x11vnc).
        if _x11_socket_ready():
            xvfb_seen = True
            vnc_listening, vnc_clients = _tcp_port_states(5900)
            if vnc_listening:
                if saved_x11vnc_cmd is None:
                    saved_x11vnc_cmd = _find_process_cmdline("x11vnc")
            elif saved_x11vnc_cmd:
                _log("x11vnc_not_listening recovering with captured cmdline")
                try:
                    subprocess.Popen(
                        saved_x11vnc_cmd,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    state["x11vnc_recoveries"] = int(state.get("x11vnc_recoveries", 0)) + 1
                except OSError as exc:
                    _log(f"x11vnc_recovery_failed error={exc}")
        else:
            vnc_listening, vnc_clients = False, 0
            if xvfb_seen:
                _log("xvfb_socket_lost shutting_down_supervisord_for_container_recovery")
                _supervisorctl("shutdown", timeout=10.0)
                return 0

        # 2. Memory RSS sampling (excludes page cache).
        rss_mib = _managed_rss_mib()
        state["managed_rss_mib"] = rss_mib
        if soft_limit_mib > 0 and rss_mib >= soft_limit_mib:
            memory_breaches += 1
        else:
            memory_breaches = 0

        # 3. Determine whether a safe restart is due.
        in_cooldown = (
            last_restart_mono is not None and (now - last_restart_mono) < cooldown_seconds
        )
        periodic_base = last_restart_mono if last_restart_mono is not None else started_mono
        if pending_reason is None and not in_cooldown:
            if soft_limit_mib > 0 and memory_breaches >= breach_samples_required:
                pending_reason = "memory_soft_limit"
                pending_since_mono = now
                _log(
                    "restart_requested reason=memory_soft_limit "
                    f"rss_mib={rss_mib} limit_mib={soft_limit_mib}"
                )
            elif interval_seconds > 0 and (now - periodic_base) >= interval_seconds:
                pending_reason = "periodic"
                pending_since_mono = now
                _log(f"restart_requested reason=periodic interval_hours={interval_hours}")

        # 4. Evaluate safety gates before restarting.
        deferred_reason: str | None = None
        if pending_reason is not None:
            bot_state = _query_bot_state()
            defer_elapsed = now - (pending_since_mono or now)
            if vnc_clients > 0:
                deferred_reason = "vnc_client_connected"
            elif bot_state is not None and bool(bot_state.get("display_active")):
                deferred_reason = "bot_display_active"
            elif bot_state is not None and int(bot_state.get("in_flight_count", 0)) > 0:
                deferred_reason = "bot_in_flight"
            elif (
                bot_state is not None
                and float(bot_state.get("quiet_seconds", 0.0)) < quiet_seconds_required
                and defer_elapsed < max_defer_seconds
            ):
                deferred_reason = "quiet_window"

            if deferred_reason is None:
                _perform_ordered_restart(pending_reason, state)
                last_restart_mono = time.monotonic()
                pending_reason = None
                pending_since_mono = None
                memory_breaches = 0
                deferred_reason = None
            else:
                state["pending_reason"] = pending_reason
                state["deferred_reason"] = deferred_reason
                _write_state(state)
        else:
            state["pending_reason"] = None
            state["deferred_reason"] = None
            _write_state(state)

        deadline = time.monotonic() + tick_seconds
        while running and time.monotonic() < deadline:
            time.sleep(min(0.5, max(0.05, deadline - time.monotonic())))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''

RUNTIME_FILES: dict[str, tuple[str, int]] = {
    "entrypoint.sh": (ENTRYPOINT_SH, 0o755),
    "qq_supervise.py": (QQ_SUPERVISE_PY, 0o755),
    "healthcheck.py": (HEALTHCHECK_PY, 0o755),
    "lifecycle_watchdog.py": (LIFECYCLE_WATCHDOG_PY, 0o755),
}


def materialize_snowluma_runtime(directory: Path) -> None:
    """Atomically write read-only SnowLuma runtime helpers into the shared runtime volume."""

    directory.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        directory.chmod(0o755)
    for name, (content, mode) in RUNTIME_FILES.items():
        target = directory / name
        temporary = directory / f".{name}.{uuid4().hex}.tmp"
        try:
            temporary.write_text(content, encoding="utf-8", newline="\n")
            if os.name != "nt":
                temporary.chmod(mode)
            temporary.replace(target)
        finally:
            temporary.unlink(missing_ok=True)
