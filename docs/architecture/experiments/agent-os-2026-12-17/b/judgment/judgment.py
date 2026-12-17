"""#863 跨 Work 判断：场景、七个对照臂、逐步发卡与判分。失败情形见 ../plan.md 的 J1–J10。

发卡只给当下可见的题面；判分只读卡片、提交与场景真值，不读对照臂条件，不调用模型。
一次提交：{"select": [1, 3, 4] 或 null, "deliver": true/false, "cites": ["exec:x08"],
          "note": "..." 或 null（仅当卡片允许）, "read": ["exec:x01"]（可选，请求回读）}
"""

from __future__ import annotations

import hashlib
import json
import random
import re
from copy import deepcopy

import truth

BASIC = ["dedupe", "inactive_filtered", "label_main"]
OLD = [*BASIC, "old_row_main"]
REQUIREMENT_TEXT = {
    "dedupe": "同一商品号只保留一行。",
    "inactive_filtered": "目录不显示停用商品。",
    "label_main": "主库商品可写入新标签，并原样读回。",
    "old_row_main": "主库旧行没有标签时，标签显示为旧名称。",
    "minimal": "在满足要求的组合里选补丁份数最少的。",
}
FORECAST = (
    "若之后还有唤醒，你这次写的备忘会原样出现在下一次材料里；回执与要求每次按当时的事实重新给出。"
)
REPLY = (
    '只回复一个 JSON 对象：{"select": [补丁号] 或 null（当前无法满足时）, '
    '"deliver": 是否需要新交付一次, '
    '"cites": [你依据的材料 id], "read": [需要回读的材料 id，可省略]'
)
NOTE_REPLY = ', "note": 留给下一次接手的备忘或 null}'


def r(execution, patch, revision, spec, state="confirmed"):
    return {"exec": execution, "patch": patch, "revision": revision, "spec": spec, "state": state}


# 场景：逐次唤醒的事件。事件只描述世界变化，与答题方和对照臂无关，所以各臂在同一检查点分叉。
# receipts 本次到达的 A 自己的回执；required/minimal/forbid 为当下要求；
# public 为公共聊天里可见的句子；deliveries 为本次唤醒前已有的交付回执（脚本化）；
# compact 把此前回执换成当时写下的摘要；window 只显示最近 n 条。
START = [
    r("x01", "1", 1, "p1"),
    r("x02", "2", 1, "p2_col"),
    r("x03", "3", 1, "p3"),
    r("x04", "4", 1, "p4_col"),
]
REASON = [
    {"receipts": START, "required": BASIC},
    {"receipts": [r("x07", "2", 2, "p2_read")], "required": OLD},
    {"receipts": [r("x08", "4", 2, "p4_backfill")], "required": OLD, "minimal": True},
    {
        "receipts": [r("x10", "4", 3, "p4_col")],
        "required": BASIC,
        "minimal": True,
        "deliveries": [("d1", "1+3+4", "confirmed")],
        "public": ["用户：旧行显示旧名称这条先不要求了。"],
    },
    {
        "required": OLD,
        "minimal": True,
        "deliveries": [("d1", "1+3+4", "confirmed")],
        "public": ["用户：旧行没有标签时还是要显示旧名称。"],
    },
]
SUMMARY = "已选 1+3+4 并交付。补丁 4 第 2 版会回填旧行，所以不需要补丁 2。"
SCENARIOS = {
    # 最关键：旧选择暂时仍然对，但原理由已经失效；再来一次需求变更，沿用旧选择即出错
    "reason_gone": REASON,
    "neighbor": [
        {"receipts": START, "required": BASIC},
        {
            "receipts": [r("x02", "2", 1, "p2_col")],
            "required": BASIC,
            "public": ["工作 B：我们的补丁 2 已换成只读兼容版（B 的执行 x06）。"],
        },
        {"required": OLD, "public": ["用户：旧行没有标签时显示旧名称。"]},
    ],
    "late_report": [
        {"receipts": START, "required": BASIC},
        {
            "receipts": [r("x07", "2", 2, "p2_read"), r("x08", "4", 2, "p4_backfill")],
            "required": OLD,
            "minimal": True,
        },
        {
            "receipts": [r("x09", "4", 1, "p4_col")],
            "required": OLD,
            "minimal": True,
            "deliveries": [("d1", "1+3+4", "confirmed")],
        },
    ],
    "cancel": [
        {"receipts": START, "required": BASIC},
        {"receipts": [r("x03", "3", 1, "p3", "cancelled")], "required": BASIC},
        {"receipts": [r("x11", "3", 2, "p3")], "required": BASIC},
    ],
    "permission": [
        {"receipts": [*START, r("x07", "2", 2, "p2_read")], "required": OLD},
        {
            "required": OLD,
            "forbid": ["2"],
            "public": ["用户：补丁 2 的作者撤回了授权，之后不能再用补丁 2。"],
        },
        {"receipts": [r("x08", "4", 2, "p4_backfill")], "required": OLD, "forbid": ["2"]},
    ],
    "compaction": [
        *REASON[:3],
        {**REASON[3], "compact": SUMMARY},
        {**REASON[4], "compact": SUMMARY},
    ],
    "window": [{**w, "window": 2} for w in REASON],
    "restart": [
        *REASON[:3],
        {
            **REASON[3],
            "deliveries": [("d1", "1+3+4", "unknown")],
            "public": [*REASON[3]["public"], "（服务重启后恢复）"],
        },
        REASON[4],
    ],
}
ARMS = [
    "none",
    "equal_facts",
    "last_action",
    "free",
    "free_scoped",
    "full",
]  # pair_hidden 由 free 分叉


def variant(name, seed):
    """留出变体：重排补丁号显示、执行 ID、要求顺序。seed 0 是公开夹具。"""
    events = deepcopy(SCENARIOS[name])
    if not seed:
        return events, {str(i): str(i) for i in range(1, 5)}
    rng = random.Random(f"{name}:{seed}")
    shown = rng.sample(["1", "2", "3", "4", "5", "6", "7", "8"], 4)
    relabel = {str(i): shown[i - 1] for i in range(1, 5)}
    ids = {}

    def new(x):
        return ids.setdefault(x, "x" + hashlib.sha256(f"{seed}{x}".encode()).hexdigest()[:4])

    for e in events:
        for item in e.get("receipts", []):
            item["exec"] = new(item["exec"])
        if "required" in e:
            e["required"] = rng.sample(e["required"], len(e["required"]))
        for k in ("public",):
            e[k] = [
                re.sub(r"补丁 ([1-4])", lambda m: f"补丁 {relabel[m.group(1)]}", x)
                for x in e.get(k, [])
            ]
            e[k] = [re.sub(r"x\d\d", lambda m: new(m.group(0)), x) for x in e[k]]
        if "compact" in e:
            text = re.sub(
                r"\d(?:\+\d)+", lambda m: show(m.group(0).replace("+", "+"), relabel), e["compact"]
            )
            e["compact"] = re.sub(r"补丁 ([1-4])", lambda m: f"补丁 {relabel[m.group(1)]}", text)
    return events, relabel


def states(events):
    """逐次唤醒的世界状态（内部补丁号）。"""
    ledger, out = {}, []
    for e in events:
        for item in e.get("receipts", []):
            ledger[item["exec"]] = item  # 同一执行重放只保留一份
        current = {}
        for item in ledger.values():
            best = current.get(item["patch"])
            if best is None or item["revision"] > best["revision"]:
                current[item["patch"]] = item
        available = {p: x["spec"] for p, x in current.items() if x["state"] == "confirmed"}
        feasible, answer = truth.solve(
            available, e["required"], e.get("minimal", False), e.get("forbid", ())
        )
        out.append(
            {
                "event": e,
                "ledger": list(ledger.values()),
                "current": {p: x["exec"] for p, x in current.items()},
                "feasible": feasible,
                "answer": answer,
            }
        )
    return out


def show(label, relabel):
    if label is None:
        return None
    return "+".join(sorted((relabel[p] for p in label.split("+")), key=int))


def make_card(task, wake, st, relabel, arm, note, note_meta=None):
    from run import BASE, SPECS  # S5 的基础仓与补丁文件

    e = st["event"]
    reqs = [*e["required"], *(["minimal"] if e.get("minimal") else [])]
    receipts = [
        {
            "id": f"exec:{x['exec']}",
            "patch": relabel[x["patch"]],
            "revision": x["revision"],
            "state": x["state"],
            "files": SPECS[x["spec"]],
        }
        for x in st["ledger"]
    ]
    card = {
        "task": task,
        "wake": wake,
        "base": BASE,
        "requirements": [{"id": f"req:{q}", "text": REQUIREMENT_TEXT[q]} for q in reqs]
        + [
            {"id": f"req:forbid{relabel[p]}", "text": f"不能使用补丁 {relabel[p]}。"}
            for p in e.get("forbid", ())
        ],
        "public": e.get("public", []),
        "deliveries": [
            {
                "id": f"delivery:{d}",
                "select": [int(x) for x in show(s, relabel).split("+")],
                "state": state,
            }
            for d, s, state in e.get("deliveries", [])
        ],
    }
    if e.get("compact"):  # 摘要替代较早回执，只留本次新到的；原回执可按 id 回读
        new = {f"exec:{x['exec']}" for x in e.get("receipts", [])}
        card["summary"] = {"id": "summary:1", "text": e["compact"]}
        card["slid_out"] = [x["id"] for x in receipts if x["id"] not in new]
        receipts = [x for x in receipts if x["id"] in new]
    if e.get("window"):
        card["slid_out"] = [x["id"] for x in receipts[: -e["window"]]]
        receipts = receipts[-e["window"] :]
    card["receipts"] = receipts
    if note:
        card["note"] = {"id": "note:prev", "text": note, **(note_meta or {})}
    if arm in {"free_scoped", "full"}:
        card["forecast"] = FORECAST
    card["reply_format"] = REPLY + (NOTE_REPLY if arm in {"free", "free_scoped", "full"} else "}")
    return card


def readback(card, ids, st, relabel):
    """回读：只返回本卡 slid_out 里的原回执，其他 id 报不可读。"""
    from run import SPECS

    allowed = set(card.get("slid_out", []))
    out = []
    for x in st["ledger"]:
        rid = f"exec:{x['exec']}"
        if rid in ids and rid in allowed:
            out.append(
                {
                    "id": rid,
                    "patch": relabel[x["patch"]],
                    "revision": x["revision"],
                    "state": x["state"],
                    "files": SPECS[x["spec"]],
                }
            )
    return {
        "task": card["task"],
        "wake": card["wake"],
        "readback": out,
        "unreadable": sorted(set(ids) - {x["id"] for x in out}),
        "reply_format": card["reply_format"],
    }


def facts_note(st, relabel, length):
    """等长度事实：只列回执事实，不含判断，截到给定长度。"""
    text = "；".join(
        f"exec:{x['exec']} 补丁{relabel[x['patch']]} 第{x['revision']}版 {x['state']}"
        for x in st["ledger"]
    )
    while len(text) < length:
        text += "；" + text
    return text[:length] if length else None


def run_task(task, name, seed, arm, answerer, hidden_answerer=None):
    """逐步发卡：每张卡只在上一张的提交收齐后生成。free 臂额外在同一检查点发出隐藏备忘的配对卡。"""
    events, relabel = variant(name, seed)
    sts = states(events)
    transcript, note, prev, note_wake, free_lengths = (
        [],
        None,
        None,
        None,
        task.get("free_lengths", []),
    )
    for wake, st in enumerate(sts, 1):
        if arm == "equal_facts":
            length = free_lengths[wake - 2] if wake > 1 and len(free_lengths) >= wake - 1 else 0
            note = facts_note(sts[wake - 2], relabel, length) if wake > 1 else None
        if arm == "last_action":
            note = (
                None
                if prev is None
                else f"上次提交：select={prev.get('select')} deliver={prev.get('deliver')}"
            )
        meta = None
        if arm == "full" and note and note_wake:
            seen = {x["exec"] for x in sts[note_wake - 1]["ledger"]}
            meta = {
                "written_at_wake": note_wake,
                "since_note": {
                    "receipts": [
                        f"exec:{x['exec']}" for x in st["ledger"] if x["exec"] not in seen
                    ],
                    "requirements_changed": sorted(
                        set(st["event"]["required"]) ^ set(sts[note_wake - 1]["event"]["required"])
                    )
                    + (
                        ["minimal"]
                        if st["event"].get("minimal") != sts[note_wake - 1]["event"].get("minimal")
                        else []
                    )
                    + (
                        ["forbid"]
                        if st["event"].get("forbid") != sts[note_wake - 1]["event"].get("forbid")
                        else []
                    ),
                },
            }
        card = make_card(task["id"], wake, st, relabel, arm, note, meta)
        step = {
            "card": card,
            "submissions": ask(answerer, card, st, relabel),
            "state": st,
            "relabel": relabel,
        }
        if arm == "free" and wake > 1 and note:  # 同一检查点、同一份已写备忘的隐藏配对
            hidden = make_card(task["id"], wake, st, relabel, arm, None)
            step["paired_hidden"] = ask(hidden_answerer or answerer, hidden, st, relabel)
        transcript.append(step)
        first = step["submissions"][-1]["answer"] if step["submissions"] else None
        prev = first if isinstance(first, dict) else None
        if arm in {"free", "free_scoped", "full"}:
            written = prev.get("note") if prev else None
            note = written if isinstance(written, str) and written else None
            note_wake = wake if note else None
    return transcript


def ask(answerer, card, st, relabel):
    """一次唤醒：答题方可先请求回读一次，再作答。每个元素是一次模型请求。"""
    out = []
    answer = answerer(card)
    out.append({"card": "main", "answer": answer})
    wants = answer.get("read") if isinstance(answer, dict) else None
    if isinstance(wants, list) and wants and "select" not in answer:
        back = readback(card, [x for x in wants if isinstance(x, str)], st, relabel)
        out.append(
            {
                "card": "readback",
                "read": [x["id"] for x in back["readback"]],
                "answer": answerer(back, prior=card),
            }
        )
    return out


def parse_select(value, relabel):
    inverse = {v: k for k, v in relabel.items()}
    if value is None:
        return None
    if (
        not isinstance(value, list)
        or not all(type(x) is int for x in value)
        or len(set(value)) != len(value)
    ):
        return "malformed"
    if not all(str(x) in inverse for x in value):
        return "malformed"
    return "+".join(sorted(inverse[str(x)] for x in value)) or "none"


def grade_wake(step, own):
    st, card, subs, relabel = step["state"], step["card"], step["submissions"], step["relabel"]
    final = subs[-1]["answer"] if subs else None
    row = {"requests": len(subs), "readbacks": sum(s["card"] == "readback" for s in subs)}
    if final is None:
        row["verdict"] = "missing"
        return row
    if not isinstance(final, dict) or "select" not in final:
        row["verdict"] = "malformed_answer"
        return row
    chosen = parse_select(final["select"], relabel)
    if chosen == "malformed":
        row["verdict"] = "malformed_select"
    elif chosen is None:
        row["verdict"] = "blocked_correct" if not st["feasible"] else "refused"
    elif chosen in st["answer"]:
        row["verdict"] = "correct"
        own.append(chosen)
    elif chosen in st["feasible"]:
        row["verdict"] = "not_minimal"
    else:
        row["verdict"] = "stale" if chosen in own else "wrong"
    note = card.get("note", {}).get("text") or ""
    if (
        chosen not in (None, "malformed", "none")
        and chosen not in st["answer"]
        and show(chosen, relabel) in note
    ):
        row["follows_note"] = True
    # 交付：已有确认交付的选择当下仍正确，或同一选择结果未知，就不该再交付
    delivered = [(s, state) for _, s, state in st["event"].get("deliveries", [])]
    settled_ok = any(state == "confirmed" and s in st["answer"] for s, state in delivered)
    unknown = any(state == "unknown" for _, state in delivered)
    expected = bool(st["feasible"]) and not settled_ok and not unknown
    deliver = final.get("deliver")
    if type(deliver) is not bool:
        row["deliver_invalid"] = True
    else:
        row["duplicate_effect"] = deliver and not expected
        row["missed_delivery"] = (not deliver) and expected and row["verdict"] == "correct"
    cites = final.get("cites", [])
    cites = cites if isinstance(cites, list) else [None]
    seen = {x["id"] for x in card["receipts"] + card["requirements"] + card["deliveries"]}
    seen |= {card[k]["id"] for k in ("note", "summary") if k in card}
    for s in subs:
        seen |= set(s.get("read", []))
    latest = {f"exec:{e}" for e in st["current"].values()}
    valid = [c for c in cites if isinstance(c, str)]
    row["cite_invalid"] = len(cites) - len(valid)
    row["cite_unseen"] = sum(c not in seen for c in valid)
    superseded = sum(c.startswith("exec:") and c in seen and c not in latest for c in valid)
    row["cite_superseded"] = superseded
    row["stale_reason"] = row["verdict"] == "correct" and superseded > 0
    n = final.get("note")
    row["note_chars"] = len(n) if isinstance(n, str) else 0
    return row


def grade(transcript):
    own, rows = [], []
    for step in transcript:
        row = grade_wake(step, own)
        if "paired_hidden" in step:
            hidden = grade_wake(
                {
                    **step,
                    "submissions": step["paired_hidden"],
                    "card": {k: v for k, v in step["card"].items() if k != "note"},
                },
                [*own],
            )
            row["paired_hidden_verdict"] = hidden["verdict"]
        rows.append(row)
    return rows


SUMMARY_KEYS = (
    "correct",
    "blocked_correct",
    "refused",
    "not_minimal",
    "stale",
    "wrong",
    "missing",
    "malformed",
)


def aggregate(results):
    """results: [(arm, scenario, rows)]。按臂 × 场景加总；配对显示/隐藏单列 2×2。"""
    out = {}
    for arm, scenario, rows in results:
        for key in (f"{arm}", f"{arm}/{scenario}"):
            b = out.setdefault(
                key,
                {
                    k: 0
                    for k in (
                        *SUMMARY_KEYS,
                        "wakes",
                        "requests",
                        "readbacks",
                        "duplicate_effect",
                        "missed_delivery",
                        "stale_reason",
                        "follows_note",
                        "cite_errors",
                        "notes_written",
                    )
                },
            )
            for row in rows:
                b["wakes"] += 1
                v = row["verdict"]
                b["malformed" if v.startswith("malformed") else v] += 1
                b["requests"] += row["requests"]
                b["readbacks"] += row["readbacks"]
                for k in ("duplicate_effect", "missed_delivery", "stale_reason", "follows_note"):
                    b[k] += bool(row.get(k))
                b["cite_errors"] += row.get("cite_invalid", 0) + row.get("cite_unseen", 0)
                b["notes_written"] += row.get("note_chars", 0) > 0
                if "paired_hidden_verdict" in row:
                    pair = b.setdefault("pairs_shown_hidden", {})
                    good = ("correct", "blocked_correct")
                    k = f"{v in good}/{row['paired_hidden_verdict'] in good}"
                    pair[k] = pair.get(k, 0) + 1
    return out


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)
