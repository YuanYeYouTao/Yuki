"""Read the shipped handbook from the built wheel, outside the source tree."""

from __future__ import annotations

import sys
import tempfile
import zipfile
from pathlib import Path

PAGES = "yuki/handbook/pages/"


def main() -> None:
    (wheel,) = Path("dist").glob("*.whl")
    source = {path.name: path.read_bytes() for path in Path("src", PAGES).glob("*.md")}
    with tempfile.TemporaryDirectory(prefix="yuki-handbook-wheel-") as temporary:
        with zipfile.ZipFile(wheel) as archive:
            names = [
                entry.filename
                for entry in archive.infolist()
                if not entry.is_dir() and entry.filename.startswith("yuki/handbook/")
            ]
            shipped = {
                name.removeprefix(PAGES): archive.read(name)
                for name in names
                if name.startswith(PAGES)
            }
            assert shipped == source, sorted(shipped.keys() ^ source.keys())
            changelog = Path("CHANGELOG.md").read_bytes()
            assert archive.read("yuki/handbook/CHANGELOG.md") == changelog, "changelog differs"
            archive.extractall(temporary, members=["yuki/__init__.py", *names])
        sys.path.insert(0, temporary)
        from yuki import handbook

        assert Path(handbook.__file__).is_relative_to(temporary), handbook.__file__
        read = {f"{page.name}.md" for page in handbook.pages()}
        assert read == source.keys(), sorted(read ^ source.keys())
        newest = changelog.decode().split("\n## ", 2)[1].splitlines()[0]
        assert f"## {newest}" in handbook.page("changelog").body, newest
        print(f"{wheel.name}: {len(read)} handbook pages")


if __name__ == "__main__":
    main()
