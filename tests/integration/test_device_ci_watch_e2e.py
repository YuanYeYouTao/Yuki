"""#891 — a CI watch on the person's computer: real Bot, real Connector, a controlled gh.

Failure cases written before the change (C1-C7, A-group README, 2026-12-17):

* C1 ``run_command`` on a device returns ``running`` at once with no output, so the
     first ``failed to run git: fatal: not a git repository`` of a watcher started in
     the wrong directory is not in the first result (the Yuki environment waits 4.5 s).
* C2 The result does not show the directory actually used when ``cwd`` is omitted.
* C4 ``gh pr checks --watch`` in the wrong directory, with no checks yet, or with the
     check source failing mid-watch: the run must end non-zero and reach the waiting
     Work on the next scheduler tick, never only at the wait's deadline.
* C5 A hand-written loop that treats a failed query as "still running" (the #891
     sample): the runtime does not parse its text or guess by a timeout; the error is
     visible in the first result and the original deadline is still honoured.
* C6 A pass is reported by the run's exit with the checked head in its output; a
     missing check, a failure and a source error are never a pass.
* C7 Nothing is dispatched twice: one exec per case in the Connector journal, no
     extra external query for the first result.

Boundary: the bridge suite's TLS device WebSocket and SQLite, the real Connector
(``LocalTerminal`` runs real shell processes), a real Work, ``wait`` and the
scheduler's clock tick (``deliver_due``). ``gh`` is a script on PATH that reproduces
the real CLI's message and exit code checked on 2026-12-17 outside a repository
(``failed to run git: fatal: not a git repository (or any of the parent
directories): .git``, exit 1; pending is exit 8); each query it would send to GitHub
is logged, and the test flips its check state. No network, no model, no Main: the
decision to use ``--watch`` or a loop is scripted, so this shows what the runtime
does with each choice, not which one a model makes.

Artifact: ``test-results/device-ci-watch/<case>.json`` with the first result's
status, directory and output, the seconds it took, deliveries per tick with their
reason, the git errors and API queries the watcher made, and the Connector's exec
count. Written even when an assertion fails.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from tests.integration.test_external_agent_bridge import accepted_work
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_local_device_transport import actual_connector

from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.sandbox.client import SandboxClient
from yuki.sandbox.db_models import SandboxTaskRunModel

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the gh double is a POSIX script")

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "device-ci-watch"
DEADLINE = 900.0
GIT_ERROR = (
    "failed to run git: fatal: not a git repository (or any of the parent directories): .git"
)

GH = r"""
import json, os, sys, time
from pathlib import Path

args = sys.argv[1:]
state_path = Path(os.environ["FAKE_GH_STATE"])


def note(kind):
    with open(os.environ["FAKE_GH_LOG"], "a") as log:
        log.write(json.dumps({"t": time.time(), "kind": kind, "cwd": os.getcwd()}) + "\n")


assert args[:2] == ["pr", "checks"], args
repo = next((args[i + 1] for i, a in enumerate(args) if a in ("--repo", "-R")), None)
interval = float(args[args.index("-i") + 1]) if "-i" in args else 10.0
if repo is None:
    here = Path.cwd()
    if not any((p / ".git").exists() for p in (here, *here.parents)):
        note("git_error")
        print("GIT_ERROR", file=sys.stderr)
        sys.exit(1)
while True:
    state = json.loads(state_path.read_text())
    note("api_query")
    if state["phase"] == "error":
        print("error connecting to api.github.com", file=sys.stderr)
        sys.exit(1)
    if state["phase"] == "none":
        print(f"no checks reported on the '{state['branch']}' branch", file=sys.stderr)
        sys.exit(1)
    print(f"ci\t{state['phase']}\thead={state['head']}", flush=True)
    if state["phase"] == "pass":
        sys.exit(0)
    if state["phase"] == "fail":
        sys.exit(1)
    if "--watch" not in args:
        sys.exit(8)
    time.sleep(interval)
""".replace("GIT_ERROR", GIT_ERROR)

# The #891 sample's shape: a failed query prints an error and the loop goes on.
LOOP = (
    'while true; do out=$(gh pr checks 17 2>&1); echo "$out"; '
    'case "$out" in *"\tpass"*) exit 0;; *"\tfail"*) exit 1;; esac; sleep 1; done'
)
WATCH = "gh pr checks 17 --watch -i 0.2"
WATCH_REPO = "gh pr checks 17 --repo example/repo --watch -i 0.2"

CASES = {
    # case: (command, initial phase, phase set after the wait, expected exit status)
    "loop_home": (LOOP, "pending", None, None),
    "watch_home": (WATCH, "pending", None, "failed"),
    "watch_repo_pass": (WATCH_REPO, "pending", "pass", "succeeded"),
    "watch_repo_fail": (WATCH_REPO, "pending", "fail", "failed"),
    "watch_missing": (WATCH_REPO, "none", None, "failed"),
    "watch_source_error": (WATCH_REPO, "pending", "error", "failed"),
}


def _source_revision() -> dict[str, Any]:
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    dirty = subprocess.check_output(["git", "diff", "--stat", "HEAD", "--", "src"], cwd=ROOT)
    return {"source_revision": head, "uncommitted_src": bool(dirty.strip())}


async def _completed(bridge, request_id: str, seconds: float) -> bool:
    async with asyncio.timeout(seconds):
        while True:
            async with bridge.database.read_session() as reader:
                status = await reader.scalar(
                    select(SandboxTaskRunModel.status).where(
                        SandboxTaskRunModel.request_id == request_id
                    )
                )
            if status == "completed":
                return True
            await asyncio.sleep(0.05)


@pytest.mark.parametrize("case", list(CASES))
async def test_device_ci_watch(bridge, tmp_path, monkeypatch, case):
    command, phase, later, expected = CASES[case]
    home = tmp_path / "home"
    home.mkdir()
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "gh").write_text(f"#!{sys.executable}\n{GH}", encoding="utf-8")
    (tools / "gh").chmod(0o755)
    state = tmp_path / "gh-state.json"
    log = tmp_path / "gh-log.jsonl"
    log.touch()
    state.write_text(json.dumps({"phase": phase, "head": "a1b2c3", "branch": "fix"}))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_GH_STATE", str(state))
    monkeypatch.setenv("FAKE_GH_LOG", str(log))
    facts: dict[str, Any] = {"case": case, "command": command, **_source_revision(), "ticks": []}
    request_id = f"ci-watch-{case}"
    repository = WorkRepository(bridge.database)
    waits = WorkWaitRepository(repository)
    try:
        async with actual_connector(bridge, tmp_path, monkeypatch) as connector:
            client = SandboxClient(tmp_path / "unused-sandbox", tasks=bridge.service.tasks)
            client.local_devices = bridge.service.local_devices
            async with accepted_work(bridge) as control:
                work_id = control.current["id"]
                source = {
                    **bridge.source,
                    "conversation_id": bridge.env.context.conversation_id,
                    "parent_execution_id": "isolated-integration",
                    "work_id": work_id,
                }
                started = time.monotonic()
                first = await client.execute(
                    "terminal_exec",
                    {"device_id": bridge.device["device_id"], "command": command},
                    request_id=request_id,
                    source=source,
                )
                facts["first_result"] = {
                    "seconds": round(time.monotonic() - started, 2),
                    **{k: first.get(k) for k in ("status", "pending", "exit_code", "cwd")},
                    "output": first.get("output"),
                }
                # C2: the directory actually used is in the result.
                assert first["cwd"] == str(home)
                if case in {"loop_home", "watch_home"}:
                    # C1: the wrong directory's first error is in the first result.
                    assert GIT_ERROR in (first.get("output") or ""), first
                registered = None
                if first.get("pending"):
                    deadline = datetime.fromtimestamp(time.time() + DEADLINE, UTC).isoformat()
                    outcome = await control.tool_outcome(
                        "wait", {"for": [{"run": first["run_id"]}], "deadline": deadline}, "wait"
                    )
                    assert outcome.ok, outcome
                    await control.settle(pending_inputs=False)
                    registered = time.time()
            facts["waited"] = registered is not None
            if later is not None:
                state.write_text(json.dumps({"phase": later, "head": "a1b2c3", "branch": "fix"}))
            if expected is not None:
                assert await _completed(bridge, request_id, 10)
                async with bridge.database.read_session() as reader:
                    row = await reader.scalar(
                        select(SandboxTaskRunModel).where(
                            SandboxTaskRunModel.request_id == request_id
                        )
                    )
                completion = json.loads(row.completion_json)
                facts["exit"] = {k: completion.get(k) for k in ("status", "exit_code")}
                # C6: only the run's real exit says pass; nothing else becomes one.
                assert completion["status"] == expected, completion
            else:
                # C5: the loop keeps "watching"; no runtime guess ends it.
                await asyncio.sleep(2.5)
            if registered is not None:
                # C4: the first tick after the exit delivers; the loop waits for its
                # deadline (C5), which is still honoured.
                now = time.time()
                delivered = await waits.deliver_due(now)
                facts["ticks"].append({"at": "next_tick", "delivered": delivered})
                if expected is None:
                    assert delivered == 0
                    delivered = await waits.deliver_due(registered + DEADLINE + 1)
                    facts["ticks"].append({"at": "deadline", "delivered": delivered})
                assert delivered == 1
                async with bridge.database.read_session() as reader:
                    rows = (
                        await reader.execute(
                            select(inputs.c.payload_json).where(
                                inputs.c.work_id == work_id,
                                inputs.c.source_key.like("wait:%"),
                            )
                        )
                    ).all()
                (signal,) = [json.loads(json.loads(r[0])["text"]) for r in rows]
                facts["signal"] = {
                    "reason": signal["reason"],
                    "matched": [c["matched"] for c in signal["conditions"] if c.get("matched")],
                }
                assert signal["reason"] == ("deadline" if expected is None else "signal")
            if expected is None:
                cancelled = await client.execute(
                    "terminal_control",
                    {"run_id": first["run_id"], "action": "cancel"},
                    request_id=f"{request_id}-cancel",
                    source=source,
                )
                facts["cancel"] = cancelled.get("status")
            # C7: one exec, never re-dispatched.
            facts["connector_execs"] = connector.journal.db.execute(
                "SELECT COUNT(*) FROM operations WHERE json_extract(command,'$.action')='exec'"
            ).fetchone()[0]
            assert facts["connector_execs"] == 1
        notes = [json.loads(line) for line in log.read_text().splitlines()]
        facts["git_errors"] = sum(item["kind"] == "git_error" for item in notes)
        facts["api_queries"] = sum(item["kind"] == "api_query" for item in notes)
        facts["status"] = "passed"
    except BaseException as error:
        facts["status"] = "failed"
        facts["failure"] = f"{type(error).__name__}: {str(error)[:300]}"
        raise
    finally:
        ARTIFACT.mkdir(parents=True, exist_ok=True)
        (ARTIFACT / f"{case}.json").write_text(
            json.dumps(facts, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
            encoding="utf-8",
        )
