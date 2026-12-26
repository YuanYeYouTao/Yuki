"""A minimal ``yuki.handbook`` for tests of a tree that does not carry the handbook yet."""

from __future__ import annotations

import importlib.util
import sys
from dataclasses import dataclass
from types import ModuleType
from typing import Literal


@dataclass(frozen=True)
class HandbookPage:
    name: str
    summary: str
    body: str
    keywords: tuple[str, ...]
    kind: Literal["feature", "architecture"]


PAGES = (
    HandbookPage(
        "agent-sharing",
        "把本机的编程 Agent 分享给别人使用",
        "把自己电脑上的 Agent 借给别人。\n\n"
        "## 分享给别人\n\n主人指定一个人，之后那个人就能委派任务。"
        "\n\n## 收回\n\n收回后不再接受新的任务。\n",
        ("codex", "claude code", "分享", "借给别人"),
        "feature",
    ),
    HandbookPage(
        "memory",
        "记住人物、偏好和经历",
        "长期记忆的说明。\n\n## 改正记错的内容\n\n直接告诉 Yuki 哪里错了。\n",
        ("记忆", "忘记", "偏好"),
        "feature",
    ),
    HandbookPage(
        "architecture-memory",
        "记忆系统的数据流",
        "事件是事实来源。\n\n## 整理\n\n夜间整理经历。\n",
        ("记忆",),
        "architecture",
    ),
)


def install() -> None:
    """Provide the contract of the handbook package only while the real one is absent."""
    if "yuki.handbook" in sys.modules or importlib.util.find_spec("yuki.handbook") is not None:
        return
    module = ModuleType("yuki.handbook")
    pages = tuple(sorted(PAGES, key=lambda item: item.name))
    module.HandbookPage = HandbookPage  # type: ignore[attr-defined]
    module.pages = lambda: pages  # type: ignore[attr-defined]
    module.page = lambda name: next(  # type: ignore[attr-defined]
        (item for item in pages if item.name == name), None
    )
    sys.modules["yuki.handbook"] = module
