"""Readonly facts about the boundary this Connector runs inside (#865).

Sharing an instance with another person needs a real isolation boundary: this process
running inside a container or a virtual machine that holds none of the owner's own
accounts. The boundary is read from the operating system; that the environment is
dedicated to shared work is the owner's explicit statement (``dedicated-environment``).
A working directory, scope, profile or command prefix on the owner's computer is not a
boundary, so on a host this reports ``isolation: none`` and nothing can be shared.
"""

from __future__ import annotations

import hashlib
import json
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

_CONTAINER_CGROUPS = ("docker", "containerd", "kubepods", "libpod", "lxc")


def _read(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def isolation() -> tuple[str, list[str]]:
    """``container``, ``vm`` or ``none``, with the OS facts that showed it."""
    evidence: list[str] = []
    if sys.platform.startswith("linux"):
        for marker in ("/.dockerenv", "/run/.containerenv"):
            if Path(marker).exists():
                evidence.append(marker)
        runtime = _read("/run/systemd/container").strip()
        if runtime:
            evidence.append(f"systemd container={runtime}")
        cgroup = _read("/proc/1/cgroup")
        evidence.extend(f"cgroup:{name}" for name in _CONTAINER_CGROUPS if name in cgroup)
        if evidence:
            return "container", evidence
        if "hypervisor" in _read("/proc/cpuinfo").split():
            return "vm", ["cpuinfo:hypervisor"]
    elif sys.platform == "darwin":
        try:
            present = subprocess.run(
                ["sysctl", "-n", "kern.hv_vmm_present"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            ).stdout.strip()
        except OSError:
            present = ""
        if present == "1":
            return "vm", ["sysctl kern.hv_vmm_present=1"]
    return "none", evidence


def environment_id() -> str:
    """Changes when the environment is replaced (a new container or machine)."""
    return _read("/etc/machine-id").strip() or socket.gethostname()


def instance_environment(source: str, dedicated: bool) -> dict[str, Any]:
    """What the catalog declares for one instance; the fingerprint names its environment
    and configured source together, so replacing either ends an existing share."""
    kind, evidence = isolation()
    fingerprint = hashlib.sha256(
        json.dumps(
            {"environment": environment_id(), "isolation": kind, "source": source},
            sort_keys=True,
        ).encode()
    ).hexdigest()
    return {
        "isolation": kind,
        "evidence": evidence,
        "dedicated": dedicated,
        "fingerprint": fingerprint,
    }
