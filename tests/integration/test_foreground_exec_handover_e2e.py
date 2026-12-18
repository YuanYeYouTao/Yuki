"""#898 — an interjection already acted on is handed over without acting twice.

Root A works on its own goal. A direct confirmation E arrives as an unassigned
interjection, A acts on it with ``run_command`` and parks on that run. Foreground
repair may then give E to a new root B, which used to run the same operation
again. The device is an isolated, non-idempotent counter: every executed
``switch-plan`` writes once. The model is scripted and decides only from what
its request shows; the runtime never decides by command text.

Failure cases written before the fix (2026-12-17):

* F1 Run finished before A registers its wait, then foreground repair runs
     before the wait tick (the incident order). B cannot see A's original run
     and repeats it: 2 writes.
* F2 Same, A's run finishes after the wait registration. Either order of
     wait delivery and foreground repair repeats the write or loses the reply.
* F3 Foreground repair runs while A's run is still running. B cannot find the
     original run to check it, and repeats instead of reading it.
* F4 A restart between A parking and foreground repair loses the attribution
     of A's run to E.
* F5 A's run failed (nothing written). B is told it succeeded, or is kept
     from trying again.
* F6 A's submission has an unknown result. B cannot verify the original
     execution and either repeats it or reports success without a fact.
* F7 The wait wakes A first. A answers E itself; a second root still appears,
     or A's answer is attributed wrongly.
* F8 A answered E without ``reply_to`` and finished. B repeats the write, or
     the runtime treats that send as the answer and suppresses the transfer.
* F9 (review, 2026-12-18) A started an unrelated write with long arguments
     while E was open. The receipt keeps the arguments in full and B's handover
     repeats them unbounded in every request of B.
Controls (no suppression, no text deduplication):
* C1 A ran its own unrelated command after seeing E. E must still go to B,
     and B must do E's operation exactly once.
* C2 A only queried. The query is not an answer; B handles E.
* C3 A never acted on E (truly unhandled): B handles E with no handover facts.
* C4 Two independent requests with the same text: the second must run again.
* C5 An explicit "do it again" after the first was answered must run again.
* C6 A direct delegation in a group behaves like the private chat. Another
     member's message never visits A as an aside (ingress requires the same
     Person), and B is shown only what get_tasks(id=A) could already read.

Artifact: ``test-results/foreground-exec-898/<case>.json`` lists events, inputs
with their final disposition, the attribution recorded on each dispatch, the
original runs and receipts, actual writes per command, replies and requests per
Work. ``summary.json`` is the identity-free view of every case, byte-identical
across runs of the same code.
Run: ``uv run pytest -q tests/integration/test_foreground_exec_handover_e2e.py``.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_work_foreground_e2e import _drain, _reopen

from yuki.persistence.database import Database
from yuki.runtime.foreground import HANDOVER_ARGUMENT_CHARACTERS, repair_foreground
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import effects, inputs, work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.sandbox.task_repository import SandboxTaskRepository

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "foreground-exec-898"
GOAL = "整理本周周报"
CONFIRM = "确认，切换到方案二"
AGAIN = "再切换一次方案二"
SWITCH = "switch-plan 2"
OWN = "weekly-report"
OWN_PART = "weekly-report --part 2"
LONG = "weekly-report --part 3 --note " + "x" * 2000
REPLY = "已切换到方案二。"


class Device:
    """A fake Manager in front of a non-idempotent counter; only the transport is fake."""

    def __init__(self, monkeypatch, plan: dict[str, list[str]]):
        self.plan = plan
        self.writes: Counter[str] = Counter()
        self.execs: Counter[str] = Counter()
        self.runs: dict[str, dict[str, Any]] = {}
        self.wire: list[dict[str, Any]] = []
        monkeypatch.setattr(asyncio, "open_unix_connection", self.connect, raising=False)

    async def connect(self, *args, **kwargs):
        reader = asyncio.StreamReader()
        device = self

        class Writer:
            def write(self, data):
                request = json.loads(data)
                device.wire.append(request)
                reply = device.handle(request)
                if isinstance(reply, Exception):
                    reader.set_exception(reply)
                    return
                reader.feed_data(json.dumps(reply).encode() + b"\n")
                reader.feed_eof()

            async def drain(self):
                pass

            def close(self):
                pass

            async def wait_closed(self):
                pass

        return reader, Writer()

    def receipt(self, run: dict[str, Any]) -> dict[str, Any]:
        done = run["status"] != "running"
        return {
            "run_id": run["run_id"],
            "status": run["status"],
            "pending": not done,
            "exit_code": {"succeeded": 0, "failed": 1}.get(run["status"]),
            "output": run["output"],
        }

    def handle(self, request: dict[str, Any]) -> Any:
        method, args = request["method"], request["args"]
        if method == "terminal_exec":
            command = args["command"]
            self.execs[command] += 1
            behaviour = (self.plan.get(command) or ["done"]).pop(0)
            run = {
                "run_id": str(uuid4()),
                "request_id": request["request_id"],
                "command": command,
                "status": "running",
                "output": "",
                "finish_on_read": behaviour == "read_finishes",
            }
            self.runs[run["run_id"]] = run
            if behaviour == "lost":
                # The Manager executed it; the reply and the recovery query are lost.
                self.finish(run["run_id"], "succeeded")
                return ConnectionResetError()
            if behaviour == "done":
                self.finish(run["run_id"], "succeeded")
            return self.receipt(run)
        if method == "terminal_read":
            run = self.runs[args["run_id"]]
            if run["finish_on_read"] and run["status"] == "running":
                self.finish(run["run_id"], "succeeded")
            return self.receipt(run)
        if method == "get_code_run_by_request":
            return ConnectionResetError()
        return {"error": f"unsupported_{method}", "retryable": False}

    def finish(self, run_id: str, status: str) -> dict[str, Any]:
        run = self.runs[run_id]
        run["status"] = status
        if status == "succeeded":
            self.writes[run["command"]] += 1
            run["output"] = f"{run['command']}: written #{self.writes[run['command']]}"
        else:
            run["output"] = f"{run['command']}: refused, nothing written"
        return run

    def by_command(self, command: str) -> list[dict[str, Any]]:
        return [run for run in self.runs.values() if run["command"] == command]


async def complete(db, device: Device, run_id: str, status: str = "succeeded") -> None:
    """The Manager's completion channel, persisted then routed like production."""
    run = device.finish(run_id, status)
    await SandboxTaskRepository(db).receive(
        {"request_id": run["request_id"], "run_id": run_id, "result": device.receipt(run)}
    )
    await WorkRepository(db).route_child_completion(run["request_id"])


def _blocks(request) -> list[dict[str, Any]]:
    found = []
    for message in request.messages:
        if message.role != "user":
            continue
        try:
            value = json.loads(message.content or "")
        except ValueError:
            continue
        if isinstance(value, dict):
            found.append(value)
    return found


def _handover(request) -> list[dict[str, Any]]:
    """What the request shows about executions of the Work that first saw this request."""
    for block in _blocks(request):
        handover = block.get("handover")
        if isinstance(handover, dict):
            return list(handover.get("executions", []))
    return []


def _open_events(request) -> set[int]:
    shown = set()
    for block in _blocks(request):
        for item in block.get("open_inputs", []):
            shown.add(item["event_id"])
    for found in re.findall(r"\[前台插话 event_id=(\d+)", scene._plain(request)):
        shown.add(int(found))
    return shown


class Lab:
    def __init__(self, case: str, db, env, harness, chat, settings, provider, device):
        self.case = case
        self.db = db
        self.env = env
        self.harness = harness
        self.chat = chat
        self.settings = settings
        self.provider = provider
        self.device = device
        self.timeline: list[dict[str, Any]] = []
        self.events: dict[str, int] = {}
        self.started = time.monotonic()

    def mark(self, kind: str, **fields: Any) -> None:
        self.timeline.append(
            {"t": round(time.monotonic() - self.started, 3), "kind": kind, **fields}
        )

    async def send(self, key: str, text: str, inbound=scene._private):
        result = await self.harness.processor.handle(inbound(self.env, text, key), MemorySender())
        self.events[key] = await scene._event_id(self.db, key)
        self.mark("inbound", key=key, event_id=self.events[key], reason=result.reason)
        return result

    async def repair(self) -> None:
        await repair_foreground(WorkRepository(self.db))
        self.mark("foreground_repair")

    async def tick(self) -> int:
        count = await WorkWaitRepository(WorkRepository(self.db)).deliver_due(time.time() + 1)
        self.mark("wait_tick", delivered=count)
        return count

    async def drain(self) -> None:
        await _drain(self.db, self.harness, self.env.router)
        self.mark("scheduler_drain", requests=len(self.provider.entered))

    async def restart(self) -> None:
        await self.db.close()
        self.db = Database(self.db.url)
        self.harness, self.env.router = _reopen(self.db, self.settings, self.provider, self.env)
        self.mark("restart")

    async def facts(self) -> dict[str, Any]:
        roots = await scene._rows(self.db, work)
        rows = await scene._rows(self.db, inputs)
        receipts = await scene._rows(self.db, effects)
        names = {value: key for key, value in self.events.items()}
        return {
            "case": self.case,
            "events": self.events,
            "works": [
                {
                    "id": r["id"],
                    "source_key": r["source_key"],
                    "goal": r["goal"],
                    "state": r["state"],
                    "checkpoint": json.loads(r["checkpoint_json"]),
                }
                for r in roots
            ],
            "inputs": [
                {
                    "id": r["id"],
                    "event": names.get(r["event_id"], r["event_id"]),
                    "work_id": r["work_id"],
                    "state": r["state"],
                    "disposition": r["disposition"],
                    "effect_key": r["effect_key"],
                }
                for r in rows
            ],
            "dispatches": [
                {
                    "effect_key": r["effect_key"],
                    "work_id": r["work_id"],
                    "state": r["state"],
                    "tool": json.loads(r["receipt_json"]).get("invocation", {}).get("tool_id"),
                    "open_event_ids": json.loads(r["receipt_json"])
                    .get("invocation", {})
                    .get("open_event_ids"),
                    "outcome": {
                        key: json.loads(r["receipt_json"]).get("outcome", {}).get(key)
                        for key in ("status", "ok", "pending", "uncertain", "run_id")
                    },
                }
                for r in sorted(receipts, key=lambda r: r["created"])
            ],
            "runs": [
                {k: run[k] for k in ("run_id", "command", "status", "output")}
                for run in self.device.runs.values()
            ],
            "writes": dict(self.device.writes),
            "execs": dict(self.device.execs),
            "replies": [
                _reply(params)
                for action, params in self.env.bot.calls
                if action in {"send_private_msg", "send_group_msg"}
            ],
            "requests_per_work": dict(Counter(str(o) for o in self.provider.ownership)),
            "timeline": self.timeline,
        }


def _reply(params: dict[str, Any]) -> dict[str, Any]:
    segments = params.get("message")
    if isinstance(segments, str):
        return {"text": segments, "quoted": None}
    text = "".join(s["data"].get("text", "") for s in segments if s["type"] == "text")
    quoted = [s["data"].get("id") for s in segments if s["type"] == "reply"]
    return {"text": text, "quoted": quoted[0] if quoted else None}


SUMMARY: dict[str, Any] = {}


@pytest.fixture(scope="module", autouse=True)
def _summary():
    yield
    ARTIFACT.mkdir(parents=True, exist_ok=True)
    (ARTIFACT / "summary.json").write_text(
        json.dumps(SUMMARY, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def _write(case: str, facts: dict[str, Any], a: str | None) -> None:
    ARTIFACT.mkdir(parents=True, exist_ok=True)
    (ARTIFACT / f"{case}.json").write_text(
        json.dumps(facts, ensure_ascii=False, indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )
    # Identity-free view: the same on every run of the same code.
    names = {value: key for key, value in facts["events"].items()}
    SUMMARY[case] = {
        "code": CODES[case],
        "writes": facts["writes"].get(SWITCH, 0),
        "execs": facts["execs"].get(SWITCH, 0),
        "new_roots": sum(w["id"] != a for w in facts["works"]),
        "dispositions": {r["event"]: r["disposition"] for r in facts["inputs"] if r["event"]},
        "attributed": [
            {
                "work": "A" if d["work_id"] == a else "B",
                "tool": d["tool"],
                "open_events": [names.get(e, e) for e in d["open_event_ids"]],
            }
            for d in facts["dispatches"]
            if d["open_event_ids"]
        ],
        "handover_shown_to_b": [
            {
                "tool": item["tool"],
                "arguments": (
                    json.loads(item["arguments"])
                    if item.get("arguments_complete", True)
                    else {"excerpt_characters": len(item["arguments"])}
                ),
                "status": item["status"],
                "pending": item["pending"],
                "uncertain": item["uncertain"],
            }
            for items in facts["b_handover"].values()
            for item in items
        ],
        "replies": [r["text"] for r in facts["replies"]],
        "requests_per_work": sorted(facts["requests_per_work"].values()),
    }


CODES = {
    "incident_done_before_wait": "F1",
    "done_after_wait_repair_first": "F2",
    "done_after_wait_tick_first": "F2/F7",
    "running_at_handover": "F3",
    "restart": "F4",
    "failed": "F5",
    "unknown": "F6",
    "bare_answer_then_finish": "F8",
    "long_arguments": "F9",
    "own_command": "C1",
    "query_only": "C2",
    "unhandled": "C3",
    "same_text_twice": "C4",
    "explicit_again": "C5",
    "group_direct": "C6",
}
CASES = {
    # case: (first switch-plan behaviour, how A acts on E, how A ends after its wake)
    "incident_done_before_wait": ("running", "switch", "reply"),
    "done_after_wait_repair_first": ("running", "switch", "reply"),
    "done_after_wait_tick_first": ("running", "switch", "reply"),
    "running_at_handover": ("read_finishes", "switch", "reply"),
    "restart": ("running", "switch", "reply"),
    "failed": ("running", "switch", "reply"),
    "unknown": ("lost", "switch", "reply"),
    "bare_answer_then_finish": ("running", "switch", "bare"),
    "long_arguments": ("done", "own_long", "reply"),
    "own_command": ("done", "own", "reply"),
    "query_only": ("done", "query", "reply"),
    "unhandled": ("done", "none", "reply"),
    "same_text_twice": ("done", "switch_answered", "reply"),
    "explicit_again": ("done", "switch_answered", "reply"),
    "group_direct": ("running", "switch", "reply"),
}


@pytest.mark.parametrize("case", list(CASES))
async def test_foreground_exec_handover(database, tmp_path, monkeypatch, case):
    behaviour, acts, ending = CASES[case]
    device = Device(monkeypatch, {SWITCH: [behaviour], OWN: ["running"], OWN_PART: ["running"]})
    state: dict[str, Any] = {"a": None, "a_steps": 0, "b_steps": {}, "results": {}}
    second = AGAIN if case == "explicit_again" else CONFIRM

    def run_of(command: str) -> str:
        return device.by_command(command)[0]["run_id"]

    def a_step(request) -> Any:
        n = state["a_steps"] = state["a_steps"] + 1
        shown = _open_events(request)
        event = lab.events.get("E")
        if n == 1:
            return scene._call("run_command", {"command": OWN}, "a-own")
        if n == 2:
            return scene._call("get_tasks", {}, "a-look")
        if n == 3:
            assert event in shown, "E must be shown to A before A acts"
            if acts in {"switch", "switch_answered"}:
                return scene._call("run_command", {"command": SWITCH}, "a-switch")
            if acts == "own":
                return scene._call("run_command", {"command": OWN_PART}, "a-own-part")
            if acts == "own_long":
                return scene._call("run_command", {"command": LONG}, "a-own-long")
            if acts == "query":
                return scene._call("read_command", {"id": run_of(OWN)}, "a-query")
            return scene._call("wait", {"for": [{"run": run_of(OWN)}]}, "a-park")
        if n == 4:
            if acts == "switch" and case == "unknown":
                # The submission's reply was lost: there is no run to wait on.
                return scene._call("wait", {"for": [{"run": run_of(OWN)}]}, "a-park")
            if acts == "switch":
                return scene._call("wait", {"for": [{"run": run_of(SWITCH)}]}, "a-park")
            if acts == "switch_answered":
                return scene._call("send", {"reply_to": event, "text": REPLY}, "a-answer")
            if acts == "own":
                return scene._call("wait", {"for": [{"run": run_of(OWN_PART)}]}, "a-park")
            if acts == "own_long":
                return scene._call("wait", {"for": [{"run": run_of(LONG)}]}, "a-park")
            return scene._call("wait", {"for": [{"run": run_of(OWN)}]}, "a-park")
        if acts == "switch_answered" and n == 5:
            return scene._call("get_tasks", {}, "a-look-2")
        if acts == "switch_answered" and n == 6:
            assert lab.events["E2"] in shown, "the second request must be shown to A"
            return scene._call("wait", {"for": [{"run": run_of(OWN)}]}, "a-park-2")
        # A's wake after its wait: answer E only if it is still A's open request.
        if event in shown and not state.get("a_answered"):
            state["a_answered"] = True
            args = {"text": REPLY} if ending == "bare" else {"reply_to": event, "text": REPLY}
            return scene._call("send", args, f"a-reply-{n}")
        return scene._call("manage_task", {"action": "finish"}, f"a-finish-{n}")

    def b_step(owner: str, request) -> Any:
        """A model that only knows what its request shows."""
        steps = state["b_steps"].setdefault(owner, [])
        results = scene._tool_results(request)
        if not steps:
            prior = [
                item
                for item in _handover(request)
                if item.get("arguments_complete", True)
                and (
                    SWITCH in json.loads(item["arguments"]).values()
                    or REPLY in json.loads(item["arguments"]).values()
                )
            ]
            state.setdefault("b_handover", {})[owner] = _handover(request)
            said = [item for item in prior if item.get("tool") == "send"]
            ran = [item for item in prior if item.get("tool") == "run_command"]
            if said and any(item.get("ok") for item in said):
                steps.append("silent")
                return scene._call("manage_task", {"action": "finish"}, f"b-{owner}-done")
            if ran and ran[-1].get("ok") and not ran[-1].get("pending"):
                steps.append("reply")
                return scene._call("send", {"text": REPLY}, f"b-{owner}-reply")
            if (
                ran
                and ran[-1].get("run_id")
                and (ran[-1].get("pending") or ran[-1].get("uncertain"))
            ):
                steps.append("verify")
                return scene._call(
                    "read_command", {"id": ran[-1]["run_id"], "wait_seconds": 1}, f"b-{owner}-read"
                )
            if ran and ran[-1].get("uncertain"):
                steps.append("unknown")
                return scene._call(
                    "send",
                    {"text": "方案二切换结果未知，正在核实原执行，未重复操作。"},
                    f"b-{owner}-unknown",
                )
            steps.append("run")
            return scene._call("run_command", {"command": SWITCH}, f"b-{owner}-run")
        last = steps[-1]
        if last in {"verify", "run"}:
            key = f"b-{owner}-read" if last == "verify" else f"b-{owner}-run"
            result = results[key]
            if last == "verify" and result.get("status") == "failed":
                # The original run wrote nothing; doing it now is the first write.
                steps.append("run")
                return scene._call("run_command", {"command": SWITCH}, f"b-{owner}-run")
            steps.append("reply")
            if result.get("status") == "succeeded":
                return scene._call("send", {"text": REPLY}, f"b-{owner}-reply")
            return scene._call("send", {"text": f"切换未完成：{result.get('status')}"}, key + "-ng")
        steps.append("done")
        return scene._call("manage_task", {"action": "finish"}, f"b-{owner}-finish")

    def respond(request):
        owner = provider.ownership[-1]
        if state["a"] is None or owner in {None, state["a"]}:
            return a_step(request)
        return b_step(owner, request)

    pauses = {2, 4} if case == "incident_done_before_wait" else {2}
    if acts == "switch_answered":
        pauses = {2, 5}
    provider = scene.ScriptedProvider(respond, pauses=pauses)
    env, harness, chat, settings = await scene._private_scene(database, tmp_path, provider)
    lab = Lab(case, database, env, harness, chat, settings, provider, device)
    inbound = scene._group if case == "group_direct" else scene._private
    try:
        runner = asyncio.create_task(lab.send("goal", GOAL, inbound))
        await provider.wait(2)
        (root,) = await scene._rows(database, work)
        state["a"] = root["id"]
        assert (await lab.send("E", CONFIRM, inbound)).reason == "work_input_queued"
        provider.release[2].set()
        if case == "incident_done_before_wait":
            # R1 ends while A's next response is still in flight: before its wait.
            await provider.wait(4)
            await complete(lab.db, device, run_of(SWITCH))
            lab.mark("switch_completed", run_id=run_of(SWITCH))
            provider.release[4].set()
        if acts == "switch_answered":
            await provider.wait(5)
            assert (await lab.send("E2", second)).reason == "work_input_queued"
            provider.release[5].set()
        await asyncio.wait_for(runner, 20)
        a = await WorkRepository(lab.db).get(state["a"])
        lab.mark("a_parked", state=a["state"], requests=len(provider.entered))
        assert a["state"] == "waiting_external", a

        if case in {
            "done_after_wait_repair_first",
            "done_after_wait_tick_first",
            "restart",
            "group_direct",
        }:
            await complete(lab.db, device, run_of(SWITCH))
            lab.mark("switch_completed", run_id=run_of(SWITCH))
        if case == "failed":
            await complete(lab.db, device, run_of(SWITCH), "failed")
            lab.mark("switch_failed", run_id=run_of(SWITCH))
        if case == "restart":
            await lab.restart()
        if case == "done_after_wait_tick_first":
            assert await lab.tick() == 1
            await lab.drain()
        elif case == "bare_answer_then_finish":
            await complete(lab.db, device, run_of(SWITCH))
            assert await lab.tick() == 1
            await lab.drain()
            await lab.drain()
        else:
            await lab.repair()
            await lab.drain()
            await lab.tick()
            await lab.drain()
        await lab.drain()
    finally:
        for pause in provider.release.values():
            pause.set()
        facts = await lab.facts()
        facts["b_handover"] = state.get("b_handover", {})
        _write(case, facts, state["a"])

    others = [w for w in facts["works"] if w["id"] != state["a"]]
    switch_writes = facts["writes"].get(SWITCH, 0)
    rows = {r["event"]: r for r in facts["inputs"] if r["work_id"] == state["a"]}
    replies = [r for r in facts["replies"] if r["text"] == REPLY]
    summary = SUMMARY[case]
    shown = summary["handover_shown_to_b"]
    # Runtime facts, independent of the scripted model: only writes and sends
    # started while E was shown and open carry E; reads, waits and controls never.
    attributed = {(item["tool"], tuple(item["open_events"])) for item in summary["attributed"]}
    expected = {
        "switch": {("run_command", ("E",))},
        "switch_answered": {("run_command", ("E",)), ("send", ("E",))},
        "own": {("run_command", ("E",))},
        "own_long": {("run_command", ("E",))},
        "query": set(),
        "none": set(),
    }[acts]
    if ending == "bare" or case == "done_after_wait_tick_first":
        # A's own later answer to E, bare or anchored, started while E was open.
        expected = expected | {("send", ("E",))}
    assert attributed == expected, summary
    if acts in {"query", "none", "switch_answered"}:
        # Nothing was started for the request B handles (C2, C3, C4, C5).
        assert shown == [], summary

    if case in {"same_text_twice", "explicit_again"}:
        # Two separate requests: two operations, two replies, the second by B.
        assert switch_writes == 2, facts
        assert rows["E"]["disposition"] == "answered"
        assert rows["E2"]["disposition"] == "transferred"
        assert len(others) == 1 and len(replies) == 2
        return
    if case == "done_after_wait_tick_first":
        # A woke first and answered E itself; no second root.
        assert not others, facts
        assert rows["E"]["disposition"] == "answered"
        assert switch_writes == 1 and len(replies) == 1
        return
    if case == "bare_answer_then_finish":
        # A's unanchored reply does not resolve E; E still goes to B, which sees the
        # reply and the original run and neither repeats the operation nor the reply.
        assert rows["E"]["disposition"] == "transferred"
        assert len(others) == 1
        assert switch_writes == 1 and len(replies) == 1, facts
        return
    # Every remaining case transfers E exactly once to exactly one new root.
    assert rows["E"]["disposition"] == "transferred", facts
    (b,) = others
    assert b["checkpoint"]["foreground_input_id"] == rows["E"]["id"]
    if acts in {"switch", "own"}:
        # B is shown A's original call with its current receipt (C1 sees the
        # unrelated command too, and still does E's operation itself).
        assert [item["arguments"]["command"] for item in shown] == [
            SWITCH if acts == "switch" else OWN_PART
        ], summary
    if acts == "own_long":
        # B sees a bounded excerpt of the unrelated long call, never its full text.
        (item,) = (i for items in facts["b_handover"].values() for i in items)
        assert len(item["arguments"]) == HANDOVER_ARGUMENT_CHARACTERS, item
        assert item["arguments_complete"] is False, item
    if case == "unknown":
        (item,) = (i for items in facts["b_handover"].values() for i in items)
        assert item["uncertain"] is True and item["request_id"] and item["effect_key"]
        assert switch_writes == 1 and facts["execs"][SWITCH] == 1, facts
        assert any("未重复" in (r["text"] or "") for r in facts["replies"]), facts
        return
    assert switch_writes == 1, facts
    assert len(replies) == 1, facts
    if case == "failed":
        assert facts["execs"][SWITCH] == 2
