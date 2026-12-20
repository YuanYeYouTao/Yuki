"""Rerun the P0 probe offline and fold its facts into a stable, desensitized results.json.

    python -B docs/architecture/experiments/agent-os-2026-12-15/replay.py           # write
    python -B docs/architecture/experiments/agent-os-2026-12-15/replay.py --check   # compare
    python -B docs/architecture/experiments/agent-os-2026-12-15/replay.py -k restart  # subset

This directory is not a tests package. probe.py is created exclusively as
tests/integration/test_research_os.py (an existing file there stops the run untouched), run
with pytest, and only that created copy is deleted. Per-case facts land in
test-results/os-p0/cases/. results.json keeps the source digest, per-case status with the
first failing frame, and the facts. Subset runs never write results.json.

Git is not read. The recorded digest covers src/ and the fixtures in HELPERS. To rerun on
3fa9ef63, the reviewer checks it out separately (e.g. `git worktree add <dir> 3fa9ef63`),
copies probe.py, replay.py and results.json into the same directory there, and runs --check.
A matching source digest shows the recorded run used that tree; a differing digest means
the facts are evidence for some other tree, whatever the declared checkout says.
"""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
COPY = ROOT / "tests/integration/test_research_os.py"
OUT = ROOT / "test-results/os-p0"
JUNIT = OUT / "junit.xml"
RESULTS = HERE / "results.json"
HELPERS = [
    "tests/conftest.py",
    "tests/integration/test_execution_continuity_e2e.py",
    "tests/integration/test_model_invocation_request_kind_e2e.py",
    "tests/integration/test_work_foreground_e2e.py",
    "tests/support/correctness_wire.py",
    "tests/support/fixed_contract_fixture.py",
    "tests/support/social_identity_cases.py",
    "tests/unit/test_work_owner_recovery.py",
]


def digest(paths):
    hasher = hashlib.sha256()
    for path in sorted(paths):
        hasher.update(path.relative_to(ROOT).as_posix().encode() + b"\0" + path.read_bytes())
    return hasher.hexdigest()


def run(select):
    shutil.rmtree(OUT / "cases", ignore_errors=True)
    OUT.mkdir(parents=True, exist_ok=True)
    JUNIT.unlink(missing_ok=True)
    try:
        with open(COPY, "xb") as handle:
            handle.write((HERE / "probe.py").read_bytes())
    except FileExistsError:
        sys.exit(f"{COPY.relative_to(ROOT)} exists; left untouched, nothing run")
    command = [
        sys.executable, "-B", "-m", "pytest", COPY.relative_to(ROOT).as_posix(), "-q",
        "-p", "no:cacheprovider", "--basetemp", str(OUT / "tmp"), "--junitxml", str(JUNIT),
    ]  # fmt: skip
    if select:
        command += ["-k", select]
    try:
        return subprocess.run(command, cwd=ROOT, check=False).returncode
    finally:
        COPY.unlink()


def frame(path, line):
    if path.endswith("test_research_os.py"):
        return f"probe.py:{line}"
    # Paths outside the repository (site-packages, home) keep only their file name.
    return f"{path if not path.startswith('/') else Path(path).name}:{line}"


def collect():
    if not JUNIT.exists():
        sys.exit("pytest wrote no junit.xml; no results")
    status = {}
    for case in ET.parse(JUNIT).iter("testcase"):
        failure = next((c for c in case if c.tag in {"failure", "error", "skipped"}), None)
        if failure is None:
            status[case.get("name")] = {"status": "passed"}
            continue
        frames = re.findall(r"^(\S+\.py):(\d+):", failure.text or "", re.MULTILINE)
        status[case.get("name")] = {
            "status": failure.tag,
            "deepest_frame": frame(*frames[-1]) if frames else None,
            "probe_line": next(
                (frame(*f) for f in reversed(frames) if f[0].endswith("test_research_os.py")),
                None,
            ),
        }
    facts = {p.stem: json.loads(p.read_text()) for p in sorted((OUT / "cases").glob("*.json"))}
    return {
        "declared_checkout": "3fa9ef63 as handed over; verify by source_sha256, see replay.py",
        "probe_sha256": digest([HERE / "probe.py"]),
        "source_sha256": digest([*(ROOT / "src").rglob("*.py"), *(ROOT / h for h in HELPERS)]),
        "command": "python -B docs/architecture/experiments/agent-os-2026-12-15/replay.py",
        "summary": {
            key: sum(s["status"] == key for s in status.values())
            for key in ("passed", "failure", "error", "skipped")
        },
        "status": status,
        "facts": facts,
    }


def first_difference(old, new, path="$"):
    if type(old) is not type(new):
        return path
    if isinstance(old, dict):
        for key in sorted(old.keys() | new.keys()):
            if key not in old or key not in new:
                return f"{path}.{key}"
            if found := first_difference(old[key], new[key], f"{path}.{key}"):
                return found
        return None
    if isinstance(old, list):
        if len(old) != len(new):
            return f"{path}[len {len(old)} -> {len(new)}]"
        for index, (a, b) in enumerate(zip(old, new, strict=True)):
            if found := first_difference(a, b, f"{path}[{index}]"):
                return found
        return None
    return None if old == new else path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("-k", dest="select")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    code = run(args.select)
    if args.select:
        return code
    current = collect()
    encoded = json.dumps(current, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if not args.check:
        RESULTS.write_text(encoded)
        return code
    recorded = json.loads(RESULTS.read_text())
    differs = 0
    for part in ("source_sha256", "probe_sha256", "summary", "status", "facts"):
        found = first_difference(recorded.get(part), current[part], part)
        differs += bool(found)
        print(f"{part}: {'first difference at ' + found if found else 'identical'}")
    same = RESULTS.read_text() == encoded
    print("results.json byte-identical" if same else "results.json differs")
    return code or differs or int(not same)


if __name__ == "__main__":
    sys.exit(main())
