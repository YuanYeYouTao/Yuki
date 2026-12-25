"""#858: real TLS device traffic, delegation, Work cancellation and SQL receipts.

Fail if an offline scan registers anything, if a new socket, an unrelated SDK owner,
a task frame or a restart retries a refusal/unknown/admission, or if a real recovery
is ignored. A late terminal belongs only to the original run. Exercise pre-upgrade
control IDs and receipts, including an unanswered write, with no new server state.

Review: a newer pre-write refusal cannot hide a previous unanswered write. Native
completion can also overtake the scan before registration or before sending.

Idle cost (production: five delegations cancelled weeks ago, about 30 statements a second):
- a refused retirement with nothing new is worked out again on every scan;
- after skipping it, a later owner declaration, event or receipt on the same connection
  is missed, or a second waiting delegation is not looked at.
"""

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import event, select
from tests.integration.test_delegation_owner_e2e import OwnerDevice
from tests.integration.test_external_agent_bridge import (
    NativeComputer,
    accepted_work,
    directory,
    settled,
    until,
)
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_delegation import _delegate, _inputs, _row

from yuki.external_agents.db_models import AgentOperationModel
from yuki.external_agents.service import ExternalAgentService
from yuki.runtime.work_management import manage_work
from yuki.sandbox.task_repository import SandboxTaskRepository

OUTPUT = Path(__file__).resolve().parents[2] / "test-results" / "external-retire"


async def _scan(bridge, operation, phase, trace):
    await bridge.service.reconcile()
    await asyncio.gather(*bridge.service._retiring.values())
    await bridge.service.drain()
    # Flush this socket only. Historical controls have no matching local writes.
    peer = bridge.peers[-1]
    if bridge.service.connections.online(bridge.device["device_id"]):
        async with asyncio.timeout(5):
            peer.ready.clear()
            await peer.socket.send(json.dumps({"type": "ping"}))
            await peer.ready.wait()
            while set(peer.receipts) - peer.acked_receipts:
                await peer.receipt_acks.get()
    async with bridge.database.read_session() as reader:
        controls = list(
            await reader.scalars(
                select(AgentOperationModel)
                .where(AgentOperationModel.action == "cancel")
                .order_by(AgentOperationModel.created_at)
            )
        )
    run = await bridge.service.tasks.get(operation.id)
    commands = [cmd for peer in bridge.peers for cmd in peer.commands]
    actual = [cmd for cmd in commands if cmd["action"] == "cancel"]
    trace.append(
        {
            "phase": phase,
            "operation": operation.id,
            "run": run.run_id,
            "run_status": run.status,
            "completion": json.loads(run.completion_json or "null"),
            "prompt_writes": [c["id"] for c in commands if c["action"] == "prompt"],
            "cancel_writes": [
                [c["id"], c["arguments"]["operation_id"], c["execution_id"]] for c in actual
            ],
            "controls": {c.id: json.loads(c.result_json or "null") for c in controls},
        }
    )
    assert trace[-1]["prompt_writes"] == [operation.id]
    assert run.run_id == operation.run_id
    assert all(c["arguments"]["operation_id"] == operation.id for c in actual)
    assert all(c["execution_id"] == operation.native_execution_id for c in actual)
    return len(controls), len(actual), run.status


async def _history(bridge, operation, *, prewrite=False):
    # Shape used by the old connection-keyed producer. A lost receipt, then a refusal.
    refusal = "source_or_connection_changed_before_dispatch" if prewrite else {"code": "not_live"}
    for result in (None, {"error": refusal, "executed": False, "admitted": False}):
        cleanup = f"external-retire:{operation.id}"
        identity = f"{cleanup}:{operation.id}:cancel:{uuid4()}"
        await bridge.service.repository.prepare(
            identity=identity,
            instance_id=operation.instance_id,
            actor=bridge.actor,
            action="cancel",
            arguments={"action": "cancel", "operation_id": operation.id, "source_cleanup": True},
            command={
                "id": identity,
                "action": "cancel",
                "execution_id": operation.native_execution_id,
                "arguments": {"operation_id": operation.id},
            },
            source={"source_cleanup": cleanup},
            session_id=operation.session_id,
            native_execution_id=None,
            lease=None,
        )
        if result is not None:
            await bridge.service.repository.response(identity, result)


@pytest.mark.parametrize(
    "case", ["history", "snapshot", "owner", "unanswered", "accepted", "prewrite"]
)
async def test_reconnect_and_retire_original(bridge, case, monkeypatch):
    peer = await (OwnerDevice(bridge) if case == "owner" else NativeComputer(bridge)).start()
    trace = []
    try:
        instance, session = await directory(bridge)
        async with accepted_work(bridge) as control:
            child, op = await _delegate(bridge, control, instance, session)
            parent = control.current["id"]
        async with bridge.database.immediate_session() as writer:
            await manage_work(writer, parent, control.current["revision"], "cancel")
        assert (await _row(bridge, child))["state"] == "cancelled"
        original_inputs = await _inputs(bridge, parent)
        await peer.close()

        async def offline():
            return not bridge.service.connections.online(bridge.device["device_id"])

        await until(offline)
        assert await _scan(bridge, op, "offline", trace) == (0, 0, "waiting")

        if case == "history":
            await _history(bridge, op)
        elif case in {"unanswered", "snapshot"}:
            peer.hold.add("cancel")
        elif case == "owner":
            peer.fail["cancel"] = {"code": "instance_unavailable", "executed": False}
            peer.owners.clear()
        await peer.start()
        if case == "prewrite":

            async def refuse(identity):
                return False

            with monkeypatch.context() as patch:
                patch.setattr(bridge.service.repository, "dispatchable", refuse)
                assert await _scan(bridge, op, "before-write", trace) == (1, 0, "waiting")
            await peer.close()
            await peer.start()
        expected = {
            "history": (2, 0, "waiting"),
            "prewrite": (2, 1, "waiting"),
        }.get(case, (1, 1, "waiting"))
        assert await _scan(bridge, op, "online", trace) == expected
        if case == "snapshot":
            [key] = peer.held
            peer.hold.clear()
            await peer.answer(
                key,
                {
                    "status": "failed",
                    "admitted": False,
                    "error": {"code": "instance_unavailable", "executed": False},
                    "state_sequence": 2,
                },
            )
            await settled(bridge)
            # Sequence 1 is older than the refusal, even if delivered after it.
            await peer.event(op.id, "progress", {"status": "running"})
        assert await _scan(bridge, op, "repeat", trace) == expected
        await peer.close()
        await peer.start()
        assert await _scan(bridge, op, "reconnect", trace) == expected
        await bridge.service.close()
        await peer.close()
        bridge.service = ExternalAgentService(
            bridge.database, SandboxTaskRepository(bridge.database)
        )
        await peer.start()
        assert await _scan(bridge, op, "restart", trace) == expected

        if case == "owner":
            peer.owners[peer.native_session] = str(uuid4())
            await peer.declare()
            assert await _scan(bridge, op, "other-owner", trace) == expected
            peer.owners[peer.native_session] = op.id
            await peer.declare()
            # The restored owner itself may still refuse. Its next hello says no more.
            expected = (2, 2, "waiting")
            assert await _scan(bridge, op, "owner", trace) == expected
            await peer.close()
            await peer.start()
            assert await _scan(bridge, op, "same-owner", trace) == expected
        elif case in {"snapshot", "history"}:
            await peer.event(op.id, "progress", {"native_task": {"status": "running"}})
            assert await _scan(bridge, op, "task", trace) == expected
            await peer.event(op.id, "progress", {"status": "running"})
            await peer.event(op.id, "progress", {"status": "unknown", "stream_gap": True})
            assert await _scan(bridge, op, "gap-and-task", trace) == expected
            peer.fail.clear()
            event = await peer.event(
                op.id, "progress", {"status": "running", "reason": "native_snapshot_restored"}
            )
            expected = (expected[0] + 1, expected[1] + 1, "waiting")
            assert await _scan(bridge, op, "restored", trace) == expected
            await peer.event(op.id, "progress", {}, event_id=event["event_id"])
            assert await _scan(bridge, op, "duplicate-event", trace) == expected
        elif case == "unanswered":
            [key] = peer.held
            assert trace[-1]["controls"][key] is None
            await peer.answer(key, {"status": "accepted", "pending": True, "admitted": True})
            await settled(bridge)
            assert await _scan(bridge, op, "late-receipt", trace) == expected
            assert trace[-1]["controls"][key]["admitted"] is True

        await peer.event(op.id, "completed", {"status": "cancelled"})
        await peer.close()
        await peer.start()
        assert await _scan(bridge, op, "late-terminal", trace) == (*expected[:2], "completed")
        assert trace[-1]["completion"]["status"] == "cancelled"
        assert (await _row(bridge, parent))["state"] == "cancelled"
        assert await _inputs(bridge, parent) == original_inputs
    finally:
        await peer.close()
        OUTPUT.mkdir(parents=True, exist_ok=True)
        (OUTPUT / f"{case}.json").write_text(json.dumps(trace, indent=2), encoding="utf-8")


@pytest.mark.parametrize("case", ["mixed", "ended-before-registration", "ended-before-write"])
async def test_retirement_keeps_the_original_outcome(bridge, case, monkeypatch):
    peer = await NativeComputer(bridge).start()
    trace = []
    try:
        instance, session = await directory(bridge)
        async with accepted_work(bridge) as control:
            _, op = await _delegate(bridge, control, instance, session)
        async with bridge.database.immediate_session() as writer:
            await manage_work(writer, control.current["id"], control.current["revision"], "cancel")
        await _history(bridge, op, prewrite=case == "mixed")
        if case == "mixed":
            assert await _scan(bridge, op, case, trace) == (2, 0, "waiting")
            return

        await peer.event(op.id, "progress", {"status": "running"})
        prepare = bridge.service.repository.prepare

        async def finish_during_cleanup(**kwargs):
            if case == "ended-before-registration":
                await peer.event(op.id, "completed", {"status": "completed"})
            result = await prepare(**kwargs)
            if case == "ended-before-write":
                await peer.event(op.id, "completed", {"status": "completed"})
            return result

        monkeypatch.setattr(bridge.service.repository, "prepare", finish_during_cleanup)
        registered = 2 if case == "ended-before-registration" else 3
        assert await _scan(bridge, op, case, trace) == (registered, 0, "completed")
        assert trace[-1]["completion"]["status"] == "succeeded"
    finally:
        await peer.close()
        OUTPUT.mkdir(parents=True, exist_ok=True)
        (OUTPUT / f"{case}.json").write_text(json.dumps(trace, indent=2), encoding="utf-8")


async def test_a_refused_retirement_costs_nothing_until_something_changes(bridge):
    peer = await OwnerDevice(bridge).start()
    trace, statements = [], []

    def record(_connection, _cursor, statement, *_):
        statements.append(statement)

    engine = bridge.database.engine.sync_engine
    try:
        instance, session = await directory(bridge)
        async with accepted_work(bridge) as control:
            _child, op = await _delegate(bridge, control, instance, session)
            parent = control.current["id"]
        peer.fail["cancel"] = {"code": "instance_unavailable", "executed": False}
        peer.owners.clear()
        await peer.declare()
        async with bridge.database.immediate_session() as writer:
            await manage_work(writer, parent, control.current["revision"], "cancel")
        assert await _scan(bridge, op, "refused", trace) == (1, 1, "waiting")
        assert await _scan(bridge, op, "same", trace) == (1, 1, "waiting")

        event.listen(engine, "before_cursor_execute", record)
        try:
            for _ in range(5):
                await bridge.service.reconcile()
                await asyncio.gather(*bridge.service._retiring.values())
        finally:
            event.remove(engine, "before_cursor_execute", record)
        scans = [item for item in statements if not item.startswith("BEGIN")]
        OUTPUT.mkdir(parents=True, exist_ok=True)
        (OUTPUT / "idle-cost.json").write_text(
            json.dumps({"scans": 5, "reads": len(scans)}, indent=2), encoding="utf-8"
        )
        assert len(scans) == 5, scans

        # The original owner comes back on the same connection: one new cancel.
        peer.owners[peer.native_session] = op.id
        await peer.declare()
        assert await _scan(bridge, op, "owner", trace) == (2, 2, "waiting")
    finally:
        await peer.close()
