"""Offline meter. Read only the paired usage ledger, no model or account access."""

import csv
import json
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).parent
SHAPE = json.loads((HERE / "shape.json").read_text())["rows"]
ARMS = {
    "story1": ("old", "clock", "public", "fork"),
    "story2": ("old", "clock", "public", "fork"),
    "today1": ("old", "flat", "fork", "late", "anchor"),
    "today2": ("old", "fork", "late"),
}
COLUMNS = (
    "batch arm case wake status input hit output ms session positioned utc input_sha tools_sha"
).split()


def export(folder):
    writer = csv.DictWriter(sys.stdout, COLUMNS, lineterminator="\n", extrasaction="ignore")
    writer.writeheader()
    for f in sorted(folder.glob("*.jsonl")):
        for line in f.read_text().splitlines():
            row = json.loads(line)
            assert row["code"] == 200 and row["model"] == "deepseek-flash"
            batch = f.stem.removesuffix("-" + row["arm"])
            writer.writerow(dict(row, batch=batch))


def totals(rows):
    # Off-peak Flash prices in USD billionths per token, 2026-12-17.
    i = sum(r["input"] for r in rows)
    h = sum(r["hit"] for r in rows)
    o = sum(r["output"] for r in rows)
    cost = 3 * h + 150 * (i - h)
    return dict(
        n=len(rows),
        input=i,
        hit=h,
        miss=i - h,
        output=o,
        rate=round(100 * h / i, 3),
        input_usd=cost / 1e9,
        total_usd=(cost + 600 * o) / 1e9,
        incomplete=sum(r.get("status") == "incomplete" for r in rows),
    )


def report():
    with (HERE / "usage.csv").open() as f:
        rows = list(csv.DictReader(f))
    for r in rows:
        for k in ("input", "hit", "output"):
            r[k] = int(r[k])
        assert 0 <= r["hit"] <= r["input"] and r["input"] > 0
        assert r["utc"].startswith("2026-12-17T17:")
    assert len(rows)==705
    print("all", totals(rows))
    real = totals([{**s, "output": 0} for s in SHAPE])
    print("production input only", real["input"], real["hit"], real["miss"], real["rate"])
    for test, arms in ARMS.items():
        batch = [r for r in rows if r["batch"] == test]
        assert len({r["tools_sha"] for r in batch}) == 1
        n = 22 if test.startswith("story") else 38
        series = {}
        for arm in arms:
            stream = [r for r in batch if r["arm"] == arm]
            assert len(stream) == (34 if n == 22 else 77 if test == "today2" else 39)
            assert stream[0]["hit"] == 0
            series[arm] = [r for r in stream if r["wake"] == "True"]
            assert len(series[arm]) == n
        old = series["old"]
        complete = [
            all(stream[i]["status"] == "completed" for stream in series.values()) for i in range(n)
        ]
        for arm, items in series.items():
            assert [r["case"] for r in items] == [r["case"] for r in old]
            values = totals(items)
            saved = 1 - values["input_usd"] / totals(old)["input_usd"]
            wins = Counter(
                "win" if a > b else "loss" if a < b else "tie"
                for a, b in (
                    (totals([x])["input_usd"], totals([y])["input_usd"])
                    for x, y in zip(old, items, strict=True)
                )
            )
            print(test, arm, values, "input savings %", round(100 * saved, 2), dict(wins))
            if 0 < sum(complete) < n:
                print(
                    "  complete-only",
                    totals([x for x, ok in zip(items, complete, strict=True) if ok]),
                )
            if test.startswith("today"):
                groups = [
                    "compact" if s["p"] or s["e"] else "note" if s["note_updates"] else "stable"
                    for s in SHAPE
                ]
                for group in ("compact", "note", "stable"):
                    print(
                        " ",
                        group,
                        totals([r for r, g in zip(items, groups, strict=True) if g == group]),
                    )
    for arm in ARMS["today2"]:
        variants = [
            [r for r in rows if r["batch"]==batch and r["arm"]==arm and r["wake"]=="True"]
            for batch in ("today1","today2")
        ]
        pairs=list(zip(*variants,strict=True))
        same=sum((a["case"],a["input"],a["hit"])==(b["case"],b["input"],b["hit"]) for a,b in pairs)
        assert all(a["status"]=="completed" or b["status"]=="completed" for a,b in pairs)
        print("same input and cached counts",arm,same)
    for arm in ARMS["story1"]:
        hits = [
            [r["hit"] for r in rows if r["batch"] == b and r["arm"] == arm and r["wake"] == "True"]
            for b in ("story1", "story2")
        ]
        print("same cached counts", arm, sum(a == b for a, b in zip(*hits, strict=True)))


if __name__ == "__main__":
    if len(sys.argv) > 1:
        export(Path(sys.argv[1]))
    else:
        report()
