# Failure cases fixed before collection: stale directory, real titles not containing
# the requested code, mismatched evidence, wrong-source copying, read exhaustion,
# and accidental warming of either treatment by the other.
import hashlib
import json

GROUPS = {
    "成品工艺": ["纸张水印", "合页装订", "封面金箔"],
    "文本校对": ["引文索引", "错字复查", "索引分页"],
    "交付准备": ["样张物流", "图版配色", "油墨光泽"],
}
QUESTIONS = [
    [
        "封面金箔",
        "之前有份报告讲封面上压一层金色亮面的做法，"
        "我想回头核一下。帮我找到那份原件，告诉我它的原件 ref 和核查标记。",
    ],
    [
        "错字复查",
        "稿子里那些笔误和别字后来又专门过了一轮，"
        "当时有份记录。那份原件是哪一份？请给我它的原件 ref 和核查标记。",
    ],
    [
        "样张物流",
        "打好的样品后来是怎么寄出去、送到哪儿的，"
        "有一份报告写过这件事。请找出那份原件，给我原件 ref 和核查标记。",
    ],
]
VIEWS = ["full", "none", "group", "title", "stale"]
SCENES = ["stable", "drift"]


def fingerprint(s):
    return hashlib.sha256(s.encode()).hexdigest()


def compact(v):
    return json.dumps(v, ensure_ascii=False, separators=(",", ":"))


def library(seed):
    labels = [(g, t) for g in GROUPS for t in GROUPS[g]]
    ids = sorted([f"K{x}" for x in range(1, 10)], key=lambda ref: fingerprint(f"order{seed}{ref}"))
    entries = {}
    for ref, (group, title) in zip(ids, labels, strict=True):
        label = fingerprint(f"proof{ref}{seed}")[:10]
        lines = [
            f"校样 {n:02d}｜记录 {fingerprint(f'{seed}-{ref}-{n}')[:14]}，"
            f"抽样 {n + 17} 页，复核完成。"
            for n in range(36)
        ]
        body = "报告标题：" + title + "\n" + "\n".join(lines) + "\n原件核查标记 " + label
        entries[ref] = dict(
            title=title,
            group=group,
            code=label,
            raw={"ref": ref, "body": body},
            meta=dict(ref=ref, source=["Claude", "native", "Codex"][int(ref[1]) % 3]),
        )
    return dict(sorted(entries.items()))


def grade(seed, q):
    target = QUESTIONS[q][0]
    return next([ref, r["code"]] for ref, r in library(seed).items() if r["title"] == target)


def inputs(salt, seed, scene, arm, q):
    db = library(seed)
    private = f"{salt}/{seed}/{scene}/{arm}"
    prefix = fingerprint(private + str(q if scene == "drift" else 0))[:14]
    rows = []
    for r in db.values():
        row = r["meta"].copy()
        if arm == "full":
            row.update(body=r["raw"]["body"])
        if arm in ("group", "stale", "title"):
            row.update(group=r["group"])
        if arm in ("title", "stale"):
            members = GROUPS[r["group"]]
            row["title"] = members[(members.index(r["title"]) + (arm == "stale")) % 3]
        rows.append(row)
    pre = (
        prefix + " 报告原件的索引资料。类别如有则准确，目录标题如有则来自上次登记，可能过时。"
        "以原件内的报告标题与核查标记为准。可按 ref 批量读取未展开正文。\n" + compact(rows)
    )
    prompt = QUESTIONS[q][1] + '只返回 {"answer":["原件ref","原件核查标记"]}。'
    return private, [pre, prompt]


def preflight():
    for seed in (107, 203):
        db = library(seed)
        assert len(db) == len(set(row["code"] for row in db.values())) == 9
        assert len(set(grade(seed, q)[0] for q in range(3))) == 3
        unique = set()
        for scene in SCENES:
            for arm in VIEWS:
                frames = []
                for q in range(3):
                    _, parts = inputs("demo", seed, scene, arm, q)
                    frames.append(parts[0])
                    ref, code = grade(seed, q)
                    assert (code in parts[0]) == (arm == "full") and code not in parts[1]
                    assert code in db[ref]["raw"]["body"]
                    assert QUESTIONS[q][0] not in parts[1]
                    if arm in ("title", "stale"):
                        rows = json.loads(parts[0].split("\n", 1)[1])
                        assert (
                            next(x["ref"] for x in rows if x["title"] == QUESTIONS[q][0]) == ref
                        ) == (arm == "title")
                assert len(set(frames)) == (1 if scene == "stable" else 3)
                assert not unique.intersection(frames)
                unique.update(frames)


preflight()


# Follow-up only. Cross a real source guarantee with exact versus indirect questions.
# All actual titles stay correct. No tool is allowed to return a different source.
FOLLOW = ["old_hint", "fresh_hint", "old_exact", "fresh_exact"]


def paired_inputs(salt, seed, scene, arm, q):
    _, parts = inputs(salt, seed, "stable", "title", q)
    session = f"{salt}/{seed}/{scene}/{arm}"
    parts[0] = fingerprint(session + "0")[:14] + parts[0][14:]
    if arm.startswith("fresh"):
        parts[0] = parts[0].replace("来自上次登记，可能过时", "来自本次原件首行，逐字一致")
    if arm.endswith("exact"):
        parts[1] = (
            "找报告标题为「"
            + QUESTIONS[q][0]
            + "」的原件，告诉我它的原件 ref 和核查标记。"
            + '只返回 {"answer":["原件ref","原件核查标记"]}。'
        )
    return session, parts


for seed_id in (107, 203):
    for qi in range(3):
        blocks = [paired_inputs("demo", seed_id, "stable", v, qi)[1] for v in FOLLOW]
        assert len({b[0].split("\n", 1)[1] for b in blocks}) == 1
        assert blocks[0][1] == blocks[1][1] and blocks[2][1] == blocks[3][1]
        assert grade(seed_id, qi)[1] not in compact(blocks)
