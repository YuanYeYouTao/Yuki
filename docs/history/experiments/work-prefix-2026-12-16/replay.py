"""Replay #871 locally from recorded usage. No credentials, network or model client."""

import hashlib
import json
from collections import Counter
from itertools import pairwise
from pathlib import Path
from statistics import median
from typing import NamedTuple

from inputs import load_wakes, request_hashes

LEDGER = Path(__file__).with_name("ledger.jsonl")
BILLION = 10**9


class Usage(NamedTuple):
    tokens: int
    read: int
    write: int
    output: int

    @property
    def input_cost(self):
        # Integer nanodollars at the 2026-12-16 Standard rate, 30-minute writes.
        return (self.tokens - self.read - self.write) * 1000 + self.read * 50 + self.write * 1250

    @property
    def cost(self):
        return self.input_cost + self.output * 5000


def totals(items):
    return Usage(*(sum(column) for column in zip(*items, strict=True)))


def audit():
    raw = LEDGER.read_text(encoding="utf-8")
    events = [json.loads(line) for line in raw.splitlines()]
    hashes = request_hashes(events[0]["salt"])
    sent, responses, usage = {}, {}, {}
    balance = peak = 0
    for event in events:
        key = event["id"]
        if "sha" in event:
            assert key not in sent and hashes[key] == event["sha"]
            sent[key] = event
            balance += event["delta"]
            peak = max(peak, balance)
            continue
        assert key in sent and key not in responses
        responses[key] = event
        u = event["usage"]
        # The first run released its reservation on zero usage. Retain it in this audit.
        if u["total_tokens"] == 0:
            assert event["status"] == "incomplete"
            continue
        details = u["input_tokens_details"]
        assert details["cache_write_tokens_details"]["ttl_12h_tokens"] == 0
        row = Usage(
            u["input_tokens"],
            details["cached_tokens"],
            details["cache_write_tokens"],
            u["output_tokens"],
        )
        assert row.cost == sent[key]["delta"] + event["delta"]
        usage[key] = row
        balance += event["delta"]
    assert sent.keys() == hashes.keys() == responses.keys()
    known = totals(usage.values())
    print("Ledger SHA-256", hashlib.sha256(raw.encode()).hexdigest())
    print("Inputs verified", len(sent), Counter(x["status"] for x in responses.values()))
    print("Metered", len(usage), known, "zero usage", len(sent) - len(usage))
    print("USD    metered   held for zero usage   combined   peak incl. in-flight")
    print(*(n / BILLION for n in (known.cost, balance - known.cost, balance, peak)))
    return usage, sent, responses


def branches(usage, sent, responses):
    public = usage["wide/common1"].read
    forward = ["return32", *(f"forward{i}" for i in range(1, 32))]
    reverse = [f"reverse{i}" for i in reversed(range(32))]
    sweep = ["return64", *(f"round64_{i}" for i in [*range(3, 64), 0, 1])]
    scans = []
    for keys, order in (
        (forward, range(32)),
        (reverse, reversed(range(32))),
        (sweep, [2, *range(3, 64), 0, 1]),
    ):
        items = [usage["wide/" + k] for k in keys]
        hits = {i: row.read for i, row in zip(order, items, strict=True)}
        scans.append(hits)
        print(
            keys[0],
            "above",
            public,
            sum(h > public for h in hits.values()),
            "/",
            len(hits),
            "private excess",
            totals(items).read - len(items) * public,
            totals(items),
        )
    print(
        "Identical across three scans",
        sum(a == scans[1][i] == scans[2][i] for i, a in scans[0].items()),
    )
    print(
        "Direct hot read and returns at 2, 4, 8, 16, 32",
        [
            usage["wide/" + k].read
            for k in ("hot0", "return2", "return4", "return8", "return16", "return32")
        ],
    )
    old = ["round64_0", "round64_1", "return64", *(f"round64_{i}" for i in range(3, 32))]
    gaps = [
        sent["wide/" + k]["at"] - responses["wide/" + ("gap1" if i == 1 else f"reverse{i}")]["at"]
        for i, k in enumerate(old)
    ]
    print("Original paths, gap in seconds", round(min(gaps), 2), round(max(gaps), 2))
    for name in ("even", "skew"):
        prefix = "growth-" + name + "/"
        print(
            name,
            "increments",
            [usage[prefix + f"back{i}"].read - usage[prefix + f"append{i}"].read for i in range(4)],
            "back / insert / restore",
            [usage[prefix + k].read for k in ("back0", "chat", "restore")],
        )
    for group in ("bound-0/", "bound-1/"):
        base = usage[group + "base"].read
        keys = ["hot", *(f"chunks{i}" for i in (1, 18, 19, 20, 21, 22, 32)), "return"]
        print(group, "public", base, {k: usage[group + k].read - base for k in keys})


def compare(usage, responses, labels):
    # Pair within a cohort. Never substitute a missing first-run observation with a later run.
    first = ["cur-101", "a2-102", "L_dyn_b-103", "split-104", "split_mark-105"]
    for arm in first[1:]:
        pairs = [(f"wake-cur-101/{k}", f"wake-{arm}/{k}") for k in labels]
        pairs = [(a, b) for a, b in pairs if a in usage and b in usage]
        print(
            arm,
            "paired / equal read",
            len(pairs),
            sum(usage[a].read == usage[b].read for a, b in pairs),
            "input USD",
            *(sum(usage[k].input_cost for k in col) / BILLION for col in zip(*pairs, strict=True)),
        )
    print("Second cohort excluding common warmups: input USD / total USD / median TTFT / elapsed")
    arms = ["cur-201", "a2-202", "L_dyn_b-203", "pack-204"]
    for arm in arms:
        keys = [f"wake-{arm}/{k}" for k in labels]
        assert all(responses[k]["status"] == "completed" for k in keys)
        t = totals(usage[k] for k in keys)
        print(
            arm,
            t,
            t.input_cost / BILLION,
            t.cost / BILLION,
            *(round(median(responses[k][f] for k in keys), 4) for f in ("ttft", "seconds")),
        )
        delta = {
            name: usage[k].read - usage["wake-cur-201/" + name].read
            for name, k in zip(labels, keys, strict=True)
        }
        print("Read changes", {k: v for k, v in delta.items() if v})
    for group in (labels, [f"A{i}" for i in range(1, 8)], [f"A{i}" for i in range(8, 20)]):
        current, packed = (
            totals(usage[f"wake-{a}/{k}"] for k in group) for a in (arms[0], arms[-1])
        )
        print(
            group[0],
            group[-1],
            "input cost change",
            f"{packed.input_cost / current.input_cost - 1:+.2%}",
        )


def snapshot(row):
    parts = row["arms"]["L_dyn_b"]
    history = [p for p in parts if p["name"] == "history"]
    head = json.loads(next(p["text"] for p in parts if p["name"] == "material"))
    head.pop("unfinished_subtask_ids", None)  # separate, later message in pack
    evidence = [json.dumps(r, ensure_ascii=False) for r in head.pop("execution_evidence")]
    return (history, head), evidence


def overlap(wakes, usage):
    full = [w for w in wakes if w["label"].startswith("A") and len(snapshot(w)[1]) == 32]
    matched = total = empty = stable = stable_matched = 0
    print(
        "Full window: next / unchanged records / common leading records / same history+head / Δread"
    )
    for before, after in pairwise(full):
        key = after["label"]
        (old_head, old), (head, new) = snapshot(before), snapshot(after)
        same = (Counter(old) & Counter(new)).total()
        prefix = next(
            (i for i, (a, b) in enumerate(zip(old, new, strict=True)) if a != b), len(old)
        )
        delta = usage["wake-pack-204/" + key].read - usage["wake-cur-201/" + key].read
        print(key, same, prefix, head == old_head, delta)
        total += len(new)
        matched += same
        empty += prefix == 0
        if head == old_head:
            stable += len(new)
            stable_matched += same
    print(
        "Shared",
        matched,
        "/",
        total,
        "empty prefixes",
        empty,
        "unchanged history+head",
        stable_matched,
        "/",
        stable,
    )


if __name__ == "__main__":
    usage, sent, responses = audit()
    wakes = load_wakes()
    branches(usage, sent, responses)
    compare(usage, responses, [w["label"] for w in wakes])
    overlap(wakes, usage)
