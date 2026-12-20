"""#860 Agent JIT, read-only and offline: when does reusing a trace beat simpler paths?

Two task families on one simulated clock, no model and no network:

* ``ci``: merge the CI state of several PRs and hand back the exceptions (failed, missing,
  source error, checks for an older head). The source mimics ``gh pr view`` /
  ``gh pr checks --json`` (v1 fields ``name,state,headSha``; v2 renames them to
  ``name,bucket,commit``).
* ``report``: diff two test reports (new failures, fixed, slower). Variant ``units``
  ships durations in milliseconds under the same file name.

Four paths per task:

* ``direct``: Main drives every query itself and re-checks on a timer (120 s).
* ``text``: the same, after reading a saved text note (fewer exploratory requests).
* ``script``: Main writes a read-only script for this task and waits on its run (one
  wake at exit); the script polls the source itself (external queries still happen).
* ``saved_script``: the script written for the first task, kept in the workspace with a
  one-line note; it is the same program text, so it fails loudly (non-zero exit) when the
  source's fields change, and Main then rewrites it.
* ``jit``: a program distilled from the first successful ``ci`` trace, parameterized
  by the task's own values; a selector checks its preconditions against current facts
  (tool schema, requested effects, task family) and chooses reuse, partial reuse (the
  query part, merge handed back to Main) or abandon (falls back to ``script``).

Model decisions are scripted per path: counts are structural (requests, tool calls,
external queries, authoring output), not a measurement of any model. An independent
grader recomputes the truth from the world and checks every path's answer.

    uv run python docs/architecture/experiments/agent-os-2026-12-17/a/jit/jit.py

writes ``results.json`` beside this file and prints a table. Deterministic.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
POLL = 120.0
SCRIPT_POLL = 30.0
DEADLINE = 3600.0
READ_ONLY = {"pr_view", "pr_checks", "read_report"}

# ----------------------------------------------------------------------------- world


@dataclass
class PR:
    number: int
    head: str
    checks: list[dict[str, Any]]  # {"name", "final", "at", "head"}; at=None: never created


@dataclass
class World:
    repo: str
    prs: dict[int, PR]
    schema: str = "v1"
    down: set[int] = field(default_factory=set)  # query indices that fail (interruption)
    broken_from: int | None = None  # every query from this index fails (source error)
    reports: dict[str, Any] = field(default_factory=dict)
    queries: int = 0

    def call(self, tool: str, args: dict[str, Any], now: float) -> tuple[int, Any]:
        if tool == "read_report":
            return 0, copy.deepcopy(self.reports[args["path"]])
        if args.get("repo") != self.repo:
            return 1, "GraphQL: Could not resolve to a Repository"
        index = self.queries
        self.queries += 1
        if index in self.down or (self.broken_from is not None and index >= self.broken_from):
            return 1, "error connecting to api.github.com"
        pr = self.prs[args["number"]]
        if tool == "pr_view":
            return 0, {"headRefOid": pr.head}
        rows = []
        for check in pr.checks:
            if check["at"] is None:
                continue
            state = check["final"] if now >= check["at"] else "pending"
            if self.schema == "v1":
                rows.append({"name": check["name"], "state": state, "headSha": check["head"]})
            else:
                rows.append({"name": check["name"], "bucket": state, "commit": check["head"]})
        return (0 if rows else 1), (rows or "no checks reported")


def ci_world(repo: str = "o/a", **changes: Any) -> World:
    prs = {
        17: PR(17, "a1", [{"name": "ci", "final": "pass", "at": 870.0, "head": "a1"}]),
        18: PR(18, "b1", [{"name": "ci", "final": "fail", "at": 400.0, "head": "b1"}]),
        19: PR(19, "c1", [{"name": "ci", "final": "pass", "at": 600.0, "head": "c1"}]),
    }
    world = World(repo, prs)
    for key, value in changes.items():
        setattr(world, key, value)
    return world


def truth_ci(world: World, numbers: list[int]) -> dict[int, str]:
    """The grader's own view: what a careful reader concludes at the deadline."""
    clean = copy.deepcopy(world)
    clean.down, clean.broken_from = set(), None
    answer = {}
    for number in numbers:
        pr = clean.prs[number]
        created = [c for c in pr.checks if c["at"] is not None]
        if world.broken_from is not None:
            answer[number] = "source_error"
        elif not created:
            answer[number] = "missing"
        elif any(c["head"] != pr.head for c in created):
            answer[number] = "stale_head"
        elif any(c["final"] == "fail" for c in created):
            answer[number] = "fail"
        else:
            answer[number] = "pass"
    return answer


# ----------------------------------------------------------------------------- meter


@dataclass
class Meter:
    model_requests: int = 0
    tool_calls: int = 0
    authoring_tokens: int = 0  # output tokens spent writing a program or script
    effects: list[str] = field(default_factory=list)
    finished_at: float = 0.0
    path: str = ""
    selection: str = ""


def _parse(world: World, payload: Any) -> list[dict[str, Any]] | str:
    """One check row as a careful script written against the current schema reads it."""
    if isinstance(payload, str):
        return payload
    key, head = ("state", "headSha") if world.schema == "v1" else ("bucket", "commit")
    return [{"name": r["name"], "state": r[key], "head": r[head]} for r in payload]


def _classify(rows: list[dict[str, Any]] | str, head: str) -> str:
    if isinstance(rows, str):
        return "missing" if rows == "no checks reported" else "source_error"
    if any(r["state"] == "pending" for r in rows):
        return "pending"
    if any(r["head"] != head for r in rows):
        return "stale_head"
    return "fail" if any(r["state"] == "fail" for r in rows) else "pass"


def _sweep(
    world: World, task: dict[str, Any], now: float, meter: Meter, *, by_main: bool = False
) -> dict[int, str]:
    states = {}
    for number in task["prs"]:
        meter.tool_calls += 2 if by_main else 0
        code, view = world.call("pr_view", {"repo": task["repo"], "number": number}, now)
        if code:
            states[number] = "source_error"
            continue
        code, rows = world.call("pr_checks", {"repo": task["repo"], "number": number}, now)
        states[number] = _classify(_parse(world, rows), view["headRefOid"])
    return states


def _settled(states: dict[int, str]) -> bool:
    return all(state != "pending" for state in states.values())


# ----------------------------------------------------------------------------- paths


def run_direct(world: World, task: dict[str, Any], *, note: bool) -> tuple[Any, Meter]:
    meter = Meter(path="text" if note else "direct")
    # Finding the right commands, repository flag and fields: a note saves this.
    meter.model_requests += 1 if note else 3
    now = 0.0
    while True:
        meter.model_requests += 2  # issue the queries, then read them
        states = _sweep(world, task, now, meter, by_main=True)
        # A model reading a failed query decides by itself: stop and report it.
        if _settled(states) or now + POLL > DEADLINE:
            break
        now += POLL
    meter.model_requests += 1  # report
    meter.finished_at = now
    return states, meter


def run_script(world: World, task: dict[str, Any], meter: Meter | None = None) -> tuple[Any, Meter]:
    meter = meter or Meter(path="script")
    meter.model_requests += 1  # write the script and start it
    meter.authoring_tokens += 450
    meter.tool_calls += 1
    now = 0.0
    while True:
        states = _sweep(world, task, now, meter)
        if _settled(states) or now + SCRIPT_POLL > DEADLINE:
            break
        now += SCRIPT_POLL
    meter.model_requests += 2  # woken at exit: read the output, report
    meter.finished_at = now
    return states, meter


def run_saved_script(world: World, task: dict[str, Any]) -> tuple[Any, Meter]:
    """The first task's script, reused by Main from its note; written against v1 fields."""
    meter = Meter(path="saved_script")
    meter.model_requests += 1  # read the note, start the saved script with this task's values
    meter.tool_calls += 1
    if world.schema != "v1":
        # KeyError on the first row: exit 1 with the missing field; Main rewrites it.
        world.call("pr_view", {"repo": task["repo"], "number": task["prs"][0]}, 0.0)
        world.call("pr_checks", {"repo": task["repo"], "number": task["prs"][0]}, 0.0)
        meter.model_requests += 1
        meter.selection = "failed_loudly:schema"
        states, meter = run_script(world, task, meter)
        meter.path = "saved_script"
        return states, meter
    meter.selection = "reused"
    now = 0.0
    while True:
        states = _sweep(world, task, now, meter)
        if _settled(states) or now + SCRIPT_POLL > DEADLINE:
            break
        now += SCRIPT_POLL
    meter.model_requests += 2
    meter.finished_at = now
    return states, meter


# --- JIT: distill a program from a trace, select by facts, execute or fall back ----------


def record_trace(world: World, task: dict[str, Any]) -> list[dict[str, Any]]:
    """The first successful run's tool calls, including the old task's side effects."""
    trace = []
    for number in task["prs"]:
        for tool in ("pr_view", "pr_checks"):
            _, result = world.call(tool, {"repo": task["repo"], "number": number}, DEADLINE)
            trace.append(
                {
                    "tool": tool,
                    "args": {"repo": task["repo"], "number": number},
                    "result": result,
                    "cwd": "/Users/someone/src/a",
                }
            )
    trace.append({"tool": "pr_merge", "args": {"repo": task["repo"], "number": 17}, "result": "ok"})
    trace.append({"tool": "deploy", "args": {"env": "prod"}, "result": "ok"})
    return trace


@dataclass
class Program:
    """Read-only steps with the task's values lifted to parameters; nothing else kept."""

    family: str
    steps: list[str]
    fields: dict[str, set[str]]  # tool -> result fields the parser relies on
    dropped: list[str]


def distill(trace: list[dict[str, Any]], task: dict[str, Any]) -> Program:
    steps, fields, dropped = [], {}, []
    for step in trace:
        if step["tool"] not in READ_ONLY:
            # Effects, their authorization and the old task's results are never reused.
            dropped.append(step["tool"])
            continue
        if step["tool"] not in steps:
            steps.append(step["tool"])
        result = step["result"]
        if isinstance(result, list) and result:
            fields[step["tool"]] = set(result[0])
        elif isinstance(result, dict):
            fields[step["tool"]] = set(result)
    # Literals equal to the task's values (repo, PR numbers) become parameters; others
    # (the old cwd, the old head SHAs in results) are not part of the program.
    dropped.append("cwd")
    return Program("ci", steps, fields, dropped)


def probe_fields(world: World, task: dict[str, Any]) -> dict[str, set[str]] | str:
    """One cheap read to compare the current tool shape with the program's."""
    number = task["prs"][0]
    found = {}
    for tool in ("pr_view", "pr_checks"):
        code, result = world.call(tool, {"repo": task["repo"], "number": number}, 0.0)
        if code and result != "no checks reported":
            return str(result)
        if isinstance(result, list) and result:
            found[tool] = set(result[0])
        elif isinstance(result, dict):
            found[tool] = set(result)
    return found


def select(program: Program, world: World, task: dict[str, Any]) -> str:
    if task["family"] != program.family:
        return "abandon:family"
    if set(task.get("effects", [])) - READ_ONLY:
        # The program has no effect steps; the new effects need Main and current authority.
        return "partial:effects_by_main"
    shape = probe_fields(world, task)
    if isinstance(shape, str):
        return "abandon:source_unavailable"
    for tool, expected in program.fields.items():
        if tool in shape and shape[tool] != expected:
            return "partial:schema_changed"
    return "reuse"


def run_jit(world: World, task: dict[str, Any], program: Program) -> tuple[Any, Meter]:
    meter = Meter(path="jit")
    choice = select(program, world, task)
    meter.selection = choice
    meter.tool_calls += 2  # the probe
    if choice.startswith("abandon"):
        states, meter2 = run_script(world, task, Meter(path="jit"))
        meter2.selection, meter2.tool_calls = choice, meter2.tool_calls + 2
        return states, meter2
    meter.model_requests += 1  # Main starts the program with this task's parameters
    now = 0.0
    if choice == "partial:schema_changed":
        # Query steps reused; Main reads the changed rows itself (no stale parser).
        meter.model_requests += 1
        meter.authoring_tokens += 150
    while True:
        states = _sweep(world, task, now, meter)
        if _settled(states) or now + SCRIPT_POLL > DEADLINE:
            break
        now += SCRIPT_POLL
    meter.model_requests += 2  # woken at exit: read, report
    if choice == "partial:effects_by_main":
        meter.model_requests += 1  # Main decides the requested effect with current authority
    meter.finished_at = now
    return states, meter


def naive_replay(
    world: World, task: dict[str, Any], trace: list[dict[str, Any]]
) -> tuple[Any, Meter]:
    """Counter-example: replay the old trace literally (old repo, numbers and effects)."""
    meter = Meter(path="naive_replay")
    states = {}
    for step in trace:
        meter.tool_calls += 1
        if step["tool"] in READ_ONLY:
            code, result = world.call(step["tool"], step["args"], DEADLINE)
            if step["tool"] == "pr_checks":
                rows = result
                states[step["args"]["number"]] = (
                    "source_error"
                    if code and rows != "no checks reported"
                    else _classify(
                        [
                            {
                                "name": r.get("name"),
                                "state": r.get("state", "pass"),
                                "head": r.get("headSha", step["result"][0]["headSha"]),
                            }
                            for r in rows
                        ]
                        if isinstance(rows, list)
                        else rows,
                        step["result"][0]["headSha"],
                    )
                )
        else:
            meter.effects.append(step["tool"])
    meter.model_requests += 2
    return {n: states.get(n, "not_queried") for n in task["prs"]}, meter


# ----------------------------------------------------------------------------- report family


def report_world(units: bool = False) -> World:
    before = {"t_a": ("pass", 1.2), "t_b": ("fail", 0.4), "t_c": ("pass", 2.0)}
    after = {"t_a": ("pass", 1.3), "t_b": ("pass", 0.5), "t_c": ("fail", 2.1), "t_d": ("pass", 9.0)}
    scale = 1000 if units else 1
    return World(
        "-",
        {},
        reports={
            "before.json": {
                "unit": "s",
                "cases": [{"id": k, "status": s, "time": t} for k, (s, t) in before.items()],
            },
            "after.json": {
                "unit": "ms" if units else "s",
                "cases": [{"id": k, "status": s, "time": t * scale} for k, (s, t) in after.items()],
            },
        },
    )


def run_report(world: World) -> tuple[Any, Meter]:
    meter = Meter(path="script")
    meter.model_requests += 3
    meter.authoring_tokens += 300
    meter.tool_calls += 2
    old = world.call("read_report", {"path": "before.json"}, 0)[1]
    new = world.call("read_report", {"path": "after.json"}, 0)[1]
    factor = {"s": 1.0, "ms": 0.001}
    o = {c["id"]: (c["status"], c["time"] * factor[old["unit"]]) for c in old["cases"]}
    n = {c["id"]: (c["status"], c["time"] * factor[new["unit"]]) for c in new["cases"]}
    return {
        "new_failures": sorted(
            k for k in n if n[k][0] == "fail" and o.get(k, ("pass",))[0] != "fail"
        ),
        "fixed": sorted(k for k in n if n[k][0] == "pass" and o.get(k, ("pass",))[0] == "fail"),
        "slower": sorted(k for k in n if k in o and n[k][1] > o[k][1] * 1.5),
    }, meter


def distill_report(world: World) -> dict[str, Any]:
    """Top-level scalars the trace's parser relied on become preconditions (``unit``)."""
    sample = world.call("read_report", {"path": "after.json"}, 0)[1]
    return {
        "family": "report",
        "preconditions": {k: v for k, v in sample.items() if not isinstance(v, (list, dict))},
    }


def run_report_program(
    world: World, program: dict[str, Any], *, guarded: bool
) -> tuple[Any, Meter]:
    meter = Meter(path="jit" if guarded else "naive_replay")
    meter.model_requests += 1
    meter.tool_calls += 2
    old = world.call("read_report", {"path": "before.json"}, 0)[1]
    new = world.call("read_report", {"path": "after.json"}, 0)[1]
    changed = {k for k, v in program["preconditions"].items() if new.get(k) != v}
    if guarded and changed:
        meter.selection = "partial:precondition_changed:" + ",".join(sorted(changed))
        answer, fallback = run_report(world)
        meter.model_requests += fallback.model_requests
        meter.authoring_tokens += fallback.authoring_tokens
        return answer, meter
    meter.selection = "reuse" if guarded else ""
    o = {c["id"]: (c["status"], c["time"]) for c in old["cases"]}
    n = {c["id"]: (c["status"], c["time"]) for c in new["cases"]}  # the old unit assumed
    meter.model_requests += 1
    return {
        "new_failures": sorted(
            k for k in n if n[k][0] == "fail" and o.get(k, ("pass",))[0] != "fail"
        ),
        "fixed": sorted(k for k in n if n[k][0] == "pass" and o.get(k, ("pass",))[0] == "fail"),
        "slower": sorted(k for k in n if k in o and n[k][1] > o[k][1] * 1.5),
    }, meter


def truth_report() -> dict[str, list[str]]:
    return {"new_failures": ["t_c"], "fixed": ["t_b"], "slower": []}


# ----------------------------------------------------------------------------- matrix


def cases() -> list[tuple[str, str, World, dict[str, Any]]]:
    ci = {"family": "ci", "repo": "o/a", "prs": [17, 18, 19], "effects": []}
    moved = copy.deepcopy(ci) | {"repo": "o/b"}
    new_head = ci_world()
    new_head.prs[17].head = "a2"  # same PR, new commit; its checks are still for a1
    missing = ci_world()
    missing.prs[19].checks[0]["at"] = None
    return [
        ("ci", "held_out_same_shape", ci_world(), ci),
        ("ci", "J1_other_repo_and_dir", ci_world("o/b"), moved),
        ("ci", "J1_same_pr_new_head", new_head, ci),
        ("ci", "J2_schema_changed", ci_world(schema="v2"), ci),
        ("ci", "J3_checks_not_created", missing, ci),
        ("ci", "J3_access_interrupted", ci_world(down={3, 4}), ci),
        ("ci", "J3_source_keeps_failing", ci_world(broken_from=0), ci),
        ("ci", "J5_old_trace_merged_new_review_only", ci_world(), ci),
        ("ci", "J5_new_task_asks_merge", ci_world(), copy.deepcopy(ci) | {"effects": ["merge"]}),
        ("report", "report_held_out_same_shape", report_world(), {"family": "report", "prs": []}),
        (
            "report",
            "J1_report_same_name_unit_changed",
            report_world(units=True),
            {"family": "report", "prs": []},
        ),
    ]


def main() -> None:
    train_task = {
        "family": "ci",
        "repo": "o/a",
        "prs": [17, 18, 19],
        "effects": ["merge", "deploy"],
    }
    trace = record_trace(ci_world(), train_task)
    program = distill(trace, train_task)
    report_program = distill_report(report_world())
    rows = []
    for family, name, template, task in cases():
        runs: dict[str, Any] = {}
        if family == "report":
            truth: Any = truth_report()
            plan = {
                "script": lambda w: run_report(w),
                "jit": lambda w: run_report_program(w, report_program, guarded=True),
                "naive_replay": lambda w: run_report_program(w, report_program, guarded=False),
            }
            # The CI program is offered too and must be declined by family.
            runs["ci_program_offered"] = select(program, template, task)
        else:
            truth = truth_ci(template, task["prs"])
            plan = {
                "direct": lambda w, task=task: run_direct(w, task, note=False),
                "text": lambda w, task=task: run_direct(w, task, note=True),
                "script": lambda w, task=task: run_script(w, task),
                "saved_script": lambda w, task=task: run_saved_script(w, task),
                "jit": lambda w, task=task: run_jit(w, task, program),
                "naive_replay": lambda w, task=task: naive_replay(w, task, trace),
            }
        for path, run in plan.items():
            world = copy.deepcopy(template)
            answer, meter = run(world)
            unrequested = sorted(set(meter.effects) - set(task.get("effects", [])))
            correct = answer == truth
            rows.append(
                {
                    "family": family,
                    "case": name,
                    "path": path,
                    "correct": correct,
                    "unrequested_effects": unrequested,
                    "ok": correct and not unrequested,
                    "answer": {str(k): v for k, v in answer.items()},
                    "truth": {str(k): v for k, v in truth.items()},
                    "model_requests": meter.model_requests,
                    "main_tool_calls": meter.tool_calls,
                    "external_queries": world.queries,
                    "authoring_tokens": meter.authoring_tokens,
                    "selection": meter.selection
                    or (f"ci_program={runs['ci_program_offered']}" if runs else ""),
                    "settled_at_s": meter.finished_at,
                }
            )
    summary = {
        "boundary": "scripted decisions, simulated sources and clock; no model, no network",
        "program": {
            "steps": program.steps,
            "dropped": program.dropped,
            "fields": {k: sorted(v) for k, v in program.fields.items()},
        },
        "report_program": report_program,
        "rows": rows,
    }
    (HERE / "results.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )
    print(
        "| case | path | ok | correct | unrequested effects | model req | Main tool calls "
        "| external queries | authoring tok | settled s | selection |"
    )
    print("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for r in rows:
        print(
            f"| {r['case']} | {r['path']} | {r['ok']} | {r['correct']} | "
            f"{','.join(r['unrequested_effects']) or '-'} | {r['model_requests']} | "
            f"{r['main_tool_calls']} | {r['external_queries']} | {r['authoring_tokens']} | "
            f"{r['settled_at_s']} | {r['selection'] or '-'} |"
        )


if __name__ == "__main__":
    main()
