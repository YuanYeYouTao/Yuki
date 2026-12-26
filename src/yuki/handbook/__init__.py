"""The product handbook Yuki reads about herself: one Markdown page per topic.

``feature`` pages say what she can do and how people ask for it, ``architecture`` pages how
she works inside. The files ship in the package, so they always describe the running version.
The ``changelog`` page is completed from the repository's own ``CHANGELOG.md``, linked here.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from functools import cache
from importlib.resources import files
from typing import Literal

type PageKind = Literal["feature", "architecture"]

_FOLDER = files(__name__) / "pages"
_CHANGELOG = files(__name__) / "CHANGELOG.md"
_CHINESE = re.compile(r"[\u3400-\u9fff]")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_KINDS: tuple[PageKind, ...] = ("feature", "architecture")


@dataclass(frozen=True, slots=True)
class HandbookPage:
    """One topic. ``keywords`` are the words people use for it, ``body`` its ``##`` sections."""

    name: str
    kind: PageKind
    summary: str
    keywords: tuple[str, ...]
    body: str


@cache
def pages() -> tuple[HandbookPage, ...]:
    """All pages, features first, then by name."""

    found = [
        _parse(entry.name.removesuffix(".md"), entry.read_text(encoding="utf-8"))
        for entry in _FOLDER.iterdir()
        if entry.name.endswith(".md")
    ]
    found = [_with_changes(item) if item.name == "changelog" else item for item in found]
    return tuple(sorted(found, key=lambda item: (_KINDS.index(item.kind), item.name)))


def page(name: str) -> HandbookPage | None:
    """The page with exactly this name."""

    return next((item for item in pages() if item.name == name), None)


def _parse(name: str, text: str) -> HandbookPage:
    _, head, body = text.split("---\n", 2)
    fields = dict(line.split(": ", 1) for line in head.splitlines())
    kind = fields["kind"]
    if fields["name"] != name or kind not in _KINDS:
        raise ValueError(f"handbook page {name}: wrong name or kind in its front matter")
    return HandbookPage(
        name=name,
        kind=kind,
        summary=fields["summary"],
        keywords=tuple(fields["keywords"].split(", ")),
        body=body.strip(),
    )


def _with_changes(page: HandbookPage) -> HandbookPage:
    """The newest version in full before the page's own text, one line per earlier one after it."""

    changelog = _LINK.sub(r"\1", _CHANGELOG.read_text(encoding="utf-8"))
    newest, *earlier = re.split(r"^## ", changelog, flags=re.MULTILINE)[1:]
    version, *groups = re.split(r"^### ", newest, flags=re.MULTILINE)
    title = version.partition("\n")[0]
    sections = [(title, version)]
    sections += [
        (f"{title}：{group.partition('\n')[0].partition(' / ')[0]}", group) for group in groups
    ]
    full = [
        f"## {name}\n\n{text}" for name, group in sections if (text := "\n".join(_chinese(group)))
    ]
    lines = [f"- {_one_line(version)}" for version in earlier]
    return replace(page, body="\n\n".join((*full, page.body, "\n".join(lines))))


def _chinese(section: str) -> list[str]:
    """The entries and paragraphs below a heading, without their English counterparts."""

    blocks = re.split(r"\n(?=- |\n)", section.partition("\n")[2])
    return [block.strip() for block in blocks if _CHINESE.search(block)]


def _one_line(version: str) -> str:
    """An earlier version by its heading and the first sentence of its introduction."""

    introduction = version.partition("\n### ")[0]
    first = next((block for block in _chinese(introduction) if not block.startswith("- ")), "")
    title = version.partition("\n")[0]
    return f"{title}：{first.partition('。')[0].replace('**', '')}。" if first else title
