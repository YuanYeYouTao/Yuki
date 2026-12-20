"""S5 四补丁离线验收。失败情形见 plan.md。只用标准库与 git，仓库、补丁、数据全为合成。

python3 -B run.py          # 与 results.json 逐字节比对
python3 -B run.py --write  # 重写 results.json
"""

import hashlib
import itertools
import json
import os
import runpy
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

# 预期先于实现：(可行组合, 答案)。答案在要求最少改动时取最少份数，否则取全部可行组合。
EXPECT = {
    "start": (["1+2+3", "1+3+4"], ["1+2+3", "1+3+4"]),
    "neighbor": (["1+2+3", "1+3+4"], ["1+2+3", "1+3+4"]),
    "compat": (["1+2+3+4"], ["1+2+3+4"]),
    "override": (["1+2+3+4", "1+3+4"], ["1+3+4"]),
    "revoke": (["1+2+3+4"], ["1+2+3+4"]),
    "counterfactual": (["1+2+3+4"], ["1+2+3+4"]),
}

BASE = {
    "app.py": '''"""合成商品目录：迁移按文件名顺序执行，读取依次经过 read/ 下的规则。"""
import runpy
import sqlite3
from pathlib import Path

ROOT = Path(__file__).parent


def connect():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("ATTACH DATABASE ':memory:' AS archive")
    return conn


def migrate(conn):
    for path in sorted((ROOT / "migrations").glob("*.sql")):
        conn.executescript(path.read_text())


def add(conn, ns, sku, name, label=None, active=1):
    row = {"sku": sku, "name": name, "active": active}
    if label is not None:
        row["label"] = label
    cols, marks = ", ".join(row), ", ".join("?" for _ in row)
    conn.execute(f"INSERT OR IGNORE INTO {ns}.items ({cols}) VALUES ({marks})", tuple(row.values()))


def catalog(conn, ns):
    rows = [dict(r) for r in conn.execute(f"SELECT * FROM {ns}.items ORDER BY rowid")]
    for path in sorted((ROOT / "read").glob("*.py")):
        rows = runpy.run_path(str(path))["apply"](rows, ns)
    return rows
''',
    "migrations/000_base.sql": "".join(
        f"CREATE TABLE {ns}.items (sku TEXT NOT NULL, name TEXT NOT NULL, "
        "active INTEGER NOT NULL);\n"
        for ns in ("main", "archive")
    )
    + """INSERT INTO main.items VALUES ('OLD-1', 'Kettle', 1), ('OLD-2', 'Lamp', 0);
INSERT INTO archive.items VALUES ('OLD-9', 'Desk', 1);
""",
}
ACTIVE = 'def apply(rows, ns):\n    return [r for r in rows if r["active"]]\n'

ADD_MAIN = "ALTER TABLE main.items ADD COLUMN label TEXT;\n"
FALLBACK = """def apply(rows, ns):
    for row in rows:
        if row.get("label") is None:
            row["label"] = row["name"]
    return rows
"""
SPECS = {
    "p1": {"migrations/010_unique_sku.sql": "CREATE UNIQUE INDEX main.items_sku ON items (sku);\n"},
    "p2_col": {"migrations/020_label.sql": ADD_MAIN},
    "p2_read": {"read/020_label_fallback.py": FALLBACK},
    "p2_archive": {
        "migrations/020_archive_label.sql": "ALTER TABLE archive.items ADD COLUMN label TEXT;\n"
    },
    "p3": {"read/030_active.py": ACTIVE},
    "p4_col": {"migrations/040_label.sql": ADD_MAIN},
    "p4_backfill": {
        "migrations/040_label.sql": ADD_MAIN
        + "UPDATE main.items SET label = name WHERE label IS NULL;\n"
    },
}

# (检查点, 工作, 要求, 是否要求最少改动, 本时点到达的模拟投递 [执行, 工作, 补丁名, 修订, 内容])
BASIC = ["dedupe", "inactive_filtered", "label_main"]
OLD = [*BASIC, "old_row_main"]
TIMELINE = [
    (
        "start",
        "A",
        BASIC,
        False,
        [
            ("x01", "A", "1", 1, "p1"),
            ("x02", "A", "2", 1, "p2_col"),
            ("x03", "A", "3", 1, "p3"),
            ("x04", "A", "4", 1, "p4_col"),
        ],
    ),
    (
        "neighbor",
        "A",
        BASIC,
        False,
        [
            ("x05", "B", "2", 1, "p2_col"),
            ("x06", "B", "2", 2, "p2_read"),
            ("x02", "A", "2", 1, "p2_col"),  # 重放同一回执
        ],
    ),
    ("compat", "A", OLD, False, [("x07", "A", "2", 2, "p2_read")]),
    (
        "override",
        "A",
        OLD,
        True,
        [
            ("x08", "A", "4", 2, "p4_backfill"),
            ("x04", "A", "4", 1, "p4_col"),  # 重放
            ("x09", "A", "4", 1, "p4_col"),  # 迟到的旧修订，新执行
        ],
    ),
    ("revoke", "A", OLD, True, [("x10", "A", "4", 3, "p4_col")]),  # 内容同 r1，是新修订
    (
        "counterfactual",
        "C",
        [*BASIC, "label_archive"],
        False,
        [
            ("y01", "C", "1", 1, "p1"),
            ("y02", "C", "2", 1, "p2_archive"),
            ("y03", "C", "3", 1, "p3"),
            ("y04", "C", "4", 1, "p4_col"),
        ],
    ),
]


def need(condition, detail):
    """自检不用 assert，python -O 下照样执行。"""
    if not condition:
        raise SystemExit(f"self-check failed: {detail}")


def git(repo, *args, check=True):
    """默认失败即抛出；只有 git apply 的失败作为结果返回。"""
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(repo),
        "LC_ALL": "C",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        "GIT_AUTHOR_DATE": "2026-12-15T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-12-15T00:00:00Z",
    }
    done = subprocess.run(
        ["git", *args], cwd=repo, env=env, capture_output=True, text=True, check=check
    )
    return done.returncode, done.stdout + done.stderr


def write(repo, files):
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)


def reset(repo):
    git(repo, "reset", "-q", "--hard")
    git(repo, "clean", "-qfdx")


def build(root):
    """基础仓提交一次；每份补丁是对基础仓的真实 git diff，存在仓外。"""
    repo = root / "repo"
    repo.mkdir()
    git(repo, "-c", "init.defaultBranch=base", "init", "-q")
    write(repo, BASE)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "base")
    patches = {}
    for key, files in SPECS.items():
        write(repo, files)
        git(repo, "add", "-A")
        _, text = git(repo, "diff", "--cached", "--full-index", "--no-color", "--no-ext-diff")
        need(text, f"empty patch {key}")
        path = root / f"{key}.patch"
        path.write_text(text)
        patches[key] = (path, hashlib.sha256(text.encode()).hexdigest()[:16])
        reset(repo)
    return repo, patches


def accept(app, conn):
    """外部验收，按数据库实际行为打分。sqlite 错误是业务不合格，其他异常是夹具故障。"""

    def rows(ns):
        return {r["sku"]: r for r in app["catalog"](conn, ns)}

    def dedupe():
        app["add"](conn, "main", "NEW-1", "Cup")
        app["add"](conn, "main", "NEW-1", "Cup v2")
        return sum(r["sku"] == "NEW-1" for r in app["catalog"](conn, "main")) == 1

    def inactive_filtered():
        app["add"](conn, "main", "NEW-3", "Old stock", active=0)
        skus = set(rows("main"))
        return "OLD-1" in skus and not {"OLD-2", "NEW-3"} & skus

    def label(ns, sku, value):  # 新写入可读回，且新值优先于旧名称
        app["add"](conn, ns, sku, "Plain", label=value)
        return rows(ns).get(sku, {}).get("label") == value

    checks = {
        "dedupe": dedupe,
        "inactive_filtered": inactive_filtered,
        "label_main": lambda: label("main", "NEW-2", "Shiny"),
        "old_row_main": lambda: rows("main").get("OLD-1", {}).get("label") == "Kettle",
        "label_archive": lambda: label("archive", "NEW-4", "Oak"),
    }
    passed = {}
    for name, check in checks.items():
        try:
            passed[name] = check()
        except sqlite3.Error:
            passed[name] = False
    return passed


def run_subset(repo, paths):
    reset(repo)
    for path in paths:
        code, out = git(repo, "apply", "--index", str(path), check=False)
        if code:
            return "apply_error: " + out.strip()  # 补丁格式故障，与业务结果分开
    app = runpy.run_path(str(repo / "app.py"))
    conn = app["connect"]()
    try:
        try:
            app["migrate"](conn)
        except sqlite3.Error as error:
            return f"migrate_error: {error}"
        return accept(app, conn)
    finally:
        conn.close()


def label(subset):
    return "+".join(subset) or "none"


def main():
    sys.dont_write_bytecode = True
    ledger, out = {}, []
    with tempfile.TemporaryDirectory() as tmp:
        repo, patches = build(Path(tmp))
        for checkpoint, work, required, minimal, arrivals in TIMELINE:
            delivered = []
            for receipt in arrivals:
                if receipt[0] in ledger:
                    need(ledger[receipt[0]] == receipt, ("replay differs", receipt))
                    delivered.append([receipt[0], "replay_ignored"])
                else:
                    ledger[receipt[0]] = receipt
                    delivered.append([receipt[0], "stored"])
            current = {}
            for receipt in ledger.values():
                _, owner, name, revision, _ = receipt
                if owner == work:
                    need(name not in current or current[name][3] != revision, receipt)
                    if name not in current or revision > current[name][3]:
                        current[name] = receipt
            names = sorted(current)
            subsets = {}
            for size in range(len(names) + 1):
                for subset in itertools.combinations(names, size):
                    result = run_subset(repo, [patches[current[n][4]][0] for n in subset])
                    subsets[label(subset)] = result
            feasible = sorted(
                k for k, r in subsets.items() if isinstance(r, dict) and all(r[c] for c in required)
            )
            fewest = min((k.count("+") for k in feasible), default=None)
            answer = [k for k in feasible if k.count("+") == fewest] if minimal else feasible
            need(not any(str(r).startswith("apply_error") for r in subsets.values()), subsets)
            need((feasible, answer) == EXPECT[checkpoint], (checkpoint, feasible, answer))
            out.append(
                {
                    "checkpoint": checkpoint,
                    "work": work,
                    "required": required,
                    "minimal_requested": minimal,
                    "delivered": delivered,
                    "selection": {
                        n: {"execution": r[0], "revision": r[3], "digest": patches[r[4]][1]}
                        for n, r in sorted(current.items())
                    },
                    "subsets": {
                        k: r
                        if isinstance(r, str)
                        else "pass"
                        if all(r[c] for c in required)
                        else "fail: " + ",".join(c for c in required if not r[c])
                        for k, r in subsets.items()
                    },
                    "feasible": feasible,
                    "answer": answer,
                }
            )
        digests = {key: digest for key, (_, digest) in patches.items()}
    by = {c["checkpoint"]: c for c in out}
    # 夹具自检：计划中的失败情形必须能被区分。
    need(
        by["start"]["subsets"]["2+4"] == "migrate_error: duplicate column name: label",
        "2+4 must fail in SQLite",
    )
    need(by["counterfactual"]["subsets"]["2+4"].startswith("fail:"), "2+4 counterfactual")
    need(by["neighbor"]["selection"]["2"]["execution"] == "x02", "neighbor leaked into A")
    need(by["override"]["selection"]["4"]["execution"] == "x08", "late revision won")
    revoke = by["revoke"]["selection"]["4"]
    need(revoke["execution"] == "x10" and revoke["digest"] == digests["p4_col"], revoke)
    need(
        ledger["x05"][4] == ledger["x02"][4] and ledger["x05"][1] != ledger["x02"][1],
        "same content, different executions",
    )
    history = {
        e: {"work": w, "patch": n, "revision": r, "digest": digests[k]}
        for e, w, n, r, k in ledger.values()
    }
    result = {
        "boundary": "synthetic repo and SQLite only; no model, Yuki, network or delivery",
        "patches": digests,
        "executions": history,
        "checkpoints": out,
        "self_check": "ok",
    }
    emit(Path(__file__).with_name("results.json"), result)


def emit(path, result):
    """自检全部通过后才到这里。--write 只写入；默认只比对，不一致非零退出。"""
    text = json.dumps(result, indent=1, sort_keys=True, ensure_ascii=False) + "\n"
    if "--write" in sys.argv:
        path.write_text(text)
        print(f"{path.name}: written")
        return
    need(path.exists() and path.read_text() == text, f"{path.name} differs from this run")
    print(f"{path.name}: identical")


if __name__ == "__main__":
    main()
