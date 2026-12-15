"""Install the environment's Debian packages and record what is installed.

Runs when building the images and when the Manager updates an existing rootFS.
Standard library only. Usage:

    python environment_programs.py MODE [DEBIAN_PACKAGE...]
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

HEADLESS = ("chromium", "fonts-noto-cjk", "fonts-noto-color-emoji")
DISPLAY_PACKAGES = (
    "tigervnc-standalone-server",
    "openbox",
    "socat",
    "xdotool",
    "x11-utils",
    "imagemagick",
)
MODE_PACKAGES: dict[str, tuple[str, ...]] = {
    "none": (),
    "headless": HEADLESS,
    "headed": (*HEADLESS, *DISPLAY_PACKAGES),
}
# Installed with a mode but not part of what makes it: without them the screen works and
# the features they serve report their own facts (``no_accessibility``, ``no_clipboard``).
DOCUMENT_TOOLS = ("poppler-utils",)
FEATURE_PACKAGES: dict[str, tuple[str, ...]] = {
    "none": DOCUMENT_TOOLS,
    "headless": DOCUMENT_TOOLS,
    "headed": (
        *DOCUMENT_TOOLS,
        # The session D-Bus the desktop service starts; at-spi2-core needs only libdbus.
        "dbus",
        # AT-SPI bus and registry for ``elements``; libatspi itself comes with GTK.
        "at-spi2-core",
        # Yuki's own clipboard for ``paste`` (Computer Use task book §6.12).
        "xclip",
    ),
}
MANIFEST = Path("/opt/yuki-runtime/manifest.json")


def wanted(mode: str, extra: tuple[str, ...] | list[str] = ()) -> list[str]:
    return list(dict.fromkeys([*MODE_PACKAGES[mode], *FEATURE_PACKAGES[mode], *extra]))


def apt(*arguments: str) -> list[str]:
    """apt-get that waits for the dpkg lock: her own apt may run while the Manager installs."""
    return ["apt-get", "-o", "DPkg::Lock::Timeout=600", *arguments]


def main(argv: list[str]) -> int:
    import fcntl

    # A docker exec may outlive its Manager. The next installer must see its record
    # before selecting packages, and the two cannot share apt's scratch lists.
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    with MANIFEST.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        install(argv)
    return 0


def install(argv: list[str]) -> None:
    mode, *extra = argv
    # A profile upgrade must not reinstall a previously supplied tool the user removed.
    tools: dict[str, str] = {}
    if MANIFEST.exists():
        tools = {
            item["name"]: item["version"] for item in json.loads(MANIFEST.read_text())["tools"]
        }
    packages = [name for name in wanted(mode, extra) if name not in tools]
    if not packages:
        return
    environment = {**os.environ, "DEBIAN_FRONTEND": "noninteractive"}
    subprocess.run(apt("update", "-qq"), check=True, env=environment)
    # apt rejects the entire transaction if one package is missing. Publish the
    # profile upgrade first, even if the optional document tools cannot be fetched.
    for batch in (
        [package for package in packages if package not in DOCUMENT_TOOLS],
        [package for package in packages if package in DOCUMENT_TOOLS],
    ):
        if not batch:
            continue
        subprocess.run(
            apt("install", "-y", "-qq", "--no-install-recommends", "--", *batch),
            check=True,
            env=environment,
        )
        for package in batch:
            tools[package] = subprocess.check_output(
                ["dpkg-query", "-W", "-f=${Version}", package], text=True
            ).strip()
        pending = MANIFEST.with_suffix(".tmp")
        records = [{"name": name, "version": version} for name, version in tools.items()]
        pending.write_text(json.dumps({"tools": records}, ensure_ascii=False))
        pending.replace(MANIFEST)
    for entry in Path("/var/lib/apt/lists").iterdir():
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
