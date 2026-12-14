"""Offline reconstruction for the 2026-12-14 Work experiment. Python 3.10+, no service calls."""

import json
from collections import defaultdict
from pathlib import Path

BASE = Path(__file__).resolve().parent
CASES = json.loads((BASE / "cases.json").read_text(encoding="utf-8"))
RUNS = defaultdict(list)
for line in (BASE / "observations.jsonl").read_text(encoding="utf-8").splitlines():
    row = json.loads(line)
    RUNS[row.pop("run")].append(row)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def dollars(rows):
    # Integer tenths of a microdollar. Prompt tokens include cache reads and writes.
    charge = 0
    for row in rows:
        if row["kind"] != "call":
            continue
        read, write, output = row["read"], row["write"], row["out"]
        plain = row["input"] - read - write
        require(min(plain, read, write, output) >= 0, "inconsistent usage")
        charge += 80 * plain + 4 * read + 100 * write + 400 * output
    return charge / 10_000_000


def select(rows, **fields):
    return [r for r in rows if all(r.get(k) == v for k, v in fields.items())]


def verify():
    """Score JSON with exact types, including false vs 0. Verify call and lookup counts."""
    for name, rows in RUNS.items():
        calls = select(rows, kind="call")
        for row in calls:
            require(row["status"] == "completed" and row["attempts"] == 1, name)
        require(
            all(r["kind"] in {"seed", "call", "strategy", "check", "result"} for r in rows), name
        )
        checks = select(rows, kind="check")
        if checks:
            require(len(checks) == len(calls) and all(r["correct"] for r in checks), name)
            continue
        keys = set()
        for r in select(rows, kind="result"):
            fields = {k: r[k] for k in ("arm", "world", "env", "seed", "q") if k in r}
            key = tuple(sorted(fields.items()))
            require(key not in keys, f"duplicate {key}")
            keys.add(key)
            hops = select(calls, **fields)
            require([c["hop"] for c in hops] == ([1, 2] if r["readback"] else [1]), key)
            if name == "twins":
                expected = CASES["twins"]["expected"][r["world"]]
            else:
                story = CASES["reports"][str(r["seed"])]
                expected = story["questions"][r["q"]]["expected"]
                if "rowcount" in r:
                    lookup = r["lookup"]
                    count = sum(lookup in ("all", x["item"]) for x in story["records"])
                    require(count == r["rowcount"], key)
            actual = json.dumps(r["answer"]) == json.dumps(expected)
            require(actual == r["ok"], f"grading mismatch {key}")
        sizes = {"paired": 30, "keyed": 18, "twins": 6, "inline": 28, "position": 24}
        require(len(keys) == sizes[name], name)
    twins = CASES["twins"]
    require(twins["views"]["compact"]["A"] == twins["views"]["compact"]["B"], "twin views")
    require(twins["expected"]["A"] != twins["expected"]["B"], "twin targets")
    require(
        len({c["sha"] for c in select(RUNS["twins"], arm="compact", hop=1)}) == 1, "twin prompts"
    )
    require(
        select(RUNS["paired"], kind="strategy") == select(RUNS["keyed"], kind="strategy"),
        "memo reuse",
    )


def report(name, rows):
    calls = select(rows, kind="call")
    answers = select(rows, kind="result")
    good = sum(a["ok"] for a in answers)
    reads = sum(a["readback"] for a in answers)
    usage = [sum(c[k] for c in calls) for k in ("input", "read", "write", "out")]
    seconds = sum(c["seconds"] for c in calls)
    score = f"{good:2}/{len(answers):<3}" if answers else "     -"
    print(f"{name:26} {score} {reads:3} {len(calls):4}", end=" ")
    print(*(f"{n:7}" for n in usage), f"{seconds:6.2f}  {dollars(rows):.7f}")


def main():
    verify()
    print("treatment                  exact  get calls   input    read   write  output    sec  USD")
    for point in (False, True):
        report(f"marked {point}", select(RUNS["marked"], point=point))
    writer = select(RUNS["paired"], arm="writer")
    report("author only", writer)
    for name in ("paired", "keyed"):
        rows = RUNS[name]
        for arm in rows[0]["order"]:
            treatment = select(rows, arm=arm)
            report(f"{name} {arm}", treatment)
            if arm in ("selected", "added"):
                report(f"{name} {arm} + writer", treatment + writer)
        net = dollars(select(rows, arm="compact")) - dollars(select(rows, arm="selected"))
        print(f"   headroom before author cost for both stories = {net:.7f}")
    for arm in ("compact", "facts", "full"):
        report(f"twins {arm}", select(RUNS["twins"], arm=arm))
    savings = {}
    for env in ("init", "stable", "drift"):
        carry, focus = (select(RUNS["inline"], arm=a, env=env) for a in ("carry", "focus"))
        report(f"{env} carry", carry)
        report(f"{env} focus", focus)
        savings[env] = dollars(carry) - dollars(focus)
        if env != "init":
            total = savings[env] + savings["init"]
            print(f"   carry minus focus, including initial turn = {total:.7f}")
    low, high = savings["stable"], savings["drift"]
    if low != high:
        t = -(low + savings["init"]) / (high - low)
        print(f"linear mixture of whole six-query batches, break-even drift weight = {t:.4%}")
    for arm in ("before", "after", "growth"):
        report(f"position {arm} follow", select(RUNS["position"], arm=arm, env="follow"))
        report(f"position {arm} total", select(RUNS["position"], arm=arm))
    print("Physical calls below include shared warm-ups and count each observed author only once.")
    for name, rows in RUNS.items():
        report(name, rows)
    report("all", [r for rows in RUNS.values() for r in rows])


if __name__ == "__main__":
    main()
