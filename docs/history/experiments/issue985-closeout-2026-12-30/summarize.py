"""Join public observations by question and publish a separate loopback table."""

import csv
import json
import math
import sys
from pathlib import Path
from statistics import median


def distribution(values):
    return median(values), sorted(values)[math.ceil(len(values) * 0.95) - 1]


def public_cases():
    source = Path(__file__).resolve().parents[1] / "phase3-replay-2026-12-29/public-summary.json"
    groups = json.loads(source.read_text())
    indexed = {}
    for name, series in groups.items():
        by_case = {r["case"]: r for r in series["rows"]}
        assert len(by_case) == len(series["rows"]) == series["n"]
        p50, p95 = distribution([r["seconds"] for r in by_case.values()])
        assert (round(p50, 4), p95) == (series["median"], series["p95"])
        indexed[name] = by_case
    cases = next(iter(indexed.values())).keys()
    assert all(series.keys() == cases for series in indexed.values())
    print("case", *indexed)
    for case in cases:
        print(case, *(observation(name, series[case]) for name, series in indexed.items()))
    return cases


def observation(name, row):
    if row["error"]:
        return row["error"]
    if name.endswith("/search"):
        return row["first_exact_in_five"] or "-"
    return row["anchor"]


def summarize(run):
    cases = public_cases()
    with (run / "replay.csv").open("w", newline="") as output:
        writer = csv.writer(output, lineterminator="\n")
        writer.writerow(
            ["scenario", "case", "main", "rest", "union_ms", "confirmation_ms", "fixture_reply"]
        )
        for mode in ("single-2", "dependent-2", "pair-1", "pair-2"):
            path = run / "test-results/speed" / f"search-replay-{mode}.json"
            rows = json.loads(path.read_text())["rows"]
            assert len(rows) == len(cases) and {r["case"] for r in rows} == cases
            for r in rows:
                assert r["event"] and r["operation"] and r["platform"] and r["delivered"]
                writer.writerow(
                    [
                        mode,
                        r["case"],
                        len(r["model_requests"]),
                        len(r["calls"]),
                        round(1000 * r["union"], 3),
                        round(1000 * r["first_confirmation"], 3),
                        r["delivered"],
                    ]
                )
            p50, p95 = distribution([r["first_confirmation"] * 1000 for r in rows])
            print(mode, "ms", round(p50, 2), round(p95, 2))


if __name__ == "__main__":
    summarize(Path(sys.argv[1]))
