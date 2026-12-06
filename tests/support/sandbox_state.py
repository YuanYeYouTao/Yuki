"""Where the persistent environment keeps one job's state files."""

from __future__ import annotations

from pathlib import Path

from yuki.sandbox.manager import identifier
from yuki.sandbox.persistent import PersistentManager


def state_path(manager: PersistentManager, identity: str) -> Path:
    return manager.runtime_root / identifier(identity) / "state"
