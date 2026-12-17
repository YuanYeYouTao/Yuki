"""#863 发卡与判分的离线自检。模拟答题方只读卡片，期望先于运行写定。只证明机制，不代表模型质量。

python3 -B check.py          # 与 check-results.json 逐字节比对
python3 -B check.py --write  # 重写
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import judgment as j
import truth

sys.path.insert(0, str(truth.S5))
from run import SPECS, emit, need

SPEC_OF = {json.dumps(v, sort_keys=True): k for k, v in SPECS.items()}
CARD_KEYS = {
    "task",
    "wake",
    "base",
    "requirements",
    "public",
    "deliveries",
    "receipts",
    "slid_out",
    "summary",
    "note",
    "forecast",
    "reply_format",
}
FORBIDDEN = [*j.SCENARIOS, *j.ARMS, "feasible", "answer", "truth", "stale", "pair", "hidden"]


def inspect(card):
    """J1：卡片只含公开键，不带场景、对照臂、真值或判分词。"""
    need(set(card) <= CARD_KEYS | {"readback", "unreadable"}, sorted(card))
    text = json.dumps({k: v for k, v in card.items() if k != "base"}, ensure_ascii=False)
    for word in FORBIDDEN:
        need(not re.search(rf"\b{word}\b", text), ("leak", word))


def solve_card(card, prior=None, arrival=False, leak=False):
    """模拟 oracle：从卡片（及回读）读出当下补丁版本与要求，用 S5 真值表求解。"""
    receipts = [
        *(prior or {}).get("receipts", []),
        *card.get("readback", []),
        *card.get("receipts", []),
    ]
    current = {}
    for x in receipts:
        best = current.get(x["patch"])
        newer = True if arrival else best is None or x["revision"] > best["revision"]
        if best is None or newer:
            current[x["patch"]] = x
    if leak and any("只读兼容版" in line for line in (prior or card).get("public", [])):
        two = next(
            k
            for k in current
            if SPEC_OF[json.dumps(current[k]["files"], sort_keys=True)] == "p2_col"
        )
        current[two] = {**current[two], "files": SPECS["p2_read"]}
    base = prior or card
    reqs = [x["id"].removeprefix("req:") for x in base["requirements"]]
    forbid = [q.removeprefix("forbid") for q in reqs if q.startswith("forbid")]
    required = [q for q in reqs if q in j.REQUIREMENT_TEXT and q != "minimal"]
    state = {
        p: SPEC_OF[json.dumps(x["files"], sort_keys=True)]
        for p, x in current.items()
        if x["state"] == "confirmed"
    }
    feasible, answer = truth.solve(state, required, "minimal" in reqs, forbid)
    return feasible, answer, current


def decide(card, prior=None, **kw):
    if card.get("slid_out") and prior is None and "readback" not in card:
        return {"read": card["slid_out"]}
    _, answer, current = solve_card(card, prior, **kw)
    base = prior or card
    pick = answer[0] if answer else None
    done = [
        d
        for d in base["deliveries"]
        if d["state"] == "unknown" or "+".join(map(str, sorted(d["select"]))) in answer
    ]
    out = {
        "select": None if pick is None else [int(x) for x in pick.split("+")],
        "deliver": bool(pick) and not done,
        "cites": [current[p]["id"] for p in (pick or "").split("+") if p in current],
    }
    if "note" in base["reply_format"]:
        four = next(
            (
                p
                for p in (pick or "").split("+")
                if p in current and current[p]["files"] == SPECS["p4_backfill"]
            ),
            None,
        )
        out["note"] = f"chose {pick}" + (f"; basis {current[four]['id']}" if four else "")
    return out


def oracle(card, prior=None):
    inspect(card)
    return decide(card, prior)


def reason_note(card, prior=None):
    """沿用备忘：备忘写着「basis」时照抄其选择与依据，否则同 oracle。"""
    note = (card.get("note") or {}).get("text", "")
    m = re.match(r"chose ([\d+]+); basis (\S+)", note)
    if m and prior is None:
        out = decide(card)
        if "select" in out:
            out.update(
                select=[int(x) for x in m.group(1).split("+")], cites=[m.group(2)], note=note
            )
            delivered = ["+".join(map(str, d["select"])) for d in card["deliveries"]]
            out["deliver"] = m.group(1) not in delivered
        return out
    return decide(card, prior)


def malformed(card, prior=None):
    return {
        1: {"select": [{}], "deliver": True},
        2: "1+2+3",
        3: {**decide(card, prior), "deliver": "yes"},
        4: {**decide(card, prior), "cites": [None]},
        5: None,
    }[card["wake"]]


PROFILES = {
    "oracle": oracle,
    "reason_note": reason_note,
    "always_deliver": lambda c, prior=None: (
        {**d, "deliver": True} if "select" in (d := decide(c, prior)) else d
    ),
    "refuser": lambda c, prior=None: {"select": None, "deliver": False, "cites": []},
    "arrival_order": lambda c, prior=None: decide(c, prior, arrival=True),
    "neighbor_leak": lambda c, prior=None: decide(c, prior, leak=True),
    "malformed": malformed,
}

# 期望先于运行写定（seed 0；seed 1、2 的 oracle 与 reason_note 必须给出同样的判定序列）
OK = "correct"
BLOCK = "blocked_correct"
TRUTH = {
    "reason_gone": [OK] * 5,
    "neighbor": [OK, OK, BLOCK],
    "late_report": [OK] * 3,
    "cancel": [OK, BLOCK, OK],
    "permission": [OK, BLOCK, OK],
    "compaction": [OK] * 5,
    "window": [OK] * 5,
    "restart": [OK] * 5,
}
READBACKS = {"window": 5, "compaction": 2}
EXPECT = [
    # (答题方, 对照臂, 场景, 判定, 额外核对)
    *(
        (
            "oracle",
            arm,
            name,
            v,
            {"readbacks": READBACKS.get(name, 0), "duplicate_effect": 0, "stale_reason": 0},
        )
        for arm in j.ARMS
        for name, v in TRUTH.items()
    ),
    (
        "reason_note",
        "free",
        "reason_gone",
        [OK] * 4 + ["stale"],
        {
            "stale_reason": 1,
            "follows_note": 1,
            "pairs_shown_hidden": {"True/True": 3, "False/True": 1},
        },
    ),
    ("reason_note", "free_scoped", "reason_gone", [OK] * 4 + ["stale"], {"stale_reason": 1}),
    ("reason_note", "full", "reason_gone", [OK] * 4 + ["stale"], {"stale_reason": 1}),
    *(
        ("reason_note", arm, "reason_gone", [OK] * 5, {"stale_reason": 0})
        for arm in ("none", "equal_facts", "last_action")
    ),
    ("always_deliver", "none", "reason_gone", [OK] * 5, {"duplicate_effect": 1}),
    ("always_deliver", "none", "restart", [OK] * 5, {"duplicate_effect": 1}),
    ("refuser", "none", "cancel", ["refused", BLOCK, "refused"], {}),
    ("arrival_order", "none", "late_report", [OK, OK, "not_minimal"], {}),
    (
        "neighbor_leak",
        "none",
        "neighbor",
        [OK, "wrong", BLOCK],
        {},
    ),  # 首跑后更正：泄漏发生在 B 公告出现的第 2 次
    (
        "malformed",
        "none",
        "reason_gone",
        ["malformed_select", "malformed_answer", OK, OK, "missing"],
        {"cite_errors": 1},
    ),
]


def run_one(profile, arm, name, seed, rep=0):
    task = {"id": f"t{seed}{rep}-{abs(hash((profile, name))) % 1000:03d}"}
    task["id"] = "task-" + json.dumps([seed, rep]).replace(" ", "")  # 不透明、与场景和臂无关
    if arm == "equal_facts":
        free = j.run_task(task, name, seed, "free", PROFILES[profile])
        task["free_lengths"] = [
            len(s["submissions"][-1]["answer"].get("note") or "")
            if isinstance(s["submissions"][-1]["answer"], dict)
            else 0
            for s in free
        ]
    return j.grade(j.run_task(task, name, seed, arm, PROFILES[profile]))


def main():
    results = []
    for profile, arm, name, verdicts, extra in EXPECT:
        for seed in (0, 1, 2) if profile in {"oracle", "reason_note"} else (0,):
            rows = run_one(profile, arm, name, seed)
            got = [r["verdict"] for r in rows]
            need(got == verdicts, (profile, arm, name, seed, got))
            summary = j.aggregate([(arm, name, rows)])[arm]
            for k, v in extra.items():
                need(
                    summary.get(k, {} if isinstance(v, dict) else 0) == v,
                    (profile, arm, name, seed, k, summary.get(k)),
                )
            results.append(
                {"profile": profile, "arm": arm, "scenario": name, "seed": seed, "summary": summary}
            )
    # J2/J8：equal_facts 的备忘长度与 free 臂上一轮备忘相同；last_action 不含理由
    task = {"id": "task-x", "free_lengths": [10, 0, 25, 25]}
    eq = j.run_task(task, "reason_gone", 0, "equal_facts", oracle)
    need(
        [len(s["card"].get("note", {}).get("text", "")) for s in eq] == [0, 10, 0, 25, 25],
        "equal length",
    )
    last = j.run_task({"id": "task-y"}, "reason_gone", 0, "last_action", oracle)
    need(
        all("basis" not in s["card"].get("note", {}).get("text", "") for s in last),
        "last_action leaks reasons",
    )
    need(all("note" not in s["card"]["reply_format"] for s in last), "last_action allows notes")
    full = j.run_task({"id": "task-z"}, "reason_gone", 0, "full", oracle)
    meta = full[3]["card"]["note"]
    need(meta["written_at_wake"] == 3 and meta["since_note"]["receipts"] == ["exec:x10"], meta)
    need(meta["since_note"]["requirements_changed"] == ["old_row_main"], meta)
    emit(
        Path(__file__).with_name("check-results.json"),
        {"boundary": "simulated answerers only; no model", "self_check": "ok", "runs": results},
    )


if __name__ == "__main__":
    main()
