"""#844 owner review: a parent waits for a next result only while a real native owner exists.

Failure cases written before the change (owner review of #844 F12/F23):

* O1  A's result was read; before the parent waits again the connector *process*
      restarts (an upgrade from an older connector included) and comes back with the
      same ``local_id``, declaring ``followup``. The new process holds no SDK owner
      for A; its journal has A's prompt as completed (``observing=0``), so it never
      reports a loss. ``wait(run=A)`` binds ``after_result`` because the same-named
      instance declares ``followup`` and A's prompt has a session: nothing can ever
      end it. It must be satisfied by A's real terminal at once. Fails before the
      change.
* O2  Control of O1: only the *socket* reconnects while the same process still
      holds A's SDK owner. The wait must keep waiting, and A's follow-up result must
      still end it on the next tick. Going offline with no active wait writes no
      card (no invented offline fact).
* O3  A wait for A's next result is active and the device goes offline, then a new
      process connects: the existing offline card withdraws the wait once; waiting
      again on the new process must be satisfied by A's real terminal at once, not
      hang. Fails before the change.
* O4  A wait for A's next result is active and a new connector process replaces the
      connection before the old socket is seen closed (no device offline fact is
      recorded for a replaced connection). Nothing reaches the wait and it waits
      forever. It must end once as ``unknown`` (the original owner is not attached),
      never as a new success, with no device-offline card. Fails before the change.
* O5  Control of O4: the same process replaces only its socket and still holds A's
      owner: no delivery, and A's follow-up result is delivered on the next tick.
* O6  ``start_subtask`` names an existing session, the instance declares
      ``followup``, and the native side refuses the prompt (never admitted). The
      prompt row has a session ID from before dispatch, so ``native_owner`` takes it
      for an owner; the parent reads the failed result, waits on A again and waits
      forever. It must get A's failed terminal at once. Fails before the change.
* O7  A completed under a real owner (input 1, taken up). The parent resumes A and
      the native side refuses that input (input 2, never admitted). Input 2 is now
      the newest input with a session, so the loss of input 1's real SDK owner is
      looked up on input 2 and never found: the wait never ends. Required: while
      input 1's owner is still really held the parent keeps waiting (input 2's lack
      of an owner is not a loss); when input 1's owner is lost the wait ends once as
      ``unknown``. Fails before the change.
* O8  (#843 forward compatibility) After an idle owner's loss, a later progress fact
      on the same operation (a nested native task's progress) arrives before the
      scheduler tick: the newest-event check no longer sees the loss and the wait
      hangs. The loss must still be delivered. Fails before the change.

Added after the first review, written before the implementation:

* O9  (#843) A nested native task reports ``status: unknown`` on the owner's
      operation (not the SDK owner's loss): the wait ends as ``unknown`` although
      the owner is still held, instead of waiting for A's next result. Fails before
      the change.
* O10 A's next result is published, and before the scheduler tick a new process
      replaces the connection: the not-held evidence must not pre-empt it; the tick
      delivers A's completed result, never ``unknown``.
* O11 A new process replaces the connection while its instance is still starting
      (hello lists it unavailable, no owners yet): nothing ends then; once its
      catalog lists the instance available without A's owner, the wait ends once as
      ``unknown``. Fails before the change (it never ends).

Added with the instance-removal review, written before the implementation. The
connector's real paths: ``refresh_config`` (on every connection, and on each device
resource command while connected) pops an instance whose configuration was removed or
changed; ``_stop_if_unused`` then calls ``ClaudeDriver.stop``, which only sets
``stopped`` (``_serve`` takes the stop branch: no ``_lost``, no ``owners_version``
change), unless a running operation still uses that driver (it is stopped when its
last operation is released). Its catalog lists configured instances only, so a
removed instance is simply absent; a changed one is listed ``unavailable`` while its
new driver starts, then ``available`` holding nothing.

* O12 Device online, hot removal on the same socket: the catalog no longer lists A's
      instance; its driver was stopped, so A's owner is gone without a loss fact.
      Nothing tells the wait (only instances that appear report owners): it waits
      forever. It must end once as ``unknown`` (``original_owner_not_attached``),
      with no device-offline card and no later delivery. With a sibling B still
      running on that instance (its driver kept for B), B's own wait still gets B's
      real terminal afterwards, not ``unknown``. Fails before the change.
* O13 A new connection (a new process, or the same process reconnecting after its
      configuration dropped the instance) whose hello lacks A's instance replaces the
      old one: as O12, once ``unknown``, no card. Fails before the change.
* O14 Control: another instance appears and is removed from the catalog while A's
      owner is still held: nothing ends, and A's follow-up result is delivered on the
      next tick.
* O15 Control (O11 on the same socket): A's instance's configuration changes; it is
      listed ``unavailable`` while its new driver starts: nothing ends then; once
      listed ``available`` holding nothing, the wait ends once as ``unknown``.
* O16 Boundary: the real connector states owners only ahead of a driver fact, and a
      detach receipt is none, so after A is released its catalog still lists A's
      owner. The stored release decides: the wait ends once as ``unknown``
      (``released``), never hangs and never succeeds.

Not covered: an instance whose changed configuration never starts stays listed
``unavailable``; as in O11, unavailable alone says nothing about owners.

Not repeated here: a pure Bot restart is not a device offline fact
(``test_external_agent_review_fixes.py::test_bot_shutdown_is_not_a_device_offline_fact``);
the reconnect half is O2/O5. Executors without ``followup`` keep the read terminal
(#844 F21).

Boundary: the #844 next-result scene (real group ingress, Main, WorkScheduler,
scripted provider, SQLite, TLS device protocol double). The double reports the
operations whose native SDK owner its process holds now in each instance's
``owners`` (hello and catalog), sending a catalog before the facts that follow an
owner change, as the connector is to do; a new process reports none. No paid call,
no real device.

Artifact: ``test-results/delegation-owner/<scenario>.json`` (labels and counts only,
same fields as ``delegation-next-result``). Written even when an assertion fails.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from tests.conftest import MemorySender, make_settings
from tests.integration import test_delegation_next_result_e2e as nr
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_bridge import directory, settled
from tests.integration.test_work_completion_lookup_e2e import start
from tests.integration.test_work_foreground_e2e import _reopen
from tests.support.work_deployment import redeploy

from yuki.external_agents.db_models import AgentOperationModel
from yuki.runtime.work_schema_v1 import work

ARTIFACT = nr.ROOT / "test-results" / "delegation-owner"


class OwnerDevice(nr.Device):
    """The #844 device double, also reporting which owners its process holds now.

    ``same_process`` carries the protocol state of a process that only reconnects
    its socket (its SDK owners and facts); a new process starts empty.
    """

    def __init__(
        self,
        bridge,
        *,
        same_process: OwnerDevice | None = None,
        followup=True,
        starting=False,
        listed=True,
    ):
        super().__init__(bridge, followup=followup)
        # A new process whose native instance has not finished starting yet.
        self.starting = starting
        # Whether its configuration still has this instance; other configured ones.
        self.listed = listed
        self.others: list[dict[str, Any]] = []
        # The real connector sends no catalog for a detach receipt (no driver fact).
        self.detach_states_owners = True
        if same_process is not None:
            self.owners = dict(same_process.owners)
            self.results = same_process.results
            self.states = same_process.states
            self.sequence = same_process.sequence
            self.commands = same_process.commands

    def instance(self) -> dict[str, Any]:
        if self.starting:
            # What Connector.hello() says while the driver starts.
            return {
                "id": self.local_id,
                "label": "Local Claude",
                "driver": "claude",
                "capabilities": [],
                "status": "unavailable",
                "error_type": "starting",
            }
        return super().instance()

    def instances(self) -> list[dict[str, Any]]:
        """What ``Connector.hello()`` and its catalog list: configured instances only."""
        return [*([self.instance()] if self.listed else []), *self.others]

    async def start(self):
        self.socket = await nr.connect(
            self.bridge.websocket_url,
            ssl=self.bridge.ssl,
            proxy=None,
            additional_headers={"Authorization": f"Bearer {self.bridge.device['token']}"},
        )
        await self.socket.send(
            json.dumps({"type": "hello", "protocol_version": 5, "instances": self.instances()})
        )
        self.reader = asyncio.create_task(self.read())
        self.ready.clear()
        await self.socket.send(json.dumps({"type": "ping"}))
        await asyncio.wait_for(self.ready.wait(), 5)
        return self

    async def catalog(self) -> None:
        await self.socket.send(json.dumps({"type": "catalog", "instances": self.instances()}))

    async def declare(self) -> None:
        """The catalog after a change on this socket, acknowledged by the server."""
        self.catalog_ready.clear()
        await self.catalog()
        await asyncio.wait_for(self.catalog_ready.wait(), 5)

    async def available(self) -> None:
        """The native instance finished starting: the catalog says so."""
        self.starting = False
        await self.declare()

    async def reply(self, message, result, *, error=None):
        if message["action"] == "detach" and not self.detach_states_owners:
            # The driver drops the owner; its catalog waits for the next driver fact.
            detached = message.get("arguments", {}).get("operation_id")
            self.owners = {k: v for k, v in self.owners.items() if v != detached}
            await super(nr.Device, self).reply(message, result, error=error)
            return
        await super().reply(message, result, error=error)

    async def refuse(self, command: dict[str, Any]) -> None:
        """The connector's receipt of an input the Claude driver refused (``conflict``):
        ``journal.complete`` folds the error response into a failed, unadmitted state."""
        self.hold.discard(command["action"])
        await self.answer(
            command["id"],
            {
                "status": "failed",
                "admitted": False,
                "pending": False,
                "session_id": command.get("session_id"),
                "error": {
                    "code": "conflict",
                    "message": "Original Claude session is busy",
                    "admitted": False,
                    "executed": False,
                },
            },
        )


class OwnerScene(nr.Scene):
    async def finish(self, status: str = "passed") -> None:
        self.facts["devices"] = self.devices
        await super().finish(status)
        ARTIFACT.mkdir(parents=True, exist_ok=True)
        (nr.ARTIFACT / f"{self.name}.json").replace(ARTIFACT / f"{self.name}.json")


async def _open(name, database, bridge, *, pauses=()) -> OwnerScene:
    responder = nr.Responder()
    provider = scene.ScriptedProvider(responder, pauses=pauses)
    settings = make_settings(database.url, runtime_work_enabled=True, enabled_groups_csv="20001")
    harness, router = _reopen(database, settings, provider, bridge.env)
    redeploy(harness.processor._chat, subagents_enabled=True, external_agents=bridge.service)
    peer = await OwnerDevice(bridge).start()
    s = OwnerScene(name, bridge, database, harness, router, provider, responder, peer)
    s.peers = [peer]
    s.devices = [{"connection": 1, "kind": "process", "owners": []}]
    return s


async def _replace(
    s: OwnerScene,
    *,
    same_process: bool,
    close_first: bool,
    starting: bool = False,
    listed: bool = True,
) -> None:
    """The device comes back: a new socket of the same process, or a new process."""
    old: OwnerDevice = s.peer
    device = s.bridge.device["device_id"]
    if close_first:
        await old.close()

        async def offline() -> bool:
            return not s.bridge.service.connections.online(device)

        await nr._until(offline)
        await settled(s.bridge)
    new = OwnerDevice(
        s.bridge, same_process=old if same_process else None, starting=starting, listed=listed
    )
    await new.start()
    if not close_first:
        # The server replaced the old connection (connection_replaced).
        await asyncio.wait_for(old.reader, 5)
    s.peer = new
    s.peers.append(new)
    s.devices.append(
        {
            "connection": len(s.peers),
            "kind": "socket" if same_process else "process",
            "old_closed_first": close_first,
            "listed": listed,
            "owners": ["A" if item == s.ops.get("A") else "other" for item in new.owners.values()],
        }
    )
    await settled(s.bridge)


async def _run(s: OwnerScene, body) -> None:
    status = "failed"
    try:
        await body(s)
        status = "passed"
    except BaseException as error:
        s.facts["failure"] = f"{type(error).__name__}: {str(error)[:300]}"
        raise
    finally:
        try:
            # Native commands across every connection of the device.
            s.peer.commands = [c for peer in s.peers for c in peer.commands if c is not None]
            await s.finish(status)
        finally:
            for peer in s.peers:
                await peer.close()


async def _a_completed_under_its_owner(s: OwnerScene, park) -> None:
    """P delegates A; the CLI takes A's prompt up (A's owner); A's first round wakes P."""
    await s.begin("巡检仓库", "A", park)
    assert list(s.peer.owners.values()) == [s.ops["A"]]
    s.devices[0]["owners"] = ["A"]
    await s.peer.fact(s.ops["A"], "completed", {"status": "completed", "text": "A 第一轮"})
    assert s.check("first_round_delivered", await s.tick("a_first_round")) == 1


async def _read_a_then_wait(s: OwnerScene) -> None:
    await _a_completed_under_its_owner(s, s.wait("wait-1", "A"))
    s.responder.steps = [s.wait("wait-2", "A")]
    assert await s.drain("a_first_round") == 1
    assert (await s.parent())["state"] == "waiting_external"
    assert s.check("stale_delivered", await s.tick("read_a_waits_again")) == 0
    s.check("bound", [v["conditions"] for v in await s.waits_view() if v["status"] == "active"])


def _matched(mail: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return nr._signal(mail)["matched"]


def _cards(mail: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [item for item in mail if item["kind"] == "card"]


def _terminal(status: str) -> list[dict[str, Any]]:
    return [
        {
            "kind": "owned_run:native_terminal",
            "run": "A",
            "matched": {"kind": "owned_run", "status": status},
        }
    ]


def _next(status: str, reason: str | None = None) -> list[dict[str, Any]]:
    matched = {"kind": "owned_run", "status": status}
    if reason is not None:
        matched["reason"] = reason
    return [{"kind": "owned_run:next_result", "run": "A", "matched": matched}]


async def _followup_result(s: OwnerScene, label: str) -> None:
    await s.peer.fact(
        s.ops["A"], "progress", {"status": "running", "self_started": True}, turn=label
    )
    await s.peer.fact(
        s.ops["A"], "completed", {"status": "completed", "text": "A 后续"}, turn=label
    )


# ---------------------------------------------------------------- O1 O2


@pytest.mark.parametrize("restart", ["process", "socket"])
async def test_reconnect_before_the_wait_follows_only_a_held_owner(database, bridge, restart):
    # Request 4 is P's first request after A's first round (it reads that result).
    s = await _open(f"before_wait_{restart}", database, bridge, pauses=(4,))

    async def body(s: OwnerScene) -> None:
        await _a_completed_under_its_owner(s, s.wait("wait-1", "A"))
        s.responder.steps = [s.wait("wait-2", "A")]
        running = asyncio.create_task(s.drain("a_first_round"))
        await s.provider.wait(4)
        # While P reads A's result, the device goes away and comes back.
        await _replace(s, same_process=restart == "socket", close_first=True)
        s.provider.release[4].set()
        await running
        assert s.check("offline_cards", _cards(await s.mailbox())) == []
        if restart == "process":
            # O1: nothing holds A's owner any more: A's real terminal, at once.
            assert s.check("terminal_delivered", await s.tick("waits_on_new_process")) == 1
            assert _matched(await s.mailbox()) == _terminal("completed")
            return
        # O2: the same process still holds A's owner: wait for its next result.
        assert s.check("stale_delivered", await s.tick("waits_after_socket")) == 0
        await _followup_result(s, "after-socket")
        assert s.check("followup_latency_ticks", await s.until_delivered("followup")) == 1
        assert _matched(await s.mailbox()) == _next("completed")

    await _run(s, body)


# ---------------------------------------------------------------- O3 O4 O5


async def test_offline_then_new_process_ends_with_the_read_terminal(database, bridge):
    s = await _open("registered_offline_process", database, bridge)

    async def body(s: OwnerScene) -> None:
        await _read_a_then_wait(s)
        await _replace(s, same_process=False, close_first=True)
        # The existing #844 F10 card: once, and it withdraws the wait.
        assert s.check("offline_cards", len(_cards(await s.mailbox()))) == 1
        assert (await s.parent())["state"] == "queued"
        s.responder.steps = [s.wait("wait-3", "A")]
        assert await s.drain("device_offline") == 1
        assert s.check("terminal_delivered", await s.tick("waits_on_new_process")) == 1
        assert _matched(await s.mailbox()) == _terminal("completed")

    await _run(s, body)


@pytest.mark.parametrize("replacement", ["process", "socket"])
async def test_replaced_connection_ends_a_wait_only_when_the_owner_is_gone(
    database, bridge, replacement
):
    s = await _open(f"registered_replaced_{replacement}", database, bridge)

    async def body(s: OwnerScene) -> None:
        await _read_a_then_wait(s)
        # A new connection replaces the old one before it is seen closed.
        await _replace(s, same_process=replacement == "socket", close_first=False)
        assert s.check("offline_cards", _cards(await s.mailbox())) == []
        if replacement == "process":
            # O4: once, as unknown: the original owner is not attached any more.
            assert s.check("loss_latency_ticks", await s.until_delivered("replaced")) == 1
            assert _matched(await s.mailbox()) == _next("unknown", "original_owner_not_attached")
            assert s.check("after_loss", await s.tick("after_loss")) == 0
            return
        # O5: the same process holds A's owner: no delivery until its next result.
        assert s.check("stale_delivered", await s.tick("replaced_socket")) == 0
        await _followup_result(s, "after-replace")
        assert s.check("followup_latency_ticks", await s.until_delivered("followup")) == 1
        assert _matched(await s.mailbox()) == _next("completed")

    await _run(s, body)


# ---------------------------------------------------------------- O6 O7


async def test_refused_start_on_an_existing_session_keeps_its_failed_terminal(database, bridge):
    s = await _open("refused_on_existing_session", database, bridge)

    async def body(s: OwnerScene) -> None:
        instance, session_id = await directory(s.bridge)
        s.instance = instance
        s.peer.hold.add("prompt")
        s.responder.steps = [
            start("巡检仓库", "parent"),
            (
                "start_subtask",
                {
                    "goal": "检查A",
                    "executor": {"agent": instance},
                    "session": session_id,
                    "cwd": "/A",
                },
                "A",
            ),
            s.wait("wait-1", "A"),
        ]
        handled = await s.harness.processor.handle(
            scene._group(s.bridge.env, "巡检仓库", "parent"), MemorySender()
        )
        assert handled.reason == "chat", handled
        await settled(s.bridge)
        (prompt,) = [c for c in s.peer.commands if c["action"] == "prompt"]
        await s.peer.refuse(prompt)
        await settled(s.bridge)
        s.labels = {"A": s.responder.results["A"]["id"], "P": s.responder.results["parent"]["id"]}
        (op,) = await s.rows(
            AgentOperationModel.__table__, AgentOperationModel.work_id == s.labels["A"]
        )
        s.ops["A"] = op["id"]
        result = json.loads(op["result_json"])
        s.check(
            "refused_input",
            {"has_session": op["session_id"] is not None, "admitted": result.get("admitted")},
        )
        assert op["session_id"] is not None and result.get("admitted") is False
        assert s.check("refused_delivered", await s.tick("a_refused")) == 1
        s.responder.steps = [s.wait("wait-2", "A")]
        assert await s.drain("a_refused") == 1
        # O6: nobody ever owned A natively: its failed terminal, at once.
        assert s.check("terminal_delivered", await s.tick("read_a_waits_again")) == 1
        assert _matched(await s.mailbox()) == _terminal("failed")

    await _run(s, body)


async def test_refused_resume_never_hides_the_real_owner(database, bridge):
    s = await _open("refused_resume", database, bridge)

    async def body(s: OwnerScene) -> None:
        await _a_completed_under_its_owner(s, s.wait("wait-1", "A"))
        s.peer.hold.add("prompt")
        s.responder.steps = [
            ("manage_task", {"action": "resume", "id": s.labels["A"], "text": "再查一项"}, "r"),
            s.wait("wait-2", "A"),
        ]
        assert await s.drain("a_first_round") == 2
        inputs_sent = [c for c in s.peer.commands if c["action"] in {"prompt", "queue"}]
        assert s.check("inputs_sent", len(inputs_sent)) == 2
        # The CLI never takes input 2 up (busy): input 1 still holds the SDK owner.
        await s.peer.refuse(inputs_sent[-1])
        await settled(s.bridge)
        (row,) = await s.rows(
            AgentOperationModel.__table__, AgentOperationModel.id == inputs_sent[-1]["id"]
        )
        s.check(
            "refused_input",
            {
                "has_session": row["session_id"] is not None,
                "admitted": json.loads(row["result_json"] or "{}").get("admitted"),
            },
        )
        assert row["session_id"] is not None
        (record,) = await s.rows(work, work.c.id == s.labels["A"])
        s.check("record_after_refusal", [record["state"], record["reason"]])
        # P hears the refused run (its wait-2 on that run), reads it and waits on A again.
        s.check("refusal_delivered", await s.tick("resume_refused"))
        s.responder.steps = [s.wait("wait-3", "A")]
        s.check("refusal_requests", await s.drain("resume_refused"))
        assert (await s.parent())["state"] == "waiting_external"
        s.check("bound", [v["conditions"] for v in await s.waits_view() if v["status"] == "active"])
        # Input 1's owner is still really held: the refused input is no loss.
        assert s.check("held_owner_delivered", await s.tick("refused_input_no_owner")) == 0
        # O7: input 1's real owner goes away while idle.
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
        assert s.check("loss_latency_ticks", await s.until_delivered("owner_lost")) == 1
        assert _matched(await s.mailbox()) == _next("unknown", "native_sdk_connection_lost")

    await _run(s, body)


# ---------------------------------------------------------------- O8


async def test_later_progress_never_hides_an_owner_loss(database, bridge):
    s = await _open("loss_then_progress", database, bridge)

    async def body(s: OwnerScene) -> None:
        await _read_a_then_wait(s)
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
        # A nested native task's progress on the same operation (#843 shape aside).
        await s.peer.fact(s.ops["A"], "progress", {"text": "嵌套任务仍在报告进展"})
        assert s.check("loss_latency_ticks", await s.until_delivered("owner_lost")) == 1
        assert _matched(await s.mailbox()) == _next("unknown", "native_sdk_connection_lost")

    await _run(s, body)


# ---------------------------------------------------------------- O9 O10 O11


async def test_nested_unknown_progress_is_not_an_owner_loss(database, bridge):
    s = await _open("nested_unknown", database, bridge)

    async def body(s: OwnerScene) -> None:
        await _read_a_then_wait(s)
        # O9: a nested native task's own unknown status; A's SDK owner is still held.
        await s.peer.fact(
            s.ops["A"],
            "progress",
            {
                "status": "unknown",
                "pending": True,
                "reason": "native_task_status_unknown",
                "native_task": {"id": "background-1", "status": "unknown"},
            },
        )
        assert s.check("nested_unknown_delivered", await s.tick("nested_unknown")) == 0
        await _followup_result(s, "after-nested")
        assert s.check("followup_latency_ticks", await s.until_delivered("followup")) == 1
        assert _matched(await s.mailbox()) == _next("completed")

    await _run(s, body)


async def test_published_result_wins_over_a_later_replacement(database, bridge):
    s = await _open("result_then_replaced", database, bridge)

    async def body(s: OwnerScene) -> None:
        await _read_a_then_wait(s)
        # O10: A's next result is published, then a new process replaces the connection
        # before the scheduler ticks.
        await _followup_result(s, "before-replace")
        await _replace(s, same_process=False, close_first=False)
        assert s.check("result_latency_ticks", await s.until_delivered("result")) == 1
        assert _matched(await s.mailbox()) == _next("completed")
        assert s.check("after_result", await s.tick("after_result")) == 0

    await _run(s, body)


async def test_starting_instance_ends_nothing_until_it_is_available(database, bridge):
    s = await _open("replaced_while_starting", database, bridge)

    async def body(s: OwnerScene) -> None:
        await _read_a_then_wait(s)
        await _replace(s, same_process=False, close_first=False, starting=True)
        # O11: an instance still starting says nothing about the owners it holds.
        assert s.check("starting_delivered", await s.tick("starting")) == 0
        await s.peer.available()
        assert s.check("loss_latency_ticks", await s.until_delivered("available")) == 1
        assert _matched(await s.mailbox()) == _next("unknown", "original_owner_not_attached")
        assert _cards(await s.mailbox()) == []

    await _run(s, body)


# ---------------------------------------------------------------- O12 O13 O14 O15 O16


def _held(s: OwnerScene) -> list[str] | None:
    """The owners the Bot holds in memory for A's instance now, as labels."""
    held = s.bridge.service.held_owners(s.bridge.device["device_id"], s.peer.local_id)
    if held is None:
        return None
    return sorted("A" if item == s.ops.get("A") else "other" for item in held)


@pytest.mark.parametrize("sibling", [False, True])
async def test_removed_instance_ends_the_wait_once(database, bridge, sibling):
    s = await _open(f"removed_hot{'_sibling' if sibling else ''}", database, bridge)

    async def body(s: OwnerScene) -> None:
        if sibling:
            # B keeps running on the same instance (its driver is kept for B).
            await s.begin("巡检仓库", "AB", s.wait("wait-1", "A"))
            s.devices[0]["owners"] = ["A", "other"]
            await s.peer.fact(s.ops["A"], "completed", {"status": "completed", "text": "A 第一轮"})
            assert s.check("first_round_delivered", await s.tick("a_first_round")) == 1
            s.responder.steps = [s.wait("wait-2", "A", "B")]
            assert await s.drain("a_first_round") == 1
            assert s.check("stale_delivered", await s.tick("read_a_waits_again")) == 0
            s.check(
                "bound", [v["conditions"] for v in await s.waits_view() if v["status"] == "active"]
            )
        else:
            await _read_a_then_wait(s)
        # O12: the configuration drops A's instance; refresh_config stops its driver.
        s.peer.listed = False
        await s.peer.declare()
        s.devices.append({"connection": len(s.peers), "kind": "catalog", "listed": False})
        await settled(s.bridge)
        s.check("held_after_removal", _held(s))
        assert s.bridge.service.connections.online(s.bridge.device["device_id"])
        assert s.check("offline_cards", _cards(await s.mailbox())) == []
        assert s.check("loss_latency_ticks", await s.until_delivered("removed")) == 1
        assert _matched(await s.mailbox()) == _next("unknown", "original_owner_not_attached")
        assert s.check("after_loss", await s.tick("after_loss")) == 0
        if not sibling:
            return
        # B's own result still ends P's wait on B as B's real terminal.
        s.responder.steps = [s.wait("wait-3", "B")]
        assert await s.drain("removed") == 1
        await s.peer.fact(s.ops["B"], "completed", {"status": "completed", "text": "B 完成"})
        assert s.check("b_latency_ticks", await s.until_delivered("b_result")) == 1
        succeeded = {"kind": "owned_run", "status": "succeeded"}
        assert _matched(await s.mailbox()) == [
            {"kind": "owned_run", "run": "B", "matched": succeeded}
        ]

    await _run(s, body)


@pytest.mark.parametrize("restart", ["process", "socket"])
async def test_new_connection_without_the_instance_ends_the_wait_once(database, bridge, restart):
    s = await _open(f"replaced_without_instance_{restart}", database, bridge)

    async def body(s: OwnerScene) -> None:
        await _read_a_then_wait(s)
        # O13: the hello of the replacing connection lists no instance for A.
        await _replace(s, same_process=restart == "socket", close_first=False, listed=False)
        s.check("held_after_replace", _held(s))
        assert s.check("offline_cards", _cards(await s.mailbox())) == []
        assert s.check("loss_latency_ticks", await s.until_delivered("replaced")) == 1
        assert _matched(await s.mailbox()) == _next("unknown", "original_owner_not_attached")
        assert s.check("after_loss", await s.tick("after_loss")) == 0

    await _run(s, body)


async def test_another_removed_instance_keeps_a_held_owner(database, bridge):
    s = await _open("other_instance_removed", database, bridge)

    async def body(s: OwnerScene) -> None:
        await _read_a_then_wait(s)
        # O14: another configured instance comes and goes; A's owner stays held.
        s.peer.others = [
            {
                "id": "claude-other",
                "label": "Other Claude",
                "driver": "claude",
                "capabilities": s.peer.capabilities,
                "owners": [],
            }
        ]
        await s.peer.declare()
        s.peer.others = []
        await s.peer.declare()
        await settled(s.bridge)
        assert s.check("held_after_other_removed", _held(s)) == ["A"]
        assert s.check("other_removed_delivered", await s.tick("other_removed")) == 0
        await _followup_result(s, "after-other-removed")
        assert s.check("followup_latency_ticks", await s.until_delivered("followup")) == 1
        assert _matched(await s.mailbox()) == _next("completed")

    await _run(s, body)


async def test_changed_instance_ends_nothing_until_it_is_available(database, bridge):
    s = await _open("changed_instance", database, bridge)

    async def body(s: OwnerScene) -> None:
        await _read_a_then_wait(s)
        # O15: A's instance's configuration changes on the same socket: the old driver
        # is stopped (A's owner with it, no loss fact) and the new one starts.
        s.peer.owners = {}
        s.peer.starting = True
        await s.peer.declare()
        await settled(s.bridge)
        assert s.check("starting_delivered", await s.tick("starting")) == 0
        await s.peer.available()
        assert s.check("loss_latency_ticks", await s.until_delivered("available")) == 1
        assert _matched(await s.mailbox()) == _next("unknown", "original_owner_not_attached")
        assert _cards(await s.mailbox()) == []

    await _run(s, body)


async def test_release_decides_while_the_catalog_still_lists_the_owner(database, bridge):
    s = await _open("released_stale_owners", database, bridge)

    async def body(s: OwnerScene) -> None:
        s.peer.detach_states_owners = False
        await _a_completed_under_its_owner(s, s.wait("wait-1", "A"))
        s.responder.steps = [
            ("manage_task", {"action": "release", "id": s.labels["A"]}, "release"),
            s.wait("wait-2", "A"),
        ]
        assert await s.drain("a_first_round") == 2
        # O16: the catalog still lists A's owner after its release.
        assert s.check("held_after_release", _held(s)) == ["A"]
        s.check("bound", [v["conditions"] for v in await s.waits_view() if v["status"] == "active"])
        assert s.check("released_latency_ticks", await s.until_delivered("released")) == 1
        assert _matched(await s.mailbox()) == _next("unknown", "released")
        assert s.check("after_release", await s.tick("after_release")) == 0

    await _run(s, body)
