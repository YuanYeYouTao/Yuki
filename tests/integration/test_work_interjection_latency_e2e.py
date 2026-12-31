"""#862 — how long an interjection waits while Work A holds the same conversation.

Failure cases written before any measurement (I1-I7, A-group README, 2026-12-17):

* I1 A is inside a long model request: an aside, a correction to A, or B's result
     (another Work of the same conversation) is seen later than the end of A's current
     request plus one boundary, or waits behind extra scheduler passes.
* I2 A makes consecutive short tool rounds: a person's interjection is not seen at the
     next round boundary but only when A's whole activation ends.
* I3 A is parked on a wait: an interjection is held back by A.
* I4 An aside is answered more or less than once; a correction is lost; B's result is
     delivered more or less than once, or seen inside A's activation (crossed Works).
* I5 The same person's other conversation is delayed by A at all.
* I6 A stream of asides keeps A from finishing (A starves), or an aside is lost.
* I7 Nothing here adds a concurrent writer to one conversation or preempts a paid request.

Boundary: real Processor ingress, Main, Work admission, steer at round boundaries,
SQLite, WaitRepository timers and a WorkScheduler polled every 50 ms (the real
scheduler is woken by commit hints; the poll adds at most that to B's queue time).
The model is scripted: every request answers at once from what it was shown, then
the provider holds the answer for the scenario's model time (long request 1.6 s,
short rounds 0.2 s, everything else 0.05 s), so the model time is known, not measured.
Times are wall clock relative to the interjection's arrival.

Artifact: ``test-results/work-interjection-latency/<case>.json``: the event timeline,
per-segment durations (ingest, inbox, execution right, assembly, model, first
delivery), model requests per Work and deliveries per marker. Written on failure too.
``summary.py`` in the A-group experiment folder tabulates the cases.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_delegation_next_result_e2e import _decision_point
from tests.unit.test_work_owner_recovery import original_scheduler

from yuki.domain.messages import ChatResponse
from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_wait import WorkWaitRepository

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "work-interjection-latency"
LONG, SHORT, QUICK = 1.6, 0.2, 0.05
SHORT_ROUNDS = 8
ASIDE = "今天开会吗"
CORRECTION = "A 改用 Documents-RED 目录"


def _calls(*steps: ChatResponse) -> ChatResponse:
    return ChatResponse("", 0, tool_calls=tuple(step.tool_calls[0] for step in steps))


class TimedProvider(scene.ScriptedProvider):
    """Decides at once from what was sent, then holds the answer for its model time."""

    def __init__(self, responder, stamp):
        super().__init__(responder)
        self.stamp = stamp
        self.hold = QUICK

    async def _complete(self, request):
        entered = time.time()
        response = await super()._complete(request)
        hold, self.hold = self.hold, QUICK
        self.stamp("request", owner=self.ownership[-1], entered=entered, model=hold)
        await asyncio.sleep(hold)
        return response


class Lab:
    def __init__(self, case: str, answer: str):
        self.case = case
        self.answer = answer
        self.timeline: list[dict[str, Any]] = []
        self.markers: dict[str, float] = {}
        self.answered: dict[str, list[str | None]] = {}
        self.a_steps: list[Any] = []
        self.b_id: str | None = None
        self.a_id: str | None = None
        self.trigger = "Prepare A"
        self.decisions: dict[str, Any] = {}

    def name(self, owner: str | None) -> str:
        if owner is not None and owner == self.a_id:
            return "A"
        if owner is not None and owner == self.b_id:
            return "B"
        return "new_turn" if owner is None else "other_work"

    def stamp(self, kind: str, **fields: Any) -> None:
        self.timeline.append({"t": time.time(), "kind": kind, **fields})

    def respond(self, request) -> Any:
        text = scene._plain(request)
        owner = self.provider.ownership[-1]
        is_b = self.b_id is not None and owner == self.b_id
        # Every interjection shown and not yet actually sent is answered. A send the
        # runtime held back for newer input is decided again on the next request.
        sent = " ".join(item["text"] for item in self.timeline if item["kind"] == "send")
        due = [m for m in self.markers if m in text and f"回：{m}" not in sent]
        if due and not is_b:
            for marker in due:
                if marker not in self.answered:
                    self.answered[marker] = [owner]
                    self.stamp("seen", marker=marker, owner=owner)
                    self.decisions.setdefault(marker, request)
            calls = []
            for m in due:
                event = scene._shown_event(request, m)
                key = f"{m}-{len(self.timeline)}"
                args: dict[str, Any] = {"text": f"回：{m}"}
                if self.answer == "reply_to":
                    args["reply_to"] = event
                calls.append(scene._call("send", args, f"reply-{key}"))
            return _calls(*calls)
        if is_b:
            if "B 结果" not in self.answered:
                self.answered["B 结果"] = [owner]
                self.stamp("seen", marker="B 结果", owner=owner)
            return _calls(
                scene._call("send", {"text": "回：B 结果"}, "reply-b"),
                scene._call("manage_task", {"action": "finish"}, "finish-b"),
            )
        # The scripted Work's own requests carry its trigger in their history.
        if self.a_steps and self.trigger in text and not is_b:
            hold, step = self.a_steps.pop(0)
            self.provider.hold = hold
            return step
        return "好的。"


async def _until(predicate, seconds: float = 20.0) -> None:
    async with asyncio.timeout(seconds):
        while not await predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.02)


SCENARIOS = [
    (state, kind, scope, answer)
    for state in ("long_request", "short_tools", "parked")
    for kind, answer in (
        ("aside", "bare"),
        ("aside", "reply_to"),
        ("correction", "bare"),
        ("b_result", "bare"),
        ("other_conversation", "bare"),
    )
    for scope in ("private", "group")
] + [
    ("short_tools", "flood", scope, answer)
    for scope in ("private", "group")
    for answer in ("bare", "reply_to")
]


@pytest.mark.parametrize(
    ("state", "kind", "scope", "answer"), SCENARIOS, ids=["-".join(item) for item in SCENARIOS]
)
async def test_interjection_latency(database, tmp_path, monkeypatch, state, kind, scope, answer):
    lab = Lab(f"{state}-{kind}-{scope}-{answer}", answer)
    provider = TimedProvider(lab.respond, lab.stamp)
    lab.provider = provider
    env, harness, chat, _ = await scene._private_scene(
        database, tmp_path, provider, conversation_auto_reply_enabled=False
    )
    inbound = scene._private if scope == "private" else scene._group
    other = scene._group if scope == "private" else scene._private
    original_call = env.bot.call_api

    async def recorded(action, **params):
        text = json.dumps(params, ensure_ascii=False)
        if action.startswith("send_"):
            lab.stamp("send", action=action, text=text)
        return await original_call(action, **params)

    monkeypatch.setattr(env.bot, "call_api", recorded)
    repository = WorkRepository(database)
    original_acquire = repository.acquire.__func__

    async def acquire(self, conversation_id, generation, **kwargs):
        lease = await original_acquire(self, conversation_id, generation, **kwargs)
        lab.stamp("lease", conversation=conversation_id, acquired=lease is not None)
        return lease

    monkeypatch.setattr(WorkRepository, "acquire", acquire)
    scheduler = original_scheduler(repository, env, harness, chat)
    polling = True

    async def poll() -> None:
        while polling:
            await scheduler.drain_once()
            await asyncio.sleep(0.05)

    async def handle(message):
        return await harness.processor.handle(message, MemorySender())

    facts: dict[str, Any] = {"case": lab.case, "timeline": lab.timeline}
    poller = None
    try:
        if kind == "b_result":
            # B: another root of the same conversation, parked on a 60 s timer.
            lab.a_steps = [
                (QUICK, scene._call("manage_task", {"action": "start", "goal": "B"}, "open-b")),
                (QUICK, scene._call("wait", {"for": [{"seconds": 60}]}, "timer-b")),
            ]
            lab.trigger = "Prepare B"
            await handle(inbound(env, "Prepare B", "B"))
            lab.trigger = "Prepare A"
            (row,) = await scene._rows(database, work, work.c.goal == "B")
            lab.b_id = row["id"]
            assert row["state"] == "waiting_external"
        start = scene._call("manage_task", {"action": "start", "goal": "A"}, "open-a")
        finish = scene._call("manage_task", {"action": "finish"}, "finish-a")
        look = scene._call("get_tasks", {}, "look")
        if state == "long_request":
            lab.a_steps = [(QUICK, start), (LONG, look), (QUICK, finish)]
        elif state == "short_tools":
            lab.a_steps = [
                (QUICK, start),
                *((SHORT, scene._call("get_tasks", {}, f"look-{n}")) for n in range(SHORT_ROUNDS)),
                (QUICK, finish),
            ]
        else:
            lab.a_steps = [
                (QUICK, start),
                (QUICK, scene._call("wait", {"for": [{"seconds": 3600}]}, "park-a")),
            ]
        poller = asyncio.create_task(poll())
        lab.stamp("a_arrival")
        busy = asyncio.create_task(handle(inbound(env, "Prepare A", "A")))

        async def a_known():
            rows = await scene._rows(database, work, work.c.goal == "A")
            return bool(rows)

        await _until(a_known)
        lab.a_id = (await scene._rows(database, work, work.c.goal == "A"))[0]["id"]
        if state == "parked":
            await busy
        else:
            # Into A's long request, or its third short round.
            await asyncio.sleep(0.3 if state == "long_request" else QUICK + 2 * SHORT + 0.1)
        arrival = time.time()
        if kind == "b_result":
            lab.markers["B 结果"] = arrival
            lab.stamp("arrival", marker="B 结果")
            delivered = await WorkWaitRepository(repository).deliver_due(time.time() + 61)
            assert delivered == 1
            lab.stamp("inbox", marker="B 结果")
        else:
            texts = {
                "aside": [ASIDE],
                "correction": [CORRECTION],
                "other_conversation": [ASIDE],
                "flood": [f"{ASIDE}{n}" for n in range(5)],
            }[kind]
            source = other if kind == "other_conversation" else inbound
            for n, text in enumerate(texts):
                lab.markers[text] = time.time()
                lab.stamp("arrival", marker=text)
                await handle(source(env, text, f"aside-{n}"))
                lab.stamp("handled", marker=text)
                if kind == "flood":
                    await asyncio.sleep(0.15)

        async def all_answered():
            sends = [item["text"] for item in lab.timeline if item["kind"] == "send"]
            return all(any(f"回：{m}" in s for s in sends) for m in lab.markers)

        await _until(all_answered)
        await asyncio.wait_for(busy, 20)
        lab.stamp("a_handle_returned")
        # A may have yielded its lease to B. Returning from the first activation
        # and delivering B's result do not mean the scheduler has resumed A yet.
        expected_a_state = "waiting_external" if state == "parked" else "completed"

        async def a_settled():
            async with database.read_session() as reader:
                return (
                    await reader.scalar(select(work.c.state).where(work.c.id == lab.a_id))
                    == expected_a_state
                )

        await _until(a_settled)
        lab.stamp("a_settled")
        # Whatever the scheduler still starts for these events after A is recorded.
        await asyncio.sleep(1.0)
        lab.stamp("observation_ended")
        polling = False
        await poller
        poller = None
        facts.update(await _segments(lab, database, arrival, kind))
        rows = await scene._rows(database, work)
        named = {r["id"]: lab.name(r["id"]) for r in rows}
        facts["model_requests"] = {
            (named[r["id"]] if named[r["id"]] in {"A", "B"} else r["goal"]): r["model_requests"]
            for r in rows
        }
        # I4: paid requests spent on Works other than A and B (re-handled interjections).
        facts["extra_requests"] = sum(
            r["model_requests"] for r in rows if named[r["id"]] not in {"A", "B"}
        )
        facts["a_state"] = next(r["state"] for r in rows if r["id"] == lab.a_id)
        boxed = await scene._rows(database, inputs, inputs.c.event_id.is_not(None))
        facts["inputs"] = [
            {
                "work": named.get(r["work_id"], "other_work"),
                **{k: r[k] for k in ("event_id", "kind", "state", "disposition")},
            }
            for r in boxed
        ]
        sends = [item["text"] for item in lab.timeline if item["kind"] == "send"]
        facts["deliveries"] = {m: sum(f"回：{m}" in s for s in sends) for m in lab.markers}
        facts["seen_by"] = {m: lab.name(o[0]) for m, o in lab.answered.items()}
        # I4: once each; B's result never inside A's activation; asides never in B.
        assert set(facts["deliveries"].values()) == {1}, facts["deliveries"]
        if kind == "b_result":
            assert facts["seen_by"] == {"B 结果": "B"}
        assert facts["a_state"] == expected_a_state
        if kind == "aside" and answer == "bare" and state != "parked":
            # W5-style decision point: the request where A's Main first saw the aside.
            _decision_point(f"aside_{state}_{scope}", lab.decisions[ASIDE])
        facts["status"] = "passed"
    except BaseException as error:
        facts["status"] = "failed"
        facts["failure"] = f"{type(error).__name__}: {str(error)[:300]}"
        raise
    finally:
        polling = False
        if poller is not None:
            poller.cancel()
        base = lab.timeline[0]["t"] if lab.timeline else 0.0
        for item in lab.timeline:
            item["t"] = round(item["t"] - base, 3)
        ARTIFACT.mkdir(parents=True, exist_ok=True)
        (ARTIFACT / f"{lab.case}.json").write_text(
            json.dumps(facts, ensure_ascii=False, indent=1, sort_keys=True, default=str) + "\n",
            encoding="utf-8",
        )


async def _segments(lab: Lab, database, arrival: float, kind: str) -> dict[str, Any]:
    """Per marker: ingest, inbox, execution right, assembly, model, first delivery."""
    out: dict[str, Any] = {}
    async with database.read_session() as reader:
        ids = {
            row.native_message_id: row.id
            for row in await reader.scalars(select(ChatEventModel))
            if row.native_message_id
        }
        rows = (await reader.execute(select(inputs.c.event_id, inputs.c.created))).all()
    boxed: dict[int, float] = {}
    for event, created in rows:
        if event is not None:
            boxed.setdefault(event, created)
    handled = {item["marker"]: item["t"] for item in lab.timeline if item["kind"] == "handled"}
    requests = [item for item in lab.timeline if item["kind"] == "request"]
    leases = [item for item in lab.timeline if item["kind"] == "lease" and item["acquired"]]
    for marker, arrived in lab.markers.items():
        seen = next(
            item for item in lab.timeline if item.get("marker") == marker and item["kind"] == "seen"
        )
        request = next(
            r for r in requests if r["t"] >= seen["t"] - 1e-6 and r["entered"] <= seen["t"]
        )
        send = next(
            item
            for item in lab.timeline
            if item["kind"] == "send" and f"回：{marker}" in item["text"]
        )
        lease = max((item["t"] for item in leases if item["t"] <= request["entered"]), default=None)
        key = f"aside-{list(lab.markers).index(marker)}"
        inbox = boxed.get(ids.get(key, -1)) if kind != "b_result" else None
        out[marker] = {
            "total_to_first_delivery": round(send["t"] - arrived, 3),
            # Processor.handle returning: ingest only while the conversation is busy (an
            # idle one runs the whole turn inside handle).
            "handle_returned": round(handled[marker] - arrived, 3) if marker in handled else None,
            "inbox": None if inbox is None else round(inbox - arrived, 3),
            "execution_right": None
            if lease is None or lease < arrived
            else round(lease - arrived, 3),
            "to_model_request": round(request["entered"] - arrived, 3),
            "model": request["model"],
            "delivery_after_model": round(send["t"] - request["entered"] - request["model"], 3),
            "request_owner": lab.name(request["owner"]),
        }
    return {"segments": out}
