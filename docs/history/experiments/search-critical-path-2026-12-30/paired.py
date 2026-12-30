"""From the repo root run four alternating pairs on one fixed production baseline."""

import csv
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

base = "34c62452"
modified = (
    "capabilities/results.py",
    "tool_results/artifacts.py",
    "tool_results/json_length.py",
    "web/bridge_state.py",
)
probe = Path(__file__).with_name("measure.py")
suite = "tests/integration/test_search_critical_path_e2e.py"
scenarios = ("direct", "search", "bridge", "parallel", "dependent", "large")
out = Path("test-results/search-critical-path")
out.mkdir(exist_ok=True, parents=True)

with tempfile.TemporaryDirectory() as tmp:
    old = Path(tmp) / "src"
    new = Path(tmp) / "candidate"
    snapshot = subprocess.check_output(["git", "archive", base, "src"])
    subprocess.run(["tar", "-xf", "-", "-C", tmp], input=snapshot, check=True)
    shutil.copytree(old, new, symlinks=True)
    for path in modified:
        shutil.copy2(Path("src/yuki") / path, new / "yuki" / path)
    for tree in (old, new):
        (tree / "yuki/_native").symlink_to(Path("src/yuki/_native").resolve())
    for pair in range(4):
        for tree in (old, new) if pair % 2 == 0 else (new, old):
            dst = out / f"{'old' if tree == old else 'new'}-{pair + 1}"
            dst.mkdir(exist_ok=True)
            env = dict(
                os.environ,
                PYTHONPATH=os.pathsep.join((str(tree), "packages/yuki-agent-connector/src")),
            )
            result = subprocess.check_output([sys.executable, "-B", str(probe)], env=env)
            (dst / "boundary.json").write_bytes(result)
            subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "pytest",
                    "-q",
                    "--tb=short",
                    "-o",
                    f"pythonpath={tree} packages/yuki-agent-connector/src",
                    suite,
                    f"--junitxml={dst}/suite.xml",
                ],
                env=env,
                check=True,
            )
            for name in scenarios:
                shutil.copy2(out / f"{name}.json", dst)
        before, after = (
            json.loads((out / f"{mode}-{pair + 1}/boundary.json").read_text())
            for mode in ("old", "new")
        )
        assert before["page_sha256"] == after["page_sha256"]

with (out / "samples.csv").open("w", newline="") as stream:
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(
        (
            "sample",
            "case",
            "main",
            "bridge",
            "rest",
            "pages",
            "tool_union_ms",
            "main_union_ms",
            "first_main_start_ms",
            "read_result_ms",
            "send_ms",
            "first_ms",
            "answer_ms",
            "complete_ms",
        )
    )
    for pair in range(4):
        for mode in ("old", "new"):
            sample = f"{mode}-{pair + 1}"
            for name in scenarios:
                row = json.loads((out / sample / f"{name}.json").read_text())
                spans = row["intervals_ms"]
                measured = list(zip(row["tool_calls"], spans["tool"], strict=True))
                writer.writerow(
                    (
                        sample,
                        name,
                        *(len(spans.get(k, ())) for k in ("main", "bridge", "web_http", "page")),
                        *(round(row["union_ms"][k], 3) for k in ("tool", "main")),
                        round(spans["main"][0][0], 3),
                        *(
                            round(sum(b - a for tool, (a, b) in measured if tool == k), 3)
                            for k in ("read_result", "send")
                        ),
                        *(
                            round(row[k], 3)
                            for k in ("first_confirmation_ms", "answer_ms", "complete_ms")
                        ),
                    )
                )
