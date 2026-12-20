"""Offline pricing and evidence checks for the 2 x 5 retrieval experiment."""

import json
from collections import Counter
from itertools import product
from pathlib import Path
from runpy import run_path
from statistics import median

from grid import FOLLOW, SCENES, VIEWS, compact, fingerprint, grade, inputs, paired_inputs

SEEDS = (107, 203)
ROOT = Path(__file__).resolve().parent
BASE = run_path(str(ROOT.parent / "work-frontier-2026-12-14" / "cases.py"))


def cost(c):
    # GPT-6.1 Terra Standard, integer nanodollars.
    plain = c["i"] - c["h"] - c["w"]
    assert plain >= 0 and c["o"] >= c["r"] >= 0
    return plain * 1000 + c["h"] * 50 + c["w"] * 1250 + c["o"] * 5000


def select(rows, **attrs):
    return [r for r in rows if all(r.get(k) == v for k, v in attrs.items())]


def verify(rows, scenes, views, build):
    (salt,) = select(rows, kind="salt")
    (init,) = select(rows, kind="init")
    assert init["model"] == "gpt-6.1-terra" and init["marker"]
    assert not [
        r for r in rows if r["kind"] not in {"salt", "init", "call", "check", "frame", "result"}
    ]
    (check,) = select(rows, kind="check")
    assert check["ok"] and check["sys_hash"] == fingerprint(BASE["fixed"](salt["salt"], 507))
    calls = select(rows, kind="call")
    assert all(r["status"] == "completed" and r["attempts"] == 1 for r in calls)
    seen = len(select(calls, arm="warm"))
    assert seen == 1
    count = len(SEEDS) * len(scenes) * len(views)
    assert len(select(rows, kind="result")) == len(select(rows, kind="frame")) == count * 3
    ids = set()
    for seed, scene, arm in product(SEEDS, scenes, views):
        hashes = set()
        for q in range(3):
            group = select(rows, seed=seed, scene=scene, arm=arm, q=q)
            (frame,) = select(group, kind="frame")
            (result,) = select(group, kind="result")
            session, (body, prompt) = build(salt["salt"], seed, scene, arm, q)
            assert frame["sid"] == fingerprint(session)[:32]
            assert frame["body"] == fingerprint(body) and frame["prompt"] == fingerprint(prompt)
            ids.add(frame["sid"])
            hashes.add(frame["body"])
            assert (compact(result["answer"]) == compact(grade(seed, q))) == result["ok"]
            hops = select(group, kind="call")
            assert hops and [c["hop"] for c in hops] == list(range(len(hops)))
            assert sum(len(c["tools"]) for c in hops) == len(result["reads"])
            if arm != "full" and result["ok"]:
                assert any(grade(seed, q)[0] in batch for batch in result["reads"])
            seen += len(hops)
        assert len(hashes) == (1 if scene == "stable" else 3)
    assert len(ids) == count and seen == len(calls)


def audit(path, scenes, views, build):
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    verify(rows, scenes, views, build)
    calls = select(rows, kind="call")
    print(
        "condition | correct | calls | documents per answer | USD by seed | total USD | "
        "first question USD | median cached on follow-up | median seconds per answer"
    )
    for scene, arm in product(scenes, views):
        cc = select(calls, scene=scene, arm=arm)
        scored = select(rows, scene=scene, arm=arm, kind="result")
        sizes = Counter(sum(map(len, r["reads"])) for r in scored)
        cached = [c["h"] for c in cc if c["q"] and c["hop"] == 0]
        seconds = [
            sum(c["seconds"] for c in select(cc, seed=s, q=q)) for s, q in product(SEEDS, range(3))
        ]
        per_seed = [sum(map(cost, select(cc, seed=s))) for s in SEEDS]
        first = sum(map(cost, select(cc, q=0)))
        print(
            scene,
            arm,
            sum(r["ok"] for r in scored),
            len(cc),
            dict(sorted(sizes.items())),
            [round(x / 1e9, 8) for x in per_seed],
            f"{sum(per_seed) / 1e9:.8f}",
            f"{first / 1e9:.8f}",
            median(cached),
            round(median(seconds), 2),
        )
        running = [sum(cost(c) for c in cc if c["q"] <= k) for k in range(3)]
        extra = sum(cost(c) for c in cc if c["hop"] > 0)
        print("  cumulative by question", [x / 1e9 for x in running], "after lookup", extra / 1e9)
    print("Preheat", sum(map(cost, select(calls, arm="warm"))) / 1e9)
    print("Physical calls including preheat", len(calls))
    print("Usage", {k: sum(c[k] for c in calls) for k in ("i", "h", "w", "o", "r")})
    print("Known API estimate USD", sum(map(cost, calls)) / 1e9)
    return calls


def main():
    main_rows = audit(ROOT / "observations.jsonl", SCENES, VIEWS, inputs)
    follow_rows = audit(ROOT / "reliability.jsonl", ["stable"], FOLLOW, paired_inputs)
    total = main_rows + follow_rows
    print("Combined API calls", len(total), "USD", sum(map(cost, total)) / 1e9)
    print("Combined usage", {k: sum(c[k] for c in total) for k in ("i", "h", "w", "o", "r")})


if __name__ == "__main__":
    main()
