"""``manual`` and ``search``: Yuki's own handbook, commands and settings, by plain words.

Everything is matched literally in memory. English is compared by word and Chinese by
overlapping character pairs, so a whole unsplit sentence finds the right entry.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from functools import cache
from importlib import import_module
from math import log
from typing import Any, Literal, Protocol, cast

from yuki.admin.config_registry import ConfigRegistry
from yuki.services.commands.catalog import (
    FAMILIES,
    WHO_MAY,
    CommandRefused,
    command_help,
    directory,
    near,
    usage,
)
from yuki.services.commands.results import Caller

SEARCH_LIMIT = 1200
MANUAL_LIMIT = 3000
OTHERS = 5
_WORDS = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]+")
type EntryKind = Literal["feature", "command", "setting", "architecture"]
# On an equal match the page a user would read comes first.
_KINDS: dict[EntryKind, str] = {
    "feature": "功能",
    "command": "命令",
    "setting": "配置",
    "architecture": "架构",
}


class HandbookPage(Protocol):
    name: str
    summary: str
    body: str
    keywords: tuple[str, ...]
    kind: Literal["feature", "architecture"]


def _handbook() -> Any:
    return import_module("yuki.handbook")


def pieces(text: str) -> frozenset[str]:
    """English words and overlapping pairs of Chinese characters."""
    found: set[str] = set()
    for run in _WORDS.findall(text.casefold()):
        if run[0] < "\u3400" or len(run) == 1:
            found.add(run)
        else:
            found.update(run[index : index + 2] for index in range(len(run) - 1))
    return frozenset(found)


@dataclass(frozen=True, slots=True)
class Section:
    text: str
    pieces: frozenset[str]


@dataclass(frozen=True, slots=True)
class Entry:
    """One thing search can find; a new family adds its own through a source."""

    kind: EntryKind
    name: str
    summary: str
    next: str
    sections: tuple[Section, ...]
    names: frozenset[str]
    summary_pieces: frozenset[str]
    who: str = ""

    @property
    def body(self) -> frozenset[str]:
        return frozenset().union(*(item.pieces for item in self.sections))


def entry(
    kind: EntryKind,
    name: str,
    summary: str,
    next_command: str,
    sections: Iterable[str],
    *,
    keywords: Iterable[str] = (),
    who: str = "",
) -> Entry:
    return Entry(
        kind,
        name,
        summary,
        next_command,
        tuple(Section(text.strip(), pieces(text)) for text in sections if text.strip()),
        pieces(" ".join((name, *keywords))),
        pieces(summary),
        who,
    )


type Source = Callable[[Caller], Awaitable[Sequence[Entry]]]


@cache
def _handbook_entries() -> tuple[Entry, ...]:
    pages = cast(tuple[HandbookPage, ...], _handbook().pages())
    return tuple(
        entry(
            page.kind,
            page.name,
            page.summary,
            f"manual {page.name}",
            re.split(r"(?m)^(?=## )", page.body),
            keywords=page.keywords,
        )
        for page in pages
    )


@cache
def _command_entries() -> tuple[Entry, ...]:
    return tuple(
        entry(
            "command",
            f"{owner.name} {command.name}",
            f"{command.summary}（{usage(owner, command)}）",
            f"help {owner.name} {command.name}",
            (command_help(owner, command),),
            keywords=owner.keywords,
            who=WHO_MAY[command.who],
        )
        for owner in FAMILIES
        for command in owner.commands
    )


def setting_entries(registry: ConfigRegistry) -> tuple[Entry, ...]:
    """Descriptions only; a value is read with ``config get`` under its own rules."""
    return tuple(
        entry(
            "setting",
            spec.key,
            spec.display_name,
            f"config get {spec.key}",
            (f"{spec.key}：{spec.display_name}\n{spec.description}",),
            keywords=(spec.display_name, *spec.aliases),
            who="所有人可看，修改只限超级管理员",
        )
        for spec in registry.list()
    )


class Lookup:
    """``manual`` and ``search``, open to every speaker."""

    def __init__(self, registry: ConfigRegistry) -> None:
        settings = setting_entries(registry)

        async def fixed(caller: Caller) -> Sequence[Entry]:
            del caller
            return (*_handbook_entries(), *_command_entries(), *settings)

        # Entries that change or differ per person, such as skills, join as another source.
        self.sources: list[Source] = [fixed]

    def manual(self, argument: str) -> str:
        name = argument.strip().casefold()
        pages = cast(tuple[HandbookPage, ...], _handbook().pages())
        if not name or name in {"feature", "architecture"}:
            return self._directory(pages, name)
        page = cast(HandbookPage | None, _handbook().page(name))
        if page is None:
            close = near(name, tuple(item.name for item in pages))
            raise CommandRefused(
                "unknown_page",
                f"手册里没有“{name[:60]}”这一页。"
                + (f"最接近的是：{'、'.join(close)}。" if close else "")
                + "用 search <词> 按意思找，或用 manual 看目录。",
            )
        return f"{page.name}：{page.summary}\n\n{page.body.strip()}"

    @staticmethod
    def _directory(pages: tuple[HandbookPage, ...], kind: str) -> str:
        def listed(wanted: str, title: str) -> str:
            return "\n".join(
                (title, *(f"{page.name}：{page.summary}" for page in pages if page.kind == wanted))
            )

        closing = "manual <页名>：看全文。search <词>：直接找到相关的一段。"
        features = listed("feature", "【功能】")
        architecture = listed("architecture", "【架构】")
        if kind:
            return "\n".join((features if kind == "feature" else architecture, closing))
        whole = "\n".join((features, architecture, closing))
        if len(whole) <= MANUAL_LIMIT:
            return whole
        return "\n".join((features, "【架构】manual architecture：看架构部分的目录。", closing))

    async def search(self, query: str, caller: Caller) -> str:
        wanted = pieces(query)
        if not wanted:
            raise CommandRefused("usage", "用法：search <词或一句话>")
        entries = [item for source in self.sources for item in await source(caller)]
        ranked = rank(wanted, entries)
        if not ranked:
            return f"没有找到和“{query.strip()[:40]}”有关的内容。目录：\n{directory()}"
        best = ranked[0]
        others = "\n".join(
            f"{item.next}：{item.summary}"[:110] + f"（{label(item)}）"
            for item in ranked[1 : OTHERS + 1]
        )
        head = f"【{label(best)}】{best.name}：{best.summary}"
        tail = f"全文：{best.next}" + (f"\n其他相关：\n{others}" if others else "")
        room = SEARCH_LIMIT - len(head) - len(tail) - 2
        return f"{head}\n{clip(section(best, wanted), room)}\n{tail}"


def label(item: Entry) -> str:
    return f"{_KINDS[item.kind]}，{item.who}" if item.who else _KINDS[item.kind]


def clip(text: str, room: int) -> str:
    return text if len(text) <= room else text[: room - 6].rstrip() + "……（未完）"


def rank(wanted: frozenset[str], entries: Sequence[Entry]) -> list[Entry]:
    """Rare shared pieces weigh most, and once more in a name or keyword.

    Equal entries are ordered by their summaries, then features before architecture.
    """
    found = [item.names | item.summary_pieces | item.body for item in entries]
    weight = {
        piece: log(len(entries) / holding)
        for piece in sorted(wanted)
        if (holding := sum(piece in pieces for pieces in found))
    }

    def total(pieces: frozenset[str]) -> float:
        return sum(value for piece, value in weight.items() if piece in pieces)

    order = tuple(_KINDS)
    hits = [
        (-(total(everything) + total(item.names)), -total(item.summary_pieces), item)
        for item, everything in zip(entries, found, strict=True)
        if wanted & everything
    ]
    hits.sort(key=lambda row: (row[0], row[1], order.index(row[2].kind), row[2].name))
    return [row[2] for row in hits]


def section(item: Entry, wanted: frozenset[str]) -> str:
    """The part that shares most with the question; the opening when none does."""
    return max(
        item.sections, key=lambda part: len(part.pieces & wanted), default=Section("", frozenset())
    ).text
