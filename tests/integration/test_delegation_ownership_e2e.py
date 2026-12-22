"""Stable native execution ownership across handovers, retries and callback races.

Failure matrix before implementation, using the TLS test device and temporary SQLite:

Case    Original evidence                                    Required outcome
I26a    P1 steered D, T3 missing, P2 resumes D               P1 recovers the same operation
I26b    Another same-person Work controls D, T3 missing       Exact caller recovers its own call
I26c    P1 failure received during P2 wait                    P2 waits for its own result once
I26d    One release detaches two runs, T3 missing             Both originals, no duplicate writes
I26e    Interrupted release, D2 takes over before completion D1 never auto-denies D2's new wait
I26f    Complete release before or after D2 takeover         No stale holder, D2 direct questions
I26g    Re-enter an old release after D resumes              No detach or cancellation of new run
I26h    A new run starts before release's local close        Close only the released runs
I27a    Old D1 and fresh D3 contend with live D2              Same owner fact on both routes
I27b    P2 waits on a D1 run after #709                       Reading D1 never grants P2 that run
I27c    A delayed native follow-up of a former holder        No reactivation over a current owner
I15a    Outstanding native question, wait via concrete run   Neither run nor D can deadlock
I15b    D1 finished before D2 resumed in same tree            Existing wait keeps its original run
I17a    Native integer request id reused on a new turn       Previous answer does not answer it
I17c    Desktop and Main read one pending request at once    Only the first writer sends
I17d    The same race for a session's deny-only question     One deny on that session
I17e    A retryable refusal or a resolved native callback    Reopen only the refusal
I17f    Reused number on a different native connection       Two independent answers
I17g    An indexed check degenerates into a history scan     Seek the original question only
I17h    Release sees a previously answered session callback Skip that wait and settle later ones
I17i    Repeated callback has a new event after release     One deny; later waits still settled
I17b    A former holder reads a new holder's session wait    It cannot decide this new question
I26i    Release interrupted before the second target          One receipt, one unregistered target
I15c    D closed before wait, then starts again              Keep the original completion

Cross-check with the existing independent tests for replay, observed sessions,
offline/unknown results, cross-person control, live and terminal parent #709,
source retirement, unrelated jobs and native driver behavior. Record only stable
labels and facts in each artifact. No real model, credential or external device.
"""

import asyncio
import json
import os
from contextvars import Context
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import event, select
from tests.integration.test_delegation_resume_parent_e2e import _accept_complete, _prompt
from tests.integration.test_external_agent_bridge import (
    NativeComputer,
    accepted_work,
    directory,
    receipt,
    settled,
)
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_delegation import (
    _delegate,
    _followup_event,
    _inputs,
    _row,
    _start,
)
from tests.integration.test_external_agent_release_settlement import _responds
from tests.integration.test_external_agent_review_fixes import _card, _texts, _unowned
from tests.support.subagents_helpers import read_results

from yuki.capabilities.invocation import direct_invocations
from yuki.client_api.errors import ClientError
from yuki.client_api.works import ClientWorks
from yuki.domain.messages import ToolCall, ToolFunction
from yuki.external_agents.db_models import AgentOperationModel
from yuki.external_agents.delegation import Delegations, last_holder, release_in_effect
from yuki.runtime.work_journal import WorkJournal
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits


@pytest.fixture
def evidence(tmp_path, request):
    location = Path(os.environ.get("YUKI_DELEGATION_ARTIFACT_DIR", str(tmp_path)))
    location.mkdir(parents=True, exist_ok=True)
    facts = {}
    yield facts
    (location / f"{request.node.name}.json").write_text(
        json.dumps(facts, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )


@pytest.fixture
async def peer(bridge):
    device = await NativeComputer(bridge).start()
    try:
        yield device
    finally:
        await device.close()


def commands(peer, action):
    return [item for item in peer.commands if item["action"] == action]


async def dropped_return(control, tool, args, *, interrupted=False):
    """T1 + T2 + the domain operation, omitting T3 as in a lost tool return."""
    invocation = direct_invocations(
        (ToolCall("original", ToolFunction(tool, json.dumps(args))),),
        SimpleNamespace(work_control=control),
        manifest_revision="contract",
    )[0]
    key = invocation.identity.operation_id
    owner = control.current["id"]
    assert await control.repository.prepare_effect(
        control.lease, owner, key, "tool", invocation=invocation.durable_metadata()
    )
    assert await control.repository.admit_dispatch(control.lease, owner, key, charge=False)
    if interrupted:
        with pytest.raises(InterruptedError):
            await control.tool_outcome(tool, args, key, invocation=invocation)
        return key
    result = await control.tool_outcome(tool, args, key, invocation=invocation)
    assert result.ok, result
    return key


async def recover(control, key):
    result = json.loads(await WorkJournal(control.repository).effect_result(key))
    assert result["replay_forbidden"]
    return result


async def resume(bridge, peer, control, child, first):
    peer.native_execution = "new-turn"
    result = await control.tool_outcome(
        "manage_task", {"action": "resume", "id": child, "text": "Next task"}, "resume"
    )
    assert result.ok, result
    await settled(bridge)
    second = await _prompt(bridge, child, skip=[first.id])
    assert second.session_id == first.session_id and second.run_id != first.run_id
    return second


async def wait_on(control, child):
    result = await control.tool_outcome("wait", {"for": [{"run": child}]}, "wait-child")
    assert result.ok, result
    parent = control.current["id"]
    row = await control.repository.get(parent)
    await control.repository.transition(control.lease, parent, row["revision"], "waiting_external")


@pytest.mark.parametrize("delayed", [False, True])
async def test_receipt_follows_caller_not_current_parent(bridge, peer, evidence, delayed):
    instance, session = await directory(bridge)
    async with accepted_work(bridge) as p1:
        child, first = await _delegate(bridge, p1, instance, session)
        if delayed:
            peer.hold.add("steer")
        key = await dropped_return(
            p1, "message_task", {"id": child, "mode": "steer", "text": "Change old run"}
        )
        await settled(bridge)
        [steer] = commands(peer, "steer")
        assert steer["arguments"]["operation_id"] == first.id
        await peer.event(first.id, "completed", {"status": "completed"})
        await read_results(p1.repository, p1.lease, p1.current["id"])
        assert (await _accept_complete(p1))["state"] == "completed"
        if not delayed:
            assert (await recover(p1, key))["operation_id"] == steer["id"]
    async with accepted_work(bridge) as p2:
        second = await resume(bridge, peer, p2, child, first)
        parent = p2.current["id"]
        assert (await _row(bridge, child))["parent_work_id"] == parent
        old_wait = await p2.tool_outcome("wait", {"for": [{"run": first.run_id}]}, "old")
        await wait_on(p2, child)
    if delayed:
        await peer.answer(
            steer["id"], {"error": "turn_not_running", "pending": False, "executed": False}
        )
        await settled(bridge)
    result = await recover(p1, key)
    async with bridge.database.read_session() as reader:
        status = await reader.scalar(
            select(waits.c.status).where(waits.c.work_id == parent).order_by(waits.c.created.desc())
        )
    evidence.update(
        old_wait=old_wait.error_code,
        old_operation_recovered=result.get("operation_id") == steer["id"],
        recovered_error=result.get("error"),
        current_wait=status,
        current_state=(await _row(bridge, parent))["state"],
        old_errors_in_new_mailbox=sum(
            item["source_key"] == "control:" + steer["id"] for item in await _inputs(bridge, parent)
        ),
    )
    await peer.event(second.id, "completed", {"status": "completed"})
    evidence["deliveries"] = await WorkWaitRepository(p2.repository).deliver_due()
    assert evidence["current_wait"] == "active"
    assert evidence["current_state"] == "waiting_external"
    assert evidence["old_errors_in_new_mailbox"] == 0 and evidence["deliveries"] == 1
    assert evidence["old_operation_recovered"]
    assert evidence["recovered_error"] == ("turn_not_running" if delayed else None)
    assert old_wait.error_code == "waiting_requires_owned_execution"
    assert len(commands(peer, "steer")) == 1


async def test_recover_another_works_control(bridge, peer, evidence):
    instance, session = await directory(bridge)
    async with accepted_work(bridge) as p1:
        child, _ = await _delegate(bridge, p1, instance, session)
    async with accepted_work(bridge) as manager:
        key = await dropped_return(
            manager, "message_task", {"id": child, "mode": "steer", "text": "Clarify"}
        )
        await settled(bridge)
        [steer] = commands(peer, "steer")
        assert (await _row(bridge, child))["parent_work_id"] == p1.current["id"]
        result = await recover(manager, key)
        evidence.update(recovered=result.get("operation_id") == steer["id"])
        assert evidence["recovered"] and result["admitted"]


async def finished_pair(bridge, peer, instance, session):
    async with accepted_work(bridge) as p1:
        child, first = await _delegate(bridge, p1, instance, session)
        await peer.event(first.id, "completed", {"status": "completed"})
        second = await resume(bridge, peer, p1, child, first)
        await peer.event(second.id, "completed", {"status": "completed"})
        await read_results(p1.repository, p1.lease, p1.current["id"])
        assert (await _accept_complete(p1))["state"] == "completed"
        return child, {first.id, second.id}


@pytest.mark.parametrize("order", ["before", "between", "after"])
async def test_release_does_not_take_back_a_session(bridge, peer, evidence, order, monkeypatch):
    instance, session = await directory(bridge)
    old, targets = await finished_pair(bridge, peer, instance, session)
    async with accepted_work(bridge) as p2:
        args = {"action": "release", "id": old}
        if order == "between":
            original = bridge.service.execute
            seen = []

            async def stop(args, *rest, **kwargs):
                if args["action"] == "detach":
                    seen.append(args["operation_id"])
                    if len(seen) == 2:
                        raise InterruptedError("second detach")
                return await original(args, *rest, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(bridge.service, "execute", stop)
                key = await dropped_return(p2, "manage_task", args, interrupted=True)
            await settled(bridge)
            partial = await recover(p2, key)
            evidence["partial"] = [len(partial["operations"]), len(partial["undispatched"])]
            assert evidence["partial"] == [1, 1]
            assert partial["undispatched"] == [seen[-1]]
        if order == "after":
            key = await dropped_return(p2, "manage_task", args)
            await settled(bridge)
        peer.native_execution = "d2-turn"
        live, _ = await _delegate(bridge, p2, instance, session, key="take-over")
        if order != "after":
            retry = key if order == "between" else "give-back"
            assert (await p2.tool_outcome("manage_task", args, retry)).ok
            await settled(bridge)
        detaches = commands(peer, "detach")
        assert len(detaches) == 2 and {d["arguments"]["operation_id"] for d in detaches} == targets
        if order == "after":
            result = await recover(p2, key)
            evidence["recovered"] = len(result.get("operations", []))
            assert {d["operation_id"] for d in result.get("operations", [])} == {
                d["id"] for d in detaches
            }
        async with bridge.database.read_session() as reader:
            evidence.update(
                released=await release_in_effect(reader, session) is not None,
                last_is_current=await last_holder(reader, session) == live,
                active=await Delegations.session_owner(reader, session) == live,
            )
        await _unowned(peer, "after-takeover")
        await settled(bridge)
        evidence["automatic_denials"] = len(_responds(peer))
        assert evidence["active"] and evidence["last_is_current"] and not evidence["released"]
        assert not _responds(peer)
        [question] = (await _card(bridge, live))["pending"]
        refused = await p2.tool_outcome(
            "message_task",
            {"id": old, "reply_to": question["permission_id"], "answer": "deny"},
            "old-owner",
        )
        evidence["stale_holder"] = refused.error_code
        assert refused.error_code == "external_agent_question_not_found"
        assert (await _card(bridge, old))["pending"] == []
        assert sum("deny_only" in t for t in _texts(await _inputs(bridge, p2.current["id"]))) == 1


async def test_replayed_release_leaves_a_new_run_alone(bridge, peer, evidence):
    instance, session = await directory(bridge)
    async with accepted_work(bridge) as control:
        child, first = await _delegate(bridge, control, instance, session)
        await peer.event(first.id, "completed", {"status": "completed"})
        args = {"action": "release", "id": child}
        assert (await control.tool_outcome("manage_task", args, "old-release")).ok
        await settled(bridge)
        new = await resume(bridge, peer, control, child, first)
        assert (await control.tool_outcome("manage_task", args, "old-release")).ok
        await settled(bridge)
        evidence.update(
            sent=len(commands(peer, "detach")), state=(await _row(bridge, child))["state"]
        )
        assert evidence == {"sent": 1, "state": "waiting_external"}
        assert (await receipt(bridge, new.id))["pending"]


async def test_reopen_before_release_finishes(bridge, peer, evidence, monkeypatch):
    instance, session = await directory(bridge)
    async with accepted_work(bridge) as control:
        child, first = await _delegate(bridge, control, instance, session)
        await peer.event(first.id, "completed", {"status": "completed"})
        original = bridge.service.release

        async def reopen(*args, **kwargs):
            released = await original(*args, **kwargs)
            await resume(bridge, peer, control, child, first)
            return released

        monkeypatch.setattr(bridge.service, "release", reopen)
        assert (
            await control.tool_outcome(
                "manage_task", {"action": "release", "id": child}, "give-back"
            )
        ).ok
        await settled(bridge)
        evidence.update(
            sent=len(commands(peer, "detach")), state=(await _row(bridge, child))["state"]
        )
        assert evidence == {"sent": 1, "state": "waiting_external"}


@pytest.mark.parametrize("action", ["resume", "followup"])
async def test_old_holder_cannot_take_over_live_session(bridge, peer, evidence, action):
    instance, session = await directory(bridge)
    async with accepted_work(bridge) as parent:
        old, first = await _delegate(bridge, parent, instance, session)
        await peer.event(first.id, "completed", {"status": "completed"})
        peer.native_execution = "d2-turn"
        live, _ = await _delegate(bridge, parent, instance, session, key="take-over")
        refused = await _start(parent, "d3", executor={"agent": instance}, session=session)
        assert refused.error_code == "conflict"
        if action == "resume":
            attempt = await parent.tool_outcome(
                "manage_task", {"action": "resume", "id": old, "text": "Late"}, "late"
            )
            evidence["error"] = attempt.error_code
            assert attempt.error_code == "conflict"
        else:
            await _followup_event(peer, first.id, "late", "progress", {"pending": True})
        await settled(bridge)
        evidence.update(
            old=(await _row(bridge, old))["state"],
            current=(await _row(bridge, live))["state"],
            sent=len(commands(peer, "prompt")),
        )
        assert evidence["old"] == "completed"
        assert evidence["current"] == "waiting_external" and evidence["sent"] == 2


@pytest.mark.parametrize("already_complete", [False, True])
async def test_registered_wait_survives_prompt_reuse(bridge, peer, evidence, already_complete):
    instance, session = await directory(bridge)
    async with accepted_work(bridge) as parent:
        child, first = await _delegate(bridge, parent, instance, session)
        if already_complete:
            await peer.event(first.id, "completed", {"status": "completed"})
        await wait_on(parent, child)
    if not already_complete:
        await peer.event(first.id, "completed", {"status": "completed"})
    async with accepted_work(bridge) as other:
        second = await resume(bridge, peer, other, child, first)
        assert (await _row(bridge, child))["parent_work_id"] == parent.current["id"]
    evidence.update(
        delivered=await WorkWaitRepository(parent.repository).deliver_due(),
        new_pending=(await receipt(bridge, second.id))["pending"],
    )
    assert evidence == {"delivered": 1, "new_pending": True}


async def test_reused_request_number_is_new_work(bridge, peer, evidence):
    instance, session = await directory(bridge)
    async with accepted_work(bridge) as control:
        child, first = await _delegate(bridge, control, instance, session)
        pending = []
        current = first
        for turn in ("first", "second"):
            await peer.event(
                current.id,
                "permission",
                {"native_request_id": 5, "connection_id": turn, "tool": turn},
            )
            card = await _card(bridge, child)
            pending.append([r["tool"] for r in card["pending"]])
            evidence["pending"] = pending
            assert pending[-1] == [turn]
            result = await control.tool_outcome(
                "message_task",
                {"id": child, "reply_to": card["pending"][0]["permission_id"], "answer": "deny"},
                f"deny-{turn}",
            )
            assert result.ok, result
            await settled(bridge)
            if turn == "first":
                await peer.event(current.id, "completed", {"status": "completed"})
                current = await resume(bridge, peer, control, child, first)
        assert len(_responds(peer)) == 2
        async with bridge.database.read_session() as reader:
            answers = list(
                await reader.scalars(
                    select(AgentOperationModel).where(AgentOperationModel.action == "respond")
                )
            )
        evidence["answered"] = len(answers)
        assert len(answers) == 2


@pytest.mark.parametrize("first", ["desktop", "main"])
@pytest.mark.parametrize("scope", ["owned", "unowned"])
async def test_two_answers_cross_the_same_pending_read(
    bridge, peer, monkeypatch, evidence, first, scope
):
    instance, session = await directory(bridge)
    async with accepted_work(bridge) as control:
        child, op = await _delegate(bridge, control, instance, session)
        if scope == "unowned":
            await peer.event(op.id, "completed", {"status": "completed"})
            await settled(bridge)
            await _unowned(peer, "one-wait")
        else:
            await peer.event(op.id, "permission", {"native_request_id": 19, "tool": "Fixture"})
        (card,) = (await _card(bridge, child))["pending"]
        question = card["permission_id"]
        principal = await bridge.chat.authenticate(bridge.chat_device["token"])
        client = ClientWorks(bridge.chat, {}, external_agents=bridge.service)
        prepare = bridge.service.repository.prepare
        both_read = asyncio.Barrier(2)
        written = asyncio.Event()
        probes = []

        def capture(_conn, _cursor, statement, parameters, _context, _many):
            if (
                statement.startswith("SELECT")
                and "$.arguments.native_request_id" in statement
                and "request_resolved" in parameters
            ):
                probes.append((statement, parameters))

        async def contested(**kwargs):
            if kwargs["action"] == "respond":
                await asyncio.wait_for(both_read.wait(), 5)
                actor = "desktop" if kwargs["identity"].startswith("client-answer:") else "main"
                if actor != first:
                    await asyncio.wait_for(written.wait(), 5)
            result = await prepare(**kwargs)
            written.set()
            return result

        async def desktop():
            try:
                receipt = await client.answer(
                    principal, child, question, str(uuid4()), "deny", None
                )
            except ClientError as exc:
                return exc.code
            assert receipt["permission_id"] == question
            return "accepted"

        async def main():
            answer = await control.tool_outcome(
                "message_task", {"id": child, "reply_to": question, "answer": "deny"}, "main"
            )
            return "accepted" if answer.ok else answer.error_code

        monkeypatch.setattr(bridge.service.repository, "prepare", contested)
        engine = bridge.database.engine.sync_engine
        event.listen(engine, "before_cursor_execute", capture)
        try:
            # The Desktop client has no ambient Work. Both paths reach the real
            # registration boundary before either caller writes.
            desktop_status, main_status = await asyncio.gather(
                asyncio.create_task(desktop(), context=Context()), main()
            )
        finally:
            event.remove(engine, "before_cursor_execute", capture)
        await settled(bridge)
        states = {"desktop": desktop_status, "main": main_status}
        evidence.update(states=states, dispatches=len(_responds(peer)))
        assert states[first] == "accepted"
        assert sorted(states.values()) == ["accepted", "request_already_answered"]
        assert len(_responds(peer)) == 1
        async with bridge.database.engine.connect() as connection:
            plans = [
                row[3]
                for statement, parameters in probes
                for row in await connection.exec_driver_sql(
                    "EXPLAIN QUERY PLAN " + statement, parameters
                )
            ]
        # SQLite can prefer the session index on tiny fixtures. Record the
        # exact plan, requiring indexed lookups without pinning its planner.
        evidence["answer_seek"] = plans
        assert plans and all("SEARCH external_agent_operations USING" in p for p in plans)


@pytest.mark.parametrize("answered_by", ["main", "release"])
async def test_an_existing_deny_does_not_block_other_released_waits(
    bridge, peer, evidence, answered_by
):
    instance, session = await directory(bridge)
    async with accepted_work(bridge) as control:
        child, _ = await _delegate(bridge, control, instance, session)
        if answered_by == "main":
            await _unowned(peer, "first")
            (card,) = (await _card(bridge, child))["pending"]
            deny = await control.tool_outcome(
                "message_task",
                {"id": child, "reply_to": card["permission_id"], "answer": "deny"},
                "first-deny",
            )
            assert deny.ok, deny
            await settled(bridge)
        release = await control.tool_outcome(
            "manage_task", {"action": "release", "id": child}, "release"
        )
        assert release.ok, release
        await settled(bridge)
        if answered_by == "release":
            await _unowned(peer, "first")
            await settled(bridge)
            # Original callback under a new event, including the same connection.
            await _unowned(peer, "first")
            await settled(bridge)
        await _unowned(peer, "second")
        await settled(bridge)
        evidence["answered"] = [item["arguments"]["native_request_id"] for item in _responds(peer)]
        assert evidence["answered"] == ["first", "second"]


@pytest.mark.parametrize("error", ["request_resolved", "not_submitted"])
async def test_only_receipts_that_consumed_a_question_close_it(
    bridge, peer, monkeypatch, evidence, error
):
    instance, session = await directory(bridge)
    async with accepted_work(bridge) as control:
        child, op = await _delegate(bridge, control, instance, session)
        reply = peer.reply

        async def refuse(message, result, **kwargs):
            if message["action"] == "respond" and len(_responds(peer)) == 1:
                return await reply(message, result, error={"code": error})
            return await reply(message, result, **kwargs)

        monkeypatch.setattr(peer, "reply", refuse)
        for index, connection in enumerate(("first", "second")):
            await peer.event(
                op.id,
                "permission",
                {
                    "native_request_id": 3,
                    "connection_id": connection,
                    "tool": "Fixture",
                },
            )
            (card,) = (await _card(bridge, child))["pending"]
            args = {"id": child, "reply_to": card["permission_id"], "answer": "deny"}
            receipt = await control.tool_outcome("message_task", args, f"answer-{index}")
            assert receipt.ok
            await settled(bridge)
            if not index:
                again = await control.tool_outcome("message_task", args, "retry")
                assert again.ok == (error == "not_submitted")
                await settled(bridge)
        evidence.update(first_receipt=error, dispatches=len(_responds(peer)))
        assert len(_responds(peer)) == 2 + int(error == "not_submitted")


async def test_run_id_cannot_wait_on_its_own_request(bridge, peer, evidence):
    instance, session = await directory(bridge)
    async with accepted_work(bridge) as parent:
        child, first = await _delegate(bridge, parent, instance, session)
        await peer.event(first.id, "permission", {"native_request_id": 7, "tool": "Read"})
        for name, target in (("record", child), ("run", first.run_id)):
            result = await parent.tool_outcome("wait", {"for": [{"run": target}]}, name)
            evidence[name] = result.error_code
        assert set(evidence.values()) == {"run_waiting_for_you"}
