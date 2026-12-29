"""#844: a parent that has read a delegation's result waits for its next valid result.

Failure cases written before the change (issue #844, its brief, and #849 §4.2):

* F1  Five delegations, ``wait(run x5)``: A's first-round receipt wakes the parent
      more or less than once.
* F2  The parent has read A's result and waits on A..E again: A's old terminal
      wakes it at once (one more activation and paid request; a model that repeats
      the call loops). Fails before the change.
* F3  The parent has read A's result and waits on A: A's next result (a follow-up
      turn the native owner started by itself) wakes it later than the next
      scheduler tick, only at its timer, or never. Fails before the change.
* F4  Progress after the turn end, a follow-up turn starting, a queue ACK or
      silence wakes the parent or counts as A's next result.
* F5  Another child completing does not wake the parent by its own condition.
* F6  The person's own supplement no longer withdraws the old wait and reaches
      the parent as before.
* F7  A next result already in the parent's mailbox, not yet read, does not
      satisfy a new wait at once.
* F8  A replayed receipt (same event, or a new event with the same terminal)
      wakes the parent again or adds an input.
* F10 A's device goes offline while A is idle and the parent waits for A's next
      result: the parent is never told and waits silently forever. Fails before
      the change.
* F10r The same offline, interleaved with the registration (review gap): the wait's
      writer has read the device online and binds ``after_result`` but has not
      committed; the disconnect's reader reads the old snapshot (no running operation,
      no idle waited record) and returns without a writer re-check; the wait then
      commits. Fails if the parent gets no device-offline card or more than one, never
      reads it (the wait stays active on an offline device: silent forever), A's ended
      state changes, a later tick delivers another signal, or a prompt is sent again.
      Ordered by event barriers around real methods, never by timers.
* F12 A's SDK owner disappears while idle: nothing reaches the parent's wait and
      it waits forever; an ``unknown`` must be delivered. Fails before the change.
* F13 A time condition (any), a deadline, or an all wait is lost, fired early, or
      satisfied by something else. ``_tell_parent`` withdrawing the active wait on
      a decision card is existing behaviour (#849 F13) and is recorded, not changed.
* F16 A permission request inside A's follow-up turn does not reach the parent
      as a card, or is taken for A's next result.
* F18 After A is released the wait never ends, or ends as A's success.
* F19 After another Work takes A's native session the wait never ends, ends as
      A's success, or the other Work's result satisfies it.
* F20 The parent's own new input to A no longer waits for that run's result.
* F21 Executors that do not declare ``followup`` (Codex, ACP, older connectors)
      change behaviour: a read terminal must still satisfy the wait at once.
* F22 Two new results arrived before the wait was registered: it waits.
* F23 A's start was refused before any native session existed (no owner to follow):
      the parent reads its failed result and waits on A again; the scheduler poll
      raises, or the wait hangs, instead of A's terminal satisfying it at once.

Review round 2 (written before any change that answers it):

* F24 While P waits past A's read result, another Work of the same person resumes A
      and the resume is refused before any native operation is registered (a real
      refusal: the live connector's catalog no longer declares ``scope``). Fails if the
      record's restored watermark (no new notice, the old result) wakes P at the next
      tick, or P's inputs, model requests or native commands change; or if A's real
      next result afterwards is not delivered on the next tick, or arrives twice.
* F25 Reverse order: A's real next result arrives, then that refused resume, before
      P's tick. Fails if the result is swallowed (not delivered on the next tick, or with
      another status); or if P, having read it, waits on A again and the old result
      counts as unread (the wait is not a next-result wait, or is delivered at once).
* F26 The other Work's resume really dispatches while P waits (#709 R4 combined).
      Fails if P is woken before the resumed run ends, A does not move to the other Work
      (#844), or P is not woken on the next tick after that run ended, or woken twice.
* F27 A obtained a native session and failed; P read the failure and waits on A; the
      same person's other Work cancels the failed record. Fails if P's wait never ends,
      ends with the stale ``failed`` instead of the real ``cancelled``, or if P, having
      consumed it, waits on A again and the real ``cancelled`` does not satisfy it at once.
* F28 P waits all(A, time) past A's read result; A's next result is committed but not
      yet ticked when A's device goes offline. Fails if A's ended terminal is not
      matched from the first tick (ruling below), the offline sends a card or withdraws
      the all wait, or the time condition is lost or fires before it is due.
* F28b The same offline under any(A, time), where A's read result still subscribes to
      its next one. Fails if an offline card is sent, the next tick does not deliver
      A's real next result exactly once (the time condition unmatched), or anything is
      delivered again afterwards, at the time's due included.

Ruling on explicit all (both reviews: a possible permanent wait), written before the
change. In ``all=true`` a bare run that has ended when the wait is registered is
satisfied by its terminal, read or unread, with or without a native owner; a batch
running at registration must still be collected. ``any`` (the default single run
included) keeps waiting for the next result past a read one (F2, F3); unread results,
no owner and older connectors keep their terminal (F7, F21, F23). A replayed wait call
returns its stored binding before any binding is computed (``register``), so stored
active waits, replays and paid requests keep their contract; the tool contract is
unchanged.

* F29 all(A, B), no deadline: A's result was delivered and read and A will not start
      again by itself; B still runs. Fails if A's condition waits for a next result
      (the group then ends only if A starts again), the group is delivered before B
      ends, or not on the next tick after B's completion.
* F30 B's permission card withdraws that all wait (#849 F13, unchanged: the old
      binding is not revived); P answers B and waits all(A, B) again. Fails if the new
      binding loses A's real ended fact as its evidence, B's completion does not deliver
      the group once on the next tick, a native prompt is sent again, the answer goes to
      anything but B's request, or the matched facts mix A's and B's.
* F13 (all part, with the ruling) all(A, B) with a deadline after A was read: A is
      matched by its terminal at once, B's running batch is not, and nothing is
      delivered until B ends.

What the model is shown (2026-12-17, A group; written before the change):

* W1  The result card's detail asks the model to judge "when it supports follow-up and
      still has a native owner", which it cannot read (owners live in the connection's
      memory). Fails if the card P is shown carries that condition.
* W2  P reads A with ``get_tasks(id)`` after a round that ended with a background task
      open (the #888-#890 sample). The writer would bind A's next result, but the card
      says nothing about whether one can come: fails unless the status line says
      ``wait(run)`` waits for the next result A brings by itself.
* W3  The same card for an executor without ``followup``: fails unless it says no next
      result will come by itself and ``wait(run)`` is met by the existing terminal.
* W4  Woken by that wait, the signal P is shown must carry which binding it was
      (``after_result`` for a next result, ``native_terminal`` for the old terminal).
* W5  The decision point (the request where P has just read that card) is kept as a
      synthetic, desensitized artifact for a real-model probe; no runtime fact changes.
* W6  ``wait``'s own result never reaches a model request (the activation ends with it
      and the wake starts a new chain): recorded, so nothing is added there.

Boundary: real group ingress, real Main and WorkScheduler activations with a
scripted provider, real SQLite, the bridge suite's TLS device WebSocket with its
protocol double (one native session per delegation, declaring ``followup`` and the
``owners`` its process holds as the Claude connector does, or not).
``deliver_due(now=...)`` is the scheduler's clock tick. No paid call, no real device.

Artifact: ``test-results/delegation-next-result/<scenario>.json`` with labels and
counts only: wait registrations by condition kind, deliveries per tick with their
matched facts, wake reasons, parent activations, model requests, native commands
(no re-dispatch), replay ACKs and new inputs, delivery latency in ticks. Written
even when an assertion fails.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from tests.conftest import MemorySender, make_settings
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_external_agent_bridge import (
    NativeComputer,
    accepted_work,
    directory,
    settled,
)
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_delegation import _delegate
from tests.integration.test_work_completion_lookup_e2e import start
from tests.integration.test_work_foreground_e2e import _reopen
from tests.support.runtime_execution import make_work_resumer
from tests.support.work_deployment import redeploy
from websockets.asyncio.client import connect

from yuki.external_agents import repository as agent_repository
from yuki.external_agents.db_models import AgentOperationModel
from yuki.runtime.subagent_schema import children
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_scheduler import WorkScheduler
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "delegation-next-result"
LABELS = "ABCDE"


class Device(NativeComputer):
    """The bridge protocol double, with one native session per new delegation.

    Separate Claude SDK processes each own their session; ``followup`` is declared
    as the Claude driver declares it, with the ``owners`` its process holds (the
    input each session's SDK owner took up last). As the connector does, a catalog
    stating changed owners precedes the facts that follow the change. Facts are
    folded as the connector journal does: a terminal operation state stays terminal.
    """

    local_id = "claude-profile"

    def __init__(self, bridge, *, followup: bool = True):
        super().__init__(bridge)
        self.followup = followup
        if followup:
            self.capabilities = [*self.capabilities, "followup"]
        self.states: dict[str, dict[str, Any]] = {}
        # Native session -> the operation whose input its SDK owner took up last.
        self.owners: dict[str, str] = {}

    def instance(self) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "id": self.local_id,
            "label": "Local Claude",
            "driver": "claude",
            "capabilities": self.capabilities,
        }
        if self.followup:
            entry["owners"] = sorted(self.owners.values())
        return entry

    async def start(self):
        self.socket = await connect(
            self.bridge.websocket_url,
            ssl=self.bridge.ssl,
            proxy=None,
            additional_headers={"Authorization": f"Bearer {self.bridge.device['token']}"},
        )
        await self.socket.send(
            json.dumps({"type": "hello", "protocol_version": 5, "instances": [self.instance()]})
        )
        self.reader = asyncio.create_task(self.read())
        self.ready.clear()
        await self.socket.send(json.dumps({"type": "ping"}))
        await asyncio.wait_for(self.ready.wait(), 5)
        return self

    async def catalog(self) -> None:
        """The owners changed: stated on the same ordered socket before later facts."""
        await self.socket.send(json.dumps({"type": "catalog", "instances": [self.instance()]}))

    async def reply(self, message, result, *, error=None):
        action = message["action"]
        if self.followup and error is None and result is not None:
            if action in {"prompt", "queue"} and result.get("admitted") is True:
                # The CLI took the input up: the session's owner is now this operation.
                self.owners[result["session_id"]] = message["id"]
                await self.catalog()
            elif action == "detach":
                detached = message.get("arguments", {}).get("operation_id")
                if detached in self.owners.values():
                    self.owners = {k: v for k, v in self.owners.items() if v != detached}
                    await self.catalog()
        await super().reply(message, result, error=error)

    @property
    def native_session(self) -> str:
        # read() answers the newest command: an existing session, or a new one.
        command = self.commands[-1] if self.commands else {}
        return command.get("session_id") or f"native-{command.get('id', 'directory')}"

    async def fact(self, operation_id, kind, payload, *, turn=None):
        """An owner's own fact, or (``turn``) one of a turn it started by itself."""
        self.sequence += 1
        key = operation_id if turn is None else f"followup:{operation_id}:{turn}"
        original = self.results[operation_id]
        previous = self.states.get(key) or (
            original if turn is None else {"status": "running", "pending": True}
        )
        if previous.get("pending") is False:
            state = dict(previous)
        else:
            state = {**previous, **payload, "pending": kind != "completed"}
        execution = turn or original["execution_id"]
        if (
            turn is None
            and payload.get("reason") == "native_sdk_connection_lost"
            and self.owners.get(original["session_id"]) == operation_id
        ):
            # The SDK owner is gone: the catalog stops listing it before this fact.
            del self.owners[original["session_id"]]
            await self.catalog()
        state.update(
            session_id=original["session_id"], execution_id=execution, state_sequence=self.sequence
        )
        self.states[key] = state
        event = {
            "type": "event",
            "event_id": str(uuid4()),
            "instance_id": self.local_id,
            "operation_id": operation_id if turn is None else None,
            **({"owner_operation_id": operation_id, "followup_execution": turn} if turn else {}),
            "session_id": original["session_id"],
            "execution_id": execution,
            "kind": kind,
            "payload": payload,
            "sequence": self.sequence,
            "operation_state": state,
        }
        await self.replay(event)
        return event

    async def replay(self, event) -> None:
        """Send (again) an event exactly as recorded; the server ACKs each original."""
        self.sent_events[event["event_id"]] = event
        await self.socket.send(json.dumps(event))
        async with asyncio.timeout(5):
            assert await self.acknowledged.get() == event["event_id"]


class Responder:
    """Scripted decisions; an exhausted script answers with plain final text."""

    def __init__(self):
        self.steps: list[Any] = []
        self.results: dict[str, Any] = {}
        self.unscripted = 0

    def __call__(self, request):
        self.request = request
        self.results.update(scene._tool_results(request))
        if not self.steps:
            self.unscripted += 1
            return "好的。"
        step = self.steps.pop(0)
        value = step(self.results) if callable(step) else step
        return value if isinstance(value, str) else scene._call(*value)


def _source() -> dict[str, str]:
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    patch = subprocess.check_output(["git", "diff", "HEAD", "--", "src"], cwd=ROOT)
    return {"source_revision": head, "source_patch_sha256": hashlib.sha256(patch).hexdigest()}


class Scene:
    """One parent P with delegations, driven through real ingress, Main and scheduler."""

    def __init__(self, name, bridge, database, harness, router, provider, responder, peer):
        self.name = name
        self.bridge = bridge
        self.database = database
        self.harness = harness
        self.router = router
        self.provider = provider
        self.responder = responder
        self.peer = peer
        self.labels: dict[str, str] = {}
        self.ops: dict[str, str] = {}
        self.clock = time.time()
        self.ticks = 0
        self.facts: dict[str, Any] = {
            "scenario": name,
            **_source(),
            "deliveries": [],
            "activations": [],
            "replays": [],
            "latency_ticks": {},
            "checks": {},
        }

    # ---- reading facts -----------------------------------------------------------

    async def rows(self, table, *where):
        async with self.database.read_session() as reader:
            return [dict(r) for r in (await reader.execute(select(table).where(*where))).mappings()]

    async def parent(self, who: str = "P") -> dict[str, Any]:
        (row,) = await self.rows(work, work.c.id == self.labels[who])
        return row

    async def bindings(self, who: str = "P") -> list[dict[str, Any]]:
        found = await self.rows(waits, waits.c.work_id == self.labels[who])
        return sorted(found, key=lambda item: (item["created"], item["id"]))

    def name_of(self, identity: str | None) -> str:
        return next((k for k, v in self.labels.items() if v == identity), "other")

    def condition(self, item: dict[str, Any]) -> dict[str, Any]:
        if item["kind"] != "owned_run":
            kind = item["kind"]
        elif "after_result" in item:
            kind = "owned_run:next_result"
        elif "native_terminal" in item:
            kind = "owned_run:native_terminal"
        else:
            kind = "owned_run"
        fact: dict[str, Any] = {"kind": kind}
        if item.get("run_id"):
            fact["run"] = self.name_of(item["run_id"])
        matched = item.get("matched")
        if matched is not None:
            fact["matched"] = {
                key: matched[key] for key in ("kind", "status", "reason") if key in matched
            }
        return fact

    async def waits_view(self, who: str = "P") -> list[dict[str, Any]]:
        return [
            {
                "status": row["status"],
                "mode": row["mode"],
                "deadline": row["deadline"] is not None,
                "conditions": [self.condition(c) for c in json.loads(row["conditions_json"])],
            }
            for row in await self.bindings(who)
        ]

    async def mailbox(self, who: str = "P") -> list[dict[str, Any]]:
        """A Work's inputs as labels: wait signals with their matched facts, child cards."""
        found = []
        for row in sorted(
            await self.rows(inputs, inputs.c.work_id == self.labels[who]),
            key=lambda item: item["id"],
        ):
            payload = json.loads(row["payload_json"])
            key = row["source_key"]
            if key.startswith("wait:"):
                signal = json.loads(payload["text"])
                found.append(
                    {
                        "kind": "wait_signal",
                        "reason": signal["reason"],
                        "matched": [
                            self.condition(c) for c in signal["conditions"] if c.get("matched")
                        ],
                        "state": row["state"],
                    }
                )
            elif key.startswith("worker-result:"):
                found.append(
                    {
                        "kind": "result",
                        "child": self.name_of(key.split(":")[1]),
                        "state": row["state"],
                    }
                )
            elif key.startswith("delegation:"):
                card = json.loads(payload["text"])
                found.append(
                    {
                        "kind": "card",
                        "child": self.name_of(payload.get("child_id")),
                        "event": card.get("event"),
                        "status": card.get("status"),
                        "state": row["state"],
                    }
                )
            else:
                found.append({"kind": row["kind"], "state": row["state"]})
        return found

    # ---- driving -----------------------------------------------------------------

    async def drain(self, label: str) -> int:
        """Run what the scheduler would start now; returns the model requests it made."""
        before = len(self.provider.entered)
        chat = self.harness.processor._chat
        resumer = make_work_resumer(
            WorkRepository(self.database),
            ledger=self.harness.ledger,
            scopes=chat._conversation_scopes,
            turns=chat._turn_coordinator,
            router=self.router,
            config=chat._runtime_config,
            generate_self=chat.generate_self_initiative,
            generate_wakeup=chat.generate_main_agent_wakeup,
            bindings=chat.runtime.bindings,
            concurrency=chat._concurrency,
            settings=self.harness.settings,
            deployment=chat.work_deployment,
        )
        scheduler = WorkScheduler(
            WorkRepository(self.database), resumer.resume, chat_admission_enabled=True
        )
        await scheduler.drain_once()
        await scheduler.drain_once()
        assert scheduler.runtime_status()["last_error_category"] is None
        await settled(self.bridge)
        made = len(self.provider.entered) - before
        parent = await self.parent()
        self.facts["activations"].append(
            {"after": label, "model_requests": made, "parent": parent["state"]}
        )
        return made

    async def tick(self, label: str, now: float | None = None) -> int:
        """One scheduler clock tick: deliver_due at the scene clock (or ``now``)."""
        self.ticks += 1
        delivered = await WorkWaitRepository(WorkRepository(self.database)).deliver_due(
            self.clock if now is None else now
        )
        parent = await self.parent()
        self.facts["deliveries"].append(
            {
                "tick": self.ticks,
                "after": label,
                "delivered": delivered,
                "parent": {"state": parent["state"], "reason": parent["reason"]},
            }
        )
        return delivered

    async def until_delivered(self, label: str, limit: int = 3) -> int:
        """Ticks until the next delivery (the latency of ``label``), at most ``limit``."""
        for count in range(1, limit + 1):
            if await self.tick(label):
                self.facts["latency_ticks"][label] = count
                return count
        self.facts["latency_ticks"][label] = None
        return 0

    async def begin(self, goal: str, children: str, park) -> None:
        """A group request: P accepts, delegates ``children`` and waits by ``park``."""
        instance, _ = await directory(self.bridge)
        self.instance = instance
        self.responder.steps = [
            start(goal, "parent"),
            *(
                (
                    "start_subtask",
                    {"goal": f"检查{key}", "executor": {"agent": instance}, "cwd": f"/{key}"},
                    key,
                )
                for key in children
            ),
            park,
        ]
        handled = await self.harness.processor.handle(
            scene._group(self.bridge.env, goal, "parent"), MemorySender()
        )
        assert handled.reason == "chat", handled
        assert not self.responder.steps
        await settled(self.bridge)
        self.labels = {key: self.responder.results[key]["id"] for key in children}
        self.labels["P"] = self.responder.results["parent"]["id"]
        for key in children:
            (op,) = await self.rows(
                AgentOperationModel.__table__,
                AgentOperationModel.work_id == self.labels[key],
                AgentOperationModel.action == "prompt",
            )
            self.ops[key] = op["id"]
        self.facts["activations"].append({"after": "request", "model_requests": 1})

    def wait(self, key: str, *runs: str, seconds: float | None = None, **extra):
        """A scripted wait on the named children (resolved when the model calls it)."""

        def step(results):
            # A child started in this very turn is known by its start_subtask result.
            items: list[dict[str, Any]] = [
                {"run": self.labels.get(name) or results[name]["id"]} for name in runs
            ]
            if seconds is not None:
                items.append({"seconds": seconds})
            return "wait", {"for": items, **extra}, key

        return step

    async def finish(self, status: str = "passed") -> None:
        parent = await self.parent() if "P" in self.labels else None
        mailbox = await self.mailbox() if parent else []
        views = await self.waits_view() if parent else []
        registered: Counter[str] = Counter()
        for view in views:
            for condition in view["conditions"]:
                registered[condition["kind"]] += 1
        self.facts.update(
            status=status,
            waits=views,
            registrations=len(views),
            registrations_by_condition=dict(sorted(registered.items())),
            mailbox=mailbox,
            wake_reasons=[
                item["reason"] if item["kind"] == "wait_signal" else f"card:{item['event']}"
                for item in mailbox
                if item["kind"] in {"wait_signal", "card"}
            ],
            parent_activations=sum(
                1 for item in self.facts["activations"] if item["model_requests"]
            ),
            model_requests=len(self.provider.entered),
            unscripted_finals=self.responder.unscripted,
            native_commands=dict(
                sorted(Counter(command["action"] for command in self.peer.commands).items())
            ),
            parent_final=(
                {"state": parent["state"], "reason": parent["reason"]} if parent else None
            ),
        )
        ARTIFACT.mkdir(parents=True, exist_ok=True)
        (ARTIFACT / f"{self.name}.json").write_text(
            json.dumps(self.facts, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def check(self, name: str, value: Any) -> Any:
        self.facts["checks"][name] = value
        return value


async def _open(name, database, bridge, *, followup=True, pauses=(), kind=Scene, cast=Responder):
    responder = cast()
    provider = scene.ScriptedProvider(responder, pauses=pauses)
    settings = make_settings(database.url, runtime_work_enabled=True, enabled_groups_csv="20001")
    harness, router = _reopen(database, settings, provider, bridge.env)
    redeploy(harness.processor._chat, subagents_enabled=True, external_agents=bridge.service)
    peer = await Device(bridge, followup=followup).start()
    return kind(name, bridge, database, harness, router, provider, responder, peer)


def _signal(mail: list[dict[str, Any]]) -> dict[str, Any]:
    return [item for item in mail if item["kind"] == "wait_signal"][-1]


async def _read_a_then_wait(
    s: Scene, *runs: str, children: str = "A", status: str = "completed", **wait
) -> None:
    """P delegates, A's first round wakes P once (F1), P reads it and waits again."""
    s.responder.steps = []
    await s.begin("巡检仓库", children, s.wait("wait-1", *children))
    await s.peer.fact(s.ops["A"], "completed", {"status": status, "text": "A 第一轮"})
    assert s.check("f1_first_round_delivered", await s.tick("a_first_round")) == 1
    s.responder.steps = [s.wait("wait-2", *runs, **wait)]
    assert await s.drain("a_first_round") == 1
    parent = await s.parent()
    assert parent["state"] == "waiting_external", parent


async def _run(s: Scene, body) -> None:
    status = "failed"
    try:
        await body(s)
        status = "passed"
    except BaseException as error:
        s.facts["failure"] = f"{type(error).__name__}: {str(error)[:300]}"
        raise
    finally:
        try:
            await s.finish(status)
        finally:
            await s.peer.close()


# ---------------------------------------------------------------- F1 F2 F3 F4 F5 F8


async def test_staggered_five_wait_for_next_results(database, bridge):
    s = await _open("staggered_five", database, bridge)

    async def body(s: Scene) -> None:
        await _read_a_then_wait(s, *LABELS, children=LABELS)
        # F2: A's result was read; its old terminal is not a new signal.
        assert s.check("f2_stale_delivered", await s.tick("read_a_waits_again")) == 0
        # F8: the original receipt replayed, and a new event with the same terminal.
        (completed,) = [
            e
            for e in s.peer.sent_events.values()
            if e["operation_id"] == s.ops["A"] and e["kind"] == "completed"
        ]
        before = len(await s.rows(inputs, inputs.c.work_id == s.labels["P"]))
        await s.peer.replay(completed)
        await s.peer.fact(s.ops["A"], "completed", {"status": "completed", "text": "A 第一轮"})
        after = len(await s.rows(inputs, inputs.c.work_id == s.labels["P"]))
        s.facts["replays"].append({"acked": 2, "new_inputs": after - before})
        assert after == before
        assert s.check("f8_replay_delivered", await s.tick("replayed_receipt")) == 0
        # F4: progress after the turn end, then A's native owner starts a turn itself.
        await s.peer.fact(s.ops["A"], "progress", {"text": "后台子代理仍在运行"})
        await s.peer.fact(
            s.ops["A"], "progress", {"status": "running", "self_started": True}, turn="wakeup"
        )
        await s.peer.fact(s.ops["A"], "progress", {"text": "继续检查"}, turn="wakeup")
        assert s.check("f4_progress_delivered", await s.tick("followup_progress")) == 0
        assert (await s.parent())["state"] == "waiting_external"
        # F3: the follow-up's own result is A's next result: delivered on the next tick.
        await s.peer.fact(
            s.ops["A"], "completed", {"status": "completed", "text": "A 后续"}, turn="wakeup"
        )
        assert s.check("f3_latency_ticks", await s.until_delivered("a_followup_result")) == 1
        signal = _signal(await s.mailbox())
        assert signal["matched"] == [
            {
                "kind": "owned_run:next_result",
                "run": "A",
                "matched": {"kind": "owned_run", "status": "completed"},
            }
        ], signal
        s.responder.steps = [s.wait("wait-3", *LABELS)]
        assert await s.drain("a_followup_result") == 1
        # F5: another child's completion wakes by its own condition.
        await s.peer.fact(s.ops["B"], "completed", {"status": "completed", "text": "B"})
        assert s.check("f5_latency_ticks", await s.until_delivered("b_completed")) == 1
        signal = _signal(await s.mailbox())
        assert [item["run"] for item in signal["matched"]] == ["B"], signal
        prompts = sum(command["action"] == "prompt" for command in s.peer.commands)
        assert s.check("prompts", prompts) == len(LABELS)

    await _run(s, body)


# ---------------------------------------------------------------- F13


def _at(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, UTC).isoformat()


def _a_ended_b_running(b: str | None = None) -> list[dict[str, Any]]:
    """all(A, B): A matched by its ended terminal; B's run, matched once it ends."""
    run_b: dict[str, Any] = {"kind": "owned_run", "run": "B"}
    if b is not None:
        run_b["matched"] = {"kind": "owned_run", "status": b}
    return [
        {
            "kind": "owned_run:native_terminal",
            "run": "A",
            "matched": {"kind": "owned_run", "status": "completed"},
        },
        run_b,
    ]


async def test_timer_all_and_deadline_keep_their_own_conditions(database, bridge):
    s = await _open("timers_and_deadline", database, bridge)

    async def body(s: Scene) -> None:
        await _read_a_then_wait(s, "A", children="AB", seconds=600)
        assert s.check("f2_stale_delivered", await s.tick("read_a_waits_with_timer")) == 0
        (binding,) = [row for row in await s.bindings() if row["status"] == "active"]
        due = next(c["due"] for c in json.loads(binding["conditions_json"]) if "due" in c)
        # The time condition of an any wait still fires at its own time.
        assert s.check("timer_delivered", await s.tick("timer_due", now=due)) == 1
        signal = _signal(await s.mailbox())
        assert [item["kind"] for item in signal["matched"]] == ["time_due"], signal
        s.responder.steps = [s.wait("wait-3", "A", "B", all=True, deadline=_at(s.clock + 1800))]
        assert await s.drain("timer_due") == 1
        # all (F13 with the ruling): A had ended, its terminal is its evidence at once;
        # B's batch was running when the wait was bound and is not collected yet.
        assert s.check("all_partial_delivered", await s.tick("all_registered")) == 0
        (active,) = [view for view in await s.waits_view() if view["status"] == "active"]
        partial = s.check("all_partial", active["conditions"])
        await s.peer.fact(s.ops["B"], "completed", {"status": "completed", "text": "B"})
        assert s.check("all_latency_ticks", await s.until_delivered("b_completed")) == 1
        assert partial == _a_ended_b_running()
        signal = _signal(await s.mailbox())
        assert signal["matched"] == _a_ended_b_running(b="succeeded"), signal
        # A deadline with no next result expires as a deadline, never as A's result.
        s.responder.steps = [s.wait("wait-4", "A", deadline=_at(s.clock + 60))]
        assert await s.drain("all_delivered") == 1
        assert s.check("before_deadline", await s.tick("before_deadline")) == 0
        assert s.check("deadline", await s.tick("deadline", now=s.clock + 61)) == 1
        signal = _signal(await s.mailbox())
        assert signal["reason"] == "deadline" and signal["matched"] == [], signal

    await _run(s, body)


@pytest.mark.parametrize("card", [False, True])
async def test_all_keeps_a_returned_terminal_until_the_running_one_ends(database, bridge, card):
    s = await _open(f"all_returned_and_running{'_card' if card else ''}", database, bridge)

    async def body(s: Scene) -> None:
        # F29: A returned and was read; B still runs; P waits all(A, B), no deadline.
        await _read_a_then_wait(s, "A", "B", children="AB", all=True)
        assert s.check("partial_delivered", await s.tick("all_registered")) == 0
        (active,) = [view for view in await s.waits_view() if view["status"] == "active"]
        bound = [s.check("partial", active["conditions"])]
        if card:
            # F30: B's permission card withdraws the all wait (#849 F13, unchanged).
            await s.peer.fact(
                s.ops["B"],
                "permission",
                {
                    "native_request_id": "bash-b",
                    "tool": "Bash",
                    "connection_id": "c1",
                    "options": ["allow", "deny"],
                },
            )
            assert [view["status"] for view in await s.waits_view()][-1] == "cancelled"
            assert s.check("card_delivered", await s.tick("b_permission")) == 0
            request = _card(await s.rows(inputs, inputs.c.work_id == s.labels["P"]), s.labels["B"])
            s.responder.steps = [
                (
                    "message_task",
                    {
                        "id": s.labels["B"],
                        "reply_to": request["permission_id"],
                        "answer": "allow",
                        "text": "可以运行",
                    },
                    "answer",
                ),
                s.wait("wait-3", "A", "B", all=True),
            ]
            assert await s.drain("b_permission") == 2
            runs = {operation: key for key, operation in s.ops.items()}
            responds = [
                runs.get(c["arguments"]["operation_id"], "other")
                for c in s.peer.commands
                if c["action"] == "respond"
            ]
            assert s.check("respond_to", responds) == ["B"]
            assert s.check("rewait_delivered", await s.tick("rewaited")) == 0
            (active,) = [view for view in await s.waits_view() if view["status"] == "active"]
            bound.append(s.check("rewait", active["conditions"]))
        await s.peer.fact(s.ops["B"], "completed", {"status": "completed", "text": "B"})
        # Delivery first: before the ruling A waits for a next result that never comes.
        assert s.check("all_latency_ticks", await s.until_delivered("b_completed")) == 1
        assert bound == [_a_ended_b_running()] * len(bound)
        signal = _signal(await s.mailbox())
        assert signal["matched"] == _a_ended_b_running(b="succeeded"), signal
        assert s.check("delivered_again", await s.tick("after_all")) == 0
        cards = [item["child"] for item in await s.mailbox() if item["kind"] == "card"]
        assert s.check("cards", cards) == (["B"] if card else [])
        writes = sorted(
            c["action"] for c in s.peer.commands if c["action"] in {"prompt", "queue", "respond"}
        )
        assert s.check("native_writes", writes) == ["prompt", "prompt", *(["respond"] * card)]

    await _run(s, body)


# ---------------------------------------------------------------- F16


def _card(mail_rows: list[dict[str, Any]], child: str) -> dict[str, Any]:
    return [
        json.loads(json.loads(row["payload_json"])["text"])
        for row in sorted(mail_rows, key=lambda item: item["id"])
        if json.loads(row["payload_json"]).get("child_id") == child
        and row["source_key"].startswith("delegation:")
    ][-1]


async def test_request_inside_a_followup_turn_reaches_the_parent(database, bridge):
    s = await _open("followup_request", database, bridge)

    async def body(s: Scene) -> None:
        await _read_a_then_wait(s, "A")
        assert s.check("f2_stale_delivered", await s.tick("read_a_waits_again")) == 0
        await s.peer.fact(
            s.ops["A"], "progress", {"status": "running", "self_started": True}, turn="wakeup"
        )
        await s.peer.fact(
            s.ops["A"],
            "permission",
            {
                "native_request_id": "bash-after-wakeup",
                "tool": "Bash",
                "connection_id": "c1",
                "options": ["allow", "deny"],
            },
            turn="wakeup",
        )
        parent = await s.parent()
        # Existing #849 F13 behaviour: the decision card withdraws the active wait.
        s.check("card_wakes_parent", [parent["state"], parent["reason"]])
        assert parent["state"] == "queued", parent
        assert [view["status"] for view in await s.waits_view()][-1] == "cancelled"
        card = _card(await s.rows(inputs, inputs.c.work_id == s.labels["P"]), s.labels["A"])
        assert card["permission_id"]
        assert s.check("card_not_a_result", await s.tick("followup_permission")) == 0
        s.responder.steps = [
            (
                "message_task",
                {
                    "id": s.labels["A"],
                    "reply_to": card["permission_id"],
                    "answer": "allow",
                    "text": "可以运行",
                },
                "answer",
            ),
            s.wait("wait-3", "A"),
        ]
        assert await s.drain("followup_permission") == 2
        responds = [c for c in s.peer.commands if c["action"] == "respond"]
        assert s.check("respond_commands", len(responds)) == 1
        assert responds[0]["arguments"]["operation_id"] == f"followup:{s.ops['A']}:wakeup"
        await s.peer.fact(
            s.ops["A"], "completed", {"status": "completed", "text": "A 后续"}, turn="wakeup"
        )
        assert s.check("followup_latency_ticks", await s.until_delivered("followup_end")) == 1
        signal = _signal(await s.mailbox())
        assert [item["run"] for item in signal["matched"]] == ["A"], signal

    await _run(s, body)


# ---------------------------------------------------------------- F10 F12


async def _until(predicate, seconds: float = 5) -> None:
    async with asyncio.timeout(seconds):
        while not await predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.02)


async def test_idle_device_offline_tells_the_waiting_parent_once(database, bridge):
    s = await _open("offline_idle", database, bridge)

    async def body(s: Scene) -> None:
        await _read_a_then_wait(s, "A")
        assert s.check("f2_stale_delivered", await s.tick("read_a_waits_again")) == 0
        await s.peer.close()

        async def told() -> bool:
            return any(item["kind"] == "card" for item in await s.mailbox())

        await _until(told)
        cards = [item for item in await s.mailbox() if item["kind"] == "card"]
        assert s.check("offline_cards", cards) == [
            {
                "kind": "card",
                "child": "A",
                "event": "device_offline",
                "status": "unknown",
                "state": "pending",
            }
        ]
        parent = await s.parent()
        assert parent["state"] == "queued", parent
        assert await s.drain("device_offline") == 1
        # Reconnecting and going offline again tells nobody a second time.
        again = await Device(s.bridge).start()
        await again.close()
        await asyncio.sleep(0.2)
        cards = [item for item in await s.mailbox() if item["kind"] == "card"]
        assert s.check("offline_cards_after_reconnect", len(cards)) == 1

    await _run(s, body)


async def test_offline_racing_the_wait_registration_still_tells_the_parent(
    database, bridge, monkeypatch
):
    """F10r: the disconnect reads its snapshot while the wait's writer is held."""
    s = await _open("offline_idle_race", database, bridge)
    order: list[str] = []
    gate, done = asyncio.Event(), asyncio.Event()
    closing: list[asyncio.Task[None]] = []
    follows = WorkWaitRepository._follows_read_result
    waited = agent_repository.idle_waited
    event = bridge.service.repository.connection_event
    writer = database.immediate_session

    async def bound(*args):
        # Inside the wait's writer, the live connection was read: disconnect now.
        following = await follows(*args)
        if following and not closing:
            order.append("wait_writer_read_online")
            closing.append(asyncio.create_task(s.peer.close()))
            await gate.wait()
            order.append("wait_writer_released")
        return following

    async def idle(session, device_id):
        found = await waited(session, device_id)
        order.append(f"disconnect_idle_waited:{len(found)}")
        gate.set()
        return found

    async def connection(device_id, connection_id, online):
        try:
            await event(device_id, connection_id, online)
        finally:
            if not online:
                order.append("disconnect_returned")
                gate.set()
                done.set()

    def admitted(*args, **kwargs):
        # A disconnect that asks for the writer first queues behind the held wait.
        if closing and not gate.is_set():
            order.append("disconnect_requested_writer")
            gate.set()
        return writer(*args, **kwargs)

    monkeypatch.setattr(WorkWaitRepository, "_follows_read_result", staticmethod(bound))
    monkeypatch.setattr(agent_repository, "idle_waited", idle)
    monkeypatch.setattr(bridge.service.repository, "connection_event", connection)
    monkeypatch.setattr(database, "immediate_session", admitted)

    async def body(s: Scene) -> None:
        await s.begin("巡检仓库", "A", s.wait("wait-1", "A"))
        await s.peer.fact(s.ops["A"], "completed", {"status": "completed", "text": "A 第一轮"})
        assert await s.tick("a_first_round") == 1
        (ended,) = await s.rows(work, work.c.id == s.labels["A"])
        s.responder.steps = [s.wait("wait-2", "A")]
        raced = await s.drain("wait_races_offline")
        async with asyncio.timeout(5):
            await done.wait()
            await closing[0]
        s.check("order", order)
        parent = await s.parent()
        s.check(
            "after_race",
            {
                "parent": [parent["state"], parent["reason"]],
                "waits": await s.waits_view(),
                "device_online": bool(bridge.service.connections.active()),
            },
        )
        silent = [await s.tick("after_offline")]
        reacted = await s.drain("after_offline")
        silent.append(await s.tick("after_reaction"))
        cards = [item for item in await s.mailbox() if item["kind"] == "card"]
        (now,) = await s.rows(work, work.c.id == s.labels["A"])
        s.check("requests_after_race", [raced, reacted])
        s.check("a_ended_before", [ended["state"], ended["reason"]])
        s.check("a_ended_after", [now["state"], now["reason"]])
        commands = Counter(command["action"] for command in s.peer.commands)
        assert order[0] == "wait_writer_read_online" and "wait_writer_released" in order, order
        assert s.check("offline_cards", cards) == [
            {
                "kind": "card",
                "child": "A",
                "event": "device_offline",
                "status": "unknown",
                "state": "consumed",
            }
        ]
        active = [view for view in await s.waits_view() if view["status"] == "active"]
        assert s.check("active_waits", active) == []
        assert s.check("signals_after_offline", silent) == [0, 0]
        assert raced + reacted == 2
        assert [now["state"], now["reason"]] == [ended["state"], ended["reason"]]
        assert s.check("prompts", commands["prompt"]) == 1 and not commands["queue"], commands

    await _run(s, body)


async def test_idle_sdk_loss_is_delivered_as_unknown(database, bridge):
    s = await _open("sdk_lost_idle", database, bridge)

    async def body(s: Scene) -> None:
        await _read_a_then_wait(s, "A")
        assert s.check("f2_stale_delivered", await s.tick("read_a_waits_again")) == 0
        await s.peer.fact(
            s.ops["A"],
            "progress",
            {
                "status": "unknown",
                "pending": True,
                "reason": "native_sdk_connection_lost",
                "stream_gap": True,
            },
        )
        assert s.check("loss_latency_ticks", await s.until_delivered("idle_sdk_lost")) == 1
        signal = _signal(await s.mailbox())
        assert signal["matched"] == [
            {
                "kind": "owned_run:next_result",
                "run": "A",
                "matched": {
                    "kind": "owned_run",
                    "status": "unknown",
                    "reason": "native_sdk_connection_lost",
                },
            }
        ], signal
        assert not [item for item in await s.mailbox() if item["kind"] == "card"]

    await _run(s, body)


# ---------------------------------------------------------------- F18 F19 F20


async def test_released_record_ends_the_wait_as_unknown(database, bridge):
    s = await _open("released", database, bridge)

    async def body(s: Scene) -> None:
        await s.begin("巡检仓库", "A", s.wait("wait-1", "A"))
        await s.peer.fact(s.ops["A"], "completed", {"status": "completed", "text": "A 第一轮"})
        assert await s.tick("a_first_round") == 1
        s.responder.steps = [
            ("manage_task", {"action": "release", "id": s.labels["A"]}, "release"),
            s.wait("wait-2", "A"),
        ]
        assert await s.drain("a_first_round") == 2
        assert [
            c["arguments"].get("release") for c in s.peer.commands if c["action"] == "detach"
        ] == [True]
        assert s.check("released_latency_ticks", await s.until_delivered("released")) == 1
        signal = _signal(await s.mailbox())
        assert signal["matched"] == [
            {
                "kind": "owned_run:next_result",
                "run": "A",
                "matched": {"kind": "owned_run", "status": "unknown", "reason": "released"},
            }
        ], signal

    await _run(s, body)


async def test_session_taken_by_another_work_ends_the_wait_and_never_crosses(database, bridge):
    s = await _open("taken_over", database, bridge)

    async def body(s: Scene) -> None:
        await _read_a_then_wait(s, "A")
        assert s.check("f2_stale_delivered", await s.tick("read_a_waits_again")) == 0
        (op,) = await s.rows(AgentOperationModel.__table__, AgentOperationModel.id == s.ops["A"])
        async with accepted_work(s.bridge) as other:
            taker, taken = await _delegate(
                s.bridge, other, s.instance, op["session_id"], key="take-over"
            )
            s.labels["T"] = taker
        assert taken.session_id == op["session_id"]
        assert s.check("taken_latency_ticks", await s.until_delivered("session_taken")) == 1
        signal = _signal(await s.mailbox())
        assert signal["matched"] == [
            {
                "kind": "owned_run:next_result",
                "run": "A",
                "matched": {
                    "kind": "owned_run",
                    "status": "unknown",
                    "reason": "session_taken_over",
                },
            }
        ], signal
        assert await s.drain("session_taken") == 1
        s.peer.results[taken.id] = s.peer.results.get(taken.id) or {
            "session_id": s.peer.results[s.ops["A"]]["session_id"],
            "execution_id": "turn-of-taker",
        }
        await s.peer.fact(taken.id, "completed", {"status": "completed", "text": "T"})
        mail = await s.mailbox()
        assert (
            s.check("taker_results_for_parent", [item for item in mail if item.get("child") == "T"])
            == []
        )
        assert await s.tick("taker_completed") == 0

    await _run(s, body)


async def test_parent_resuming_its_record_waits_for_that_run(database, bridge):
    s = await _open("continued", database, bridge)

    async def body(s: Scene) -> None:
        await s.begin("巡检仓库", "A", s.wait("wait-1", "A"))
        await s.peer.fact(s.ops["A"], "completed", {"status": "completed", "text": "A 第一轮"})
        assert await s.tick("a_first_round") == 1
        s.responder.steps = [
            (
                "manage_task",
                {"action": "resume", "id": s.labels["A"], "text": "再查一项"},
                "resume",
            ),
            s.wait("wait-2", "A"),
        ]
        assert await s.drain("a_first_round") == 2
        inputs_sent = [c for c in s.peer.commands if c["action"] in {"prompt", "queue"}]
        assert s.check("inputs_sent", len(inputs_sent)) == 2
        assert s.check("resumed_stale_delivered", await s.tick("resumed")) == 0
        await s.peer.fact(
            inputs_sent[-1]["id"], "completed", {"status": "completed", "text": "A 续"}
        )
        assert s.check("resume_latency_ticks", await s.until_delivered("resumed_result")) == 1
        signal = _signal(await s.mailbox())
        assert [item["run"] for item in signal["matched"]] == ["A"], signal

    await _run(s, body)


# ---------------------------------------------------------------- F21 F23 F7 F22 F6


async def test_executor_without_followup_keeps_the_read_terminal(database, bridge):
    s = await _open("undeclared", database, bridge, followup=False)

    async def body(s: Scene) -> None:
        await _read_a_then_wait(s, "A")
        assert s.check("terminal_delivered", await s.tick("read_a_waits_again")) == 1
        signal = _signal(await s.mailbox())
        assert signal["matched"] == [
            {
                "kind": "owned_run:native_terminal",
                "run": "A",
                "matched": {"kind": "owned_run", "status": "completed"},
            }
        ], signal

    await _run(s, body)


# ---------------------------------------------------------------- W1-W6

DECISIONS = ROOT / "test-results" / "wait-decision-points"


def _texts(s: Scene) -> list[str]:
    return [scene._plain(request) for request in s.provider.entered]


def _decision_point(name: str, request) -> None:
    """The request P decided on, as Yuki's adapters would send it (synthetic scene)."""
    DECISIONS.mkdir(parents=True, exist_ok=True)
    point = {
        "scenario": name,
        **_source(),
        "messages": [
            {
                "role": message.role,
                "content": message.content,
                "tool_call_id": message.tool_call_id,
                "tool_calls": [
                    {"id": c.id, "name": c.function.name, "arguments": c.function.arguments}
                    for c in message.tool_calls
                ],
            }
            for message in request.messages
        ],
        "tools": [
            {"name": t.name, "description": t.description, "parameters": t.parameters}
            for t in request.tools
        ],
    }
    (DECISIONS / f"{name}.json").write_text(
        json.dumps(point, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )


async def _round_with_background(s: Scene) -> None:
    """A's round ends while a native background task it started has no end receipt."""
    s.responder.steps = []
    await s.begin("巡检仓库并跑完测试", "A", s.wait("wait-1", "A"))
    await s.peer.fact(s.ops["A"], "progress", {"native_task": _BG})
    await s.peer.fact(s.ops["A"], "completed", {"status": "completed", "text": "A 第一轮"})
    assert await s.tick("a_first_round") == 1
    s.responder.steps = [("get_tasks", {"id": s.labels["A"]}, "look"), s.wait("wait-2", "A")]
    assert await s.drain("a_first_round") == 2


@pytest.mark.parametrize("followup", [True, False], ids=["followed", "undeclared"])
async def test_card_says_whether_a_next_result_can_come(database, bridge, followup):
    name = f"card_next_result_{'followed' if followup else 'undeclared'}"
    s = await _open(name, database, bridge, followup=followup)

    async def body(s: Scene) -> None:
        await _round_with_background(s)
        notice = next(text for text in _texts(s) if "A 第一轮" in text)
        assert s.check("w1_condition_in_card", "原生持有者" in notice) is False
        line = s.responder.results["look"]["card"]["status_line"]
        s.check("w2_w3_status_line", line)
        assert "1 个后台任务未见结束回执" in line, line
        if followup:
            assert line.endswith(
                '已读这份结果后 wait(for=[{"run": id}]) 等它自己交回的下一份结果'
            ), line
        else:
            assert line.endswith(
                '它不会自己交回下一份结果，wait(for=[{"run": id}]) 按现有终态满足'
            ), line
        # W5: the request P decided on after reading that card.
        _decision_point(name, s.provider.entered[-1])
        if followup:
            assert await s.tick("read_a_waits_again") == 0
            await s.peer.fact(s.ops["A"], "progress", {"native_task": {**_BG, "ended": True}})
            await s.peer.fact(
                s.ops["A"], "progress", {"status": "running", "self_started": True}, turn="bg"
            )
            await s.peer.fact(
                s.ops["A"], "completed", {"status": "completed", "text": "测试跑完"}, turn="bg"
            )
            assert await s.until_delivered("a_followup_result") == 1
        else:
            assert await s.tick("read_a_waits_again") == 1
        s.responder.steps = []
        assert await s.drain("woken") == 1
        # W4 + W6: the wake shows the binding in its signal, never wait's own result.
        woken = _texts(s)[-1]
        marker = "after_result" if followup else "native_terminal"
        assert s.check("w4_signal_binding", marker in woken) is True
        assert s.check("w6_wait_result_shown", "wait-2" in s.responder.results) is False

    await _run(s, body)


_BG = {"task_id": "bg-1", "task_type": "local_bash", "description": "pytest"}


async def test_start_refused_without_a_session_keeps_the_read_terminal(database, bridge):
    s = await _open("never_started", database, bridge)

    async def body(s: Scene) -> None:
        s.peer.reject_next = "prompt"
        await s.begin("巡检仓库", "A", s.wait("wait-1", "A"))
        (op,) = await s.rows(AgentOperationModel.__table__, AgentOperationModel.id == s.ops["A"])
        assert s.check("owner_session", op["session_id"]) is None
        assert s.check("refused_delivered", await s.tick("a_refused")) == 1
        s.responder.steps = [s.wait("wait-2", "A")]
        assert await s.drain("a_refused") == 1
        assert s.check("terminal_delivered", await s.tick("read_a_waits_again")) == 1
        signal = _signal(await s.mailbox())
        assert signal["matched"] == [
            {
                "kind": "owned_run:native_terminal",
                "run": "A",
                "matched": {"kind": "owned_run", "status": "failed"},
            }
        ], signal

    await _run(s, body)


async def test_unread_next_results_satisfy_a_new_wait_at_once(database, bridge):
    # Request 4 is P's first request after A's first round: it already holds that card.
    s = await _open("unread_results", database, bridge, pauses=(4,))

    async def body(s: Scene) -> None:
        await s.begin("巡检仓库", "A", s.wait("wait-1", "A"))
        await s.peer.fact(s.ops["A"], "completed", {"status": "completed", "text": "A 第一轮"})
        assert await s.tick("a_first_round") == 1
        s.responder.steps = [s.wait("wait-2", "A")]
        running = asyncio.create_task(s.drain("a_first_round"))
        await s.provider.wait(4)
        for turn in ("one", "two"):
            await s.peer.fact(
                s.ops["A"], "progress", {"status": "running", "self_started": True}, turn=turn
            )
            await s.peer.fact(
                s.ops["A"], "completed", {"status": "completed", "text": turn}, turn=turn
            )
        s.provider.release[4].set()
        await running
        pending = [
            item
            for item in await s.mailbox()
            if item["kind"] == "result" and item["state"] == "pending"
        ]
        s.check("unread_results", len(pending))
        assert s.check("unread_delivered", await s.tick("registered_with_unread")) == 1
        signal = _signal(await s.mailbox())
        assert [item["run"] for item in signal["matched"]] == ["A"], signal

    await _run(s, body)


async def test_own_supplement_still_reaches_the_waiting_parent(database, bridge):
    s = await _open("supplement", database, bridge)
    text = "顺便看一下 README"

    async def body(s: Scene) -> None:
        await _read_a_then_wait(s, "A")
        assert s.check("f2_stale_delivered", await s.tick("read_a_waits_again")) == 0
        # The neutral foreground hands the person's new message back to P (resume with
        # its event), as a model attributing it to P would.
        s.responder.steps = [
            lambda results: (
                "manage_task",
                {
                    "action": "resume",
                    "id": s.labels["P"],
                    "event_id": scene._shown_event(s.responder.request, text),
                },
                "hand-back",
            ),
            "交给原任务。",
        ]
        handled = await s.harness.processor.handle(
            scene._group(s.bridge.env, text, "more"), MemorySender()
        )
        s.check("supplement_handled", handled.reason)
        assert s.check("withdrawn", [view["status"] for view in await s.waits_view()]) == [
            "delivered",
            "cancelled",
        ]
        parent = await s.parent()
        assert parent["state"] == "queued", parent
        s.responder.steps = [s.wait("wait-3", "A")]
        assert s.check("supplement_requests", await s.drain("supplement")) == 1
        assert s.check("supplement_delivered", await s.tick("after_supplement")) == 0

    await _run(s, body)


# ---------------------------------------------------------------- F24 F25 F26 F27 F28


async def _record(s: Scene) -> dict[str, Any]:
    """A's state, internal revision and watermark, its stored result, P's notices of it."""
    async with s.database.read_session() as reader:
        row = (
            (
                await reader.execute(
                    select(
                        work.c.state,
                        work.c.reason,
                        work.c.parent_work_id,
                        work.c.revision,
                        children.c.notified_revision,
                        func.json_extract(children.c.result_json, "$.state").label("result"),
                    )
                    .join(children, children.c.work_id == work.c.id)
                    .where(work.c.id == s.labels["A"])
                )
            )
            .mappings()
            .one()
        )
        keys = await reader.scalars(
            select(inputs.c.source_key).where(
                inputs.c.work_id == s.labels["P"],
                inputs.c.source_key.like(f"worker-result:{s.labels['A']}:%"),
            )
        )
    found = dict(row)
    found["parent"] = s.name_of(found.pop("parent_work_id"))
    return {**found, "notices": sorted(int(key.rsplit(":", 1)[1]) for key in keys)}


async def _quiet(s: Scene) -> dict[str, Any]:
    """What may not move without a new result: P's inputs, model requests, commands."""
    return {
        "mailbox": await s.mailbox(),
        "model_requests": len(s.provider.entered),
        "commands": len(s.peer.commands),
    }


async def _followup(s: Scene, turn: str) -> None:
    """A's native owner starts a turn by itself and ends it: A's real next result."""
    await s.peer.fact(
        s.ops["A"], "progress", {"status": "running", "self_started": True}, turn=turn
    )
    await s.peer.fact(s.ops["A"], "completed", {"status": "completed", "text": turn}, turn=turn)


async def _manage_from_another_work(s: Scene, action: str, **extra) -> Any:
    """The same person's other Work manages A through the real Work control tool."""
    async with accepted_work(s.bridge) as other:
        outcome = await other.tool_outcome(
            "manage_task", {"action": action, "id": s.labels["A"], **extra}, f"{action}-other"
        )
    await settled(s.bridge)
    return outcome


async def _refused_resume(s: Scene) -> str | None:
    """The live connector's catalog stops declaring scope; then the other Work resumes A."""
    row = {
        **s.peer.instance(),
        "capabilities": [item for item in s.peer.capabilities if item != "scope"],
    }
    s.peer.catalog_ready.clear()
    await s.peer.socket.send(json.dumps({"type": "catalog", "instances": [row]}))
    async with asyncio.timeout(5):
        await s.peer.catalog_ready.wait()
    outcome = await _manage_from_another_work(s, "resume", text="再查一项")
    return s.check("resume_error", outcome.error_code)


def _next_result(status: str, kind: str = "owned_run:next_result") -> list[dict[str, Any]]:
    return [{"kind": kind, "run": "A", "matched": {"kind": "owned_run", "status": status}}]


async def test_refused_resume_by_another_work_is_not_a_next_result(database, bridge):
    s = await _open("resume_refused", database, bridge)

    async def body(s: Scene) -> None:
        await _read_a_then_wait(s, "A")
        assert s.check("f2_stale_delivered", await s.tick("read_a_waits_again")) == 0
        s.check("record_read", await _record(s))
        quiet = await _quiet(s)
        assert await _refused_resume(s) == "connector_outdated"
        s.check("record_after_refusal", await _record(s))
        refused = s.check("refusal_delivered", await s.tick("resume_refused"))
        moved = await _quiet(s)
        s.check("quiet_moved", {key: moved[key] != quiet[key] for key in quiet})
        assert refused == 0, _signal(await s.mailbox())
        assert moved == quiet
        # A's real next result still comes on the next tick, once.
        await _followup(s, "after_refusal")
        s.check("record_after_result", await _record(s))
        assert s.check("result_latency_ticks", await s.until_delivered("a_next_result")) == 1
        assert _signal(await s.mailbox())["matched"] == _next_result("completed")
        assert s.check("delivered_again", await s.tick("after_result")) == 0
        assert s.check("prompts", sum(c["action"] == "prompt" for c in s.peer.commands)) == 1

    await _run(s, body)


async def test_result_then_refused_resume_keeps_the_result_and_the_read(database, bridge):
    s = await _open("result_then_resume_refused", database, bridge)

    async def body(s: Scene) -> None:
        await _read_a_then_wait(s, "A")
        assert s.check("f2_stale_delivered", await s.tick("read_a_waits_again")) == 0
        await _followup(s, "one")
        s.check("record_after_result", await _record(s))
        assert await _refused_resume(s) == "connector_outdated"
        s.check("record_after_refusal", await _record(s))
        assert s.check("result_latency_ticks", await s.until_delivered("result_refusal")) == 1
        assert _signal(await s.mailbox())["matched"] == _next_result("completed")
        s.responder.steps = [s.wait("wait-3", "A")]
        assert await s.drain("result_refusal") == 1
        s.check("record_read_again", await _record(s))
        (active,) = [view for view in await s.waits_view() if view["status"] == "active"]
        s.check("rewait", active["conditions"])
        quiet = await _quiet(s)
        rewaited = s.check("rewait_delivered", await s.tick("read_again_waits"))
        moved = await _quiet(s)
        s.check("quiet_moved", {key: moved[key] != quiet[key] for key in quiet})
        assert active["conditions"] == [{"kind": "owned_run:next_result", "run": "A"}]
        assert rewaited == 0 and moved == quiet
        await _followup(s, "two")
        assert s.check("second_latency_ticks", await s.until_delivered("a_second_result")) == 1
        assert _signal(await s.mailbox())["matched"] == _next_result("completed")

    await _run(s, body)


async def test_real_resume_by_another_work_reports_its_run_once(database, bridge):
    s = await _open("resume_by_another", database, bridge)

    async def body(s: Scene) -> None:
        await _read_a_then_wait(s, "A")
        assert s.check("f2_stale_delivered", await s.tick("read_a_waits_again")) == 0
        resumed = await _manage_from_another_work(s, "resume", text="再查一项")
        assert resumed.ok, resumed
        (op,) = await s.rows(
            AgentOperationModel.__table__,
            AgentOperationModel.work_id == s.labels["A"],
            AgentOperationModel.action == "prompt",
            AgentOperationModel.id != s.ops["A"],
        )
        record = s.check("record_resumed", await _record(s))
        assert record["parent"] == "other" and record["state"] == "waiting_external", record
        assert s.check("running_delivered", await s.tick("resumed_running")) == 0
        await s.peer.fact(op["id"], "completed", {"status": "completed", "text": "A 续"})
        s.check("record_after_run", await _record(s))
        assert s.check("resume_latency_ticks", await s.until_delivered("resumed_result")) == 1
        assert _signal(await s.mailbox())["matched"] == _next_result("completed")
        assert s.check("delivered_again", await s.tick("after_resumed_result")) == 0
        assert s.check("prompts", sum(c["action"] == "prompt" for c in s.peer.commands)) == 2

    await _run(s, body)


async def test_failed_record_cancelled_by_another_work_ends_the_wait_as_cancelled(database, bridge):
    s = await _open("failed_then_cancelled", database, bridge)

    async def body(s: Scene) -> None:
        await _read_a_then_wait(s, "A", status="failed")
        (active,) = [view for view in await s.waits_view() if view["status"] == "active"]
        s.check("failed_read_wait", active["conditions"])
        s.check("record_read", await _record(s))
        assert s.check("f2_stale_delivered", await s.tick("read_failure_waits")) == 0
        cancelled = await _manage_from_another_work(s, "cancel")
        assert cancelled.ok, cancelled
        s.check("record_cancelled", await _record(s))
        latency = s.check("cancel_latency_ticks", await s.until_delivered("cancelled"))
        mail = await s.mailbox()
        s.check("cancel_signal", _signal(mail)["matched"] if latency else None)
        assert latency == 1
        assert _signal(mail)["matched"] == _next_result("cancelled")
        s.responder.steps = [s.wait("wait-3", "A")]
        assert await s.drain("cancelled") == 1
        rewaited = s.check("rewait_delivered", await s.tick("read_cancel_waits_again"))
        s.check("rewait_active", [v for v in await s.waits_view() if v["status"] == "active"])
        assert rewaited == 1
        assert _signal(await s.mailbox())["matched"] == _next_result(
            "cancelled", "owned_run:native_terminal"
        )

    await _run(s, body)


async def _result_then_offline(s: Scene, monkeypatch) -> float:
    """A's next result is committed, then its device goes offline before any tick.

    Returns the wait's time due. Ordered by the disconnect handler's own return.
    """
    (binding,) = [row for row in await s.bindings() if row["status"] == "active"]
    due = next(c["due"] for c in json.loads(binding["conditions_json"]) if "due" in c)
    await _followup(s, "later")
    s.check("record_after_result", await _record(s))
    done = asyncio.Event()
    event = s.bridge.service.repository.connection_event

    async def connection(device_id, connection_id, online):
        try:
            await event(device_id, connection_id, online)
        finally:
            if not online:
                done.set()

    monkeypatch.setattr(s.bridge.service.repository, "connection_event", connection)
    await s.peer.close()
    async with asyncio.timeout(5):
        await done.wait()
    cards = [item for item in await s.mailbox() if item["kind"] == "card"]
    views = s.check("after_offline", await s.waits_view())
    parent = await s.parent()
    s.check("parent_after_offline", [parent["state"], parent["reason"]])
    assert s.check("offline_cards", cards) == []
    assert [view["status"] for view in views] == ["delivered", "active"]
    return due


async def test_offline_after_an_unticked_next_result_keeps_the_all_wait(
    database, bridge, monkeypatch
):
    s = await _open("offline_after_result_all", database, bridge)

    async def body(s: Scene) -> None:
        await _read_a_then_wait(s, "A", seconds=600, all=True)
        # F28: A's ended terminal is matched from the first tick; the time is not due.
        terminal = [*_next_result("completed", "owned_run:native_terminal"), {"kind": "time_due"}]
        assert s.check("f2_stale_delivered", await s.tick("read_a_waits_all")) == 0
        (active,) = [view for view in await s.waits_view() if view["status"] == "active"]
        assert s.check("first_tick", active["conditions"]) == terminal
        due = await _result_then_offline(s, monkeypatch)
        assert s.check("partial_delivered", await s.tick("result_before_offline")) == 0
        (active,) = [view for view in await s.waits_view() if view["status"] == "active"]
        assert s.check("partial", active["conditions"]) == terminal
        assert s.check("due_delivered", await s.tick("time_due", now=due)) == 1
        assert [c["kind"] for c in _signal(await s.mailbox())["matched"]] == [
            "owned_run:native_terminal",
            "time_due",
        ]

    await _run(s, body)


async def test_offline_after_an_unticked_next_result_wakes_any_once(database, bridge, monkeypatch):
    s = await _open("offline_after_result_any", database, bridge)

    async def body(s: Scene) -> None:
        await _read_a_then_wait(s, "A", seconds=600)
        assert s.check("f2_stale_delivered", await s.tick("read_a_waits_any")) == 0
        # F28b: A's read result still subscribes to the next one under any.
        (active,) = [view for view in await s.waits_view() if view["status"] == "active"]
        assert s.check("bound", active["conditions"]) == [
            {"kind": "owned_run:next_result", "run": "A"},
            {"kind": "time_due"},
        ]
        due = await _result_then_offline(s, monkeypatch)
        assert s.check("result_delivered", await s.tick("result_before_offline")) == 1
        assert _signal(await s.mailbox())["matched"] == _next_result("completed")
        assert s.check("delivered_again", await s.tick("after_result")) == 0
        assert s.check("due_delivered", await s.tick("time_due", now=due)) == 0
        signals = [item for item in await s.mailbox() if item["kind"] == "wait_signal"]
        assert s.check("signals", len(signals)) == 2

    await _run(s, body)


# I3. A parent waiting for X + plugin never asked that Y should stop it.
# Failure: Y's permission or an ordinary progress card wakes P, an X card
# is itself reported as completion, revocation loses the run, or reconnect
# buys an extra turn for an already delivered request.
# A timeline can also supply the exact native run, not only the delegation.
# The original and competing approvals must behave the same on both references.
@pytest.mark.parametrize("order", ["before", "between", "after", "specific"])
async def test_only_the_requested_run_interrupts_mixed_wait(database, bridge, order):
    from tests.integration.test_plugin_wait_entry_e2e import grant
    from tests.support.notification_fixture import BRANCH, PLUGIN, install

    from yuki_plugin_sdk.models import NotificationTarget

    s = await _open(f"mixed_wait_{order}", database, bridge)

    async def body(s: Scene) -> None:
        env = bridge.env
        repo = await install(database)
        target = NotificationTarget(
            target_type="group",
            target_id=env.space,
            conversation_id=env.context.conversation_id,
        )
        await grant(repo, target, env.presence, env.person)

        def exact(results):
            (prompt,) = results["timeline"]["timeline"]["operations"]
            return "wait", {"for": [{"run": prompt["run_id"]}, BRANCH]}, "original"

        def park(results):
            if order == "specific":
                s.responder.steps.append(exact)
                return "get_tasks", {"id": results["X"]["id"], "view": "timeline"}, "timeline"
            return "wait", {"for": [{"run": results["X"]["id"]}, BRANCH]}, "original"

        async def permission(key):
            fact = await s.peer.fact(
                s.ops[key],
                "permission",
                {
                    "native_request_id": f"ask-{key}",
                    "tool": "Read",
                    "connection_id": "first",
                    "options": ["allow", "deny"],
                },
            )
            await s.peer.replay(fact)

        await s.begin("检查两份材料，先等 X", "XY", park)
        await s.peer.fact(s.ops["X"], "progress", {"text": "X 正在检查"})
        assert await s.tick("progress") == 0
        if order == "before":
            await repo.revoke_target(plugin_id=PLUGIN, target=target)
        await permission("Y")
        assert (await s.parent())["state"] == "waiting_external"
        assert (await s.waits_view())[0]["status"] == "active"
        assert await s.drain("other_approval") == 0
        if order == "between":
            await repo.revoke_target(plugin_id=PLUGIN, target=target)
        await permission("X")
        if order in {"after", "specific"}:
            await repo.revoke_target(plugin_id=PLUGIN, target=target)
        assert await s.tick("requested_approval") == 0
        assert (await s.parent())["state"] == "queued"
        assert not any(c["matched"] for c in json.loads((await s.bindings())[0]["conditions_json"]))
        cards = [m["child"] for m in await s.mailbox() if m["kind"] == "card"]
        assert s.check("actual_approvals", cards) == ["Y", "X"]
        request = _card(await s.rows(inputs, inputs.c.work_id == s.labels["P"]), s.labels["X"])
        s.responder.steps = [
            (
                "message_task",
                {
                    "id": s.labels["X"],
                    "reply_to": request["permission_id"],
                    "answer": "allow",
                    "text": "可以读取",
                },
                "answer",
            ),
            s.wait("remaining", "X"),
        ]
        assert await s.drain("approval") == 2
        ended = await s.peer.fact(s.ops["X"], "completed", {"status": "completed", "text": "done"})
        await s.peer.replay(ended)
        assert await s.tick("actual_completion") == 1
        assert await s.tick("replay") == 0
        assert _signal(await s.mailbox())["matched"][0]["run"] == "X"

    await _run(s, body)


# The original X is already finished. A later, self-started X must not
# cancel the wait on its predecessor, even before the due driver has run.
@pytest.mark.parametrize("matched", [False, True])
async def test_followup_request_keeps_prior_batch_wait(database, bridge, matched):
    s = await _open(f"followup_keeps_batch_{matched}", database, bridge)

    async def body(s: Scene) -> None:
        await s.begin("等两份原始结果", "XY", s.wait("batch", "X", "Y", all=True))
        await s.peer.fact(s.ops["X"], "completed", {"status": "completed", "text": "X"})
        if matched:
            assert await s.tick("partial_before") == 0
        await s.peer.fact(
            s.ops["X"], "progress", {"status": "running", "self_started": True}, turn="next"
        )
        await s.peer.fact(
            s.ops["X"],
            "permission",
            {
                "native_request_id": "second-turn",
                "tool": "Read",
                "connection_id": "second",
                "options": ["allow", "deny"],
            },
            turn="next",
        )
        assert (await s.parent())["state"] == "waiting_external"
        assert (await s.waits_view())[0]["status"] == "active"
        assert [m["child"] for m in await s.mailbox() if m["kind"] == "card"] == ["X"]
        assert await s.drain("new_request") == 0
        await s.peer.fact(s.ops["Y"], "completed", {"status": "completed", "text": "Y"})
        assert await s.tick("originals") == 1
        assert s.check("matched", [m["run"] for m in _signal(await s.mailbox())["matched"]]) == [
            "X",
            "Y",
        ]

    await _run(s, body)
