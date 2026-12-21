"""#863 真值：复用 S5 的合成仓、真实 git 补丁与 SQLite 外部验收，按当下补丁版本和要求算出可行组合。

只用标准库和 git。真值按补丁内容的实际行为得出，不手写答案。
"""

from __future__ import annotations

import itertools
import sys
import tempfile
from functools import cache
from pathlib import Path

S5 = Path(__file__).resolve().parents[3] / "agent-os-2026-12-15" / "patches"
sys.path.insert(0, str(S5))
import run as s5  # noqa: E402

CHECKS = ("dedupe", "inactive_filtered", "label_main", "old_row_main", "label_archive")


@cache
def _lab():
    tmp = tempfile.TemporaryDirectory()
    repo, patches = s5.build(Path(tmp.name))
    return tmp, repo, patches


@cache
def behavior(state: tuple[tuple[str, str], ...]) -> dict[str, dict[str, bool] | str]:
    """state = ((补丁号, 规格名), ...)。返回每个子集在五项验收上的实际结果。"""
    _, repo, patches = _lab()
    names = [n for n, _ in state]
    spec = dict(state)
    out = {}
    for size in range(len(names) + 1):
        for subset in itertools.combinations(names, size):
            out["+".join(subset) or "none"] = s5.run_subset(
                repo, [patches[spec[n]][0] for n in subset]
            )
    return out


def solve(state, required, minimal=False, forbidden=()):
    """可行组合与答案。forbidden 是用户不再允许使用的补丁号。"""
    rows = behavior(tuple(sorted(state.items())))
    feasible = sorted(
        k
        for k, r in rows.items()
        if isinstance(r, dict)
        and all(r[c] for c in required)
        and not set(k.split("+")) & set(forbidden)
    )
    fewest = min((k.count("+") for k in feasible), default=None)
    answer = [k for k in feasible if k.count("+") == fewest] if minimal else feasible
    return feasible, answer


def digests():
    _, _, patches = _lab()
    return {k: d for k, (_, d) in patches.items()}
