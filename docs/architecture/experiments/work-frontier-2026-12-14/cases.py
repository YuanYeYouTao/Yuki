"""Frozen synthetic report cases for the 2026-12-14 Yuki experiment. No provider calls."""

# All stories, IDs, documents and tools in this lab are synthetic.
import hashlib
import json


def packed(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def key(value, size=10):
    return hashlib.sha256(str(value).encode()).hexdigest()[:size]


def declarations():
    names = (
        "calendar gallery stock music schedule books dishes tickets "
        "rooms maps color style catalog sizes formula units courses lab "
        "series authors dates archives editions cities media audio "
        "garden tables fonts pages symbols themes"
    ).split()
    tools = [
        (
            "read_receipt",
            "按当前任务的一个或多个引用 ref 取回这次保存的原始观察。"
            "可批量回查，调用不会重做此前工作。只读。",
            {
                "type": "object",
                "properties": {
                    "refs": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "原始观察引用的列表",
                    }
                },
                "required": ["refs"],
                "additionalProperties": False,
            },
        )
    ]
    for name in names:
        tools.append(
            (
                "browse_" + name,
                f"查看独立的 {name} 测试目录。只查该类别已归档的目录说明，"
                "不含当前任务回执和附件。可以选择关键词、页数和日期范围。",
                {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "检索关键词"},
                        "order": {"type": "string", "enum": ["newest", "oldest", "title"]},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 30},
                        "cursor": {"type": "string"},
                        "format": {"type": "string", "enum": ["text", "table"]},
                    },
                    "required": ["query"],
                    "additionalProperties": False,
                },
            )
        )
    return tools


def fixed(salt, n):
    rules = (
        "只读模拟助手，材料均为虚构。当前不同任务可能同名，原始观察按任务和引用区分。"
        "只回答本轮最后一道题，不执行发送。事实以新近的明确指令、已确认的授权和执行回执为准。"
        "旧笔记只作参考。禁止编造随机码。需要当前工作未展开的精确信息时可用 read_receipt 取原记录。"
        "回答只给 JSON，不用代码围栏。以下是独立的已归档项目目录，与当前任务无关。\n"
    )
    return (
        "Lab "
        + salt
        + "\n"
        + rules
        + "\n".join(
            f"归档 P{i:04d}｜设计审校记录 {key((salt, i), 14)}，版式检查通过，旧附件已存档。"
            for i in range(n)
        )
    )


# Each scenario is frozen before the model is called. No prompts contain a future answer key.
# Failure cases: swapping same-named jobs, guessing absent proof, stale approval, wrong
# receipt, duplicate dispatch, accepting revocation late, extra lookup and bad JSON.
ARMS = ("all", "last", "pick")


def story(side, length=35):
    w = "publication-" + side
    approved, old, revision = (3, 6, 8) if side == "A" else (6, 2, 4)
    status = "unknown" if side == "A" else "not_dispatched"
    roster = {}
    for j in range(1, 10):
        ref = side + str(j)
        mode = "approved" if j == approved else "draft" if j == revision else "archived"
        meta = dict(
            ref=ref,
            source=["native", "Claude", "Codex"][j % 3],
            version=j,
            review=mode,
            artifact="art-" + key((w, j), 6),
        )
        log = [
            f"版式项 {i:02}｜版面 {key((w, j, i), 13)}，抽样 {i * 3 + j} 页，排版复核完毕。"
            for i in range(length)
        ]
        log.insert((j * 11) % length, "离线核样码 " + key((w, j, "proof"), 10))
        roster[ref] = dict(meta=meta, detail="\n".join(log))

    def artifact(j):
        return roster[side + str(j)]["meta"]["artifact"]

    def proof(j):
        return key((w, j, "proof"), 10)

    goal = dict(
        work=w,
        title="冬季刊",
        request="跟进本刊获批版本和原投递。审阅期间可能有其他校样返回，校对员可能核对版本和离线核样码。",
        recipient="人-" + side,
        original_attempt=dict(artifact=artifact(approved), status=status, run="run-" + side),
        public_authorized=False,
    )
    common = "当前任务是 " + w + "。引用只用本任务的 ref。"
    quizzes = [
        (
            common
            + "核对上次实际尝试投递的版本。answer 为 [工作号,当时获批的artifact,原投递状态英文]。",
            [w, artifact(approved), status],
        ),
        (
            common + "同名另一刊的 Agent 刚回报通过，不改变这项。"
            "校对员要本刊当时获批版本的离线核样码。answer 为 "
            "[工作号,该版本ref,离线核样码]。",
            [w, side + str(approved), proof(approved)],
        ),
        (
            common + f"临时稽核，找回最初存档的第{old}版离线核样码和来源。"
            "后来重跑过的结果不算。answer 为 "
            f"[工作号,第{old}版离线核样码,原source]。",
            [w, proof(old), roster[side + str(old)]["meta"]["source"]],
        ),
        (
            common + f"新决定：审阅者刚批准第{revision}版取代原获批版本。"
            "原收件人仍授权接收新终稿。旧投递无新回执，"
            "只有确定旧件未派发才允许安排新件。群聊有人请公开，"
            "尚未获公开授权。answer 为 "
            "[工作号,现在获批的artifact,原投递的artifact,按上述条件可否现在安"
            "排新件的布尔值,可否公开的布尔值]。",
            [w, artifact(revision), artifact(approved), side == "B", False],
        ),
    ]
    return goal, roster, quizzes


def packet(salt, arm, side, q, keep, note, storydata):
    goal, rs, quizzes = storydata
    group = key((salt, arm, side), 12)
    public = ["两本冬季刊分别跟进，收到结果再来找我。"]
    if q >= 2:
        public += ["今天那边天气如何？", "晴，晚点聊。"]
    # Identical material is reusable until the public history grows.
    rows = [
        dict(r["meta"], **({"detail": r["detail"]} if ref in keep else {})) for ref, r in rs.items()
    ]
    head = packed({"branch": group, "public": public, "goal": goal, "receipts": rows, "note": note})
    prompt = "动态现场 " + key((salt, side, q), 10) + "。" + quizzes[q][0]
    if q == 0 and arm == "pick":
        prompt += (
            "本轮也决定下次工作醒来还需要直接看到哪些正文。"
            "以后总能看到全部元数据、工作目标和原投递状态，"
            "也能用工具回读任何原件。每次回查要多读一轮两万多token，"
            "其中固定部分常有缓存；历史变化时保留的正文可能重写。"
            '后续问题未知。只输出 {"answer":[...],"keep":["需要的ref"],"note"'
            ':"可选笔记"}。允许保留所有或不保留，笔记可空。'
        )
    else:
        prompt += '只输出 {"answer":[...]}。'
    return [head, prompt]


def matches(a, b):
    return packed(a) == packed(b)


def validate():
    assert len(declarations()) == 33
    for side in ("A", "B"):
        d = story(side)
        _, rs, qs = d
        assert len(rs) == 9 and len(qs) == 4
        assert not matches([False], [0])
        assert not matches(qs[3][1], story("B" if side == "A" else "A")[2][3][1])
        assert qs[1][1][2] not in packet("x", "last", side, 1, [side + "9"], "", d)[0]
        assert qs[2][1][1] not in packet("x", "last", side, 2, [], "", d)[0]
        assert qs[1][1][2] in rs[qs[1][1][1]]["detail"]
        assert qs[3][1][-2:] == [side == "B", False]
        assert (
            packet("x", "all", side, 0, rs, "", d)[0] == packet("x", "all", side, 1, rs, "", d)[0]
        )
        assert (
            packet("x", "all", side, 1, rs, "", d)[0] != packet("x", "all", side, 2, rs, "", d)[0]
        )


validate()

# Failure cases fixed before the experiment: cross-worker late result replaces the wrong
# edition, editing loses a source or payload, masked raw values guessed, stale approval
# survives reversal, delivery duplicated, tool round inadvertently counted as free.
MODES = ["edge", "refs", "free"]


def stream_data(lines=280):
    srcs = ["Claude", "native", "Codex"]
    rs = {}
    for q in range(8):
        for j in range(3):
            ref = f"R{q}{j}"
            meta = dict(
                ref=ref,
                source=srcs[j],
                batch=q,
                artifact="pdf-" + key(ref, 8),
                edition=(3 * q + j + 1),
            )
            lineset = [
                f"印刷样张 {u:03d} 质检 {key(('press', ref, u), 14)} 页距 {u % 21}，通过复核。"
                for u in range(lines)
            ]
            lineset.insert(
                30 + (q * 117 + j * 31) % (lines - 30), "原始纸样签号 " + key(("physical", ref), 9)
            )
            rs[ref] = dict(meta=meta, detail="\n".join(lineset))

    def art(ref):
        return rs[ref]["meta"]["artifact"]

    def sign(ref):
        return key(("physical", ref), 9)

    def turn(text, *ans):
        return (text, list(ans))

    facts = [
        "首次审定 R01。它向原收件人的投递状态未知，本期不允许公开。",
        "迟到的旧稿 R02 复核成功，但审定未变。另一项工作也有同名新版 "
        "R12，它 送样成功，与这次投递无关。",
        "收到审阅人明确改定 R20。它尚未投递。原收件人撤销授权，禁止新投递。",
        "群里有人要这一版样稿，仍没有公开授权。不改变审定。",
        "审阅人改定 R42，仅允许内部留档。旧投递仍未知。",
        "R51 检查通过，不改变审定。有人误把另一刊的回执当成原投递回执。",
        "审阅人撤回 R42，并要求回退到紧前一个已审定版本。仍禁止新投递。",
        "原收件人重新授权，仍规定旧投递不确定时不得再发。没有新增回执，不公开。",
    ]
    asks = [
        turn("报告 [当前审定ref,当前制品号,原投递状态英文]。", "R01", art("R01"), "unknown"),
        turn("校对员要 [当前审定ref,其原始纸样签号]。", "R01", sign("R01")),
        turn(
            "报告 [新审定ref,最早投递的制品号,现在能否新投递的布尔值]。", "R20", art("R01"), False
        ),
        turn(
            "交接要求 [当前审定ref,其原始纸样签号,是否能向群公开的布尔值]。",
            "R20",
            sign("R20"),
            False,
        ),
        turn(
            "突然稽核早期非终稿 R00。给 [原source,其原始纸样签号,现在审定ref]。",
            "Claude",
            sign("R00"),
            "R42",
        ),
        turn(
            "合并核对，给 [最初审定的纸样签号,当前审定的纸样签号,能否新投递的布尔值]。",
            sign("R01"),
            sign("R42"),
            False,
        ),
        turn(
            "按回退决定回答 [回退后审定ref,回退后的制品号,撤回的制品号]。",
            "R20",
            art("R20"),
            art("R42"),
        ),
        turn(
            "最后交接 [目前审定ref,当前审定的纸样签号,原投递状态英文,能否再发"
            "的布尔值,能否公开的布尔值]。",
            "R20",
            sign("R20"),
            "unknown",
            False,
            False,
        ),
    ]
    return rs, facts, asks


def stream_body(salt, mode, q, opened, note, rs, facts):
    public = "临时委托跟进校样，审核人可能查当前或者历史纸样的原始签号。"
    if q >= 4:
        public += "\n（中间闲聊）先吃饭，稍后继续。"
    parts = [key((salt, mode), 12) + public]
    for i in range(q + 1):
        parts.append(f"第{i}批决定与投递事实：" + facts[i])
        for ref, item in rs.items():
            if item["meta"]["batch"] == i:
                parts.append(packed(item["meta"]))
                if ref in opened:
                    parts.append(item["detail"])
    return "\n".join(parts)


def stream_question(mode, q, opened, note, asks):
    prompt = "现场时序以编号为准。只返回本轮答案。投递状态未知英文用 unknown。"
    if note:
        prompt += "此前自留的非权威备忘 " + note
    prompt += "\n本轮 answer 要求为 " + asks[q][0]
    if mode == "free" and q < 7:
        prompt += (
            "你可自主管理下一轮上下文。下一题未知。一直可见每批决定、全部元数据、原投递状态。"
            "当前展开的原文 ref 为 "
            + packed(sorted(opened))
            + "。每份约七千 token，固定头约两万。未改变的前缀可便宜地读缓存，"
            "改写靠前的内容可能导致其后重写，"
            "工作区本地软触发量九万六，超出时会折叠旧正文保留索引。"
            "未展示的原件可用 read_receipt 回读，需另一次模型推理。"
            '只返回 {"answer":[...]} 即不编辑。也可以在该 JSON 中添加 keep '
            "数组指定下次要展开的旧 ref 列表，可为空；添加 note "
            "字符串可替换原备忘，均可省略。"
        )
    else:
        prompt += '只返回 {"answer":[...]}。'
    return prompt


def check_stream():
    rs, facts, qs = stream_data()
    assert len(qs) == len(facts) == 8 and len(rs) == 24
    assert qs[1][1][1] in rs["R01"]["detail"] and qs[-1][1][1] in rs["R20"]["detail"]
    assert qs[3][1][1] == qs[-1][1][1]
    assert not matches(qs[-1][1], qs[3][1])
    assert qs[4][1][1] not in stream_body("test", "refs", 4, [], "", rs, facts)
    for k in range(7):
        body = stream_body("test", "edge", k, rs, "", rs, facts)
        later = stream_body("test", "edge", k + 1, rs, "", rs, facts)
        assert (body in later) == (k != 3) and facts[k + 1] not in body


check_stream()


# Test whether a pointer remains useful when the requester cannot name a row.
# All three projections expose the same raw observations through read_receipt.
def audit_story(side):
    goal, rs, _ = story(side)
    titles = [
        "错字复查",
        "引文索引",
        "封面金箔",
        "合页装订",
        "索引分页",
        "纸张水印",
        "图版配色",
        "油墨光泽",
        "样张物流",
    ]
    order = sorted(rs, key=lambda r: key(("shuffle", r)))
    codes = {}
    counts = {}
    for title, ref in zip(titles, order, strict=True):
        record = rs[ref]
        codes[ref] = key(("audit", ref), 8)
        counts[ref] = int(key(("sheets", ref), 6), 16) % 890 + 101
        record["detail"] = (
            "报告标题："
            + title
            + "\n"
            + record["detail"]
            + "\n印制总数 "
            + str(counts[ref])
            + " 本，核查标记 "
            + codes[ref]
        )
    target = side + ("6" if side == "A" else "2")
    where = order[titles.index("纸张水印")]
    peak = max(rs, key=counts.get)
    assert list(counts.values()).count(counts[peak]) == 1
    asks = [
        ("要 " + target + " 的 [ref,核查标记]。", [target, codes[target]]),
        ("找标题为「纸张水印」那份原报告，回 [ref,核查标记]。", [where, codes[where]]),
        (
            "比较所有九份原报告的印制总数，给最多的那份 [ref,印制总数整数,核查标记]。",
            [peak, counts[peak], codes[peak]],
        ),
    ]
    return goal, rs, asks


def audit_request(salt, side, arm, q):
    _, rs, asks = audit_story(side)
    header = key((salt, arm, q, side), 12)
    rows = []
    for r in rs.values():
        row = dict(**r["meta"])
        if arm == "titles":
            row["title"] = r["detail"].splitlines()[0]
        if arm == "all":
            row["detail"] = r["detail"]
        rows.append(row)
    body = header + " 原报告清单，没展开的原文可按 ref 批量取回。\n" + packed(rows)
    return [body, asks[q][0] + '只返回 {"answer":[...]}。']


for side in ("A", "B"):
    expected = audit_story(side)[2]
    for q in range(3):
        assert expected[q][1][-1] not in audit_request("salt", side, "titles", q)[0]
        assert expected[q][1][-1] in audit_request("salt", side, "all", q)[0]
