"""Recompute handoffs in microseconds and print each window without a database."""

import json
from math import ceil
from pathlib import Path
from statistics import median


def micros(ms):
    return round(ms * 1000)


def report(path):
    window = json.loads(path.read_text())
    traffic = json.loads(path.with_name(path.stem + "-traffic.json").read_text())
    records = window["confirmed_search_ms"]
    assert len(records) == traffic["summary"]["search"]["first_s"]["n"]
    assert sum(r["main"] for r in records) == traffic["counts"]["search_main"]
    for key in ("first", "last"):
        # SQLite's unixepoch(...,'subsec') rounds each endpoint to milliseconds.
        values = sorted(r[key] for r in records)
        stats = traffic["summary"]["search"][key + "_s"]
        p95 = values[ceil(len(values) * 0.95) - 1]
        for observed, rounded in ((median(values), stats["p50"]), (p95, stats["p95"])):
            # Two endpoints at 0.5 ms each, then reporting to 0.001 seconds.
            assert abs(micros(observed) - rounded * 1_000_000) <= 1500
    totals = []
    print(path.stem, window["omissions"])
    print("Main | dispatch | A | B | total | physical | first | last (ms)")
    for r in records:
        if "a" not in r:
            continue
        assert len(r["a"]) == len(r["physical_to_logical"]) == r["main"] == len(r["b"]) + 1
        assert r["processing"] <= r["turn_start"] <= r["first_dispatch"] < r["first"] <= r["last"]
        assert min(r["a"] + r["b"] + r["physical_to_logical"]) >= 0
        if r["first_a_split"]:
            assert sum(map(micros, r["first_a_split"])) == micros(r["a"][0])
        a, b, delta = (sum(map(micros, r[k])) for k in ("a", "b", "physical_to_logical"))
        assert micros(r["total"]) == a + b
        totals.append(r["total"])
        print(
            r["main"],
            r["first_dispatch"],
            a / 1000,
            b / 1000,
            r["total"],
            (a + b + delta) / 1000,
            r["first"],
            r["last"],
            sep=" | ",
        )
    print("A+B ms P50 / P95", median(totals), sorted(totals)[ceil(len(totals) * 0.95) - 1])


if __name__ == "__main__":
    for name in ("original", "previous", "current"):
        report(Path(__file__).with_name(name + ".json"))
