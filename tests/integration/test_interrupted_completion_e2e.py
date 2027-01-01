"""Original batch vs. later decision, including a cold SQLite restart.

See docs/history/2026-12/phase1-runtime.md for the failure cases. We inject
the competing input's disposition exactly between dispatch and settlement.
Real ingress, Work, journal, provider adapters and simulated OneBot.
"""

import json
from pathlib import Path

import pytest
from sqlalchemy import update
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration import test_send_end_turn_e2e as chat
from tests.integration.test_work_seen_inputs_e2e import GOAL, Room
from tests.integration.test_work_wake_rule_e2e import _calls
from tests.support.provider_wire import wire_calls_and_results
from tests.unit.test_history_dispatch_ownership import retry_due_now

from yuki.llm.base import LLMUnavailableError
from yuki.persistence.models import ChatEventModel
from yuki.runtime.foreground import resolve_event
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_journal import JournalUnavailable
from yuki.runtime.work_schema_v1 import effects, journal
from yuki.runtime.work_session import WorkSession
from yuki.services.invocation_service import InvocationService

OUT = Path("test-results/interrupted-completion")


def _write(case, **facts):
    OUT.mkdir(exist_ok=True, parents=True)
    (OUT / f"{case}.json").write_text(json.dumps(facts, indent=2) + "\n")


@pytest.mark.parametrize("order", ["send_first", "finish_first"])
@pytest.mark.parametrize(
    "cut", ["live", "keep", "silent", "receipts", "paired", "edit", "partial", "fault"]
)
async def test_reconsider_only_interrupted_batch(database, tmp_path, monkeypatch, order, cut):
    send = ("send", {"text": "stale answer"}, "send")
    finish = ("manage_task", {"action": "finish", "result": "obsolete"}, "finish")
    correction = "Do not send a message" if cut == "silent" else "Another instruction"
    restarted = cut in {"partial", "receipts", "paired", "edit"}
    visible = []

    def respond(request):
        match len(provider.entered):
            case 1:
                return scene._call("manage_task", {"action": "start", "goal": "Review"}, "open")
            case 2:
                return _calls(send, finish) if order == "send_first" else _calls(finish, send)
            case 3:
                visible.append(scene._plain(request))
                decide = ("manage_task", {"action": "finish", "result": "revised"}, "revised")
                if cut == "silent":
                    return _calls(decide)
                return _calls(("send", {"text": "updated answer"}, "report"), decide)
            case _:
                return "unexpected request"

    provider = scene.ScriptedProvider(respond, pauses={2})
    room = await Room.open(database, tmp_path, provider)
    save = WorkSession.save
    keys = {}
    seen = []

    async def transfer(session):
        # The original Work no longer owns B by the time its decision settles.
        if cut not in {"keep", "silent"}:
            async with database.immediate_session() as writer:
                assert await resolve_event(
                    writer, session.control.current["id"], room.events[correction], "transferred"
                )

    async def checkpoint(session, phase, *args, **kwargs):
        if phase == "response" and len(provider.entered) == 2:
            keys.update({name: session.call_key(name) for name in ("send", "finish")})
        if phase != "paired" or len(provider.entered) != 2 or seen:
            return await save(session, phase, *args, **kwargs)
        seen.append(phase)
        await transfer(session)
        if cut == "fault":
            raise JournalUnavailable("work_journal_unavailable")
        if cut in {"receipts", "edit"}:
            raise LLMUnavailableError("before pairing")
        await save(session, phase, *args, **kwargs)
        if cut == "paired":
            raise LLMUnavailableError("after pairing")

    monkeypatch.setattr(WorkSession, "save", checkpoint)
    if cut == "partial":
        invoke = InvocationService.invoke

        async def interrupt(service, invocation, *args, **kwargs):
            if invocation.call.id == ("finish" if order == "send_first" else "send"):
                if order == "send_first":
                    await transfer(invocation.context.runtime.work_control.session)
                raise LLMUnavailableError("between calls")
            return await invoke(service, invocation, *args, **kwargs)

        monkeypatch.setattr(InvocationService, "invoke", interrupt)
    await room.start(correction)
    monkeypatch.setattr(WorkSession, "save", save)
    if cut == "partial":
        monkeypatch.setattr(InvocationService, "invoke", invoke)
    (before,) = await scene._rows(database, journal)
    if restarted:
        assert before["phase"] == ("paired" if cut == "paired" else "response")
    if cut == "edit":
        async with database.immediate_session() as writer:
            await writer.execute(
                update(ChatEventModel)
                .where(ChatEventModel.id == room.events[GOAL])
                .values(content="Review with correction")
            )
    if restarted:
        await room.restart()
        await retry_due_now(room.db)
    try:
        await room.drain()
        (root,) = await room.roots()
        (budget,) = await scene._rows(room.db, budgets)
        receipts = {
            row["effect_key"]: json.loads(row["receipt_json"])["outcome"]
            for row in await scene._rows(room.db, effects, effects.c.effect_key.in_(keys.values()))
        }
        outgoing = scene._private_sends(room.env)
        result = json.loads(root["checkpoint_json"]).get("sync_result")
        _write(
            f"{order}-{cut}",
            keys=keys,
            receipts=receipts,
            before=before["phase"],
            dispositions=await room.records(),
            requests=budget["models"],
            state=root["state"],
            result=result,
            outgoing=outgoing,
        )
        assert receipts[keys["send"]]["error_code"] == "new_input_before_execution"
        assert receipts[keys["send"]]["executed"] is False
        if cut == "fault":
            assert root["state"] == "failed" and root["reason"] == "work_journal_unavailable"
            assert result is None and not outgoing and len(provider.entered) == 2
            return
        assert root["state"] == "completed" and result == "revised"
        assert len(visible) == 1 and (cut not in {"keep", "silent"} or correction in visible[0])
        assert len(provider.entered) == budget["models"] == 3
        assert len(outgoing) == (0 if cut == "silent" else 1)
        assert not outgoing or "updated answer" in str(outgoing)
    finally:
        if restarted:
            await room.db.close()


@chat.dialects
async def test_partial_delivery_visible_to_work(database, tmp_path, monkeypatch, vendor, protocol):
    """The next real model request and explicit local lookup must agree on all segments."""
    monkeypatch.setattr(chat, "OUT", OUT)
    send = ("send", {"text": "first\nlost\nnever"}, "split")

    def inspect(payload):
        _, pairs = wire_calls_and_results(payload, protocol)
        sent = json.loads(dict(pairs)["split"])
        return [("read_chat", {"target": {"operation_id": sent["operation_id"]}}, "lookup")]

    finish = ("manage_task", {"action": "finish", "result": "reviewed"}, "finish")
    report, wire = await chat._run(
        database, tmp_path, vendor, protocol, "partial", [[chat.READ], [send], inspect, [finish]]
    )
    _, pairs = wire_calls_and_results(wire[-1], protocol)
    receipts = dict(pairs)
    sent = json.loads(receipts["split"])
    receipt = json.loads(receipts["lookup"])["receipt"]
    _write(protocol, observed=sent, lookup=receipt, physical=report["physical"])
    assert report["physical"] == ["first", "lost"] and report["work"] == ["completed"]
    assert sent["status"] == receipt["receipt_status"] == "unknown"
    assert sent["operation_id"] == receipt["operation_id"]
    assert sent["parts"] == receipt["parts"]
    assert [item["status"] for item in sent["parts"]] == ["succeeded", "unknown", "not_sent"]


@pytest.mark.parametrize("after_send", [True, False], ids=["confirmed", "undispatched"])
async def test_recover_paid_finish_without_interruption(
    database, tmp_path, monkeypatch, after_send
):
    """A recoverable shutdown is not a new instruction. Do not buy a replacement finish."""

    def respond(request):
        if len(provider.entered) == 1:
            return scene._call("read_chat", {"limit": 1}, "open")
        if len(provider.entered) == 2:
            return _calls(
                ("manage_task", {"action": "finish", "result": "accepted"}, "finish"),
                ("send", {"text": "original report"}, "report"),
            )
        return "unexpected request"

    provider = scene.ScriptedProvider(respond)
    room = await Room.open(database, tmp_path, provider)
    invoke = InvocationService.invoke

    async def interrupt(service, invocation, *args, **kwargs):
        if invocation.call.id == "report":
            if after_send:
                await invoke(service, invocation, *args, **kwargs)
            raise LLMUnavailableError("shutdown while pairing finish and report")
        return await invoke(service, invocation, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(InvocationService, "invoke", interrupt)
        await room.say(GOAL)

    (record,) = await scene._rows(database, journal)
    assert record["phase"] == "response"
    assert len(scene._private_sends(room.env)) == int(after_send)
    await room.restart()
    try:
        await retry_due_now(room.db)
        await room.drain()
        (root,) = await room.roots()
        result = json.loads(root["checkpoint_json"]).get("sync_result")
        outgoing = scene._private_sends(room.env)
        _write(
            f"resume-{after_send}", result=result, requests=len(provider.entered), outgoing=outgoing
        )
        assert root["state"] == "completed" and result == "accepted"
        assert len(outgoing) == 1 and len(provider.entered) == root["model_requests"] == 2
    finally:
        await room.db.close()
