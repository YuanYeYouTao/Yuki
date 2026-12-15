"""F13 offline probe: how delegation cards and results meet the parent's one active wait.

Failure cases are listed first in plan.md (same directory). Real TLS device WebSocket,
real SQLite Work rows, the real wait/message_task tools and deliver_due; the native
peer is the bridge suite's explicit protocol double. No model, no network, no paid call.

Run as a temporary copy: tests/integration/test_research_interrupt.py.
Artifact: test-results/os-interrupt/<scenario>.json (labels only: no IDs, no bodies).
"""

import asyncio
import json
import time
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from tests.integration.test_external_agent_bridge import NativeComputer, accepted_work, settled
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_delegation import (
    _delegate,
    _inputs,
    _row,
    _set_state,
)

from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "os-interrupt"
LOST = {"status": "unknown", "reason": "native_sdk_connection_lost"}


class Probe:
    def __init__(self, bridge, control, name):
        self.bridge = bridge
        self.control = control
        self.name = name
        self.parent = control.current["id"]
        self.labels = {self.parent: "P"}
        self.steps = []

    def label(self, value):
        return self.labels.get(value, "other" if value else value)

    async def two_children(self, computer, instance):
        a, op_a = await _delegate(self.bridge, self.control, instance, key="call-a", cwd="/a")
        b, op_b = await _delegate(self.bridge, self.control, instance, key="call-b", cwd="/b")
        self.labels.update({a: "A", b: "B"})
        return (a, op_a), (b, op_b)

    async def wait(self, key, runs, *, all_=False, deadline=None, extra=()):
        arguments = {"for": [{"run": run} for run in runs] + list(extra)}
        if all_:
            arguments["all"] = True
        if deadline is not None:
            arguments["deadline"] = deadline
        outcome = await self.control.tool_outcome("wait", arguments, key)
        return outcome

    async def park(self):
        """The activation ends on its accepted wait (tests elsewhere do the same)."""
        await _set_state(self.bridge, self.parent, "waiting_external")

    async def deliver(self, now=None):
        return await WorkWaitRepository(self.control.repository).deliver_due(now)

    async def snapshot(self, step, **extra):
        parent = await _row(self.bridge, self.parent)
        async with self.bridge.database.read_session() as reader:
            rows = list(
                (
                    await reader.execute(
                        select(waits)
                        .where(waits.c.work_id == self.parent)
                        .order_by(waits.c.created, waits.c.id)
                    )
                ).mappings()
            )
        wait_facts = [
            {
                "status": row["status"],
                "mode": row["mode"],
                "deadline": row["deadline"] is not None,
                "conditions": [
                    {
                        "kind": condition["kind"],
                        "run": self.label(condition.get("run_id")),
                        "matched": None
                        if condition.get("matched") is None
                        else condition["matched"].get("status", condition["matched"]["kind"]),
                    }
                    for condition in json.loads(row["conditions_json"])
                ],
            }
            for row in rows
        ]
        mailbox = []
        for item in await _inputs(self.bridge, self.parent):
            payload = json.loads(item["payload_json"])
            try:
                body = json.loads(payload.get("text") or "{}")
            except ValueError:
                body = {}
            mailbox.append(
                {
                    "kind": item["kind"],
                    "source": item["source_key"].split(":", 1)[0],
                    "state": item["state"],
                    "signal": bool(payload.get("signal")),
                    "child": self.label(payload.get("child_id") or body.get("child_id")),
                    "event": body.get("event") or body.get("kind"),
                    "child_state": body.get("state"),
                    "reason": body.get("reason"),
                }
            )
        children = {}
        for identity, name in self.labels.items():
            if name == "P":
                continue
            row = await _row(self.bridge, identity)
            children[name] = {"state": row["state"], "reason": row["reason"]}
        fact = {
            "step": step,
            "parent": {"state": parent["state"], "reason": parent["reason"]},
            "waits": wait_facts,
            "inputs": mailbox,
            "children": children,
            **extra,
        }
        self.steps.append(fact)
        return fact

    def write(self, verdict):
        ARTIFACT.mkdir(parents=True, exist_ok=True)
        (ARTIFACT / f"{self.name}.json").write_text(
            json.dumps(
                {"scenario": self.name, "verdict": verdict, "steps": self.steps},
                ensure_ascii=False,
                indent=1,
            )
        )


async def until(predicate):
    async with asyncio.timeout(8):
        while not await predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.02)


def iso(seconds_from_now):
    return datetime.fromtimestamp(time.time() + seconds_from_now, UTC).isoformat()


def card_of(fact, child, event):
    return [item for item in fact["inputs"] if item["child"] == child and item["event"] == event]


async def permission(computer, operation, request="req-b"):
    return await computer.event(
        operation.id,
        "permission",
        {"native_request_id": request, "tool": "Write", "options": ["allow", "deny"]},
    )


# 1, 3: any[A,B] is met by A's real result only; progress never touches the wait.
async def test_any_is_met_by_one_real_result_and_progress_is_inert(bridge):
    computer = await NativeComputer(bridge).start()
    try:
        instance = (await bridge.http.get("/agents/v1/devices", headers=bridge.headers)).json()[
            "instances"
        ][0]["id"]
        async with accepted_work(bridge) as control:
            probe = Probe(bridge, control, "any_hit")
            (a, op_a), (b, op_b) = await probe.two_children(computer, instance)
            assert (await probe.wait("wait-any", [a, b])).ok
            await probe.park()
            for text in ("reading", "editing"):
                await computer.event(op_a.id, "progress", {"text": text})
                await computer.event(op_b.id, "progress", {"text": text})
            progress = await probe.snapshot("progress_on_both")
            assert progress["inputs"] == [] and progress["waits"][0]["status"] == "active"
            assert progress["parent"]["state"] == "waiting_external"
            await computer.event(op_a.id, "completed", {"status": "completed", "text": "A"})
            before = await probe.snapshot("a_completed_before_poll")
            delivered = await probe.deliver()
            again = await probe.deliver()
            after = await probe.snapshot("after_poll", delivered=delivered, second_poll=again)
            [row] = after["waits"]
            assert row["status"] == "delivered" and delivered == 1 and again == 0
            assert [c["matched"] for c in row["conditions"]] == ["succeeded", None]
            assert after["children"]["B"]["state"] == "waiting_external"
            assert after["parent"] == {"state": "queued", "reason": "wait_signal_arrived"}
            assert before["waits"][0]["status"] == "active"
            probe.write("matches_contract")
    finally:
        await computer.close()


# 2: all[A,B] keeps A's partial match and waits for B's own result.
async def test_all_keeps_partial_and_waits_for_the_other(bridge):
    computer = await NativeComputer(bridge).start()
    try:
        instance = (await bridge.http.get("/agents/v1/devices", headers=bridge.headers)).json()[
            "instances"
        ][0]["id"]
        async with accepted_work(bridge) as control:
            probe = Probe(bridge, control, "all_pending")
            (a, op_a), (b, op_b) = await probe.two_children(computer, instance)
            assert (await probe.wait("wait-all", [a, b], all_=True)).ok
            await probe.park()
            await computer.event(op_a.id, "completed", {"status": "completed", "text": "A"})
            first = await probe.deliver()
            partial = await probe.snapshot("a_completed", delivered=first)
            assert first == 0 and partial["waits"][0]["status"] == "active"
            assert [c["matched"] for c in partial["waits"][0]["conditions"]] == ["succeeded", None]
            assert partial["parent"]["state"] == "waiting_external"
            await computer.event(op_b.id, "progress", {"text": "still going"})
            assert (await probe.deliver()) == 0
            await computer.event(op_b.id, "completed", {"status": "completed", "text": "B"})
            second = await probe.deliver()
            done = await probe.snapshot("b_completed", delivered=second)
            assert second == 1 and done["waits"][0]["status"] == "delivered"
            assert [c["matched"] for c in done["waits"][0]["conditions"]] == [
                "succeeded",
                "succeeded",
            ]
            probe.write("matches_contract")
    finally:
        await computer.close()


# 4, 7: all[A met, B asks] → B's request interrupts; its replay never cancels the new wait.
async def test_all_partial_then_permission_then_replay(bridge):
    computer = await NativeComputer(bridge).start()
    try:
        instance = (await bridge.http.get("/agents/v1/devices", headers=bridge.headers)).json()[
            "instances"
        ][0]["id"]
        async with accepted_work(bridge) as control:
            probe = Probe(bridge, control, "all_partial_permission_replay")
            (a, op_a), (b, op_b) = await probe.two_children(computer, instance)
            assert (await probe.wait("wait-all", [a, b], all_=True, deadline=iso(3600))).ok
            await probe.park()
            await computer.event(op_a.id, "completed", {"status": "completed", "text": "A"})
            await probe.deliver()
            await permission(computer, op_b)
            asked = await probe.snapshot("b_permission")
            [old] = asked["waits"]
            [card] = card_of(asked, "B", "permission")
            assert card["kind"] == "subagent" and not card["signal"]
            assert [c["matched"] for c in old["conditions"]] == ["succeeded", None]
            assert asked["children"]["B"]["state"] == "waiting_user"
            replay = await permission(computer, op_b)
            replayed = await probe.snapshot("b_permission_replayed_same_request")
            assert len(card_of(replayed, "B", "permission")) == 1
            # The parent reads the card and answers, then waits for both again.
            await _set_state(bridge, probe.parent, "running")
            refused = await probe.wait("wait-before-answer", [a, b], all_=True)
            refused_code = refused.error_code
            last = (await _inputs(bridge, probe.parent))[-1]
            pending = json.loads(json.loads(last["payload_json"])["text"])
            answered = await control.tool_outcome(
                "message_task",
                {"id": b, "reply_to": pending["permission_id"], "answer": "allow", "text": "ok"},
                "answer-b",
            )
            assert answered.ok, answered
            await settled(bridge)
            assert (await probe.wait("wait-all-again", [a, b], all_=True)).ok
            await probe.park()
            first = await probe.deliver()
            await computer.event(
                op_b.id,
                "permission",
                {"native_request_id": "req-b", "tool": "Write", "options": ["allow", "deny"]},
                event_id=replay["event_id"],
            )
            await permission(computer, op_b)
            await computer.event(op_a.id, "completed", {"status": "completed", "text": "A"})
            rewaited = await probe.snapshot(
                "rewait_then_replays",
                wait_refused_while_b_asks=refused_code,
                first_poll=first,
            )
            assert rewaited["waits"][-1]["status"] == "active"
            await computer.event(op_b.id, "completed", {"status": "completed", "text": "B"})
            last = await probe.deliver()
            done = await probe.snapshot("b_completed", delivered=last)
            assert done["waits"][-1]["status"] == "delivered"
            assert len([i for i in done["inputs"] if i["source"] == "worker-result"]) == 2
            probe.write("interrupt_cancels_wait_by_design; replay_inert")
    finally:
        await computer.close()


# Explicit deadline, uninterrupted: all[A met, B open] expires without settling B.
async def test_all_deadline_expires_with_partial_and_never_counts_b(bridge):
    computer = await NativeComputer(bridge).start()
    try:
        instance = (await bridge.http.get("/agents/v1/devices", headers=bridge.headers)).json()[
            "instances"
        ][0]["id"]
        async with accepted_work(bridge) as control:
            probe = Probe(bridge, control, "all_deadline_expires")
            (a, op_a), (b, _op_b) = await probe.two_children(computer, instance)
            assert (await probe.wait("wait-all", [a, b], all_=True, deadline=iso(600))).ok
            await probe.park()
            await computer.event(op_a.id, "completed", {"status": "completed", "text": "A"})
            early = await probe.deliver()
            late = await probe.deliver(time.time() + 601)
            again = await probe.deliver(time.time() + 700)
            done = await probe.snapshot(
                "deadline_passed", before_deadline=early, at_deadline=late, second_poll=again
            )
            [row] = done["waits"]
            assert (early, late, again) == (0, 1, 0)
            assert row["status"] == "expired"
            assert [c["matched"] for c in row["conditions"]] == ["succeeded", None]
            assert done["children"]["B"]["state"] == "waiting_external"
            assert done["parent"] == {"state": "queued", "reason": "wait_signal_arrived"}
            [signal] = [item for item in done["inputs"] if item["signal"]]
            assert signal["reason"] == "deadline"
            probe.write("matches_contract")
    finally:
        await computer.close()


# 5: a wait for A only (with deadline) is withdrawn by B's request or B's lost executor.
async def test_deadline_wait_for_a_is_withdrawn_by_the_other_childs_fact(bridge):
    computer = await NativeComputer(bridge).start()
    try:
        instance = (await bridge.http.get("/agents/v1/devices", headers=bridge.headers)).json()[
            "instances"
        ][0]["id"]
        async with accepted_work(bridge) as control:
            probe = Probe(bridge, control, "deadline_other_child")
            (a, _op_a), (_b, op_b) = await probe.two_children(computer, instance)
            assert (await probe.wait("wait-a", [a], deadline=iso(600))).ok
            await probe.park()
            await computer.event(op_b.id, "progress", LOST)
            lost = await probe.snapshot("b_lost_executor")
            past = await probe.deliver(time.time() + 601)
            view = await WorkWaitRepository(control.repository).describe(probe.parent)
            after = await probe.snapshot(
                "after_deadline_poll",
                delivered=past,
                describe={
                    "status": view["status"] if view else None,
                    "deadline_kept": bool(view and view.get("deadline")),
                },
            )
            [row] = after["waits"]
            assert row["status"] == "cancelled" and past == 0
            assert after["children"]["A"]["state"] == "waiting_external"
            assert after["children"]["B"]["state"] == "waiting_external"
            assert after["children"]["B"]["reason"] == "native_sdk_connection_lost"
            assert lost["parent"]["reason"] == "delegation_requires_action"
            # Second loss of the same operation after a fresh wait: told once only.
            await _set_state(bridge, probe.parent, "running")
            assert (await probe.wait("wait-a-again", [a], extra=[{"seconds": 600}])).ok
            await probe.park()
            await computer.event(op_b.id, "progress", LOST)
            again = await probe.snapshot("b_lost_again_after_rewait")
            assert again["waits"][-1]["status"] == "active"
            # A different, never-answered request of B does interrupt the new wait.
            await permission(computer, op_b, "req-b2")
            asked = await probe.snapshot("b_permission_after_rewait")
            probe.write("other_child_fact_cancels_deadline_wait")
            assert asked["waits"][-1]["status"] == "cancelled"
    finally:
        await computer.close()


# 6: the device goes offline under all[A,B]; neither child is settled by it.
async def test_offline_interrupts_once_and_settles_nothing(bridge):
    computer = await NativeComputer(bridge).start()
    try:
        instance = (await bridge.http.get("/agents/v1/devices", headers=bridge.headers)).json()[
            "instances"
        ][0]["id"]
        async with accepted_work(bridge) as control:
            probe = Probe(bridge, control, "offline_both")
            (a, op_a), (b, op_b) = await probe.two_children(computer, instance)
            assert (await probe.wait("wait-all", [a, b], all_=True)).ok
            await probe.park()
            await computer.close()

            async def told():
                return [(await _row(bridge, child))["reason"] for child in (a, b)] == [
                    "device_offline"
                ] * 2

            await until(told)
            offline = await probe.snapshot("device_offline")
            polled = await probe.deliver()
            computer = await NativeComputer(bridge).start()

            async def back():
                return [(await _row(bridge, child))["reason"] for child in (a, b)] == [
                    "native_executor"
                ] * 2

            await until(back)
            online = await probe.snapshot("reconnected", polled_while_offline=polled)
            assert online["inputs"] == offline["inputs"]
            assert {c["state"] for c in online["children"].values()} == {"waiting_external"}
            assert offline["waits"][0]["status"] == "cancelled"
            assert len(card_of(offline, "A", "device_offline")) == 1
            assert len(card_of(offline, "B", "device_offline")) == 1
            await _set_state(bridge, probe.parent, "running")
            assert (await probe.wait("wait-all-again", [a, b], all_=True)).ok
            await probe.park()
            await computer.event(op_a.id, "completed", {"status": "completed", "text": "A"})
            await computer.event(op_b.id, "completed", {"status": "completed", "text": "B"})
            done = await probe.snapshot("both_completed", delivered=await probe.deliver())
            assert done["waits"][-1]["status"] == "delivered"
            probe.write("offline_interrupts_once; no settlement")
    finally:
        await computer.close()


# 7: a replayed terminal receipt never publishes twice or touches a later wait.
async def test_replayed_terminal_receipt_is_inert(bridge):
    computer = await NativeComputer(bridge).start()
    try:
        instance = (await bridge.http.get("/agents/v1/devices", headers=bridge.headers)).json()[
            "instances"
        ][0]["id"]
        async with accepted_work(bridge) as control:
            probe = Probe(bridge, control, "terminal_replay")
            (a, op_a), (b, _op_b) = await probe.two_children(computer, instance)
            assert (await probe.wait("wait-any", [a, b])).ok
            await probe.park()
            ended = await computer.event(op_a.id, "completed", {"status": "completed", "text": "A"})
            await probe.deliver()
            await _set_state(bridge, probe.parent, "running")
            assert (await probe.wait("wait-b", [b])).ok
            await probe.park()
            await computer.event(
                op_a.id,
                "completed",
                {"status": "completed", "text": "A"},
                event_id=ended["event_id"],
            )
            await computer.event(op_a.id, "completed", {"status": "completed", "text": "A"})
            replay = await probe.snapshot("a_terminal_replayed", delivered=await probe.deliver())
            assert replay["waits"][-1]["status"] == "active"
            assert len([i for i in replay["inputs"] if i["source"] == "worker-result"]) == 1
            assert replay["parent"]["state"] == "waiting_external"
            probe.write("matches_contract")
    finally:
        await computer.close()


# 8: B's card arrives while the parent still runs, then it waits for A only.
async def test_card_while_running_then_wait_for_other_child(bridge):
    computer = await NativeComputer(bridge).start()
    try:
        instance = (await bridge.http.get("/agents/v1/devices", headers=bridge.headers)).json()[
            "instances"
        ][0]["id"]
        async with accepted_work(bridge) as control:
            probe = Probe(bridge, control, "card_while_running")
            (a, _op_a), (_b, op_b) = await probe.two_children(computer, instance)
            start = await probe.snapshot("parent_running")
            await computer.event(op_b.id, "progress", LOST)
            arrived = await probe.snapshot("b_lost_while_running")
            outcome = await probe.wait("wait-a", [a])
            await control.settle(pending_inputs=bool(await control.pending()))
            ended = await probe.snapshot(
                "after_wait_and_settle",
                wait_ok=outcome.ok,
                wait_error=outcome.error_code,
            )
            assert start["parent"]["state"] == "running"
            assert arrived["waits"] == []
            assert ended["parent"]["state"] == "queued"
            probe.write("card_not_stranded")
    finally:
        await computer.close()
