"""Alternate two source archives under the same Python and local HTTP harness."""

import argparse
import csv
import io
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import tracemalloc
from pathlib import Path
from xml.etree import ElementTree

import pytest

SOURCE = Path(__file__).resolve()
ROOT = SOURCE.parents[4]
TESTS = [
    "tests/integration/test_runtime_dispatch_cost_e2e.py",
    "tests/integration/test_runtime_tool_handoff_e2e.py",
]


class Allocations:
    """Separate run. Compare Python allocations across whole HTTP test calls."""

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_call(self, item):
        tracemalloc.start()
        try:
            yield
        finally:
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            target = Path(os.environ["YUKI_RUNTIME_SAMPLE"]) / f"{item.name}.json"
            target.write_text(json.dumps(dict(peak_python_bytes=peak)) + "\n")


def extract(ref, destination):
    revision = subprocess.check_output(
        ["git", "rev-parse", "--verify", f"{ref}^{{commit}}"], cwd=ROOT, text=True
    ).strip()
    archive = subprocess.check_output(
        [
            "git",
            "archive",
            revision,
            "--",
            "src",
            "tests",
            "config",
            "pyproject.toml",
            "packages/yuki-agent-connector/src",
            "migrations",
            "alembic.ini",
        ],
        cwd=ROOT,
    )
    with tarfile.open(fileobj=io.BytesIO(archive)) as files:
        files.extractall(destination, filter="data")
    for path in TESTS:
        shutil.copyfile(ROOT / path, destination / path)
    native = ROOT / "src/yuki/_native"
    if native.exists():
        shutil.copytree(native, destination / "src/yuki/_native")
    return revision


def run(source, target, *, heap=False):
    target.mkdir(parents=True)
    args = [sys.executable, str(SOURCE), "--heap"] if heap else [sys.executable, "-m", "pytest"]
    args.extend([*TESTS, "-q", "--tb=short", f"--junitxml={target / 'results.xml'}"])
    env = dict(os.environ, YUKI_RUNTIME_SAMPLE=str(target))
    env["PYTHONPATH"] = os.pathsep.join(
        str(source / part) for part in ("src", "packages/yuki-agent-connector/src")
    )
    with (target / "run.log").open("w") as log:
        process = subprocess.run(args, cwd=source, env=env, stdout=log, stderr=subprocess.STDOUT)
    report = ElementTree.parse(target / "results.xml")
    failed = [
        case.attrib["name"]
        for case in report.iter("testcase")
        if case.find("failure") is not None or case.find("error") is not None
    ]
    print(target.name, "failed", failed, flush=True)
    return process.returncode, failed


def summarize(sample):
    """Retain per-trial values. Never add overlapping writer/HTTP intervals."""
    rows = []
    for path in sorted(sample.glob("*-*/*.json")):
        revision, trial = path.parent.name.split("-")
        data = json.loads(path.read_text())
        events = data.get("events", ()) if isinstance(data, dict) else data
        facts = (
            {key: value for key, value in data.items() if isinstance(value, int)}
            if isinstance(data, dict)
            else {}
        )
        if isinstance(data, dict) and "samples" in data:
            facts["resolved"] = data["samples"][0]["resolved"]
        if events and "counts" in events[-1]:
            facts.update(events[-1]["counts"], duration_us=events[-1]["us"])
            start = None
            for event in events:
                if event["stage"] in {"cold", "warm"}:
                    start = event
                elif event["stage"] == "http_send" and start:
                    phase = start["stage"]
                    facts[f"{phase}_us"] = event["us"] - start["us"]
                    facts[f"{phase}_checkouts"] = event["counts"]["checkouts"] - start[
                        "counts"
                    ].get("checkouts", 0)
                    start = None
        rows.append(dict(case=path.stem, revision=revision, trial=trial, **facts))
    with (sample / "samples.csv").open("w", newline="") as output:
        labels = dict.fromkeys(key for row in rows for key in row)
        writer = csv.DictWriter(output, labels, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def compare():
    parser = argparse.ArgumentParser()
    parser.add_argument("baseline")
    parser.add_argument("candidate")
    parser.add_argument("--repeat", type=int, default=3)
    args = parser.parse_args()
    output = ROOT / "test-results/phase3/runtime"
    output.mkdir(parents=True, exist_ok=True)
    sample = Path(tempfile.mkdtemp(prefix="paired-", dir=output))
    print(sample, flush=True)
    failed = False
    with tempfile.TemporaryDirectory(dir=output) as directory:
        paths = {name: Path(directory) / name for name in ("before", "after")}
        revisions = {
            name: extract(ref, paths[name])
            for name, ref in zip(paths, (args.baseline, args.candidate), strict=True)
        }
        (sample / "run.json").write_text(
            json.dumps(
                dict(
                    sources=revisions,
                    python=platform.python_version(),
                    sqlite=sqlite3.sqlite_version,
                    tests=TESTS,
                    repeat=args.repeat,
                ),
                indent=2,
            )
            + "\n"
        )
        for number in range(args.repeat + 1):
            suffix = str(number + 1) if number < args.repeat else "heap"
            for name, path in paths.items():
                status, failures = run(path, sample / f"{name}-{suffix}", heap=suffix == "heap")
                if status:
                    # The original baseline loses distinct cache hints on equal messages.
                    if not (
                        name == "before"
                        and status == 1
                        and failures == ["test_cold_rendering_hints_and_changed_observations"]
                    ):
                        failed = True
    summarize(sample)
    return int(failed)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--heap"]:
        sys.exit(
            pytest.main(
                [*sys.argv[2:], "-k", "terminal_does_not_hide_suffix"], plugins=[Allocations()]
            )
        )
    sys.exit(compare())
