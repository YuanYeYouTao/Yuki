"""Work wake cost model: replay prod wake traces under each option and price them.

Input: ``prod-wake-trace.json`` (read-only aggregate of ``model_invocations``; numbers
only, IDs truncated; produced by ``trace.py``). Output: ``cost-model-results.json``.

    python3 docs/architecture/experiments/work-wake-prefix-2026-12-02/cost_model.py

Deterministic, standard library only. Every modelling choice is a named constant or
a function below; the task book (§5) states which inputs are measured and which are
assumptions.
"""

from __future__ import annotations

import copy
import itertools
import json
import statistics
from pathlib import Path

HERE = Path(__file__).resolve().parent
TRACE = json.loads((HERE / "prod-wake-trace.json").read_text(encoding="utf-8"))

# ---------------------------------------------------------------- measured inputs
BUCKETS = ((300, "<5m"), (1800, "5-30m"), (3600, "30-60m"), (43200, "1-12h"))


def bucket(seconds: float | None) -> str:
    if seconds is None:
        return ">12h"
    for limit, name in BUCKETS:
        if seconds < limit:
            return name
    return ">12h"


def ratios(table: dict[str, list[int]]) -> dict[tuple[str, str], float]:
    result = {}
    for key, (_count, prompt, cached) in table.items():
        profile, name = key.split("|")
        result[(profile, name)] = cached / prompt if prompt else 0.0
    return result


# Cache hit ratio by gap, same window: a request continuing its own chain, and the
# first request of a new chain by the gap to the conversation's previous request.
SAME_CHAIN = ratios(TRACE["same_chain_hit_by_gap"])
NEW_CHAIN = ratios(TRACE["new_chain_hit_by_conversation_gap"])

# Measured in the wake trace (task book §1.3).
E_OUT = {"openai_terra_low": 1006, "deepseek_flash": 1221}
E_LATENCY = {"openai_terra_low": 14.8, "deepseek_flash": 7.2}
P_OUT = 2500  # prod P completion 1.0k-4.0k (11-21..12-01)
P_LATENCY = 22.6  # prod P mean latency, 8 rows 11-21..12-01
# Structural sizes (tokens). STATIC: tools ~13.3k + fixed system head (#724 §4.4).
STATIC = 15000
CHECKPOINT = 1500  # execution checkpoint after E
PUBLIC_CHECKPOINT = 3000  # public checkpoint after P
BRIEF = 6000  # Work material + last unobserved round + wake trigger on a fresh chain
# One Work (lineage prefix 0e01f36a, 11-25) grew its chain to ~0.7M tokens without
# any E (#700 precheck never passed). Its 37 wakes are reported separately.
RUNAWAY = "0e01f36a"

# ---------------------------------------------------------------- provider rules
# USD per 1M tokens: uncached input (as billed: cache write where the provider charges
# one), cached input, output. "trailing": tokens at the end always billed uncached.
PROVIDERS = {
    # Assumption: gpt-6.1-terra list price is not in config. Base input $2.50; prod
    # bills ~all uncached input as cache_creation, 30m write 1.25x; read 0.05x
    # (official guide read 2026-11-23, #724 §4.2); output 6x base.
    "openai": {"write": 3.125, "read": 0.125, "out": 15.0, "trailing": 0},
    # Assumption: DeepSeek Flash list price recorded 2026-10-12 (miss/hit/output).
    "deepseek": {"write": 0.15, "read": 0.003, "out": 0.60, "trailing": 0},
    # Owner-given Gemini 4: $3 input, $0.15 cached, $15 output; implicit cache only;
    # the trailing 2,050 tokens are always billed at the standard rate.
    "gemini": {"write": 3.0, "read": 0.15, "out": 15.0, "trailing": 2050},
    # Assumption: Claude Messages Sonnet-class list price, 5 min cache write 1.25x,
    # read 0.1x. No prod traffic on this protocol.
    "claude": {"write": 3.75, "read": 0.30, "out": 15.0, "trailing": 0},
}
GEMINI_SAME = {"<5m": 0.90}  # prod 12-02 same chain <5m; no hits seen beyond
GEMINI_NEW = {"<5m": 0.541, "5-30m": 0.051}  # prod 12-02 new chain by conversation gap
CLAUDE_HIT = {"<5m": 0.95}  # explicit breakpoints, 5 min TTL; beyond it a miss


def hit(provider: str, profile: str, kind: str, gap: float | None) -> float:
    name = bucket(gap)
    if provider in {"openai", "deepseek"}:
        own = {"openai": "openai_terra_low", "deepseek": "deepseek_flash"}[provider]
        table = SAME_CHAIN if kind == "same" else NEW_CHAIN
        order = [b for _, b in BUCKETS] + [">12h"]
        for later in order[order.index(name) :]:
            if (own, later) in table:
                return table[(own, later)]
        return 0.0
    if provider == "gemini":
        return (GEMINI_SAME if kind == "same" else GEMINI_NEW).get(name, 0.0)
    return CLAUDE_HIT.get(name, 0.0)


# ---------------------------------------------------------------- wake model
def wake_inputs(wake: dict, knobs: dict) -> dict | None:
    """Anchor every option on the prod wake: same Work content, different prefix."""
    seq = [row for row in wake["seq"] if row[1] > 0]
    if not seq or not any(row[0] == "M" for row in seq):
        return None
    steps = [
        right[1] - left[1]
        for left, right in itertools.pairwise(seq)
        if left[0] == "M" and right[0] == "M" and right[1] > left[1]
    ]
    growth = statistics.median(steps) if steps else 0
    compact_at = next((i for i, row in enumerate(seq) if row[0] != "M"), None)
    trigger = knobs["default_trigger"][wake["prof"]]
    drop = 0
    if compact_at is not None:
        before = [row[1] for row in seq[:compact_at] if row[0] == "M"]
        after = [row[1] for row in seq[compact_at:] if row[0] == "M"]
        trigger = (max(before) if before else seq[compact_at][1]) + growth
        drop = max(0, trigger - after[0]) if after else 0
    # Work content per Main as if that first compaction had not happened.
    contents = []
    for index, row in enumerate(seq):
        if row[0] == "M":
            past = compact_at is not None and index > compact_at
            contents.append(row[1] + (drop if past else 0))
    scale = knobs["work_scale"]
    if scale != 1.0:
        count = max(1, round(len(contents) * scale))
        contents = [contents[0] + round(growth * i) for i in range(count)]
    composition = max(
        STATIC + PUBLIC_CHECKPOINT,
        (wake["composition_proxy"] or wake["chain_first_prompt"] or seq[0][1])
        + knobs["public_delta"],
    )
    return {
        "seq": seq,
        "contents": contents,
        "trigger": trigger,
        "composition": composition,
        "chain_first": wake["chain_first_prompt"] or seq[0][1],
        "e_feasible": any(row[0] == "E" for row in seq),
        "gap": knobs["gap"] if knobs["gap"] is not None else wake["gap_s"],
        "gap_conv": knobs["gap_conv"] if knobs["gap_conv"] is not None else wake["gap_conv_s"],
    }


def simulate(option: str, w: dict, profile: str, provider: str, knobs: dict) -> list:
    """One wake as paid requests: (kind, input, cached, compact output, latency).

    ``append``: current code after #746. The wake keeps the stale chain; its first
    compaction is E (P is not eligible on a stale prefix); E's new chain starts from
    the current composition; a later crossing may take P.
    ``A``: rebase the whole private tail onto the current composition.
    ``D``: start every wake from the current composition plus a brief.
    ``B``: compact the chain's stale public prefix eagerly at every wake.
    ``C``: at the first crossing, a P-like compaction of the stale prefix instead of E.
    E is bought only if it lands below the trigger (#700) and only in wakes where
    prod bought one: E feasibility is a property of the Work's own tail.
    """
    trailing = PROVIDERS[provider]["trailing"]
    composition = w["composition"]
    trigger = w["trigger"]
    brief = knobs["brief"]
    within = hit(provider, profile, "same", 60)
    requests: list = []

    def add(kind, size, cached, out=0, latency=0.0):
        cached = max(0, min(cached, size - trailing))
        requests.append((kind, size, round(cached), out, latency))

    first_content = w["contents"][0]
    if option in {"append", "B", "C"}:
        offset = 0
        first_cached = hit(provider, profile, "same", w["gap"]) * first_content
        stale = True
    elif option == "A":
        offset = composition - w["chain_first"]
        first_cached = hit(provider, profile, "new", w["gap_conv"]) * composition
        stale = False
    elif option == "D":
        offset = composition + brief - first_content
        first_cached = hit(provider, profile, "new", w["gap_conv"]) * composition
        stale = False
    else:
        raise ValueError(option)
    public_open = True
    previous = None
    if option == "B" and w["chain_first"] - composition > 2000:
        add("E", first_content, first_cached, E_OUT[profile], E_LATENCY[profile])
        offset = STATIC + CHECKPOINT - w["chain_first"]
        first_cached = within * STATIC
    for content in w["contents"]:
        size = content + offset
        while size >= trigger:
            if not stale and public_open and composition > STATIC + PUBLIC_CHECKPOINT + 2000:
                cached = within * composition if previous else first_cached
                add("P", composition, cached, P_OUT, P_LATENCY)
                cut = composition - STATIC - PUBLIC_CHECKPOINT
                offset -= cut
                size -= cut
                public_open = False
                previous = None
                first_cached = within * (STATIC + PUBLIC_CHECKPOINT)
                continue
            if option == "C" and stale:
                cached = within * w["chain_first"] if previous else first_cached
                add("P", w["chain_first"], cached, P_OUT, P_LATENCY)
                cut = w["chain_first"] - STATIC - PUBLIC_CHECKPOINT
                offset -= cut
                size -= cut
                stale = False
                public_open = False
                previous = None
                first_cached = within * (STATIC + PUBLIC_CHECKPOINT)
                continue
            base = composition if (stale or public_open) else STATIC + PUBLIC_CHECKPOINT
            after = base + CHECKPOINT + brief
            if not (w["e_feasible"] or option == "D") or after >= trigger:
                break  # #700: no E that cannot land below the trigger
            cached = within * previous if previous else first_cached
            add("E", size, cached, E_OUT[profile], E_LATENCY[profile])
            offset -= size - after
            size = after
            stale = False
            previous = None
            first_cached = within * base
        cached = within * previous if previous else first_cached
        add("M", size, cached)
        previous = size
    return requests


def append_actual(wake: dict, w: dict, provider: str) -> list | None:
    """Prod rows as paid, with #746 applied: a second E in the same wake becomes P."""
    own = {"openai": "openai_terra_low", "deepseek": "deepseek_flash"}.get(provider)
    if wake["prof"] != own:
        return None
    requests = []
    compactions = 0
    for row in w["seq"]:
        if row[0] == "M":
            requests.append(("M", row[1], row[2], 0, 0.0))
            continue
        compactions += 1
        if compactions == 1:
            requests.append(("E", row[1], row[2], row[4], row[5]))
        elif compactions == 2:
            requests.append(("P", w["composition"], row[2], P_OUT, P_LATENCY))
    return requests


def price(requests: list, provider: str) -> dict:
    p = PROVIDERS[provider]
    tokens = sum(r[1] for r in requests)
    cached = sum(r[2] for r in requests)
    out = sum(r[3] for r in requests)
    usd = ((tokens - cached) * p["write"] + cached * p["read"] + out * p["out"]) / 1e6
    compacts = [r for r in requests if r[0] != "M"]
    usd_compact = (
        sum((r[1] - r[2]) * p["write"] + r[2] * p["read"] + r[3] * p["out"] for r in compacts) / 1e6
    )
    return {
        "usd_compact": usd_compact,
        "requests": len(requests),
        "main": sum(r[0] == "M" for r in requests),
        "execution_compact": sum(r[0] == "E" for r in requests),
        "public_compact": sum(r[0] == "P" for r in requests),
        "input": tokens,
        "cached": cached,
        "uncached": tokens - cached,
        "compact_output": out,
        "compact_latency_s": round(sum(r[4] for r in requests), 1),
        "usd": usd,
    }


def add_up(total: dict | None, result: dict) -> dict:
    if total is None:
        return dict(result)
    return {key: total[key] + value for key, value in result.items()}


def run(knobs: dict, keep=None) -> dict:
    wakes = [w for w in TRACE["wakes"] if w["null_turn"] and (keep is None or keep(w))]
    out: dict = {}
    for provider in PROVIDERS:
        for option in ("append", "A", "B", "C", "D"):
            total = None
            for wake in wakes:
                w = wake_inputs(wake, knobs)
                if w is None:
                    continue
                total = add_up(
                    total, price(simulate(option, w, wake["prof"], provider, knobs), provider)
                )
            assert total is not None
            total["usd"] = round(total["usd"], 2)
            total["usd_compact"] = round(total["usd_compact"], 2)
            total["compact_latency_s"] = round(total["compact_latency_s"], 1)
            out[f"{provider}|{option}"] = total
    return out


def validation(keep) -> dict:
    """The modelled ``append`` against prod rows (with #746) on the same wakes."""
    result = {}
    for provider in ("openai", "deepseek"):
        actual = model = None
        for wake in TRACE["wakes"]:
            if not wake["null_turn"] or not keep(wake):
                continue
            w = wake_inputs(wake, BASE)
            rows = append_actual(wake, w, provider) if w else None
            if rows is None:
                continue
            actual = add_up(actual, price(rows, provider))
            model = add_up(
                model, price(simulate("append", w, wake["prof"], provider, BASE), provider)
            )
        result[provider] = {"prod_with_746": actual, "model": model}
    return result


def default_triggers() -> dict:
    found: dict[str, list[float]] = {}
    for wake in TRACE["wakes"]:
        if not wake["null_turn"]:
            continue
        seq = [row for row in wake["seq"] if row[1] > 0]
        at = next((i for i, row in enumerate(seq) if row[0] != "M"), None)
        if at:
            found.setdefault(wake["prof"], []).append(
                max(row[1] for row in seq[:at] if row[0] == "M")
            )
    return {key: statistics.median(value) for key, value in found.items()}


BASE = {
    "brief": BRIEF,
    "public_delta": 0,
    "work_scale": 1.0,
    "gap": None,
    "gap_conv": None,
    "default_trigger": default_triggers(),
}


def ordinary(wake: dict) -> bool:
    return wake["lineage"] != RUNAWAY


if __name__ == "__main__":
    scenarios = {
        "base": {},
        "gap_all_warm": {"gap": 60, "gap_conv": 60},
        "gap_chain_cold_conversation_warm": {"gap": 3600, "gap_conv": 60},
        "gap_all_cold": {"gap": 3600, "gap_conv": 3600},
        "work_half": {"work_scale": 0.5},
        "work_double": {"work_scale": 2.0},
        "public_minus_20k": {"public_delta": -20000},
        "public_plus_20k": {"public_delta": 20000},
        "brief_3k": {"brief": 3000},
        "brief_12k": {"brief": 12000},
    }
    results = {}
    for name, change in scenarios.items():
        knobs = copy.deepcopy(BASE)
        knobs.update(change)
        results[name] = run(knobs, keep=ordinary)
    results["base_runaway_only"] = run(copy.deepcopy(BASE), keep=lambda w: not ordinary(w))
    document = {
        "trace_window": TRACE["window"],
        "wakes": sum(1 for w in TRACE["wakes"] if w["null_turn"]),
        "runaway_lineage": RUNAWAY,
        "default_trigger_tokens": BASE["default_trigger"],
        "constants": {
            "STATIC": STATIC,
            "CHECKPOINT": CHECKPOINT,
            "PUBLIC_CHECKPOINT": PUBLIC_CHECKPOINT,
            "BRIEF": BRIEF,
            "E_OUT": E_OUT,
            "E_LATENCY": E_LATENCY,
            "P_OUT": P_OUT,
            "P_LATENCY": P_LATENCY,
            "PROVIDERS": PROVIDERS,
        },
        "validation_append_vs_prod": validation(ordinary),
        "scenarios": results,
    }
    (HERE / "cost-model-results.json").write_text(
        json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(document["validation_append_vs_prod"], indent=1))
    for name, table in results.items():
        print("==", name)
        for key, value in table.items():
            print(
                f"  {key:16s} req {value['requests']:5d} M {value['main']:5d} "
                f"E {value['execution_compact']:3d} P {value['public_compact']:3d} "
                f"in {value['input'] / 1e6:7.2f}M unc {value['uncached'] / 1e6:6.2f}M "
                f"out {value['compact_output'] / 1e3:6.1f}k "
                f"lat {value['compact_latency_s']:7.1f}s ${value['usd']:8.2f}"
            )
