"""Python sources a trusted plugin can load under its isolated module name."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType


@dataclass(frozen=True, slots=True)
class PluginSource:
    entry: Path
    files: Mapping[Path, bytes] = field(repr=False)

    @classmethod
    def read(cls, root: Path, module: str) -> PluginSource:
        """Cover the plugin tree, including helpers imported by filename."""
        root = root.resolve()
        module_path = Path(*module.split("."))
        files: dict[Path, bytes] = {}

        def collect(directory: Path) -> None:
            for child in directory.iterdir():
                if child.is_dir():
                    # Follow Host discovery for hidden directories. PEP 405
                    # identifies an interpreter environment by pyvenv.cfg.
                    if (
                        not child.name.startswith(".")
                        and not child.is_symlink()
                        and not (child / "pyvenv.cfg").is_file()
                    ):
                        collect(child)
                elif child.suffix == ".py":
                    if not child.resolve().is_relative_to(root):
                        raise ValueError("plugin source must be inside the plugin root")
                    files[child.relative_to(root)] = child.read_bytes()

        collect(root)
        entry = module_path / "__init__.py"
        if entry not in files:
            entry = module_path.with_suffix(".py")
        if entry not in files:
            raise ValueError("plugin entrypoint module was not found")
        return cls(entry, MappingProxyType(files))

    def digests(self) -> dict[str, str]:
        return {
            path.as_posix(): hashlib.sha256(source).hexdigest()
            for path, source in self.files.items()
        }
