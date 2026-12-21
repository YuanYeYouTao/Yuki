"""Recompute the dated synthetic study. Only the local standard library and cases.py are used."""

import json
from collections import defaultdict
from pathlib import Path
from statistics import median

from cases import audit_story, matches, story, stream_data

# Nanodollars per token, short Standard input, cached read, 30-minute write, output.
RATES = {
    "terra": (1000, 50, 1250, 5000),
    "astra": (8000, 400, 10000, 40000),
    "flash": (150, 3, None, 600),
    "pro": (660, 22, None, 1980),
}
SOURCE = Path(__file__).with_name("observations.jsonl")


def cost(c):
    x, y, z, v = RATES[c["tag"]]
    i, h, w, o = c["i"], c["h"], c["w"], c["o"]
    if z is None:
        return (i - h) * x + h * y + o * v
    return (i - h - w) * x + h * y + w * z + o * v


def key(r):
    return tuple(r.get(k) for k in ("run", "tag", "arm", "side", "q"))


def expected(r, stream):
    q = r["q"]
    if r["run"] in ("cross", "linked"):
        return story(r["side"])[2][q][1]
    if r["run"] in ("fan", "reuse"):
        return audit_story(r["side"])[2][q][1]
    return stream[q][1]


def verify(rows):
    attempts = defaultdict(list)
    scored = set()
    stream = stream_data()[2]
    for r in rows:
        idx = key(r)
        if r["kind"] in ("call", "error"):
            attempts[idx].append(r)
            if r["kind"] == "call":
                assert r["attempts"] == 1 and r["i"] >= r["h"] + (r["w"] or 0)
                assert r["status"] == "completed" and r["o"] >= (r["r"] or 0)
                assert r["tag"] in ("flash", "pro") or r["w"] is not None
            continue
        if r["kind"] == "result":
            assert idx not in scored and attempts[idx]
            scored.add(idx)
            assert [a["hop"] for a in attempts[idx]] == list(range(len(attempts[idx])))
            assert matches(r["answer"], expected(r, stream)) == r["ok"]
            if attempts[idx][-1]["kind"] == "error":
                assert r["answer"] is None
                r["missing"] = True
    assert set(attempts) >= scored
    assert all(key(a) in scored for a in rows if "hop" in a)
    assert all(r["base"] < 96000 for r in rows if r["kind"] == "view")


def group(rows, fields):
    values = defaultdict(list)
    for r in rows:
        values[tuple(str(r.get(f, "-")) for f in fields)].append(r)
    return values


def report(keys, rows):
    calls = [r for r in rows if r["kind"] == "call"]
    errors = [r for r in rows if r["kind"] == "error"]
    scores = [r for r in rows if r["kind"] == "result"]
    missing = {key(r) for r in scores if r.get("missing")}
    right = sum(r["ok"] for r in scores)
    reads = sum(len(v) for r in scores for v in r["reads"])
    money = sum(cost(c) for c in calls) / 1e9
    usage = [
        sum(c[k] for c in calls) if all(c[k] is not None for c in calls) else "-"
        for k in ("i", "h", "w", "o")
    ]
    latency = defaultdict(float)
    for c in calls:
        if key(c) not in missing:
            latency[key(c)] += c["seconds"]
    middle = median(latency.values()) if latency else 0
    score = f"{right}/{len(scores)}" if scores else "-"
    print(
        f"{'/'.join(keys):31} {score:7} {len(missing):4} {len(calls):4} {len(errors):3} {reads:4}",
        *(f"{v:>8}" for v in usage),
        f"{middle:6.2f} {money:11.8f}",
    )


def main():
    rows = [json.loads(line) for line in SOURCE.read_text(encoding="utf-8").splitlines()]
    verify(rows)
    print(
        "run/model/arm                   right/n miss used err docs    input"
        "     hits   writes      out    med   known USD"
    )
    events = [r for r in rows if r["kind"] in ("call", "error", "result")]
    for k, rs in group(events, ["run", "tag", "arm"]).items():
        report(k, rs)
    print("Final audit by query, excluding warm-up")
    audit = [r for r in events if r["run"] in ("fan", "reuse") and r["arm"] != "warm"]
    for k, rs in sorted(group(audit, ["run", "q", "arm"]).items()):
        report(k, rs)
    print("Whole three-query sequences, including the first presentation")
    for label in ("changed", "stable"):
        sequence = [
            r
            for r in audit
            if r["run"] == ("fan" if label == "changed" or r["q"] == 0 else "reuse")
        ]
        for k, rs in sorted(group(sequence, ["arm"]).items()):
            report((label, *k), rs)
    print("Physical requests with known usage plus error counts. Preheating included.")
    for k, rs in group(events, ["tag"]).items():
        report(k, rs)
    report(["all"], events)
    print("Checks (separate from task results)")
    checks = [r for r in rows if r["kind"] == "check"]
    for k, rs in group(checks, ["run", "tag"]).items():
        print(*k, sum(s["ok"] for s in rs), "/", len(rs))
    print(
        "Planned folds",
        [
            (r["run"], r["tag"], r["arm"], r["q"])
            for r in rows
            if r["kind"] == "view" and r["planned"] >= 96000
        ],
    )


if __name__ == "__main__":
    main()
