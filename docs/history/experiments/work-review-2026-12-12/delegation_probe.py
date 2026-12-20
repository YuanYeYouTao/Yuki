"""Cross-parent native delegation recovery probe, using the loopback bridge.

Failure cases to check before evaluating a changed implementation:

* P1 sends a steer under a journaled call but its final tool result is missing.
  The original native receipt must be locatable by P1's call both before and
  after P2 resumes the completed delegation D. A read must not execute again.
* Another active Work manages D on behalf of the same person. Its own receipt
  must be locatable even if it was never D's parent.
* A delayed failure of P1's action arrives after P2 takes D and starts waiting.
  The old receipt must stay on its own operation and leave P2's wait intact.
  A genuine terminal of the new prompt should still satisfy that wait once.
* Explicitly ask to wait on the exact old run before and after P2 takes D.
  Distinguish a changed ownership decision from an accidental match of a wait
  for the new run. The probe deliberately asks for the old ID in both calls.
* A release detaches several operations under one call. Recovery must account
  for every actual detach, even if the final tool result went missing.
* D2 has taken over D1's old session. A fresh D3 and resuming D1 now contend
  for that same session. Compare server dispatches before the device decides.
  Cancelling the attempted D1 run must not target the live D2 operation.
* Distinguish an absent dispatch, an unknown device result, a lost tool return
  with a known device receipt, and a duplicated native submission.

Use synthetic Work activations and a protocol peer on the test bridge. Exercise
real WorkControl, WorkJournal, SQLite, dispatch and callback paths. No model,
real connector, production data, or actual OS process interruption is involved.
Run the whole file with pytest -p tests.conftest. Set RECORD_DELEGATION=1 only
to regenerate the baseline, otherwise all cases compare against the JSON.
"""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from tests.integration.test_delegation_resume_parent_e2e import (
    _accept_complete,
    _delegate,
    _mail,
    _prompt,
    _row,
)
from tests.integration.test_external_agent_bridge import (
    NativeComputer,
    accepted_work,
    directory,
    receipt,
    settled,
    until,
)
from tests.integration.test_external_agent_bridge import bridge as bridge

from yuki.capabilities.invocation import direct_invocations
from yuki.domain.messages import ToolCall, ToolFunction
from yuki.runtime.work_journal import WorkJournal
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits

OUTPUT = Path(__file__).with_name("delegation.json")


@pytest.fixture(scope="module")
def evidence():
    cases = {}
    yield cases
    if cases.keys() == {"known", "delayed", "nonparent", "release", "historical", "contested"}:
        encoded = json.dumps(cases, indent=2, sort_keys=True) + "\n"
        if os.environ.get("RECORD_DELEGATION") == "1":
            OUTPUT.write_text(encoded, encoding="utf-8")
        assert OUTPUT.read_text(encoding="utf-8") == encoded


@pytest.fixture
async def device(bridge):
    peer = await NativeComputer(bridge).start()
    try:
        yield peer
    finally:
        await peer.close()


async def missing_return(control, name, args):
    """Stop at T2 plus the domain operation. Intentionally omit the final T3 result."""
    invocation = direct_invocations(
        (ToolCall("probe", ToolFunction(name, json.dumps(args))),),
        SimpleNamespace(work_control=control),
        manifest_revision="contract",
    )[0]
    key = invocation.identity.operation_id
    repo = control.repository
    owner = control.current["id"]
    assert await repo.prepare_effect(
        control.lease, owner, key, "tool", invocation=invocation.durable_metadata()
    )
    assert await repo.admit_dispatch(control.lease, owner, key, charge=False)
    result = await control.tool_outcome(name, args, key, invocation=invocation)
    assert result.ok, result
    return key


async def recover(control, key, actions):
    result = json.loads(await WorkJournal(control.repository).effect_result(key))
    assert result["replay_forbidden"]
    operation_ids = {result.get("operation_id")}
    operation_ids.update(row["operation_id"] for row in result.get("operations", []))
    return {
        "action": result.get("action"),
        "error": result.get("error"),
        "replay_forbidden": result["replay_forbidden"],
        "original_operations_found": sum(action["id"] in operation_ids for action in actions),
    }


def commands(peer, action):
    return [item for item in peer.commands if item["action"] == action]


async def snapshot(bridge, parent, steer):
    row = await _row(bridge, parent)
    async with bridge.database.read_session() as reader:
        status = await reader.scalar(select(waits.c.status).where(waits.c.work_id == parent))
    cards = [item["source_key"] for item in await _mail(bridge, parent)]
    return {
        "parent_state": row["state"],
        "reason": row["reason"],
        "wait": status,
        "old_failure_cards": cards.count(f"control:{steer}"),
        "worker_results": sum(key.startswith("worker-result:") for key in cards),
    }


async def resume(bridge, device, p2, child, first):
    device.native_execution = "second-turn"
    resumed = await p2.tool_outcome(
        "manage_task", {"action": "resume", "id": child, "text": "New run"}, "p2-resume"
    )
    assert resumed.ok, resumed
    await settled(bridge)
    second = await _prompt(bridge, child, skip=[first.id])
    assert (await _row(bridge, child))["parent_work_id"] == p2.current["id"]
    assert first.session_id == second.session_id and first.run_id != second.run_id
    assert first.native_execution_id != second.native_execution_id
    return second


async def wait_for(control, run):
    waited = await control.tool_outcome("wait", {"for": [{"run": run}]}, "p2-wait")
    assert waited.ok, waited
    parent = control.current["id"]
    row = await control.repository.get(parent)
    await control.repository.transition(control.lease, parent, row["revision"], "waiting_external")


@pytest.mark.parametrize("case", ["known", "delayed"])
async def test_reparent(bridge, device, evidence, case):
    """D changes parents via #709. Give each prompt a different native turn."""
    facts = {}
    instance, session = await directory(bridge)
    async with accepted_work(bridge) as p1:
        child, first = await _delegate(bridge, p1, instance, session)
        args = {"mode": "steer", "id": child, "text": "Amend the first run"}
        if case == "delayed":
            device.hold.add("steer")
            sent = await p1.tool_outcome("message_task", args, "p1-steer")
            assert sent.ok, sent
        else:
            key = await missing_return(p1, "message_task", args)
        await settled(bridge)
        [steer] = commands(device, "steer")
        assert steer["arguments"]["operation_id"] == first.id
        original = await receipt(bridge, steer["id"])
        if case == "known":
            assert original["admitted"]
            facts["before_completion"] = await recover(p1, key, [steer])
        else:
            assert original is None and steer["id"] in device.held
        await device.event(first.id, "completed", {"status": "completed"})
        assert (await _accept_complete(p1))["state"] == "completed"
        assert (await _row(bridge, child))["parent_work_id"] == p1.current["id"]

    async with accepted_work(bridge) as p2:
        parent = p2.current["id"]
        if case == "known":
            facts["terminal_before_move"] = await recover(p1, key, [steer])
        second = await resume(bridge, device, p2, child, first)
        await wait_for(p2, child)
    facts["p2_waiting"] = await snapshot(bridge, parent, steer["id"])
    if case == "delayed":
        await device.answer(
            steer["id"], {"error": "turn_not_running", "executed": False, "pending": False}
        )
        await settled(bridge)
        facts["p1_steer_error"] = (await receipt(bridge, steer["id"]))["error"]
    else:
        facts["after_move"] = await recover(p1, key, [steer])
        facts["unchanged_device_receipt"] = await receipt(bridge, steer["id"]) == original
    facts["before_second_completion"] = await snapshot(bridge, parent, steer["id"])
    await device.event(second.id, "completed", {"status": "completed"})
    facts["wait_deliveries"] = await WorkWaitRepository(p2.repository).deliver_due()
    facts["after_second_completion"] = await snapshot(bridge, parent, steer["id"])
    facts["prompts"] = len(commands(device, "prompt"))
    facts["steers"] = len(commands(device, "steer"))
    facts["p1_state"] = (await _row(bridge, p1.current["id"]))["state"]
    facts["p1_failure_cards"] = sum(
        item["source_key"] == "control:" + steer["id"]
        for item in await _mail(bridge, p1.current["id"])
    )
    evidence[case] = facts


async def test_historical_run(bridge, device, evidence):
    instance, session = await directory(bridge)
    async with accepted_work(bridge) as p1:
        child, first = await _delegate(bridge, p1, instance, session)
        await device.event(first.id, "completed", {"status": "completed"})
        assert (await _accept_complete(p1))["state"] == "completed"
    async with accepted_work(bridge) as p2:
        parent = p2.current["id"]
        before = await p2.tool_outcome("wait", {"for": [{"run": first.run_id}]}, "old-before")
        assert not before.ok
        second = await resume(bridge, device, p2, child, first)
        await wait_for(p2, first.run_id)
    deliveries = await WorkWaitRepository(p2.repository).deliver_due()
    async with bridge.database.read_session() as reader:
        raw = await reader.scalar(select(waits.c.conditions_json).where(waits.c.work_id == parent))
    [condition] = json.loads(raw)
    assert condition["run_id"] == first.run_id
    evidence["historical"] = {
        "before_move_error": before.error_code,
        "after_move_wait_deliveries": deliveries,
        "requested_old_run": True,
        "matched_old_run": condition["matched"]["run_id"] == first.run_id,
        "new_run_still_pending": (await receipt(bridge, second.id))["pending"],
        "p2_state": (await _row(bridge, parent))["state"],
    }


async def test_nonparent(bridge, device, evidence):
    instance, session = await directory(bridge)
    async with accepted_work(bridge) as p1:
        child, first = await _delegate(bridge, p1, instance, session)
    async with accepted_work(bridge) as manager:
        key = await missing_return(
            manager, "message_task", {"mode": "steer", "id": child, "text": "Review"}
        )
        await settled(bridge)
        [steer] = commands(device, "steer")
        assert steer["arguments"]["operation_id"] == first.id
        assert (await _row(bridge, child))["parent_work_id"] == p1.current["id"]
        evidence["nonparent"] = {
            "device_admitted": (await receipt(bridge, steer["id"]))["admitted"],
            "another_work_recovery": await recover(manager, key, [steer]),
            "steers": len(commands(device, "steer")),
        }


async def test_release(bridge, device, evidence):
    instance, session = await directory(bridge)
    async with accepted_work(bridge) as parent:
        child, first = await _delegate(bridge, parent, instance, session)
        device.native_execution = "queued-turn"
        queued = await parent.tool_outcome("message_task", {"id": child, "text": "More"}, "extra")
        assert queued.ok
        await settled(bridge)
        key = await missing_return(parent, "manage_task", {"action": "release", "id": child})
        await settled(bridge)
        detaches = commands(device, "detach")
        targets = [item["arguments"]["operation_id"] for item in detaches]
        assert set(targets) == {first.id, queued.data["operation_id"]}
        answers = [await receipt(bridge, item["id"]) for item in detaches]
        evidence["release"] = {
            "detach_receipts_admitted": sum(answer["admitted"] for answer in answers),
            "distinct_targets": len(set(targets)),
            "parent_recovery": await recover(parent, key, detaches),
            "detaches": len(commands(device, "detach")),
            "cancels": len(commands(device, "cancel")),
        }


async def test_contested_session(bridge, device, evidence):
    instance, session = await directory(bridge)
    async with accepted_work(bridge) as p1:
        old, first = await _delegate(bridge, p1, instance, session)
        await device.event(first.id, "completed", {"status": "completed"})
        assert (await _accept_complete(p1))["state"] == "completed"
    args = {"goal": "Independent", "executor": {"agent": instance}, "session": session}
    async with accepted_work(bridge) as p2:
        device.native_execution = "other-turn"
        started = await p2.tool_outcome("start_subtask", args, "start-d2")
        assert started.ok, started
        await settled(bridge)
        live = started.data["id"]
        other = await _prompt(bridge, live)
        assert other.session_id == first.session_id and live != old
    async with accepted_work(bridge) as p3:
        device.hold.add("prompt")
        fresh = await p3.tool_outcome("start_subtask", args, "start-d3")
        await settled(bridge)
        assert not fresh.ok and not device.held
        command = {"action": "resume", "id": old, "text": "Resume the old target"}
        resumed = await p3.tool_outcome("manage_task", command, "resume-d1")
        await settled(bridge)
        [attempt] = device.held.values()
        assert attempt["session_id"] == device.native_session
        facts = {
            "fresh_start_error": fresh.error_code,
            "resume_ok": resumed.ok,
            "extra_prompt_received_no_device_answer": len(device.held),
            "d1_state": (await _row(bridge, old))["state"],
            "d2_state": (await _row(bridge, live))["state"],
        }
        cancel = await p3.tool_outcome("manage_task", {"action": "cancel", "id": old}, "stop-d1")
        assert cancel.ok
    await bridge.service.reconcile()

    async def cancel_seen():
        return bool(commands(device, "cancel"))

    await until(cancel_seen)
    await settled(bridge)
    [stop] = commands(device, "cancel")
    facts["cancel_targets_attempt"] = stop["arguments"]["operation_id"] == attempt["id"]
    facts["d2_still_pending"] = (await receipt(bridge, other.id))["pending"]
    facts["d2_after_cancel"] = (await _row(bridge, live))["state"]
    evidence["contested"] = facts
