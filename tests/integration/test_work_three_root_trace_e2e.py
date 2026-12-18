"""Three paired roots replayed from the anonymized live trace (many/actual.json).

Failure cases are listed first in
docs/architecture/experiments/work-fork-2026-12-17/many/failure-cases.md (O ownership,
H public head and compaction, C chat visibility, T clock/notes/receipts, W window,
R cold restart and contract, M measurement). This E2E drives the real
SQLite, scheduler, journal, context assembly and the DeepSeek Responses serializer;
only model replies are scripted at the HTTP boundary. No paid request.

Schedule. 23 scored business_resume first requests in the live order
A A B C A C B A C, then A fourteen times. B starts from a chat turn, hands off
an independent root C. Public compaction happens mid-round in B's activation
(+213s) and C's first activation (+308s) while A sleeps, and in A3's own
activation (+614s). Per-interval receipts, receipt updates, note updates and
public message sizes follow the trace rows. Unscored activations (A's start, B's
start turn, B0, C0) carry the receipts the trace attributes to them.

The artifact (test-results/work-three-root-trace/) stores positions, sizes, hashes
and checks only: no prompt text. For each HTTP request it also stores the
old / flat / fork arm rendering as simcore Item sequences (key = SHA-256 of the
canonical wire item, tokens = the project estimator, ascii/3 + non-ascii).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import subprocess
import tempfile
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from tests.integration.test_model_invocation_request_kind_e2e import oracle
from tests.integration.test_work_wake_cache_layout_e2e import (
    Story,
    VirtualClock,
    _legacy_parts,
    _material,
    _material_message,
    _parts,
    _physical_parts,
    _shown_event,
    _text,
)
from tests.integration.test_work_wake_rule_e2e import _calls

import yuki.admin.config_service as config_service
from yuki.domain.messages import ChatResponse
from yuki.model_runtime.capacity import InputTokenCost
from yuki.runtime.work_schema_v1 import effects
from yuki.services.turn_execution import TurnExecution

ROOT = Path(__file__).resolve().parents[2]
TRACE = ROOT / "docs/architecture/experiments/work-fork-2026-12-17/many/actual.json"
OUT = ROOT / "test-results" / "work-three-root-trace"
OFFSET = 7200  # keep every absolute wait in the future of the real clock
GOALS = {
    "A": "PROJECT_A compare vendor quotes " + "需求细节，核对报价与交付；" * 40,
    "B": "PROJECT_B track the parcel",
    "C": "PROJECT_C follow the handed-off parcel claim " + "交接材料；" * 220,
}
MARK = {r: f"PRIVATE_MARK_{r}" for r in "ABC"}
CHECKPOINT = "PUBLIC_CHECKPOINT_{n}: shared discussion summarised. " + "检查点摘要内容；" * 300
COVERED = "COVERED_HISTORY_FACT shared earlier discussion; " * 160
START_A = "PROJECT_A: compare the vendor quotes. " + "请对比三家报价并按小时跟进；" * 70
B_REQUEST_FILL = "请另开一件事跟踪包裹并整理理赔；"
PRIVATE_KINDS = (
    "work_current_material",
    "work_checkpoint",
    "work_receipts",
    "work_judgment",
    "work_live",
)


class TriggerContext:
    """Same fields as ContextRuntimeConfig; the trigger is read when the runtime compares.

    Armed, the trigger is the local estimate of the request the runtime prepared last,
    so exactly that request crosses it. Dropping the covered public history then brings
    the request below it, so P is bought with or without the compaction precheck.
    """

    __slots__ = ("_base", "local_event_limit")
    armed = False
    prepared = 0

    def __init__(self, local_event_limit: int, compact_trigger_tokens: int = 96000) -> None:
        self.local_event_limit = local_event_limit
        self._base = compact_trigger_tokens

    @property
    def compact_trigger_tokens(self) -> int:
        return TriggerContext.prepared if TriggerContext.armed else self._base


def _owner(request, labels: dict[str, str]) -> str | None:
    """The label of the root whose Work material this request carries."""
    for message in request.messages:
        content = (message.content or "").strip()
        if content.startswith(
            ('{"kind":"work_current_material"', '{"kind": "work_current_material"')
        ):
            return labels.get(json.loads(content)["work_id"])
    text = _text(request.messages[-1:])
    return (
        labels.get(next((w for w, lab in labels.items() if lab == "C0"), ""))
        if ("PROJECT_C" in text)
        else None
    )


def _note(root: str, version: int, size: int) -> dict[str, Any]:
    text = f"{MARK[root]} v{version} "
    filler = "判断：下一步核对报价与交付；"
    while len(json.dumps(text + filler, ensure_ascii=False).encode()) < size - 60:
        text += filler
    return {"next_steps": [{"text": text, "refs": ["goal"]}]}


def _sized(prefix: str, size: int) -> str:
    text = prefix
    while len(text.encode()) < size:
        text += " 消息"
    return text.encode()[: max(size, len(prefix.encode()))].decode(errors="ignore")


class Trace(Story):
    def __init__(self, database, tmp_path, monkeypatch) -> None:
        super().__init__(database, tmp_path, "deepseek", monkeypatch)
        TriggerContext.armed = False
        monkeypatch.setattr(config_service, "ContextRuntimeConfig", TriggerContext)
        prepare = TurnExecution._prepare_capacity

        def prepared(execution, request):
            result = prepare(execution, request)
            TriggerContext.prepared = result.input_tokens
            return result

        monkeypatch.setattr(TurnExecution, "_prepare_capacity", prepared)
        self.compactions: list[dict[str, Any]] = []
        self.runs: list[dict[str, Any]] = []
        self.scored: list[str] = []
        self.t = 0.0
        self.event_ids: dict[str, int] = {}
        self.auto: dict[str, str] | None = None
        self.times: list[float] = []
        self.notes_written: list[tuple[int, str, int]] = []
        self.sends_emitted: list[tuple[int, str]] = []

    async def reopen(self) -> None:
        await super().reopen()
        self.sandbox.socket = self.socket

    def at(self, t: float) -> float:
        self.t = t
        return (t + OFFSET) / 3600

    def wait_until(self, t: float, call: str) -> ChatResponse:
        due = datetime.fromtimestamp(self.t0 + OFFSET + t - 1, UTC).isoformat()
        return _calls(("wait", {"for": [{"at": due}]}, call))

    def respond(self, request):
        kind = oracle(request)
        self.times.append(self.t)
        if self.auto and kind == "main":
            owner = _owner(request, self.auto)
            if owner is not None:
                self.label = owner
        if kind == "public_compact":
            TriggerContext.armed = False
            n = len(self.compactions) + 1
            self.compactions.append(
                {"n": n, "label": self.label, "t": self.t, "sent_index": self.requests_sent - 1}
            )
            self.labels.append(kind)
            return ChatResponse(CHECKPOINT.format(n=n), 0)
        return super().respond(request)

    def compact_next(self, response: ChatResponse):
        """Cross the soft trigger on the next round of this activation (mid-round P)."""

        def item(request):
            TriggerContext.armed = True
            return response

        return item

    def logged(self, response: ChatResponse, *, note: tuple[str, int] | None = None):
        """Record which request emitted a note update or a public send."""

        def item(request):
            index = len(self.labels) - 1
            if note is not None:
                self.notes_written.append((index, *note))
            for call in response.tool_calls:
                if call.function.name == "send":
                    text = json.loads(call.function.arguments)["text"]
                    self.sends_emitted.append((index, text.split(" ", 1)[0]))
            return response

        return item

    async def manager(self, reader, writer) -> None:
        try:
            call = json.loads(await reader.readline())
            run = f"00000000-0000-4000-8000-{len(self.runs) + 1:012d}"
            self.runs.append({**call, "run": run, "label": self.label, "settled": None})
            receipt = {"run_id": run, "status": "running", "pending": True}
            writer.write(json.dumps(receipt).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def settle(self, run: dict[str, Any]) -> None:
        run["settled"] = self.t
        await self.sandbox.tasks.receive(
            {
                "request_id": run["request_id"],
                "run_id": run["run"],
                "result": {
                    "run_id": run["run"],
                    "status": "succeeded",
                    "pending": False,
                    "exit_code": 0,
                },
            }
        )

    async def wake_at(self, label: str, t: float, script, *, scored: bool) -> int:
        hours = self.at(t)
        if scored:
            self.scored.append(label)
        return await self.wake(label, hours, *script)


def _activation_calls(trace: Trace, label: str, plan: dict[str, Any]) -> list[Any]:
    """Tool calls that create the planned receipts; the trace counts them at the next wake."""
    root = plan["root"]
    calls: list[tuple[str, dict[str, Any], str]] = []
    for i in range(plan["runs"]):
        command = f"sleep 30 # {label} run {i}"
        calls.append(("run_command", {"command": command, "tty": True}, f"{label}-run{i}"))
    for i in range(plan["notes"]):
        calls.append(("set_short_note", {"slot": 1, "text": "stable"}, f"{label}-s{i}"))
    script: list[Any] = []
    if calls:
        first = _calls(*calls)
        script.append(trace.compact_next(first) if plan.get("compact") else first)
    elif plan.get("compact"):
        script.append(
            trace.compact_next(
                _calls(("set_short_note", {"slot": 1, "text": "stable"}, f"{label}-c"))
            )
        )
    if plan.get("note"):
        version = plan["note"]
        arguments = {"action": "update", "note": _note(root, version, plan["note_bytes"])}
        response = _calls(("manage_task", arguments, f"{label}-note"))
        script.append(trace.logged(response, note=(root, version)))
    for i, size in enumerate(plan.get("sends", ())):
        text = _sized(f"SEND_{label}_{i} ", size)
        script.append(trace.logged(_calls(("send", {"text": text}, f"{label}-send{i}"))))
    return script


def _plans(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Receipts created in activation k are counted by row k+1 of the same root."""
    by_root: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_root.setdefault(row["root"], []).append(row)
    plans: dict[str, dict[str, Any]] = {}
    for root, seq in by_root.items():
        # Activation 0 is the unscored start (and B0/C0); activation k is row k.
        labels = [f"{root}0", *(r["label"] for r in seq)]
        for k, label in enumerate(labels):
            following = seq[k] if k < len(seq) else None
            after = seq[k + 1] if k + 1 < len(seq) else None
            runs = after["updated_existing"] if after else 0
            created = following["created"] if following else 2
            note = following["note_updates"] if following else 0
            plans[label] = {
                "root": root,
                "runs": runs,
                "created": created,
                "note": (k + 1) if note else 0,
                "note_bytes": (following or seq[-1])["note_bytes"] or 465,
            }
    return plans


async def _story(s: Trace, data: dict[str, Any]) -> None:
    rows = sorted(data["rows"], key=lambda r: r["t"])
    plans = _plans(rows)
    events = data["public_events"]
    # Sends between activations, attributed to the activation that precedes them
    # in the live public timeline (all roles but the user message at +37s are sends).
    sends = {
        "A0": [e["bytes"] for e in events if e["t"] < 0],
        "B0": [e["bytes"] for e in events if 37 < e["t"] < 89],
        "Bx": [e["bytes"] for e in events if 89 < e["t"] < 213],
        "C0": [e["bytes"] for e in events if 308 < e["t"] < 351],
        "B2": [e["bytes"] for e in events if 710 < e["t"] < 834],
        "A5": [e["bytes"] for e in events if 858 < e["t"] < 870],
        "A6": [e["bytes"] for e in events if 870 < e["t"] < 920],
    }
    (user37,) = [e for e in events if e["role"] == "user"]

    # Plain chat history that A's own start compaction (-3343 s) will cover.
    seed = s.logged(_calls(("send", {"text": COVERED}, "seed-send")))
    await s.turn("seed", s.at(-3600), "Please record this.", seed)

    # A's start: one turn, compaction mid-round, then the 856-byte send.
    a0 = plans["A0"]
    a0["compact"] = True
    a0["notes"] = a0["created"] - a0["runs"] - len(sends["A0"])
    a0["sends"] = sends["A0"]
    a0_script = _activation_calls(s, "A0", a0)
    s.plan("startA", s.at(-3400), ())
    s.scripts["startA"] = [
        _calls(("manage_task", {"action": "start", "goal": GOALS["A"]}, "startA-begin")),
        *a0_script,
        s.wait_until(0, "A0-wait"),
    ]
    await s.harness.processor.handle(_chained(s, START_A, "startA"), _sender())
    s.roots["A"] = await _root_id(s, None)

    # B's start: the only live user message (+37 s), sends at +47..58 s.
    b0 = plans["B0"]
    user_text = _sized("PROJECT_B 请求 ", user37["bytes"]).replace("消息", B_REQUEST_FILL[:2])
    b0_sends = sends["B0"]
    start_b = [
        _calls(("manage_task", {"action": "start", "goal": GOALS["B"]}, "startB-begin")),
        *(
            s.logged(_calls(("send", {"text": _sized(f"SEND_startB_{i} ", n)}, f"startB-send{i}")))
            for i, n in enumerate(b0_sends)
        ),
        s.wait_until(100, "B0-wait"),
    ]
    s.plans = plans
    s.sends = sends
    s.user37 = user_text

    # A1 at 0 runs before the +37 s chat in the sequential replay.
    assert await _wake(s, "A1", 0, 89) == 1
    s.t = 37
    s.plan("startB", s.at(37), start_b)
    await s.harness.processor.handle(_chained(s, user_text, "startB"), _sender())
    s.roots["B"] = await _root_id(s, s.roots["A"])

    assert await _wake(s, "A2", 89, 587) == 1

    # B0 (unscored resume): the +116 s send, B's own mid-round compaction (+213 s),
    # then the handoff that creates the independent root C.
    b0["notes"] = max(0, b0["created"] - len(b0_sends) - len(sends["Bx"]) - 2)

    def remember_event(response):
        def item(request):
            s.event_ids["user37"] = _shown_event(request.messages, user_text[:40])
            return response(request)

        return item

    def handoff(request):
        arguments = {"action": "start", "goal": GOALS["C"], "event_id": s.event_ids["user37"]}
        return _calls(("manage_task", arguments, "B0-handoff"))

    bx = [
        s.logged(_calls(("send", {"text": _sized(f"SEND_B0_{i} ", n)}, f"B0-send{i}")))
        for i, n in enumerate(sends["Bx"])
    ]
    notes = _calls(
        *(("set_short_note", {"slot": 1, "text": "stable"}, f"B0-s{i}") for i in range(b0["notes"]))
    )
    b0_script = [
        remember_event(bx[0]),
        *bx[1:],
        s.compact_next(notes),
        handoff,
        s.wait_until(351, "B0-wait-next"),
    ]
    s.t = 100
    assert await s.wake("B0", s.at(100), *b0_script) == 1
    s.roots["C"] = await _root_id(s, s.roots["A"], s.roots["B"])

    # C0: C's first activation, compaction at +308 s, note, the +340 s send. B's
    # own chain continues after the handoff round; requests are labeled by owner.
    c0 = plans["C0"]
    c0["compact"] = True
    c0["sends"] = sends["C0"]
    c0["notes"] = max(0, c0["created"] - len(c0["sends"]) - (1 if c0["note"] else 0))
    s.scripts["C0"] = [*_activation_calls(s, "C0", c0), s.wait_until(441, "C0-wait")]
    s.auto = {s.roots["B"]: "B0", s.roots["C"]: "C0"}
    VirtualClock.hours = s.at(300)
    for _ in range(4):
        await s.scheduler().drain_once()
    s.auto = None
    states = {r["id"]: r["state"] for r in await s.works()}
    assert states[s.roots["B"]] == states[s.roots["C"]] == "waiting_external", states

    assert await _wake(s, "B1", 351, 710) == 1
    assert await _wake(s, "C1", 441, 683) == 1
    # R1: a cold restart while A sleeps through the two foreign compactions.
    await s.reopen()
    s.plans["A3"]["compact"] = True
    assert await _wake(s, "A3", 587, 834) == 1
    assert await _wake(s, "C2", 683, 842) == 1
    s.plans["B2"]["sends"] = sends["B2"]
    assert await _wake(s, "B2", 710, 99999) == 1
    assert await _wake(s, "A4", 834, 858) == 1
    assert await _wake(s, "C3", 842, 99999) == 1
    a_rows = [r for r in rows if r["root"] == "A" and r["i"] >= 5]
    for row, nxt in zip(a_rows, [*a_rows[1:], None], strict=True):
        label = row["label"]
        s.plans[label]["sends"] = sends.get(label, [])
        assert await _wake(s, label, row["t"], nxt["t"] if nxt else 99999) == 1


async def _wake(s: Trace, label: str, t: float, until: float) -> int:
    plan = s.plans[label]
    plan.setdefault("sends", [])
    plan["notes"] = max(
        0, plan["created"] - plan["runs"] - (1 if plan["note"] else 0) - len(plan["sends"])
    )
    # Settle runs created two activations earlier: they were pending at the previous
    # wake and are updated before this one (updated_existing of this row).
    for run in s.runs:
        if run["settled"] is None and run.get("due") == label:
            s.t = t - 1
            VirtualClock.hours = s.at(t - 1)
            await s.settle(run)
    script = [*_activation_calls(s, label, plan), s.wait_until(until, f"{label}-wait")]
    delivered = await s.wake_at(label, t, script, scored=True)
    # Runs created now are due to settle before this root's activation after next.
    root = plan["root"]
    order = [k for k in s.plans if s.plans[k]["root"] == root]
    position = order.index(label)
    if position + 2 < len(order):
        for run in s.runs:
            if run["label"] == label and "due" not in run:
                run["due"] = order[position + 2]
    return delivered


def _chained(s: Trace, text: str, identity: str):
    from tests.integration.test_model_invocation_request_kind_e2e import chained

    return chained(s.env, text, identity)


def _sender():
    from tests.conftest import MemorySender

    return MemorySender()


async def _root_id(s: Trace, *known: str | None) -> str:
    rows = await s.works()
    (root,) = [r["id"] for r in rows if r["parent_work_id"] is None and r["id"] not in known]
    return root


# ------------------------------------------------------------------ wire items


def _tokens(value: object) -> int:
    serialized = json.dumps(value, ensure_ascii=False, sort_keys=True)
    ascii_count = sum(ord(c) < 128 for c in serialized)
    return InputTokenCost(ascii_count, len(serialized) - ascii_count).tokens


def _key(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()[:24]


CHUNK = 256  # characters per sub-item; DeepSeek matches tokens, not whole messages


def _chunks(text: str) -> list[list[Any]]:
    """Cumulative-prefix keys: two items that share leading text share leading chunks."""
    out = []
    for end in range(CHUNK, len(text) + CHUNK, CHUNK):
        piece = text[end - CHUNK : end]
        ascii_count = sum(ord(c) < 128 for c in piece)
        tokens = InputTokenCost(ascii_count, len(piece) - ascii_count).tokens
        out.append([hashlib.sha256(text[:end].encode()).hexdigest()[:20], tokens])
    return out


def _items(body: dict[str, Any], table: dict[str, Any]) -> list[str]:
    """One fixed head item (tools + instructions + model) then each input item."""
    head = {k: body.get(k) for k in ("model", "tools", "instructions", "tool_choice")}
    keys = []
    for index, entry in enumerate([head, *body["input"]]):
        if index == 0:
            kind = "fixed"
        else:
            content = entry.get("content") if isinstance(entry.get("content"), str) else ""
            kind = entry.get("type") or entry.get("role")
            stripped = (content or "").strip()
            if stripped.startswith('{"kind"'):
                kind = json.loads(stripped)["kind"]
            elif "<runtime_context>" in (content or ""):
                kind = "runtime_context"
            elif "PUBLIC_CHECKPOINT_" in (content or ""):
                kind = "checkpoint"
        key = _key(entry)
        if key not in table:
            text = json.dumps(entry, ensure_ascii=False, sort_keys=True)
            table[key] = {"tokens": _tokens(entry), "kind": kind, "chunks": _chunks(text)}
        keys.append(key)
    return keys


def original(messages):
    """The pre-patch material text: no note time, no added instruction (capture.py)."""
    for m in messages:
        content = (m.content or "").strip()
        if content.startswith('{"kind":"work_current_material"') or content.startswith(
            '{"kind": "work_current_material"'
        ):
            fields = json.loads(content)
            fields["instruction"] = fields["instruction"].split("笔记和摘要是当时的判断")[0]
            if fields.get("context_note"):
                fields["context_note"].pop("saved_at", None)
            fields.get("task_material", {}).pop("execution_checkpoint_input_prepared_at", None)
            m = _material_message(m, fields)
        yield m


# ------------------------------------------------------------------ the test


@pytest.mark.skipif(not hasattr(asyncio, "start_unix_server"), reason="Unix socket Manager")
async def test_three_root_live_trace(database, tmp_path, monkeypatch):
    data = json.loads(TRACE.read_text())
    s = Trace(database, tmp_path, monkeypatch)
    await s.open()
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        s.socket = s.sandbox.socket = Path(folder) / "manager.sock"
        async with await asyncio.start_unix_server(s.manager, str(s.sandbox.socket)):
            try:
                await _story(s, data)
            finally:
                await s.close()
                rows = await s.works()
                async with s.database.read_session() as reader:
                    effect_rows = [
                        dict(r) for r in (await reader.execute(select(effects))).mappings()
                    ]
                await s.database.close()
    report, trace = _analyse(s, data, rows, effect_rows)
    if __import__("os").environ.get("TRACE_DUMP"):
        for label in ("A2", "A4"):
            index = s.labels.index(label)
            for m in s.sent[index]["request"].messages:
                print("MSG", label, m.role, repr((m.content or "")[:90]))
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1) + "\n")
    (OUT / "trace-3root.json").write_text(json.dumps(trace, ensure_ascii=False) + "\n")
    assert not report["failures"], report["failures"]


def _wake_captures(s: Trace, roots: dict[str, str], wakes: set[str]) -> dict[int, dict]:
    """The first Main request of each business wake, checked against its own layout."""
    out: dict[int, dict] = {}
    seen: set[str] = set()
    for index, (label, item) in enumerate(zip(s.labels, s.sent, strict=True)):
        request = item["request"]
        if label in seen or label not in wakes or oracle(request) != "main":
            continue
        seen.add(label)
        layout = s.layouts[request.request_chain_id]
        physical = _physical_parts(s, request, layout)
        material = _material(physical)
        before = [r for r in s.evidence if r["sent"] <= index]
        record = [r for r in before if r["work_id"] == material["work_id"]][-1]
        parts = _legacy_parts(layout, material, record)
        out[index] = {
            "index": index,
            "label": label,
            "root": roots.get(material["work_id"]),
            "wake": True,
            "request": request,
            "body": item["body"],
            "physical": physical,
            "fork": s.forks[request.request_chain_id],
            "parts": parts,
            "material": _material(parts),
            "record": record,
        }
    return out


def _wire_text(messages) -> str:
    return "\n".join(m.content or "" for m in messages) + "\n".join(
        call.function.arguments for m in messages for call in m.tool_calls
    )


def _arm_markers(text: str) -> list[str]:
    return re.findall(r"SEND_[A-Za-z0-9]+_\d+", text)


def _private_root_of(label: str) -> str | None:
    if label.startswith(("A", "startA")):
        return "A"
    if label.startswith(("B", "startB")):
        return "B"
    if label.startswith("C"):
        return "C"
    return None


def _kinds(messages) -> list[str]:
    out = []
    for m in messages:
        content = (m.content or "").strip()
        if m.role in {"system", "developer"}:
            out.append("system")
        elif content.startswith('{"kind"'):
            out.append(json.loads(content)["kind"])
        elif "<runtime_context>" in content:
            out.append("runtime_context")
        elif "PUBLIC_CHECKPOINT_" in content:
            out.append("checkpoint")
        else:
            out.append(m.role)
    return out


def _analyse(s: Trace, data, works, effect_rows):
    from tests.integration.test_work_wake_cache_layout_e2e import Serializer

    roots = {v: k for k, v in s.roots.items()}
    serializer = Serializer("deepseek")
    wakes = {*s.scored, "B0"}
    caps = _wake_captures(s, roots, wakes)
    failures: list[str] = []
    checks: dict[str, Any] = {}
    requests = []
    chain_first: dict[str, dict[str, Any]] = {}
    tools_digest, instructions_digest = set(), set()
    compact_at = [c["sent_index"] for c in s.compactions]
    sends = s.sends_emitted
    wake_rows = []
    table: dict[str, Any] = {}
    for index, (label, item) in enumerate(zip(s.labels, s.sent, strict=True)):
        request = item["request"]
        chain = request.request_chain_id
        body = item["body"]
        kind = oracle(request)
        if kind == "main":
            tools_digest.add(_key(body.get("tools")))
            instructions_digest.add(_key(body.get("instructions")))
        cap = caps.get(index)
        if cap is not None:
            layout = s.layouts[chain]
            physical = list(request.messages)
            old = list(original(m for _, m in cap["parts"]))
            flat = [m for _, m in _parts(layout)]
            chain_first[chain] = {"old": old, "flat": flat, "fork": physical, "n": len(physical)}
            arms = {"old": old, "flat": flat, "fork": physical}
        elif chain in chain_first and kind == "main":
            first = chain_first[chain]
            messages = list(request.messages)
            if messages[: first["n"]] != first["fork"]:
                failures.append(f"M2 {label}#{index} continuation does not extend its first")
            tail = messages[first["n"] :]
            arms = {arm: [*first[arm], *tail] for arm in ("old", "flat", "fork")}
        else:
            arms = {arm: list(request.messages) for arm in ("old", "flat", "fork")}
        rendered = {}
        for arm, messages in arms.items():
            payload = serializer.adapter._build_payload(replace(request, messages=tuple(messages)))
            if arm == "fork" and payload["input"] != body["input"]:
                failures.append(f"M2 {label}#{index} fork serialization differs from HTTP body")
            rendered[arm] = _items(payload, table)
        text = _wire_text(request.messages)
        owner = _private_root_of(label) if kind == "main" else None
        # O2/O3: no other root's mark or private kinds in a request it does not own.
        for root, mark in MARK.items():
            if mark in text and owner != root:
                failures.append(f"O2/O3 {label}#{index} ({kind}) carries {root}'s note")
        if kind == "public_compact" and any(k in text for k in PRIVATE_KINDS):
            failures.append(f"O3 public compaction #{index} carries private material")
        if compact_at and index > compact_at[0] and "COVERED_HISTORY_FACT" in text:
            failures.append(f"H4 {label}#{index} still carries covered history")
        checkpoints = sorted({int(n) for n in re.findall(r"PUBLIC_CHECKPOINT_(\d+)", text)})
        published = [c["n"] for c in s.compactions if c["sent_index"] < index]
        row = {
            "index": index,
            "label": label,
            "kind": kind,
            "t": s.times[index],
            "chain": chain[:8],
            "root": owner,
            "wake_first": cap is not None,
            "scored": cap is not None and label in s.scored,
            "checkpoints": checkpoints,
            "latest_published": published[-1] if published else None,
            "fork_positions": list(cap["fork"]) if cap and cap["fork"] else None,
            "arms": rendered,
        }
        requests.append(row)
        if cap is None:
            continue
        # ---------------------------------------------------------- wake checks
        root = label[0]
        material = cap["material"]
        if roots.get(material["work_id"]) != root:
            failures.append(f"O1 {label} resumed {roots.get(material['work_id'])}")
        # H1/H4: no public message the adopted checkpoint already covers.
        through = re.findall(r"through internal event_id=(\d+)", text)
        shown_ids = [
            int(n)
            for m in request.messages
            if m.role in {"user", "assistant"}
            and not (m.content or "")
            .lstrip()
            .startswith(("{", "<runtime_context>", "[Conversation compact checkpoint]"))
            for n in re.findall(r"(?m)^#(\d+)>", m.content or "")
        ]
        if through and any(n <= int(through[-1]) for n in shown_ids):
            failures.append(f"H4 {label} shows events covered by its checkpoint")
        if kind == "main" and checkpoints != ([published[-1]] if published else []):
            failures.append(f"H1 {label} head checkpoints {checkpoints}, latest {published}")
        fork_kinds = _kinds(arms["fork"])
        stable = [
            i for i, k in enumerate(fork_kinds) if k in {"work_current_material", "work_receipts"}
        ]
        clock = fork_kinds.index("runtime_context")
        if stable and clock < max(stable):
            failures.append(f"T1 {label} runtime_context before stable material")
        markers = {arm: _arm_markers(_wire_text(m)) for arm, m in arms.items()}
        evidence = {
            arm: sorted(re.findall(r'"effect_key": ?"([^"]+)"', _wire_text(m)))
            for arm, m in arms.items()
        }
        if len({tuple(sorted(v)) for v in markers.values()}) != 1:
            failures.append(f"M1 {label} arms differ in public messages {markers}")
        owners = {row["effect_key"]: row["work_id"] for row in effect_rows}
        foreign = [k for k in evidence["fork"] if owners.get(k) != material["work_id"]]
        if foreign:
            failures.append(f"O2/O4 {label} carries {len(foreign)} receipts of another Work")
        if evidence["fork"] != evidence["flat"]:
            failures.append(f"M1 {label} fork/flat differ in receipts")
        if set(evidence["old"]) != set(evidence["fork"]):
            failures.append(f"M1 {label} old/fork differ in receipt keys")
        # C1/C2: shown sends are a gap-free suffix of the sends emitted before, in order.
        emitted = [m for i, m in sends if i < index]
        shown = markers["fork"]
        if len(set(shown)) != len(shown):
            failures.append(f"C1 {label} duplicates a public message")
        if shown and sorted(emitted[-len(shown) :]) != sorted(shown):
            failures.append(f"C1 {label} public messages {shown} are not the latest sends")
        if markers["fork"] != markers["flat"] or markers["old"] != markers["flat"]:
            failures.append(f"C2 {label} layouts reorder public messages")
        if shown != emitted[-len(shown) :]:
            checks.setdefault("projection_order_differs_from_send_order", []).append(label)
        # T2: the newest note of this root, with a real saved_at.
        written = [v for i, r, v in s.notes_written if r == root and i < index]
        note = material.get("context_note")
        live_note = json.loads(
            next(m.content for m in arms["fork"] if '"work_judgment"' in (m.content or ""))
        )["context_note"]
        if written:
            if not live_note or f"{MARK[root]} v{written[-1]} " not in json.dumps(
                live_note, ensure_ascii=False
            ):
                failures.append(f"T2 {label} note is not version {written[-1]}")
            elif "saved_at" not in live_note:
                failures.append(f"T2 {label} note without saved_at")
        elif note:
            failures.append(f"T2 {label} shows a note that was never written")
        record = cap["record"]
        wake_rows.append(
            {
                "label": label,
                "index": index,
                "t": s.times[index],
                "fork": row["fork_positions"],
                "checkpoints": checkpoints,
                "window": len(record["window"]),
                "pending": len(record["pending"]),
                "shown_sends": len(shown),
                "note_version": written[-1] if written else None,
                "kinds_fork": fork_kinds,
            }
        )
    if len(tools_digest) != 1:
        failures.append(f"R2 tool declarations changed: {len(tools_digest)}")
    if len(instructions_digest) != 1:
        failures.append(f"R3 instructions changed: {len(instructions_digest)}")
    # M3: the trace's situations actually happened.
    by_label = {c["n"]: c["label"] for c in s.compactions}
    if [by_label.get(n) for n in (1, 2, 3, 4)] != ["startA", "B0", "C0", "A3"]:
        failures.append(f"M3 compactions {s.compactions}")
    a2 = next(r for r in wake_rows if r["label"] == "A2")
    a3 = next(r for r in wake_rows if r["label"] == "A3")
    between = [c["n"] for c in s.compactions if a2["index"] < c["sent_index"] < a3["index"]]
    if between != [2, 3]:
        failures.append(f"M3 compactions while A slept {between}")
    if a3["fork"] is not None:
        failures.append("H2 A3 kept insertion points across a foreign head change")
    for label in ("C2", "B2"):
        r = next(r for r in wake_rows if r["label"] == label)
        if r["checkpoints"] != [4]:
            failures.append(f"H5 {label} checkpoints {r['checkpoints']}")
    if next(r for r in wake_rows if r["label"] == "A4")["fork"] is not None:
        failures.append("H5 A4 kept positions across its own compaction")
    if not any(run["settled"] is not None for run in s.runs):
        failures.append("M3 no receipt update happened")
    checks["wakes"] = wake_rows
    checks["window_targets"] = {r["label"]: r["turnover32"] for r in data["rows"]}

    # H3: was A3's adopted head sent before, in that order, by any request?
    def head(row):
        items = row["arms"]["fork"]
        cut = next(
            i
            for i, key in enumerate(items)
            if table[key]["kind"]
            in {
                "work_current_material",
                "work_receipts",
                "work_live",
                "runtime_context",
                "work_unobserved_tool_round",
            }
        )
        return items[:cut]

    adoption = {}
    for r in requests:
        if not r["wake_first"]:
            continue
        h = head(r)
        earlier = [q for q in requests[: r["index"]] if q["arms"]["fork"][: len(h)] == h]
        checkpoint_prefix = h[:2]
        carried = [q for q in requests[: r["index"]] if q["arms"]["fork"][:2] == checkpoint_prefix]
        adoption[r["label"]] = {
            "checkpoint_prefix_first_sent_by": (
                (carried[0]["label"], carried[0]["index"], carried[0]["kind"]) if carried else None
            ),
            "checkpoint_prefix_senders": sorted({q["label"] for q in carried}),
            "checkpoint": r["checkpoints"],
            "head_items": len(h),
            "head_tokens": sum(table[k]["tokens"] for k in h),
            "first_sent_by": (earlier[0]["label"], earlier[0]["index"]) if earlier else None,
            "last_sent_by": (earlier[-1]["label"], earlier[-1]["index"]) if earlier else None,
        }
    checks["head_adoption"] = adoption
    report = {
        "suite": "tests/integration/test_work_three_root_trace_e2e.py",
        "generated_at": datetime.now(UTC).isoformat(),
        "source_revision": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
        ).strip(),
        "source_patch_sha256": hashlib.sha256(
            subprocess.check_output(["git", "diff", "HEAD", "--", "src"], cwd=ROOT)
        ).hexdigest(),
        "failures": failures,
        "checks": checks,
        "compactions": s.compactions,
        "runs": [{k: v for k, v in r.items() if k in {"label", "due", "settled"}} for r in s.runs],
        "notes_written": s.notes_written,
        "sends_emitted": s.sends_emitted,
        "labels": s.labels,
    }
    trace = {
        "about": (
            "Three-root live trace replayed through Yuki (F2, 2026-12-17). One row per HTTP "
            "request in send order. arms[old|flat|fork] = list of item keys into items{}; a key "
            "is the SHA-256 (24 hex) of the canonical DeepSeek Responses wire item, item 0 is the "
            "fixed head (model, tools, instructions). items[key].chunks splits the item text into "
            "256-character pieces keyed by the SHA-256 of the item's text prefix, so a chunk-level "
            "trie approximates DeepSeek's token-level prefix match. tokens = ascii/3 + "
            "non-ascii (project "
            "estimator, ~1.2x real). Requests whose chain starts at a scored wake are rewritten "
            "per arm (continuations keep the arm's first request as prefix); all other requests "
            "(chat, starts, compactions, post-compaction chains) are identical across arms. "
            "Rebuild the prefix tree by inserting rows in order; t is trace seconds."
        ),
        "requests": [
            {
                k: r[k]
                for k in (
                    "index",
                    "label",
                    "kind",
                    "t",
                    "root",
                    "wake_first",
                    "scored",
                    "checkpoints",
                    "fork_positions",
                    "arms",
                )
            }
            for r in requests
        ],
        "compactions": s.compactions,
        "items": table,
    }
    return report, trace
