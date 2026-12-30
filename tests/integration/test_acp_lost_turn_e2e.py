"""E2E: an ACP agent's turn that broke ends for its parent as unknown, once, and can go on.

Production fact (Work 8b51b40e): the prompt calls of three ACP delegations ended with an
exception. The connector reported ``unknown`` / ``native_prompt_result_unknown``, the parent
was told, waited on the same runs again and slept for 2 h 45 min; only ``device_offline``
cards followed.

What the connector can still report (checked in its sources before the change): an ACP turn
is the prompt call held by the connector process that sent it. After the call raised, the
agent process exited or the connector restarted, nothing ever completes that operation
(``drivers/acp.py`` ``_prompt``; ``connector.py`` ``_original_driver`` never re-attaches an
ACP owner). ``previous_acp_owner_not_attached`` is not such a fact: reading an operation back
while its turn is still being admitted sends it too. Codex re-attaches to its daemon after
``original_owner_not_attached``. A Claude SDK owner's late terminal still settles its record
(``test_f14_f15...``).

Failure cases written before the change, for a prompt error, an agent process exit and a
connector restart:

L1 the parent is not woken, is woken twice for one loss, or its card says only "unknown"
   without saying that this turn broke, no result will follow and the session can go on;
L2 the parent waits on the run again and that wait never ends;
L3 the record is judged failed, or the lost prompt is sent again;
L4 every later disconnect tells the parent ``device_offline`` for a turn that is gone, and
   the reconnect then shows the record as running;
L5 the parent can never complete, because the lost run counts as still executing;
L6 ``manage_task(resume, id, text)`` does not continue in the original session, or the new
   turn's result never reaches the parent (the lost run counts as another one pending);
L7 a resume refused because the agent process is gone leaves the record "running";
L8 a record paused when its turn broke shows as running after ``resume``;
L9 a loss stored before this change stays as it was after the device reconnects;
L10 a fact that is not final ends the run: ``previous_acp_owner_not_attached`` during
   admission, or Codex's ``original_owner_not_attached``; the real result is then dropped.
L11 watchdog still tracks a broken turn as waiting for execution, or drops a provisional
   loss or the next prompt on the same record.
L12 the connector dies during an approval and the orphaned request still expects an answer.
L13 replacing only the Bot loses or restarts a prompt, including one that ends offline.

Real Bot, real Connector with its ACP driver and a scripted stdio agent (L1-L8); the bridge
suite's TLS device double for facts a real connector cannot be made to order (L9, L10).
``deliver_due`` is the scheduler's tick. No model, no paid call.
Artifact: ``test-results/acp-lost-turn-e2e.json``, written even when an assertion fails.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select, update
from tests.integration.test_acp_connector_delegation_e2e import AGENT, traced, until
from tests.integration.test_external_agent_bridge import (
    NativeComputer,
    accepted_work,
    directory,
    settled,
)
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_delegation import _delegate, _operations
from tests.support.subagents_helpers import read_results
from websockets.asyncio.client import connect
from yuki_agent_connector import connector as connector_module
from yuki_agent_connector.config import Config, Instance
from yuki_agent_connector.connector import Connector
from yuki_agent_connector.journal import Journal

from yuki.external_agents.db_models import AgentOperationModel
from yuki.external_agents.delegation import watch_records
from yuki.external_agents.service import ExternalAgentService
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.sandbox.db_models import SandboxTaskRunModel
from yuki.sandbox.task_repository import SandboxTaskRepository

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "acp-lost-turn-e2e.json"
RESULTS: dict[str, Any] = {}
# An exiting process also breaks its prompt call: whichever the driver sees first is told.
REASONS = {
    "prompt_error": {"native_prompt_result_unknown"},
    "process_exit": {"native_prompt_result_unknown", "native_acp_process_exited"},
    "connector_restart": {"original_owner_not_attached"},
}


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {"suite": "tests/integration/test_acp_lost_turn_e2e.py", **RESULTS},
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


class Computer:
    """The person's computer: a real Connector whose process can be killed and started."""

    def __init__(self, bridge, tmp_path, monkeypatch):
        self.bridge, self.tmp_path = bridge, tmp_path
        self.trace = tmp_path / "agent-trace.jsonl"
        self.project = tmp_path / "project"
        self.project.mkdir()
        self.started = 0
        monkeypatch.setattr(
            connector_module,
            "connect",
            lambda url, **kw: connect(url, ssl=bridge.ssl, proxy=None, **kw),
        )

    @property
    def journal_path(self) -> Path:
        return self.tmp_path / f"journal-{self.started}.sqlite3"

    async def start(self) -> str:
        device = self.bridge.device
        self.connector = Connector(
            Config(
                self.bridge.websocket_url,
                device["device_id"],
                device["token"],
                instances=[
                    Instance(
                        "acp-one",
                        "acp",
                        "ACP",
                        sys.executable,
                        args=[str(AGENT)],
                        cwd=str(self.tmp_path),
                        # Like Gemini CLI: a stored session is loaded, not listed.
                        env={"FAKE_ACP_TRACE": str(self.trace), "FAKE_ACP_NO_LIST": "1"},
                    )
                ],
            ),
            Journal(self.journal_path, namespace=device["device_id"]),
        )
        self.running = asyncio.create_task(self.connector.run())
        return await until(self.online)

    async def online(self) -> str | None:
        catalog = await self.bridge.service.catalog(self.bridge.env.person)
        return next((item["id"] for item in catalog["instances"] if item["online"]), None)

    async def offline(self) -> bool:
        return await self.online() is None

    async def kill(self) -> None:
        """What survives a killed connector is its journal exactly as it was then."""
        copy = self.tmp_path / f"journal-{self.started + 1}.sqlite3"
        with sqlite3.connect(self.journal_path) as source, sqlite3.connect(copy) as target:
            source.backup(target)
        await self.close()
        self.started += 1
        await until(self.offline)

    async def reconnect(self) -> None:
        """The socket drops and the same connector process connects again."""
        before = self.bridge.service.connections.get(self.bridge.device["device_id"]).id
        assert self.connector.stream is not None
        await self.connector.stream.close()

        async def replaced():
            return (
                self.bridge.service.connections.online(self.bridge.device["device_id"])
                and self.bridge.service.connections.get(self.bridge.device["device_id"]).id
                != before
            )

        await until(replaced)
        await self.drained()

    async def drained(self) -> None:
        """Every fact the connector recorded was committed and acknowledged."""

        async def empty():
            return self.connector.journal.next_event() is None

        await until(empty)

    async def close(self) -> None:
        self.running.cancel()
        if self.connector.stream is not None:
            await self.connector.stream.close()
        await asyncio.gather(self.running, return_exceptions=True)
        await asyncio.gather(
            *(driver.stop() for driver in self.connector.drivers.values()), return_exceptions=True
        )
        self.connector.journal.close()


@asynccontextmanager
async def acting(bridge, identity: str):
    """One more activation of an existing Work."""
    async with accepted_work(bridge) as control:
        control.current = await control.repository.get(identity)
        yield control


async def _row(bridge, identity) -> dict[str, Any]:
    return await WorkRepository(bridge.database).get(identity)


async def _watched(bridge, record) -> bool:
    async with bridge.database.read_session() as reader:
        return any(item["id"] == record for item in await watch_records(reader))


async def _runs(bridge, record) -> list[str]:
    async with bridge.database.read_session() as reader:
        return list(
            await reader.scalars(
                select(SandboxTaskRunModel.status)
                .join(AgentOperationModel, AgentOperationModel.id == SandboxTaskRunModel.request_id)
                .where(AgentOperationModel.work_id == record)
                .order_by(AgentOperationModel.created_at)
            )
        )


async def _cards(bridge, parent) -> list[dict[str, Any]]:
    """What the parent's model is shown about the delegation, without child results."""
    async with bridge.database.read_session() as reader:
        rows = await reader.execute(
            select(inputs.c.source_key, inputs.c.payload_json)
            .where(inputs.c.work_id == parent, inputs.c.kind == "subagent")
            .order_by(inputs.c.id)
        )
    return [
        {"key": key.split(":")[0], **json.loads(json.loads(payload)["text"])}
        for key, payload in rows
    ]


async def _wait(control, record, key) -> None:
    await read_results(control.repository, control.lease, control.current["id"])
    waited = await control.tool_outcome("wait", {"for": [{"run": record}]}, key)
    assert waited.ok, waited
    current = await control.repository.get(control.current["id"])
    if current["state"] != "waiting_external":
        await control.repository.transition(
            control.lease, current["id"], current["revision"], "waiting_external"
        )


def _is(bridge, identity, state):
    async def check():
        return (await _row(bridge, identity))["state"] == state

    return check


async def _tick(bridge) -> int:
    return await WorkWaitRepository(WorkRepository(bridge.database)).deliver_due()


async def _lose(computer, loss, gate) -> None:
    if loss == "connector_restart":
        await computer.kill()
        await computer.start()
    else:
        gate.touch()


async def _start_script(control, instance, computer, steps):
    started = await control.tool_outcome(
        "start_subtask",
        {
            "goal": json.dumps({"during": steps}),
            "executor": {"agent": instance},
            "cwd": str(computer.project),
        },
        "start",
    )
    assert started.ok, started
    return started.data["id"]


@pytest.mark.parametrize("loss", list(REASONS))
async def test_a_broken_turn_ends_as_unknown_once_and_continues_in_its_session(
    bridge, tmp_path, monkeypatch, loss
):
    """L1-L4, L6, L7."""
    computer = Computer(bridge, tmp_path, monkeypatch)
    gate = tmp_path / "gate"
    ending = {"prompt_error": {"fail": "stream closed"}, "process_exit": {"exit": 3}}.get(
        loss, {"say": "never"}
    )
    try:
        instance = await computer.start()
        async with accepted_work(bridge) as control:
            parent = control.current["id"]
            record = await _start_script(
                control, instance, computer, [{"say": "half"}, {"wait": str(gate)}, ending]
            )

            async def prompted():
                return bool(traced(computer.trace, "session/prompt"))

            await until(prompted)
            await _wait(control, record, "wait-1")

        await _lose(computer, loss, gate)

        async def reported():
            return (await _row(bridge, record))["reason"] in REASONS[loss]

        await until(reported)
        await computer.drained()
        woken = await _row(bridge, parent)
        lost = await _row(bridge, record)
        cards = await _cards(bridge, parent)
        told = [item for item in cards if item.get("reason") in REASONS[loss]]

        # L4: the device drops and comes back; nothing about the gone turn is new.
        await computer.reconnect()
        after_reconnect = await _row(bridge, record)
        watched = await _watched(bridge, record)
        later_cards = (await _cards(bridge, parent))[len(cards) :]

        # L2: the parent waits on the same run again.
        async with acting(bridge, parent) as control:
            view = await control.tool_outcome("get_tasks", {"id": record}, "read")
            await _wait(control, record, "wait-2")
        delivered = await _tick(bridge)
        after_wait = (await _row(bridge, parent))["state"]

        # L6, L7: go on in the original session.
        refused = None
        async with acting(bridge, parent) as control:
            resume = {
                "action": "resume",
                "id": record,
                "text": json.dumps({"during": [{"say": "second half"}]}),
            }
            if loss == "process_exit":
                answer = await control.tool_outcome("manage_task", resume, "resume-early")
                row = await _row(bridge, record)
                refused = [answer.ok, answer.error_code, row["state"]]
                refused.append(row["reason"] == lost["reason"])
        if loss == "process_exit":
            await computer.kill()
            await computer.start()
        async with acting(bridge, parent) as control:
            resumed = await control.tool_outcome("manage_task", resume, "resume")
            assert resumed.ok, resumed
            await _wait(control, record, "wait-3")

        async def ended():
            return (await _runs(bridge, record))[-1] != "waiting"

        await until(ended)
        await computer.drained()
        finished = await _row(bridge, record)
        await _tick(bridge)
        results = [item for item in await _cards(bridge, parent) if item["key"] == "worker-result"]
        sessions = {row["session"] for row in traced(computer.trace, "session/prompt")}
        [created] = traced(computer.trace, "session/new")
        facts = {
            "parent_after_loss": woken["state"],
            "record_after_loss": lost["state"],
            "told_about_the_loss": len(told),
            "card_says_broken_and_continuable": [
                "这一轮断了" in item.get("detail", "") and "resume" in item.get("detail", "")
                for item in told
            ],
            "card_status": [item["status"] for item in told],
            "still_lost_after_reconnect": after_reconnect["reason"] == lost["reason"],
            "watched_after_reconnect": watched,
            "cards_after_reconnect": [item.get("event") for item in later_cards],
            "status_line_says_broken": "这一轮断了" in view.data["card"]["status_line"],
            "card_state": view.data["card"]["state"],
            "second_wait_delivered": delivered,
            "parent_after_second_wait": after_wait,
            "resume_while_process_is_gone": refused,
            "record_after_resume": finished["state"],
            "results_given_to_the_parent": [
                json.loads(item["text"]).get("summary") for item in results
            ],
            "prompts_sent": len(traced(computer.trace, "session/prompt")),
            "one_native_session": sessions == {created["session"]},
        }
        RESULTS[loss] = facts
        assert facts == {
            "parent_after_loss": "queued",
            "record_after_loss": "waiting_external",
            "told_about_the_loss": 1,
            "card_says_broken_and_continuable": [True],
            "card_status": ["unknown"],
            "still_lost_after_reconnect": True,
            "watched_after_reconnect": False,
            "cards_after_reconnect": [],
            "status_line_says_broken": True,
            "card_state": "unknown",
            "second_wait_delivered": 1,
            "parent_after_second_wait": "queued",
            "resume_while_process_is_gone": (
                [False, "device_offline", "waiting_external", True]
                if loss == "process_exit"
                else None
            ),
            "record_after_resume": "completed",
            "results_given_to_the_parent": ["second half"],
            "prompts_sent": 2,
            "one_native_session": True,
        }
    finally:
        await computer.close()


async def _acp_scene(bridge, driver="acp"):
    computer = NativeComputer(bridge)
    computer.driver = driver
    await computer.start()
    instance, session_id = await directory(bridge)
    return computer, instance, session_id


@pytest.mark.parametrize("offline", [True, False])
async def test_replacing_only_the_bot_preserves_the_active_turn(
    bridge, tmp_path, monkeypatch, offline
):
    """L13. Pause only the new socket handshake. The connector and ACP owner live on."""
    computer = Computer(bridge, tmp_path, monkeypatch)
    gate = tmp_path / "end"
    reconnect = asyncio.Event()
    try:
        instance = await computer.start()
        async with accepted_work(bridge) as control:
            parent = control.current["id"]
            record = await _start_script(
                control,
                instance,
                computer,
                [{"say": "one "}, {"wait": str(gate)}, {"say": "result"}],
            )
            await _wait(control, record, "wait-for-turn")

        async def admitted():
            [op] = await _operations(bridge, record)
            return op if json.loads(op.result_json or "{}").get("pending") else None

        original = await until(admitted)
        await computer.drained()
        connection = computer.connector.connection

        async def reattach(socket):
            await reconnect.wait()
            await connection(socket)

        monkeypatch.setattr(computer.connector, "connection", reattach)
        old = bridge.service
        bridge.service = ExternalAgentService(
            bridge.database, SandboxTaskRepository(bridge.database)
        )
        await old.close()
        if offline:
            gate.touch()

            async def local_result():
                return computer.connector.journal.operation(original.id).get("pending") is False

            await until(local_result)
        waiting = await _runs(bridge, record)
        reconnect.set()
        await until(computer.online)
        if not offline:
            gate.touch()
        await until(_is(bridge, record, "completed"))
        await computer.drained()
        await _tick(bridge)
        [after] = await _operations(bridge, record)
        cards = await _cards(bridge, parent)
        facts = {
            "during_restart": waiting,
            "same_run": (original.id, original.run_id) == (after.id, after.run_id),
            "native_processes": len(traced(computer.trace, "started")),
            "prompts": len(traced(computer.trace, "session/prompt")),
            "parent": (await _row(bridge, parent))["state"],
            "cards": [item["key"] for item in cards],
            "result": json.loads(after.result_json)["text"],
        }
        RESULTS[f"bot_restart_offline_result_{offline}"] = facts
        assert facts == {
            "during_restart": ["waiting"],
            "same_run": True,
            "native_processes": 1,
            "prompts": 1,
            "parent": "queued",
            "cards": ["worker-result"],
            "result": "one result",
        }
    finally:
        reconnect.set()
        await computer.close()


async def test_a_broken_turn_stops_waiting_for_its_native_approval(bridge, tmp_path, monkeypatch):
    """L12: only loss of the turn ends the callback. A transport reconnect does not."""
    computer = Computer(bridge, tmp_path, monkeypatch)
    try:
        instance = await computer.start()
        permission = {
            "toolCall": {"toolCallId": "app", "kind": "execute", "title": "make"},
            "options": [{"optionId": "reject", "name": "Reject", "kind": "reject_once"}],
        }
        async with accepted_work(bridge) as control:
            parent = control.current["id"]
            record = await _start_script(control, instance, computer, [{"permission": permission}])
        await until(_is(bridge, record, "waiting_user"))
        await computer.reconnect()
        async with acting(bridge, parent) as control:
            live = await control.tool_outcome("get_tasks", {"id": record}, "live")
        await computer.kill()
        await computer.start()

        async def settled_loss():
            return await _runs(bridge, record) == ["completed"]

        await until(settled_loss)
        # The old Bot left this live record at waiting_user even though the
        # original operation was already settled. Do not replay its approval.
        async with bridge.database.immediate_session() as writer:
            await writer.execute(
                update(work).where(work.c.id == record).values(state="waiting_user")
            )
        await computer.reconnect()
        async with acting(bridge, parent) as control:
            lost = await control.tool_outcome("get_tasks", {"id": record}, "lost")
            watched = await _watched(bridge, record)
            resumed = await control.tool_outcome(
                "manage_task",
                {
                    "action": "resume",
                    "id": record,
                    "text": json.dumps({"during": [{"say": "continued"}]}),
                },
                "resume",
            )
        if resumed.ok:
            await until(_is(bridge, record, "completed"))
        facts = {
            "live_requests": len(live.data["card"]["pending"]),
            "requests_after_loss": len(lost.data["card"]["pending"]),
            "state": lost.data["card"]["state"],
            "watched": watched,
            "resumed": resumed.ok,
            "prompts": len(traced(computer.trace, "session/prompt")),
        }
        RESULTS["permission_at_loss"] = facts
        assert facts == {
            "live_requests": 1,
            "requests_after_loss": 0,
            "state": "unknown",
            "watched": False,
            "resumed": True,
            "prompts": 2,
        }
    finally:
        await computer.close()


LOST = {"status": "unknown", "reason": "native_prompt_result_unknown", "error_type": "Error"}


async def test_the_parent_can_complete_after_a_broken_turn(bridge):
    """L5: a completion waits for execution that is really out, not for a gone turn."""
    computer, instance, session_id = await _acp_scene(bridge)
    try:
        async with accepted_work(bridge) as control:
            parent = control.current["id"]
            record, operation = await _delegate(bridge, control, instance, session_id)
            repository = control.repository
            await repository.accept_control(
                control.lease, parent, {"action": "complete", "call_key": "done", "result": "ok"}
            )
            current = await repository.get(parent)
            before = await repository.transition(
                control.lease, parent, current["revision"], "completed"
            )
            await computer.event(operation.id, "progress", LOST)
            queued = await repository.get(parent)
            await read_results(repository, control.lease, parent)
            after = await repository.transition(
                control.lease, parent, queued["revision"], "completed"
            )
        facts = {
            "while_running": [before["state"], before["reason"]],
            "after_loss": queued["state"],
            "completes": after["state"],
            "record": (await _row(bridge, record))["state"],
        }
        RESULTS["parent_completion"] = facts
        assert facts == {
            "while_running": ["waiting_external", "work_owned_execution_pending"],
            "after_loss": "queued",
            "completes": "completed",
            "record": "waiting_external",
        }
    finally:
        await computer.close()


async def test_a_turn_that_broke_while_paused_is_still_shown_as_broken(bridge):
    """L8."""
    computer, instance, session_id = await _acp_scene(bridge)
    try:
        async with accepted_work(bridge) as control:
            record, operation = await _delegate(bridge, control, instance, session_id)
            paused = await control.tool_outcome(
                "manage_task", {"action": "pause", "id": record}, "pause"
            )
            assert paused.ok, paused
            await computer.event(operation.id, "progress", LOST)
            bare = await control.tool_outcome(
                "manage_task", {"action": "resume", "id": record}, "resume-bare"
            )
            state = (await _row(bridge, record))["state"]
            resumed = await control.tool_outcome(
                "manage_task", {"action": "resume", "id": record, "text": "go on"}, "resume"
            )
            assert resumed.ok, resumed
            await settled(bridge)
        prompts = [item for item in computer.commands if item["action"] == "prompt"]
        facts = {
            "bare_resume": [bare.ok, bare.error_code],
            "record_after_bare_resume": state,
            "record_after_resume": (await _row(bridge, record))["state"],
            "watching_new_prompt": await _watched(bridge, record),
            "prompts": len(prompts),
            "same_session": prompts[-1].get("session_id") == computer.native_session,
        }
        RESULTS["paused"] = facts
        assert facts == {
            "bare_resume": [False, "resume_text_required"],
            "record_after_bare_resume": "suspended",
            "record_after_resume": "waiting_external",
            "watching_new_prompt": True,
            "prompts": 2,
            "same_session": True,
        }
    finally:
        await computer.close()


async def test_a_loss_stored_earlier_is_settled_when_the_device_reconnects(bridge):
    """L9: the rows the running version left behind."""
    computer, instance, session_id = await _acp_scene(bridge)
    try:
        async with accepted_work(bridge) as control:
            parent = control.current["id"]
            record, operation = await _delegate(bridge, control, instance, session_id)
            await computer.close()

            async def offline():
                return (await _row(bridge, record))["reason"] == "device_offline"

            await until(offline)
            async with bridge.database.immediate_session() as writer:
                await writer.execute(
                    update(AgentOperationModel)
                    .where(AgentOperationModel.id == operation.id)
                    .values(
                        result_json=func.json_patch(
                            AgentOperationModel.result_json, json.dumps({**LOST, "pending": True})
                        )
                    )
                )
            await _wait(control, record, "wait-old")
        computer = NativeComputer(bridge)
        computer.driver = "acp"
        await computer.start()

        async def noted():
            return (await _row(bridge, record))["reason"] != "device_offline"

        await until(noted)
        delivered = await _tick(bridge)
        row = await _row(bridge, record)
        facts = {
            "record": [row["state"], row["reason"]],
            "watched_after_settlement": await _watched(bridge, record),
            "runs": await _runs(bridge, record),
            "wait_delivered": delivered,
            "parent": (await _row(bridge, parent))["state"],
            "prompts": len([i for i in computer.commands if i["action"] == "prompt"]),
        }
        RESULTS["stored_before"] = facts
        assert facts == {
            "record": ["waiting_external", "native_prompt_result_unknown"],
            "watched_after_settlement": False,
            "runs": ["completed"],
            "wait_delivered": 1,
            "parent": "queued",
            "prompts": 0,
        }
    finally:
        await computer.close()


@pytest.mark.parametrize(
    ("driver", "reason"),
    [
        ("acp", "previous_acp_owner_not_attached"),
        ("codex", "original_owner_not_attached"),
        ("claude", "original_owner_not_attached"),
    ],
)
async def test_a_provisional_loss_keeps_the_real_result(bridge, driver, reason):
    """L10, and the SDK owners' existing behaviour."""
    computer, instance, session_id = await _acp_scene(bridge, driver)
    try:
        async with accepted_work(bridge) as control:
            parent = control.current["id"]
            record, operation = await _delegate(bridge, control, instance, session_id)
            await computer.event(operation.id, "progress", {"status": "unknown", "reason": reason})
            unknown = await _row(bridge, record)
            runs = await _runs(bridge, record)
            watched = await _watched(bridge, record)
            await computer.event(operation.id, "completed", {"status": "completed", "text": "real"})
        facts = {
            "while_unknown": [unknown["state"], unknown["reason"], *runs],
            "watched_while_unknown": watched,
            "record": (await _row(bridge, record))["state"],
            "result": [
                json.loads(item["text"]).get("summary")
                for item in await _cards(bridge, parent)
                if item["key"] == "worker-result"
            ],
        }
        RESULTS[f"provisional_{driver}"] = facts
        assert facts == {
            "while_unknown": ["waiting_external", reason, "waiting"],
            "watched_while_unknown": True,
            "record": "completed",
            "result": ["real"],
        }
    finally:
        await computer.close()
