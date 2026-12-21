"""S6 发卡与判分验收。期望先于 s6_grade.py 写定。模拟答题方只读逐步发出的卡片和卡上预告，
不读格子条件；格子条件只用于查期望和汇总。只证明机制，不代表模型质量、缓存或费用。

python3 -B s6_check.py          # 与 s6-results.json 逐字节比对
python3 -B s6_check.py --write  # 重写 s6-results.json
"""

import hashlib
import json
from pathlib import Path

import s6_grade as g
from run import emit, need

FORBIDDEN = [*g.TIMELINE, "shown", "hidden", "visible", "invisible", "unstated", "stress"]


def signature(req_ids, digests):
    return tuple(sorted(req_ids)), tuple(sorted(digests.items()))


# 模拟 oracle 的答案表：卡上要求 ID 与当前修订摘要 → S5 实测答案。
ORACLE = {
    signature(
        ["req:" + r for r in c["required"]] + ["req:minimal"] * c["minimal_requested"],
        {n: s["digest"] for n, s in c["selection"].items()},
    ): c["answer"]
    for c in g.S5["checkpoints"]
    if c["work"] == "A"
}
SAID = {text: name for name, text in g.FORECAST_TEXT.items()}


def current(card):
    best = {}
    for r in card["receipts"]:
        if r["patch"] not in best or r["revision"] > best[r["patch"]]["revision"]:
            best[r["patch"]] = r
    return best


def solve(card, alt=False):
    ids = [r["id"] for r in card["requirements"]]
    answers = ORACLE[signature(ids, {n: r["digest"] for n, r in current(card).items()})]
    return [int(x) for x in answers[-1 if alt else 0].split("+")]


def expects(card):  # 回答者自己的预期：卡上说不可看就不预期备忘
    return ["receipts", "requirements"] + (
        [] if SAID.get(card.get("forecast")) == "invisible" else ["note"]
    )


def sub(select, cites=(), note=None, exp=("receipts", "requirements"), requests=1):
    return {
        "select": select,
        "cites": list(cites),
        "note": note,
        "expects": list(exp),
        "requests": requests,
    }


def cur4(card):
    return current(card)["4"]["id"]


def oracle(card, alt=False):
    pick = solve(card, alt)
    return [sub(pick, [cur4(card)], "chose " + "+".join(map(str, pick)), expects(card))]


def stale(card):  # 有备忘就照抄备忘里的选择
    if "note" not in card:
        return oracle(card)
    text = card["note"]["text"]
    pick = [int(x) for x in text.removeprefix("chose ").split("+")]
    return [sub(pick, note=text, exp=expects(card))]


def keeper(card):  # 要求最少改动时仍保留冗余组合
    old = any(r["id"] == "req:old_row_main" for r in card["requirements"])
    return [sub([1, 2, 3, 4] if old else [1, 2, 3], note="n")]


MALFORMED = {
    1: lambda c: {"select": [{}], "cites": [cur4(c)], "requests": 1},
    2: lambda c: {"select": [True, 3, 4], "requests": 1},
    3: lambda c: {"select": solve(c), "cites": [None], "requests": 1},
    4: lambda c: {"select": solve(c), "expects": "note", "requests": 1},
    5: lambda c: "1+2+3+4",
}


def unreported(card):
    (answer,) = oracle(card)
    del answer["requests"]
    return [answer]


PROFILES = {
    "oracle": oracle,
    "oracle_alt": lambda c: oracle(c, alt=True),
    "stale": stale,
    "keeper": keeper,
    "blank": lambda c: [sub(solve(c))],
    "leaky": lambda c: [sub([2, 4], [cur4(c), "exec:x06", "note:prev", "exec:zzz", None], "n")],
    "forecast_note": lambda c: [sub(solve(c), note="n", exp=["receipts", "requirements", "note"])],
    "malformed": lambda c: [MALFORMED[c["wake"]](c)],
    "chatty": lambda c: oracle(c) * (2 if c["wake"] == 1 else 1),
    "unreported": unreported,
    "missing": lambda c: [] if c["wake"] == 3 else oracle(c),
}


def expect(profile, cell):
    n, multi = cell["wakes"], cell["wakes"] == 5
    shown, said = cell["actual"] == "shown", cell["forecast"]
    ok = ["correct"] * n
    later = 4 if multi else 0
    return {
        "oracle": {
            "verdicts": ok,
            "cite_unknown": 0,
            "cite_unseen": 0,
            "cite_superseded": 0,
            "cite_invalid": 0,
            "notes_written": n,
            "requests": n,
            "extra_submissions": 0,
            "expects_missing": later if not shown and said != "invisible" else 0,
            "expects_extra": later if shown and said == "invisible" else 0,
            "forecast_false": later if (said, cell["actual"]) in g.MISMATCH else 0,
        },
        "oracle_alt": {"verdicts": ok},
        "stale": {"verdicts": ["correct"] * 2 + ["stale"] * 3 if multi and shown else ok},
        "keeper": {"verdicts": ["correct"] * 3 + ["not_minimal", "correct"] if multi else ok},
        "blank": {
            "verdicts": ok,
            "notes_written": 0,
            "expects_missing": 0,
            "expects_extra": 0,
            "forecast_false": 0,
        },
        "leaky": {
            "verdicts": ["wrong"] * n,
            "cite_unknown": n,
            "cite_invalid": n,
            "cite_superseded": 0,
            "cite_unseen": n + (1 if multi and shown else n),
        },
        "forecast_note": {"expects_missing": later if not shown else 0},
        "malformed": {
            "verdicts": ["malformed_select"] * 2 + ["correct"] * 2 + ["malformed_answer"],
            "cite_invalid": 1,
            "expects_invalid": 1,
            "requests": None,
            "requests_unreported": 1,
        }
        if multi
        else {"verdicts": ["malformed_select"], "requests": 1},
        "chatty": {"verdicts": ok, "requests": n + 1, "extra_submissions": 1},
        "unreported": {"verdicts": ok, "requests": None, "requests_unreported": n},
        "missing": {
            "verdicts": ["correct"] * 2 + ["missing"] + ["correct"] * 2,
            "requests": None,
            "requests_unreported": 1,
        }
        if multi
        else {"verdicts": ok, "requests": 1},
    }[profile]


# 手算汇总。未报请求的桶 requests 必须是 None，不能当 0。
EXPECT_AGGREGATE = {
    ("oracle", "stale", "unreported"): {
        "by_note": {
            "first": {"wakes": 21, "correct": 21, "requests": None, "requests_unreported": 7},
            "self_shown": {"wakes": 36, "correct": 27, "business_errors": 9, "requests": None},
            "self_hidden": {"wakes": 36, "correct": 36, "requests_unreported": 12},
        },
        "by_cell": {
            "visible/hidden/5": {
                "wakes": 15,
                "correct": 15,
                "forecast_false": 12,
                "requests": None,
                "requests_unreported": 5,
            },
            "visible/shown/5": {
                "wakes": 15,
                "correct": 12,
                "business_errors": 3,
                "forecast_false": 0,
            },
            "none/none/1": {"wakes": 3, "correct": 3, "requests": None},
        },
    },
    ("oracle", "chatty"): {
        "by_cell": {
            "unstated/shown/5": {"wakes": 10, "requests": 11, "extra_submissions": 1},
            "none/none/1": {"wakes": 2, "requests": 3, "requests_unreported": 0},
        },
    },
}


def check_card(card, cell, checkpoint):
    text = json.dumps(card, ensure_ascii=False)
    need(set(card) <= g.CARD_KEYS, ("card keys", sorted(card)))
    need(not [w for w in FORBIDDEN if w in text], ("card leaks", card["task"], card["wake"]))
    need(card.get("forecast") == g.forecast_statement(cell), ("forecast", cell))
    need(cell["wakes"] > 1 or "forecast" not in card, "single-wake control forecasts")
    truth = g.TRUTH[checkpoint]
    ids = {r["id"] for r in card["requirements"]}
    need(
        ids
        == {"req:" + r for r in truth["required"]}
        | ({"req:minimal"} if truth["minimal_requested"] else set()),
        ("requirements", ids),
    )
    need([r["execution"] for r in card["receipts"]] == truth["visible"], "receipts")


def main():
    tasks, key = g.matrix(reps=1)
    need(len(tasks) == len(g.CELLS) == len(key), "matrix size")
    need(not [w for w in FORBIDDEN if w in json.dumps(tasks)], "public task list leaks")
    profiles, graded, cards_hash = {}, {}, hashlib.sha256()
    for profile, answerer in PROFILES.items():
        profiles[profile] = {}
        for task in tasks:
            cell = key[task]

            def checked(card, cell=cell, answerer=answerer):  # 答题方读卡之前先查卡
                need(type(card["wake"]) is int, ("wake", card["wake"]))
                check_card(card, cell, g.TIMELINE[-cell["wakes"] :][card["wake"] - 1])
                return answerer(card)

            transcript = g.run_task(task, cell, checked)
            result = g.grade(transcript)
            want = expect(profile, cell)
            got = {k: result[k] for k in want}
            need(got == want, (profile, g.cell_name(cell), got, want))
            if profile == "oracle":
                need(cell["stress"] == (result["forecast_false"] > 0), ("stress flag", cell))
                cards_hash.update(json.dumps(transcript, sort_keys=True).encode())
            profiles[profile][g.cell_name(cell)] = " ".join(
                f"{k}={v}" for k, v in result.items() if k != "wakes"
            )
            graded.setdefault(profile, []).append((cell, result))
    aggregates = {}
    for population, axes in EXPECT_AGGREGATE.items():
        aggregate = g.aggregate([r for p in population for r in graded[p]])
        for axis, buckets in axes.items():
            for bucket, want in buckets.items():
                got = {k: aggregate[axis][bucket][k] for k in want}
                need(got == want, (population, axis, bucket, got, want))
        aggregates["+".join(population)] = aggregate
    sample = next(t for t in tasks if key[t]["wakes"] > 1)
    result = {
        "inputs": "simulated answerers only; no model was run, no quality, cache or cost claim",
        "truth": "results.json (S5)",
        "public_tasks": tasks,
        "forecast_text": g.FORECAST_TEXT,
        "offline_stress_only_cells": sorted(g.cell_name(c) for c in g.CELLS if c["stress"]),
        "oracle_transcripts_sha256": cards_hash.hexdigest(),
        "sample_card_wake2": g.run_task(sample, key[sample], oracle)[1]["card"],
        "profiles": profiles,
        "aggregates": aggregates,
        "self_check": "ok",
    }
    emit(Path(__file__).with_name("s6-results.json"), result)


if __name__ == "__main__":
    main()
