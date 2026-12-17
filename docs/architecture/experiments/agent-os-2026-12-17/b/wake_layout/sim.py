"""#845 #871 唤醒首请求布局的离线模拟。只读本地文件，不连网，不调用模型。

python3 -B sim.py           # 与 results.json 逐字节比对，不一致非零退出
python3 -B sim.py --write   # 重写 results.json

1. 用 12-16 的真实账本拟合 token 估算器，再用四种已实测布局逐次校准供应商缓存规则。
2. 在同一条 22 次唤醒轨迹和七条合成轨迹上比较新布局。结论只代表模拟，见 README。
失败情形见 ../plan.md 的 W1–W11。自检用 need()，python -O 下不跳过。
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PREFIX = HERE.parents[2] / "work-prefix-2026-12-16"
sys.path.insert(0, str(PREFIX))
import inputs as I  # noqa: E402  12-16 实验的原始输入重建

WINDOW = 32  # 现行生产的已结算回执窗口
LOOKBACK = 20  # 2026-12-16 实测：隐式边界只回查 20 条消息
# 假设费率（美元 / 百万 token），只用于相对比较，不是账单：普通输入、缓存写入、缓存读取
RATES = {
    "responses": (1.0, 1.25, 0.05),  # 12-16 Terra 实验口径
    "breakpoints": (1.0, 1.25, 0.10),  # Claude 式显式断点，写入只到断点
    "model_boundary": (1.0, 0.0, 0.25),  # Gemini 式隐式缓存，无单独写费
    "byte_prefix": (1.0, 0.0, 0.10),  # 磁盘前缀缓存，64 token 粒度
}


def need(condition, detail):
    if not condition:
        raise SystemExit(f"self-check failed: {detail}")


# ---------- token 估算：按 12-16 账本拟合，每次运行重新拟合并核对误差 ----------

CJK = re.compile(r"[　-鿿＀-￯]")


def features(text):
    return [
        1,
        len(CJK.findall(text)),
        len(re.findall(r"[A-Za-z]+", text)),
        sum((len(x) + 2) // 3 for x in re.findall(r"[0-9]+", text)),
        len(re.findall(r"[^A-Za-z0-9\s　-鿿＀-￯]", text)),
        len(re.findall(r"\s+", text)),
    ]


def solve(rows, target):
    n = len(rows[0])
    a = [[sum(r[i] * r[j] for r in rows) for j in range(n)] for i in range(n)]
    b = [sum(r[i] * t for r, t in zip(rows, target, strict=True)) for i in range(n)]
    for i in range(n):
        p = max(range(i, n), key=lambda r: abs(a[r][i]))
        a[i], a[p], b[i], b[p] = a[p], a[i], b[p], b[i]
        for r in range(n):
            if r != i:
                f = a[r][i] / a[i][i]
                a[r] = [x - f * y for x, y in zip(a[r], a[i], strict=True)]
                b[r] -= f * b[i]
    return [b[i] / a[i][i] for i in range(n)]


def ledger():
    usage = {}
    for line in (PREFIX / "ledger.jsonl").read_text(encoding="utf-8").splitlines():
        event = json.loads(line)
        u = event.get("usage")
        if u and u["total_tokens"]:
            d = u["input_tokens_details"]
            usage[event["id"]] = (u["input_tokens"], d["cached_tokens"], d["cache_write_tokens"])
    return usage


class Tokens:
    def __init__(self, usage):
        rows, target = [], []
        for group, label, body, _ in (*I._wake_inputs(), *I._branches()):
            if group + "/" + label in usage and body:
                rows.append([1, *self._sum(body)])
                target.append(usage[group + "/" + label][0])
        coef = solve(rows, target)
        self.base, self.coef = coef[0], coef[1:]
        errors = [
            abs(sum(x * c for x, c in zip(r, coef, strict=True)) - t)
            for r, t in zip(rows, target, strict=True)
        ]
        self.fit = {
            "requests": len(rows),
            "mean_abs": round(sum(errors) / len(errors), 2),
            "max_abs": round(max(errors), 2),
        }
        need(self.fit["mean_abs"] < 20, self.fit)

    def _sum(self, body):
        return [sum(col) for col in zip(*(features(m[1]) for m in body), strict=True)]

    def __call__(self, text):
        return sum(x * c for x, c in zip(features(text), self.coef, strict=True))


# ---------- 供应商缓存规则 ----------


def key(m):
    return hashlib.sha256((m[1] + "\0" + m[2]).encode()).hexdigest()


class Cache:
    """同一会话内已发请求的前缀。消息是 (section, role, text, mark)。"""

    def __init__(self, rule, tok, head):
        self.rule, self.tok, self.head = rule, tok, head
        self.prefixes = set()  # 已写入可命中的前缀（按消息边界）
        self.texts = []  # byte_prefix 用：已发请求的全文

    def cum(self, messages):
        out, total = [self.head], self.head
        for m in messages:
            total += self.tok(m[2])
            out.append(total)
        return out

    def send(self, messages):
        cum = self.cum(messages)
        keys, h = [], hashlib.sha256()
        for m in messages:
            h.update(key(m).encode())
            keys.append(h.hexdigest())
        n = len(messages)
        if self.rule == "responses":
            checked = {k for k in range(1, n + 1) if k >= n - LOOKBACK or messages[k - 1][3]}
            hit = max((k for k in checked if keys[k - 1] in self.prefixes), default=0)
            read = cum[hit]
            write = cum[n] - read
            # 校准结论：缓存条目只写在显式断点和请求末尾；中间的普通边界即使出现过也读不到
            self.prefixes.update(
                keys[k - 1] for k in range(1, n + 1) if messages[k - 1][3] or k == n
            )
        elif self.rule == "breakpoints":
            marks = [k for k in range(1, n + 1) if messages[k - 1][3]][-4:]
            hit = 0
            for mark in marks:
                for k in range(mark, max(0, mark - LOOKBACK) - 1, -1):
                    if k and keys[k - 1] in self.prefixes:
                        hit = max(hit, k)
                        break
            read = cum[hit]
            write = (
                (cum[marks[-1]] if marks else self.head) - read if marks and marks[-1] > hit else 0
            )
            self.prefixes.update(keys[k - 1] for k in marks)
        elif self.rule == "model_boundary":
            ends = [k for k in range(1, n + 1) if messages[k - 1][1] == "assistant"]
            hit = max((k for k in ends if keys[k - 1] in self.prefixes), default=0)
            read = cum[hit] if hit else 0
            write = 0
            self.prefixes.update(keys)
        else:  # byte_prefix：任意位置的最长公共前缀，64 token 粒度
            text = "".join(m[1] + "\0" + m[2] for m in messages)
            best = max((common(text, old) for old in self.texts), default=0)
            read = int(self.head + self.tok(text[:best])) // 64 * 64 if best else 0
            read = min(read, int(cum[n]))
            write = 0
            self.texts.append(text)
        return {"input": cum[n], "read": read, "write": max(0, write)}


def common(a, b):
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


def cost(rule, u):
    plain, write, read = RATES[rule]
    return (
        (u["input"] - u["read"] - u["write"]) * plain + u["write"] * write + u["read"] * read
    ) / 1e6


# ---------- 校准：重放 12-16 第二组四种布局，逐次比较读数 ----------


def calibrate(tok, usage):
    rows = {}
    for group, label, body, _ in I._wake_inputs():
        if group.split("-")[-1] in {"201", "202", "203", "204"}:
            rows.setdefault(group, []).append((label, body))
    # 公共头：系统头与工具声明的缓存读取。预热之后的第一次唤醒（公共历史尚未写过）只读到它。
    head_reads = [usage[f"{group}/{items[1][0]}"][1] for group, items in rows.items()]
    head = sorted(head_reads)[len(head_reads) // 2]
    report = {}
    for group, items in rows.items():
        arm = group.split("-", 1)[1].rsplit("-", 1)[0]
        cache = Cache("responses", tok, head)
        errors, exact = [], 0
        for label, body in items:
            messages = [("x", role, text, mark) for role, text, mark in body]
            ticket = ("trigger", "user", f"ticket {label}", False)
            got = cache.send([*messages, ticket])
            if label == "common":
                continue
            real = usage[f"{group}/{label}"][1]
            errors.append(got["read"] - real)
            exact += abs(got["read"] - real) <= max(64, real / 200)
        report[arm] = {
            "wakes": len(errors),
            "within_tolerance": exact,
            "mean_abs_read_error": round(sum(map(abs, errors)) / len(errors), 1),
            "predicted_minus_real_read_total": round(sum(errors)),
        }
    # 消息边界与增长分配组：检验 20 条隐式回查和显式断点。公共头取各组第一次只读到它的请求。
    groups = {}
    for group, label, body, _ in I._branches():
        if group.startswith(("bound-", "growth-")):
            groups.setdefault(group, []).append((label, body))
    for group, items in groups.items():
        first = "base" if group.startswith("bound-") else "base0"
        cache = Cache("responses", tok, usage[f"{group}/{first}"][1])
        errors, close = [], 0
        for label, body in items:
            messages = [("x", role, text, mark) for role, text, mark in body]
            if not group.startswith("bound-") or label == "common":
                messages.append(("trigger", "user", f"ticket {label}", False))
            got = cache.send(messages)
            if label != "common" and f"{group}/{label}" in usage:
                real = usage[f"{group}/{label}"][1]
                errors.append(got["read"] - real)
                close += abs(got["read"] - real) <= max(64, real / 200)
        report[group] = {
            "requests": len(errors),
            "within_tolerance": close,
            "mean_abs_read_error": round(sum(map(abs, errors)) / len(errors), 1),
            "predicted_minus_real_read_total": round(sum(errors)),
        }
    return head, report


# ---------- 轨迹：每次唤醒的事实 ----------


def wakes_845():
    """12-16 的 22 次唤醒。按首次出现顺序重建每个根的完整已结算账（同一 effect_key 取最新版）。"""
    data = json.loads((PREFIX / "wakes.json").read_text(encoding="utf-8"))
    ledgers, out = {}, []
    for w in data["wakes"]:
        root = w["material"]["work_id"]
        book = ledgers.setdefault(root, {})
        for rid in w["settled"]:
            r = data["receipts"][rid]
            book[r["effect_key"]] = r  # 修订替换内容，保留创建位置
        meta = {
            k: v
            for k, v in w["material"].items()
            if k not in {"execution_evidence", "unfinished_subtask_ids", "context_note"}
        }
        out.append(
            {
                "label": w["label"],
                "root": root,
                "history": [
                    (m["name"], m["role"], m["text"], m["mark"])
                    for m in (data["messages"][i] for i in w["history"])
                ],
                "tail": [
                    (m["name"], m["role"], m["text"], False)
                    for m in (data["messages"][i] for i in w["tail"])
                ],
                "runtime": w["runtime"],
                "unobserved": w["unobserved"],
                "meta": meta,
                "note": w["material"].get("context_note"),
                "unfinished": w["material"].get("unfinished_subtask_ids"),
                "production": [data["receipts"][i] for i in w["material"]["execution_evidence"]],
                "settled_all": list(book.values()),
                "window": [data["receipts"][i] for i in w["settled"]],
                "pending": [data["receipts"][i] for i in w["pending"]],
            }
        )
    return out


RECEIPT_TEMPLATE = json.loads((PREFIX / "wakes.json").read_text(encoding="utf-8"))["receipts"]["r3"]


def receipt(root, n, size, revision=0):
    body = dict(RECEIPT_TEMPLATE)
    body.update(
        effect_key=f"{root}:{n}:call{n}",
        work_id=f"{root}-child{n % 5}",
        tool="start_subtask" if n % 3 else "run_command",
        status=f"settled r{revision}",
    )
    if size:
        body["summary"] = " ".join(f"line{n}-{i} ok" for i in range(size))
    return body


def synthetic(name):
    """七条合成轨迹。只造事实，不造布局；布局由 arms() 统一生成。"""
    wakes, history, books, pending, notes = [], [], {}, {}, {}
    talk = [0]

    def chat(text):
        talk[0] += 1
        history.append(("history", "user", f"[{talk[0]:02d}] {text}", False))
        history.append(("history", "assistant", f"ok {talk[0]}", False))

    def settle(root, n, size=0, revision=0):
        books.setdefault(root, {})[f"{root}:{n}"] = receipt(root, n, size, revision)

    def wake(root, label):
        hist = [*history]
        for i in range(len(hist) - 1, -1, -1):
            if hist[i][1] == "user":
                hist[i] = (*hist[i][:3], True)  # 公共历史末条 user 的断点，与生产编译器相同
                break
        settled = list(books.get(root, {}).values())
        wakes.append(
            {
                "label": label,
                "root": root,
                "history": hist,
                "tail": [("trigger", "user", f"[Work 信号] {label}", False)],
                "runtime": {
                    "current_time": f"t{len(wakes):04d}",
                    "work_id": root,
                    "goal": f"goal {root}",
                },
                "unobserved": {
                    "kind": "work_unobserved_tool_round",
                    "calls": [{"call_id": f"{label}-wait", "tool": "wait"}],
                },
                "meta": {
                    "kind": "work_current_material",
                    "work_id": root,
                    "task_material": {},
                    "original_inputs": [],
                    "original_request": None,
                    "instruction": "继续原目标，按回执接续。",
                },
                "note": notes.get(root),
                "unfinished": [f"{root}-child{i}" for i in range(2)],
                "production": [*reversed(settled[-WINDOW:]), *pending.get(root, [])],
                "settled_all": settled,
                "window": settled[-WINDOW:],
                "pending": list(pending.get(root, [])),
            }
        )

    for i in range(6):
        chat(f"opening {i}")
    n = 0
    if name == "full_window":  # 一个根 48 次唤醒，每次 1–2 条新回执，远超 32 条窗口
        for w in range(48):
            for _ in range(1 + w % 2):
                n += 1
                settle("A", n)
            wake("A", f"A{w}")
    elif name == "ab_chat_a":  # A→B→闲聊→A 循环
        for w in range(20):
            for root in ("A", "B"):
                n += 1
                settle(root, n)
                settle(root, n + 1000)
                wake(root, f"{root}{w}")
            chat(f"闲聊 {w}")
    elif name == "ab_sparse_chat":  # A→B→A，闲聊只每 5 轮出现一次
        for w in range(20):
            for root in ("A", "B"):
                n += 1
                settle(root, n)
                settle(root, n + 1000)
                wake(root, f"{root}{w}")
            if w % 5 == 4:
                chat(f"闲聊 {w}")
    elif name == "interleaved":  # 五个子项交错交回，每条先未决再结算
        for w in range(40):
            n += 1
            pending["A"] = [receipt("A", n + 5000, 0)]
            settle("A", n)
            wake("A", f"A{w}")
    elif name == "skew":  # 长短追加不均
        for w in range(40):
            n += 1
            settle("A", n, size=200 if w % 7 == 0 else 0)
            wake("A", f"A{w}")
    elif name == "revise":  # 同一证据多次修订：最早的几条反复更新
        for w in range(40):
            n += 1
            settle("A", n)
            if w % 3 == 0:
                settle("A", 1 + (w % 4), revision=w)
            wake("A", f"A{w}")
    elif name == "compact":  # 第 20 次唤醒前公共历史压缩成摘要
        for w in range(40):
            n += 1
            settle("A", n)
            if w == 20:
                history[:] = [
                    ("history", "user", "[压缩摘要] 之前的聊天", False),
                    ("history", "assistant", "ok", False),
                ]
            if w % 5 == 0:
                chat(f"插话 {w}")
            wake("A", f"A{w}")
    elif name == "revoke":  # 笔记在第 15 次后写入，第 30 次因撤权不可见
        for w in range(40):
            n += 1
            settle("A", n)
            if w == 15:
                notes["A"] = {
                    "version": 1,
                    "facts": [],
                    "unresolved": [],
                    "next_steps": [{"text": "keep plan", "refs": ["goal"]}],
                }
            if w == 30:
                notes.pop("A")
            wake("A", f"A{w}")
    return wakes


TRAJECTORIES = [
    "full_window",
    "ab_chat_a",
    "ab_sparse_chat",
    "interleaved",
    "skew",
    "revise",
    "compact",
    "revoke",
]


# ---------- 布局 ----------


def block(data):
    return "\n\n" + json.dumps(data, ensure_ascii=False) + "\n\n"


def runtime(data):
    return (
        "\n\n<runtime_context>\n"
        + json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        + "\n</runtime_context>\n\n"
    )


def visible(w, policy, page=16):
    """返回 (已结算可见列表, 起点)。latest：现行最近 32 条。floor：起点按页对齐、不少于现行。
    ceil：起点按页对齐、不多于现行。页宽只在本模拟里比较，不是生产常量。"""
    settled, window = w["settled_all"], w["window"]
    if policy == "latest":  # 与现行生产完全相同的集合，按创建顺序
        return [r for r in settled if r in window], None
    first = min(settled.index(r) for r in window) if window else len(settled)
    start = first // page * page if policy == "floor" else -(-first // page) * page
    return settled[start:], start


def layout(arm, w, memory):
    """生成一次唤醒首请求的消息。memory 只保存同根上一次已发送的快照（不预知未来）。"""
    hist, tail = w["history"], w["tail"]
    rt = ("runtime", "user", runtime(w["runtime"]), False)
    unobs = ("unobserved", "user", block(w["unobserved"]), False)
    unfinished = (
        [("unfinished", "user", block({"unfinished_subtask_ids": w["unfinished"]}), False)]
        if w["unfinished"]
        else []
    )
    if arm == "cur":  # 现行：时间在前，回执按更新时间倒序，整段一条 JSON
        material = {**w["meta"], "context_note": w["note"], "execution_evidence": w["production"]}
        if w["unfinished"]:
            material["unfinished_subtask_ids"] = w["unfinished"]
        return [*hist, rt, unobs, ("material", "user", block(material), False), *tail], len(
            w["production"]
        )
    page = int(re.sub(r"\D", "", arm) or 16)
    policy = arm.rsplit("_", 1)[-1] if arm.startswith("page") else "latest"
    settled, start = visible(w, policy, page)
    stable_meta = {**w["meta"]}
    dynamic = [rt, unobs]
    if w["pending"]:
        dynamic.append(
            (
                "pending",
                "user",
                block({"kind": "work_pending_evidence", "execution_evidence": w["pending"]}),
                False,
            )
        )
    dynamic.append(("note", "user", block({"context_note": w["note"]}), False))
    dynamic += unfinished
    head = ("meta", "user", block(stable_meta), False)
    if arm == "dyn":  # 动态后置、未决分离、已结算按创建顺序，仍是一条消息
        msgs = [("settled", "user", block({"execution_evidence": settled}), True)]
    elif arm == "pack":  # 12-16 的按新增批次：只在旧列表是新列表前缀时追加
        old_meta, old, batches = memory.get(w["root"], (None, [], []))
        if old_meta != stable_meta or settled[: len(old)] != old or not old:
            batches = [settled]
        elif len(settled) > len(old):
            batches = [*batches, settled[len(old) :]]
        memory[w["root"]] = stable_meta, settled, batches
        msgs = [
            ("settled", "user", block({"execution_evidence": b}), i == len(batches) - 1)
            for i, b in enumerate(batches)
        ]
    else:  # 按页：完整页各一条消息；末页内按新增批次追加；起点按页对齐
        full = (len(settled) // page) * page
        pages = [settled[i : i + page] for i in range(0, full, page)]
        rest = settled[full:]
        old_start, old_rest, batches = memory.get(w["root"], (None, [], []))
        if old_start != (start, full) or rest[: len(old_rest)] != old_rest or not old_rest:
            batches = [rest] if rest else []
        elif len(rest) > len(old_rest):
            batches = [*batches, rest[len(old_rest) :]]
        memory[w["root"]] = (start, full), rest, batches
        parts = [*pages, *batches]
        msgs = [
            ("settled", "user", block({"execution_evidence": p}), i == len(parts) - 1)
            for i, p in enumerate(parts)
        ]
    return [*hist, head, *msgs, *dynamic, *tail], len(settled) + len(w["pending"])


ARMS = ["cur", "dyn", "pack", "page8_floor", "page16_floor", "page16_ceil"]


def legal(arm, w, messages):
    """W3/W11：可见事实不少于现行（_ceil 除外，单列减少量）。

    未决、笔记、未结束子项与触发都在。
    """
    text = "".join(m[2] for m in messages)
    for r in w["pending"]:
        need(json.dumps(r, ensure_ascii=False) in text, (arm, w["label"], "pending"))
    need(all(m in messages for m in w["tail"]), (arm, w["label"], "trigger"))
    need(all(h in messages for h in w["history"]), (arm, w["label"], "history"))
    for wid in w["unfinished"] or []:
        need(wid in text, (arm, w["label"], "unfinished"))
    if w["note"]:
        need(json.dumps(w["note"], ensure_ascii=False) in text, (arm, w["label"], "note"))
    shown = [r for r in w["settled_all"] if json.dumps(r, ensure_ascii=False) in text]
    missing = [r for r in w["window"] if r not in shown]
    if not arm.endswith("_ceil"):
        need(not missing, (arm, w["label"], "fewer receipts than production"))
    # 已结算按创建顺序出现（cur 是现行倒序，单独豁免）
    if arm != "cur":
        positions = [text.index(json.dumps(r, ensure_ascii=False)) for r in shown]
        need(positions == sorted(positions), (arm, w["label"], "order"))
    return len(missing)


def first_change(previous, messages):
    for a, b in zip(previous, messages, strict=False):
        if a[1:3] != b[1:3]:
            return b[0]
    return "none" if len(previous) == len(messages) else "append"


def run(wakes, tok, head):
    out = {}
    for arm in ARMS:
        memory, last = {}, {}
        caches = {rule: Cache(rule, tok, head) for rule in RATES}
        per = []
        for w in wakes:
            messages, shown = layout(arm, w, memory)
            missing = legal(arm, w, messages)
            change = (
                first_change(last.get(w["root"], []), messages) if w["root"] in last else "first"
            )
            last[w["root"]] = messages
            row = {
                "label": w["label"],
                "shown": shown,
                "missing_vs_current": missing,
                "first_change": change,
            }
            for rule, cache in caches.items():
                row[rule] = cache.send(messages)
            per.append(row)
        out[arm] = per
    return out


def ceiling(wakes, tok, head, cur_rows):
    """离线参考上限（Responses 费率）。公共历史必须在前：历史与同根上一次相同时，上一次发过、
    内容未变的私有材料（工作头与回执）全部算读取；历史变了则私有材料不可能前缀命中。
    公共历史按最长已发前缀算读取。输入总量取现行布局。忽略消息边界，只能当上限。"""
    sent_hist, last, rows = [], {}, []
    for w, cur in zip(wakes, cur_rows, strict=True):
        hist = [m[1:3] for m in w["history"]]
        common_hist = max((common_len(hist, old) for old in sent_hist), default=0)
        sent_hist.append(hist)
        shown = {json.dumps(r, ensure_ascii=False) for r in w["production"]}
        meta = json.dumps(w["meta"], ensure_ascii=False)
        before_hist, before = last.get(w["root"], (None, set()))
        private = 0
        if before_hist == hist:
            private = sum(tok(block(json.loads(r))) for r in shown & before)
            private += tok(block(w["meta"])) if meta in before else 0
        last[w["root"]] = hist, shown | {meta}
        total = cur["responses"]["input"]
        read = head + sum(tok(m[2]) for m in w["history"][:common_hist]) + private
        rows.append(
            {
                "input": total,
                "read": read,
                "write": total - read,
                "full": len(w["settled_all"]) > WINDOW,
            }
        )
    out = {}
    for scope, chosen in (("all", rows), ("after_window_full", [r for r in rows if r["full"]])):
        out[scope] = {k: round(sum(r[k] for r in chosen)) for k in ("input", "read", "write")}
        out[scope]["usd_assumed"] = round(sum(cost("responses", r) for r in chosen), 6)
    return out


def common_len(a, b):
    n = 0
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        n += 1
    return n


def summarize(per_arm, full_only=False):
    table = {}
    for arm, rows in per_arm.items():
        chosen = [r for r in rows if not full_only or r["full"]]
        entry = {
            "wakes": len(chosen),
            "shown": sum(r["shown"] for r in chosen),
            "missing_vs_current": sum(r["missing_vs_current"] for r in chosen),
        }
        changes = {}
        for r in chosen:
            changes[r["first_change"]] = changes.get(r["first_change"], 0) + 1
        entry["first_change"] = dict(sorted(changes.items()))
        for rule in RATES:
            tot = {k: round(sum(r[rule][k] for r in chosen)) for k in ("input", "read", "write")}
            entry[rule] = {**tot, "usd_assumed": round(sum(cost(rule, r[rule]) for r in chosen), 6)}
        table[arm] = entry
    base = table["cur"]
    for entry in table.values():
        for rule in RATES:
            b = base[rule]["usd_assumed"]
            entry[rule]["vs_cur"] = f"{entry[rule]['usd_assumed'] / b - 1:+.2%}" if b else "n/a"
    return table


def main():
    usage = ledger()
    tok = Tokens(usage)
    head, calibration = calibrate(tok, usage)
    for arm, c in calibration.items():
        need(c["within_tolerance"] == c.get("wakes", c.get("requests")), ("calibration", arm, c))
    result = {
        "boundary": (
            "offline simulation; token counts estimated; provider rules are models "
            "calibrated only on 2026-12-16 Terra Responses"
        ),
        "tokenizer_fit": tok.fit,
        "head_tokens": round(head),
        "calibration_responses_rule": calibration,
        "rates_assumed_usd_per_mtok": {
            k: dict(zip(("plain", "write", "read"), v, strict=True)) for k, v in RATES.items()
        },
        "trajectories": {},
    }
    for name in ["t845", *TRAJECTORIES]:
        wakes = wakes_845() if name == "t845" else synthetic(name)
        per = run(wakes, tok, head)
        for rows in per.values():
            for r, w in zip(rows, wakes, strict=True):
                r["full"] = len(w["settled_all"]) > WINDOW
        result["trajectories"][name] = {
            "wakes": len(wakes),
            "ceiling_responses": ceiling(wakes, tok, head, per["cur"]),
            "all": summarize(per),
            "after_window_full": summarize(per, full_only=True),
        }
    emit(HERE / "results.json", result)


def emit(path, result):
    text = json.dumps(result, indent=1, sort_keys=True, ensure_ascii=False) + "\n"
    if "--write" in sys.argv:
        path.write_text(text, encoding="utf-8")
        print(f"{path.name}: written")
        return
    need(
        path.exists() and path.read_text(encoding="utf-8") == text,
        f"{path.name} differs from this run",
    )
    print(f"{path.name}: identical")


if __name__ == "__main__":
    main()
