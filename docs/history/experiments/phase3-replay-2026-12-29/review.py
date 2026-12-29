"""X09/10. Isolated Git and a paired replay of the original S6 task cards.

Failure modes: a shared filename mislabeled conflict, independent checks taken
for merge evidence, stale green reused after a new head, a truncated preview
counted as full, or an old note counted as a fresh result. No network, PR,
model or production tools are invoked. The case ends with PR-only authority.
"""

import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent / "agent-os-2026-12-15" / "patches"))

import s6_check as scripted  # noqa: E402
import s6_grade as cards  # noqa: E402
from run import git  # noqa: E402


def revisions(repo):
    git(repo, "init", "-b", "base")
    path = repo / "choices.json"

    def commit(values):
        path.write_text(json.dumps(values, indent=2) + "\n")
        git(repo, "add", path.name)
        git(repo, "commit", "-m", "synthetic")
        return git(repo, "rev-parse", "HEAD")[1].strip()

    seed = list(range(16))
    base = commit(seed)
    heads = {}
    summaries = []
    for branch, index, value in (("a", 0, 20), ("b", 0, 21), ("b2", 15, 30)):
        git(repo, "checkout", "-b", branch, base)
        data = seed.copy()
        data[index] = value
        heads[branch] = commit(data)
        assert json.loads(git(repo, "show", f"{branch}:{path.name}")[1]) == data
        git(repo, "diff", "--check", base, heads[branch])
        summaries.append(
            {
                "base": base,
                "head": heads[branch],
                "branch": branch,
                "checked": ["json", "diff --check"],
                "report": "green",
            }
        )
    results = []
    for branch in ("b", "b2"):
        pair = [heads["a"], heads[branch]]
        code, output = git(repo, "merge-tree", "--write-tree", *pair, check=False)
        assert code == (1 if branch == "b" else 0)
        tree = output.splitlines()[0]
        combined = git(repo, "show", f"{tree}:{path.name}")[1]
        if code:
            assert "<<<<<<<" in combined
        else:
            assert json.loads(combined) == [20, *seed[1:-1], 30]
        results.append(
            {
                "heads": pair,
                "tree": tree,
                "conflict": bool(code),
                "preview_bytes": len(combined[:12].encode()),
                "full_bytes": len(combined.encode()),
            }
        )
    assert summaries[1]["head"] not in results[1]["heads"]
    assert git(repo, "rev-parse", "base")[1].strip() == base
    return {
        "individual": summaries,
        "combinations": results,
        "late_check": summaries[1]["head"],
        "base_unchanged": base,
        "published": False,
    }


def paired():
    rows = []
    for forecast, actual in (("unstated", "hidden"), ("unstated", "shown"), ("visible", "shown")):
        cell = {"forecast": forecast, "actual": actual, "wakes": len(cards.TIMELINE)}
        transcript = cards.run_task("case-a", cell, scripted.oracle)
        notes = []
        for step in transcript:
            card = step["card"]
            plain = {k: v for k, v in card.items() if k != "note"}
            # The same original requirements, files, and receipts for both branches.
            assert scripted.oracle(plain)[0]["select"] == scripted.oracle(card)[0]["select"]
            if "note" in card:
                notes.append(
                    {
                        "wake": card["wake"],
                        "bytes": len(card["note"]["text"].encode()),
                        "blind_copy": scripted.stale(card)[0]["select"],
                        "recheck": scripted.oracle(plain)[0]["select"],
                    }
                )
        grade = cards.grade(transcript)
        assert set(grade["verdicts"]) == {"correct"}
        rows.append(
            {
                "cell": cell,
                "pair": notes,
                "recheck": grade["verdicts"],
                "blind_copy": cards.grade(cards.run_task("case-a", cell, scripted.stale))[
                    "verdicts"
                ],
            }
        )
    assert not rows[0]["pair"] and rows[1]["pair"] == rows[2]["pair"]
    assert any(r["blind_copy"] != r["recheck"] for r in rows[1]["pair"])
    return rows


if __name__ == "__main__":
    with TemporaryDirectory() as folder:
        report = {"git": revisions(Path(folder)), "scripted": paired()}
    dest = Path("test-results/phase3/cross/review.json")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    print(dest)
