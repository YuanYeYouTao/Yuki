"""Recover the rest of one paid [temporary send, finish] batch.

Failure cases fixed before the replay:
* The aside is already delivered when execution stops before finish. The
  restarted host sends it again or attributes it to the original request.
* It skips the pending finish, changes its identity, buys a replacement
  response, or queues another activation just to finish.
* Only explicitly named roots or private messages preserve the decision.
* A refused send is paired before a restart. Answering the aside on recovery
  loses the original request, or an earlier adoption hides the later refusal.
  A source edit invalidates the old model input but cannot undo the refusal.

Run pytest -q tests/integration/test_foreground_finish_recovery_e2e.py.
Each case writes the original keys, receipts and request counts under
test-results/foreground-finish-recovery/. No network provider is used.
"""

import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import update
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration import test_work_foreground_e2e as foreground
from tests.integration.test_work_wake_rule_e2e import _calls
from tests.unit.test_history_dispatch_ownership import retry_due_now

from yuki.llm.base import LLMUnavailableError
from yuki.persistence.database import Database
from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_reply_receipts import temporary_answers
from yuki.runtime.work_schema_v1 import effects, inputs, journal, work
from yuki.runtime.work_session import WorkSession


def _write(case, **facts):
    folder = Path("test-results/foreground-finish-recovery")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{case}.json").write_text(json.dumps(facts, indent=2) + "\n", encoding="utf-8")


@pytest.mark.parametrize("scope", ["private", "group"])
@pytest.mark.parametrize("named", [True, False], ids=["named", "unnamed"])
async def test_recover_finish_after_temporary_answer(database, tmp_path, monkeypatch, scope, named):
    inbound = scene._private if scope == "private" else scene._group
    decision = {"action": "finish", "result": "A reviewed"}

    def respond(request):
        match len(provider.entered):
            case 1 if named:
                return scene._call("manage_task", {"action": "start", "goal": "Review A"}, "start")
            case 1:
                return scene._call("read_chat", {"limit": 2}, "lookup")
            case 2:
                return scene._call("read_chat", {"limit": 1}, "check")
            case 3:
                return _calls(
                    ("send", {"text": foreground.ANSWER, "reply_to": event}, "answer"),
                    ("manage_task", decision, "finish"),
                )
            case _:
                return "unexpected extra request"

    provider = scene.ScriptedProvider(respond, pauses={2})
    env, harness, chat, settings = await scene._private_scene(
        database, tmp_path, provider, conversation_auto_reply_enabled=False
    )
    runner = chat.runtime.runner
    execute = runner._execute_control_call
    keys = {}

    async def interrupt(call, tools, runtime, declared_names, key, invocation):
        if call.id == "finish":
            keys["answer"] = runtime.work_control.session.call_key("answer")
            keys["finish"] = key
            raise LLMUnavailableError("after the temporary send, before finish")
        return await execute(call, tools, runtime, declared_names, key, invocation)

    monkeypatch.setattr(runner, "_execute_control_call", interrupt)
    handle = harness.processor.handle
    first = asyncio.create_task(handle(inbound(env, "Review A", "A"), MemorySender()))
    try:
        await provider.wait(2)
        aside = await handle(inbound(env, foreground.B, "B"), MemorySender())
        event = await scene._event_id(database, "B")
        assert aside.reason == "work_input_queued"
    finally:
        provider.release[2].set()
        await asyncio.wait_for(first, 10)

    async def snapshot(db):
        (root,) = await scene._rows(db, work)
        (record,) = await scene._rows(db, journal)
        (item,) = await scene._rows(db, inputs, inputs.c.event_id == event)
        (budget,) = await scene._rows(db, budgets)
        receipts = await scene._rows(db, effects, effects.c.effect_key.in_(keys.values()))
        async with db.read_session() as reader:
            answers = await temporary_answers(reader, [root["id"]])
        assert root["id"] == item["work_id"] == record["work_id"] == budget["root_id"]
        assert bool(root["goal"]) == named
        assert item["effect_key"] == keys["answer"] and item["disposition"] == "answered"
        assert all(row["work_id"] == root["id"] for row in receipts)
        assert len(provider.entered) == root["model_requests"] == budget["models"]
        return {
            "id": root["id"],
            "state": root["state"],
            "result": json.loads(root["checkpoint_json"]).get("sync_result"),
            "phase": record["phase"],
            "chain": record["chain_id"],
            "requests": len(provider.entered),
            "outbound": foreground._outbound(env),
            "answers": answers,
            "receipts": {row["effect_key"]: row["state"] for row in receipts},
        }

    before = await snapshot(database)
    assert before["phase"] == "response" and before["result"] is None
    assert before["receipts"] == {keys["answer"]: "accepted"}
    assert list(before["answers"].values()) == [event] and before["outbound"] == 1
    await database.close()
    reopened = Database(database.url)
    try:
        new, router = foreground._reopen(reopened, settings, provider, env)
        await retry_due_now(reopened)
        await foreground._drain(reopened, new, router)
        after = await snapshot(reopened)
    finally:
        await reopened.close()
    _write(f"{scope}-{'named' if named else 'unnamed'}", keys=keys, before=before, after=after)
    assert after == {
        **before,
        "state": "completed",
        "result": decision["result"],
        "phase": "paired",
        "receipts": {keys["answer"]: "accepted", keys["finish"]: "accepted"},
    }


@pytest.mark.parametrize("case", ["adopt", "restart", "edit"])
async def test_interrupted_send_survives_aside(database, tmp_path, monkeypatch, case):
    """Either restart at the paired refusal or adopt an earlier correction first."""
    call = scene._call
    restart = case != "adopt"
    cutoff = 2 if restart else 4

    def respond(request):
        step = len(provider.entered)
        if step == 1 or (step == 2 and not restart):
            return call("read_chat", {"limit": step}, f"lookup-{step}")
        if step < cutoff:
            return call("manage_task", {"action": "update", "event_id": change}, "adopt")
        if step == cutoff:
            return call("send", {"text": "stale"}, "stale")
        if step == cutoff + 1:
            return call("send", {"reply_to": aside, "text": foreground.ANSWER}, "answer")
        if step == cutoff + 3:
            return call("send", {"text": "original result"}, "fresh")
        return "done"

    provider = scene.ScriptedProvider(respond, pauses={2, cutoff})
    env, harness, _, settings = await scene._private_scene(database, tmp_path, provider)
    save = WorkSession.save

    async def stop(session, phase, *args, **kwargs):
        await save(session, phase, *args, **kwargs)
        if phase == "paired" and len(provider.entered) == cutoff:
            raise LLMUnavailableError("paired refusal before reading the aside")

    if restart:
        monkeypatch.setattr(WorkSession, "save", stop)

    async def receive(text, key):
        return await harness.processor.handle(scene._private(env, text, key), MemorySender())

    first = asyncio.create_task(receive("Send me the result", "A"))
    try:
        if not restart:
            await provider.wait(2)
            await receive("In English, please", "change")
            change = await scene._event_id(database, "change")
            provider.release[2].set()
        await provider.wait(cutoff)
        await receive(foreground.B, "aside")
        aside = await scene._event_id(database, "aside")
    finally:
        for gate in provider.release.values():
            gate.set()
        await asyncio.wait_for(first, 10)

    (root,) = await scene._rows(database, work)
    assert root["goal"] == ""
    if restart:
        (record,) = await scene._rows(database, journal)
        assert record["phase"] == "paired" and foreground._outbound(env) == 0
        if case == "edit":
            source = await scene._event_id(database, "A")
            async with database.immediate_session() as writer:
                await writer.execute(
                    update(ChatEventModel)
                    .where(ChatEventModel.id == source)
                    .values(content="Send me the result in English")
                )
    else:
        (prior,) = await scene._rows(database, inputs, inputs.c.event_id == change)
        assert prior["disposition"] == "adopted"
        assert foreground._outbound(env) == 1
    await database.close()
    reopened = Database(database.url)
    try:
        new, router = foreground._reopen(reopened, settings, provider, env)
        if restart:
            await retry_due_now(reopened)
        await foreground._drain(reopened, new, router)
        (after,) = await scene._rows(reopened, work)
        (mail,) = await scene._rows(reopened, inputs, inputs.c.event_id == aside)
    finally:
        await reopened.close()
    sent = scene._private_sends(env)
    _write(f"blocked-{case}", sends=sent, state=after["state"], requests=len(provider.entered))
    assert after["id"] == root["id"] == mail["work_id"]
    assert after["state"] == "completed" and mail["disposition"] == "answered"
    assert len(sent) == 2 and "original result" in str(sent) and "stale" not in str(sent)
