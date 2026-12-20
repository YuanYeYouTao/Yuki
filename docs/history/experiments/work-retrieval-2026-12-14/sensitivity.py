"""Post-hoc analysis, no new requests. Exclude preheats and never mix follow-up calls.

Check units against replay, group each seed separately, compare the same three
questions, and keep every post-lookup hop. Zero/negative read deltas must not be
interpreted as an upper bound on the read price.
"""

import json
from itertools import product

from grid import SCENES, VIEWS, inputs
from replay import ROOT, SEEDS, cost, select, verify


def usage(rows):
    h, w, o = (sum(c[k] for c in rows) for k in ("h", "w", "o"))
    return sum(c["i"] for c in rows) - h - w, h, w, o


def main():
    raw = (ROOT / "observations.jsonl").read_text(encoding="utf-8")
    rows = [json.loads(line) for line in raw.splitlines()]
    verify(rows, SCENES, VIEWS, inputs)
    assert all(r["ok"] for r in select(rows, kind="result"))
    calls = select(rows, kind="call")
    semantic, bare = [], []
    for scene, arm in product(SCENES, VIEWS):
        if arm == "full":
            continue
        delta = [0] * 4
        for seed in SEEDS:
            group = select(calls, scene=scene, seed=seed)
            full, lookup = (select(group, arm=a) for a in ("full", arm))
            gap = [x - y for x, y in zip(usage(lookup), usage(full), strict=True)]
            delta = [x + y for x, y in zip(delta, gap, strict=True)]
            f = sum(map(cost, full))
            d = sum(map(cost, select(lookup, hop=0)))
            r = sum(cost(c) for c in lookup if c["hop"] > 0)
            assert d + r == sum(map(cost, lookup))
            (bare if arm == "none" else semantic).append((scene, f - d, r))
            print(scene, arm, seed, "delta", gap, "F-D", (f - d) / 1e9, "R", r / 1e9)
        n, h, w, o = delta
        signed = n + 0.05 * h + 1.25 * w + 5 * o
        print("aggregate", delta, "USD", signed / 1e6)
        if h > 0 and (credit := -(n + 1.25 * w + 5 * o)) > 0:
            print("break-even read USD per million:", credit / h)
    print("semantic: max stable budget, min/max R, min drift budget")
    print(
        max(b for s, b, _ in semantic if s == "stable") / 1e9,
        min(r for _, _, r in semantic) / 1e9,
        max(r for _, _, r in semantic) / 1e9,
        min(b for s, b, _ in semantic if s == "drift") / 1e9,
    )
    print("bare: max budget, min R")
    print(max(b for _, b, _ in bare) / 1e9, min(r for _, _, r in bare) / 1e9)


if __name__ == "__main__":
    main()
