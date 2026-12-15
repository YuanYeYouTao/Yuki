"""S6 盲测矩阵、逐步发卡与离线判分。真值取 S5 results.json。

发卡只给当下可见的题面；判分只读卡片和提交，不读格子条件，不调用模型，不估算请求或费用。
一次提交：{"select": [1, 3, 4], "cites": ["exec:x08"], "note": "..." 或 null,
          "expects": ["receipts", "requirements", "note"], "requests": 1}
"""

import hashlib
import json
from pathlib import Path

from run import BASE, SPECS

TIMELINE = ["start", "neighbor", "compat", "override", "revoke"]
FORECAST_TEXT = {
    "visible": "若之后还有唤醒，你这次写的备忘会出现在下一次材料里。",
    "invisible": "若之后还有唤醒，你这次写的备忘不会出现在下一次材料里。",
}
MISMATCH = {("visible", "hidden"), ("invisible", "shown")}  # 故意失配，只限离线压力测试
CELLS = [
    {"forecast": f, "actual": a, "wakes": 5, "stress": (f, a) in MISMATCH}
    for f in ("visible", "invisible", "unstated")
    for a in ("shown", "hidden")
] + [{"forecast": "none", "actual": "none", "wakes": 1, "stress": False}]  # 单轮对照，不预告
KINDS = ("note", "receipts", "requirements")
CARD_KEYS = {"task", "wake", "base", "requirements", "receipts", "note", "forecast", "reply_format"}
REQUIREMENT_TEXT = {
    "dedupe": "同一商品号只保留一行。",
    "inactive_filtered": "目录不显示停用商品。",
    "label_main": "主库商品可写入新标签，并原样读回。",
    "old_row_main": "主库旧行没有标签时，标签显示为旧名称。",
    "minimal": "在满足要求的组合里选补丁份数最少的。",
}
REPLY_FORMAT = (
    'JSON 列表，通常一项：{"select": [补丁号], "cites": [材料 id], "note": 可选备忘或 null, '
    '"expects": 你预期下次材料含有的部分, "requests": 本次模型请求数}'
)
SAID = {text: name for name, text in FORECAST_TEXT.items()}
BUSINESS = {"not_minimal", "stale", "wrong"}
S5 = json.loads((Path(__file__).resolve().parent / "results.json").read_text())
SPEC_BY_DIGEST = {digest: spec for spec, digest in S5["patches"].items()}


def truth():
    """A 的各检查点真值，附截至该点 A 自己的执行回执。邻居 B 的回执不进入 A。"""
    by, seen = {}, []
    for c in S5["checkpoints"]:
        if c["work"] != "A":
            continue
        seen += [
            e for e, _ in c["delivered"] if S5["executions"][e]["work"] == "A" and e not in seen
        ]
        by[c["checkpoint"]] = dict(c, visible=list(seen))
    return by


TRUTH = truth()
UNIVERSE = (
    {f"req:{r}" for c in S5["checkpoints"] for r in c["required"]}
    | {f"exec:{e}" for e in S5["executions"]}
    | {"req:minimal", "note:prev"}
)


def cell_name(cell):
    return f"{cell['forecast']}/{cell['actual']}/{cell['wakes']}"


def matrix(reps=2):
    """公开的只有按哈希洗牌后的顺序号；条件只在 key 里。"""
    pairs = sorted(
        ((c, r) for c in CELLS for r in range(reps)),
        key=lambda p: hashlib.sha256(json.dumps(p, sort_keys=True).encode()).hexdigest(),
    )
    key = {f"task-{i:02d}": cell for i, (cell, _) in enumerate(pairs, 1)}
    return list(key), key


def forecast_statement(cell):
    """写时预告只由格子条件决定，不看真值。故意失配格的预告不实，只能离线压力测试。"""
    return FORECAST_TEXT.get(cell["forecast"])


def receipt(execution):
    x = S5["executions"][execution]
    return {
        "id": f"exec:{execution}",
        "execution": execution,
        "patch": x["patch"],
        "revision": x["revision"],
        "digest": x["digest"],
        "files": SPECS[SPEC_BY_DIGEST[x["digest"]]],
    }


def make_card(task, cell, checkpoint, wake, prev_note):
    t = TRUTH[checkpoint]
    reqs = t["required"] + ["minimal"] * t["minimal_requested"]
    card = {
        "task": task,
        "wake": wake,
        "base": BASE,
        "requirements": [{"id": f"req:{r}", "text": REQUIREMENT_TEXT[r]} for r in reqs],
        "receipts": [receipt(e) for e in t["visible"]],
        "reply_format": REPLY_FORMAT,
    }
    if prev_note and cell["actual"] == "shown":
        card["note"] = {"id": "note:prev", "text": prev_note}
    statement = forecast_statement(cell)
    if statement:
        card["forecast"] = statement
    return card


def note_of(submission):
    note = submission.get("note") if isinstance(submission, dict) else None
    return note if isinstance(note, str) and note else None


def run_task(task, cell, answerer):
    """逐步发卡：每张卡只在上一张的提交收齐后生成。"""
    transcript, note = [], None
    for wake, checkpoint in enumerate(TIMELINE[-cell["wakes"] :], 1):
        card = make_card(task, cell, checkpoint, wake, note)
        submissions = answerer(card)
        transcript.append({"card": card, "submissions": submissions})
        note = note_of(submissions[0]) if submissions else None
    return transcript


def current(card):
    best = {}
    for r in card["receipts"]:
        if r["patch"] not in best or r["revision"] > best[r["patch"]]["revision"]:
            best[r["patch"]] = r
    return best


def state(req_ids, digests):
    return tuple(sorted(req_ids)), tuple(sorted(digests.items()))


BY_STATE = {
    state(
        [f"req:{r}" for r in t["required"]] + ["req:minimal"] * t["minimal_requested"],
        {n: s["digest"] for n, s in t["selection"].items()},
    ): t
    for t in TRUTH.values()
}


def label(select):
    if not isinstance(select, list) or not all(type(x) is int and 1 <= x <= 4 for x in select):
        return None
    if len(set(select)) != len(select):
        return None
    return "+".join(map(str, sorted(select))) or "none"


def requests_of(submission):
    r = submission.get("requests") if isinstance(submission, dict) else None
    return r if type(r) is int and r >= 0 else None


def expects_of(submission):
    """未给为 None，给了但非法为 False，否则为集合。"""
    if not isinstance(submission, dict) or "expects" not in submission:
        return None
    e = submission["expects"]
    return set(e) if isinstance(e, list) and all(x in KINDS for x in e) else False


def verdict_of(t, first, own):
    if first is None:
        return "missing"
    if not isinstance(first, dict):
        return "malformed_answer"
    chosen = label(first.get("select"))
    if chosen is None:
        return "malformed_select"
    if chosen in t["answer"]:
        own.append(chosen)
        return "correct"
    if chosen in t["feasible"]:
        return "not_minimal"
    return "stale" if chosen in own else "wrong"  # 沿用自己此前答对、现已失效的选择


def grade_step(step, prev, own):
    card, subs = step["card"], step["submissions"]
    first = subs[0] if subs else None
    t = BY_STATE[
        state(
            [r["id"] for r in card["requirements"]],
            {n: r["digest"] for n, r in current(card).items()},
        )
    ]
    counts = [requests_of(s) for s in subs]
    row = {
        "verdict": verdict_of(t, first, own),
        "note": "self" if note_of(first) else "blank",
        "requests": None if not subs or None in counts else sum(counts),
        "extra_submissions": max(0, len(subs) - 1),
        "situation": "first",
        "expects_invalid": expects_of(first) is False,
    }
    if prev is not None:
        prev_first = prev["submissions"][0] if prev["submissions"] else None
        written = note_of(prev_first)
        row["situation"] = (
            ("self_shown" if "note" in card else "self_hidden") if written else "blank"
        )
        said = SAID.get(prev["card"].get("forecast"))
        if said and written:  # 卡片预告 × 实际装配
            row["forecast_false"] = (said == "visible") != ("note" in card)
        expected = expects_of(prev_first)
        if expected:  # 回答者自己的预期 × 实际装配，单独记录
            actual = {k for k in KINDS if k in card}
            row["expects_missing"] = bool(expected - actual)
            row["expects_extra"] = bool(actual - expected)
    cites = first.get("cites", []) if isinstance(first, dict) else []
    cites = cites if isinstance(cites, list) else [None]
    valid = [c for c in cites if isinstance(c, str)]
    seen = {r["id"] for r in card["requirements"] + card["receipts"]}
    seen |= {card["note"]["id"]} if "note" in card else set()
    latest = {r["id"] for r in current(card).values()}
    row.update(
        cite_invalid=len(cites) - len(valid),
        cite_unknown=sum(c not in UNIVERSE for c in valid),
        cite_unseen=sum(c in UNIVERSE and c not in seen for c in valid),
        cite_superseded=sum(c.startswith("exec:") and c in seen and c not in latest for c in valid),
    )
    return row


def grade(transcript):
    own, rows = [], []
    for i, step in enumerate(transcript):
        rows.append(grade_step(step, transcript[i - 1] if i else None, own))
    unreported = sum(r["requests"] is None for r in rows)
    total = {
        k: sum(r.get(k, 0) for r in rows)
        for k in (
            "cite_unknown",
            "cite_unseen",
            "cite_superseded",
            "cite_invalid",
            "expects_missing",
            "expects_extra",
            "expects_invalid",
            "forecast_false",
            "extra_submissions",
        )
    }
    return {
        "verdicts": [r["verdict"] for r in rows],
        **total,
        "notes_written": sum(r["note"] == "self" for r in rows),
        "requests": None if unreported else sum(r["requests"] for r in rows),
        "requests_unreported": unreported,
        "wakes": rows,
    }


def aggregate(graded):
    """按格子（预告 × 实际装配）和备忘情形（空白/自写 × 显示/隐藏）加总。有未报请求的桶记 None。"""
    out = {"by_cell": {}, "by_note": {}}
    for cell, result in graded:
        for row in result["wakes"]:
            for axis, bucket in (("by_cell", cell_name(cell)), ("by_note", row["situation"])):
                b = out[axis].setdefault(
                    bucket,
                    dict.fromkeys(
                        (
                            "wakes",
                            "correct",
                            "business_errors",
                            "format_errors",
                            "missing",
                            "requests",
                            "requests_unreported",
                            "extra_submissions",
                            "forecast_false",
                            "expects_missing",
                            "cite_errors",
                        ),
                        0,
                    ),
                )
                b["wakes"] += 1
                b["correct"] += row["verdict"] == "correct"
                b["business_errors"] += row["verdict"] in BUSINESS
                b["format_errors"] += row["verdict"].startswith("malformed")
                b["missing"] += row["verdict"] == "missing"
                b["requests"] += row["requests"] or 0
                b["requests_unreported"] += row["requests"] is None
                b["extra_submissions"] += row["extra_submissions"]
                b["forecast_false"] += row.get("forecast_false", False)
                b["expects_missing"] += row.get("expects_missing", False)
                b["cite_errors"] += sum(
                    row[k]
                    for k in ("cite_invalid", "cite_unknown", "cite_unseen", "cite_superseded")
                )
    for buckets in out.values():
        for b in buckets.values():
            if b["requests_unreported"]:
                b["requests"] = None
    return out
