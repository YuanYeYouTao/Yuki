"""Foreground continuity through the real processor, SQLite, Main, Social and scheduler.

Failure cases specified before implementation, I01/I02/I05/I23/I28:

* An ordinary B wins before validation, between validation and the Host commit,
  after that commit but before control.current publication, or while A is
  published but the first call is still unsent. A stale write escapes. The
  competing Main deadlocks with A or B is answered twice. The opposite order
  erases a call which has already completed. Compare private and direct group.
* A direct correction cannot change A. Conversely an unrelated answer or a
  deliberate no-reply final completes A, strands A, or causes repeated wakes.
  A source already adopted by A is salvaged again upon cancellation.
* Only A is cancelled before B's admission (including ingress cancellation),
  while B is ready, staged, consumed after a directory lookup, or already
  answered. Reopening the scheduler and redelivery may lose B, recreate A,
  misattribute the new root, use A's authority or duplicate the answer.
* A withdrawn or invalidated B, a delivery with unknown result, and an
  observation from the same member can be mistaken for independent work.
  Compare unmentioned group speech with and without an active A.
* Duplicate maintenance and the still-live ingress race to claim the same
  original event. Historical ownership and paid counters must survive.
  A later user request cannot inherit unknown earlier effects.
* Withdrawing only B during the paid response that answers it still dispatches
  an implicit answer or explicitly anchored reply. Refusing B's dispatch must
  not prevent the original A from continuing with a subsequent response.
* A tool-only exchange receives and answers B, then pays for another Main
  just to finish. Conversely B causes an actual A write to be refused, or A
  is an independent goal, and the same answer mistakenly ends A. An explicit
  finish, an unanswered aside, and an adopted correction have distinct scopes.
  A completed local edit does not need a public report to count, and the
  decision to continue after B must still be able to write the original note.

Local scripted provider, isolated paired client and temporary data only.
Restart cases recreate the database owner and scheduler without simulating
a power cut. No live gateways, network or model service.
Run with pytest -q tests/integration/test_work_foreground_e2e.py.
Reproducible observations in test-results/work-foreground-e2e.json.
"""

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
from tests.conftest import MemorySender, build_harness
from tests.integration import test_execution_continuity_e2e as scene
from tests.support.client_identity import client_identity_service
from tests.support.runtime_execution import make_work_resumer
from tests.support.service_dependencies import social_service, workspace_service

from yuki.client_api.works import ClientWorks
from yuki.identity.routing import PresenceRouter
from yuki.persistence.database import Database
from yuki.persistence.scoped_event_uow import ScopedEventLedgerUnitOfWork
from yuki.runtime.work_control import WorkControl
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_scheduler import WorkScheduler
from yuki.runtime.work_schema_v1 import effects, inputs, work
from yuki.runtime.work_session import WorkSession

OUTPUT = Path(__file__).resolve().parents[2] / "test-results" / "work-foreground-e2e.json"
FACTS = {}
A = "Complete the original report A."
B = "Separate question B. What is 37 plus 2?"
ANSWER = "B answer 39"
BACKGROUND = "UNMENTIONED_SAME_MEMBER_FOREGROUND_PROBE"


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(FACTS, sort_keys=True, indent=2) + "\n", encoding="utf-8")


async def _drain(database, harness, router):
    repo = WorkRepository(database)
    chat = harness.processor._chat
    resumer = make_work_resumer(
        repo,
        ledger=harness.ledger,
        scopes=chat._conversation_scopes,
        turns=chat._turn_coordinator,
        router=router,
        config=chat._runtime_config,
        generate_self=chat.generate_self_initiative,
        generate_wakeup=chat.generate_main_agent_wakeup,
        bindings=chat.runtime.bindings,
        concurrency=chat._concurrency,
        settings=harness.settings,
    )
    scheduler = WorkScheduler(repo, resumer.resume, chat_admission_enabled=True)
    await scheduler.drain_once()
    await scheduler.drain_once()
    assert scheduler.runtime_status()["last_error_category"] is None


def _reopen(db, settings, provider, env):
    harness = build_harness(db, settings, provider)
    chat = harness.processor._chat
    router = PresenceRouter(db, env.registry)
    service = social_service(
        db,
        router,
        ScopedEventLedgerUnitOfWork(db),
        workspace=workspace_service(env.store, database=db),
    )
    service.runtime_config = chat._runtime_config
    chat._tools.social_service = service
    return harness, router


async def _cancel(db, env, row):
    identity = client_identity_service(db, env.router)
    issued = await identity.issue_for_operator(env.person, str(uuid4()), str(uuid4()))
    device = await identity.pair(issued["code"], "fixture owner")
    principal = await identity.authenticate(device["token"])
    client = ClientWorks(identity, {}, external_agents=None)
    args = (principal, row["id"], str(uuid4()), row["revision"])
    receipt = await client.cancel(*args)
    assert receipt["state"] == "cancelled"
    assert await client.cancel(*args) == {**receipt, "replay": True}


def _outbound(env):
    return sum(action in {"send_private_msg", "send_group_msg"} for action, _ in env.bot.calls)


BOUNDARIES = {
    "before_publish": 2,
    "lost_ingress": 2,
    "ready": 2,
    "model_in_flight": 3,
    "directory_returned": 4,
    "answer_sent": 5,
    "withdrawn": 2,
    "adopted": 4,
    "sending": 4,
}


@pytest.mark.parametrize("scope", ["private", "group"])
@pytest.mark.parametrize("phase", BOUNDARIES)
async def test_cancel_only_host(database, tmp_path, scope, phase, monkeypatch):
    inbound = scene._private if scope == "private" else scene._group
    pause = BOUNDARIES[phase]
    recovered = False

    def respond(request):
        index = len(provider.entered)
        if index == 1:
            return scene._call("manage_task", {"action": "start", "goal": A}, "open")
        if index == 2:
            return scene._call("get_tasks", {}, "first-check")
        if index == 3 and not recovered and provider.ownership[-1]:
            if phase == "adopted":
                return scene._call("manage_task", {"action": "update", "event_id": event}, "adopt")
            return scene._call("get_tasks", {"status": "all"}, "second-check")
        if B in scene._plain(request) and "answer" not in scene._tool_results(request):
            return scene._call("send", {"text": ANSWER, "reply_to": event}, "answer")
        return "internal end"

    provider = scene.ScriptedProvider(respond, pauses={2, pause})
    env, harness, chat, settings = await scene._private_scene(
        database, tmp_path, provider, conversation_auto_reply_enabled=False
    )
    processor = harness.processor
    entered = asyncio.Event()
    release = asyncio.Event()
    publish = chat.ready_work_input

    async def pause_publication(*args, **kwargs):
        entered.set()
        await release.wait()
        return await publish(*args, **kwargs)

    async def send(item):
        return await processor.handle(item, MemorySender())

    if phase in {"before_publish", "lost_ingress"}:
        monkeypatch.setattr(chat, "ready_work_input", pause_publication)
    first = asyncio.create_task(send(inbound(env, A, "A")))
    second = inbound(env, B, "B")
    pending = None
    try:
        await provider.wait(2)
        (original,) = await scene._rows(database, work)
        pending = asyncio.create_task(send(second))
        if phase in {"before_publish", "lost_ingress"}:
            await asyncio.wait_for(entered.wait(), 10)
        else:
            await asyncio.wait_for(pending, 10)
        event = await scene._event_id(database, "B")
        if pause > 2:
            provider.release[2].set()
            await provider.wait(pause)
        (current,) = await scene._rows(database, work)
        assert current["id"] == original["id"]
        (before,) = await scene._rows(database, inputs, inputs.c.event_id == event)
        if phase in {"directory_returned", "answer_sent"}:
            assert "second-check" in scene._tool_results(provider.entered[3])
        if phase in {"sending", "withdrawn"}:
            # Inject only the durable boundary under test, not a gateway result.
            from yuki.runtime.foreground import resolve_event

            async with database.immediate_session() as session:
                assert await resolve_event(
                    session,
                    current["id"],
                    event,
                    phase,
                    effect_key="unknown" if phase == "sending" else None,
                )
        await _cancel(database, env, current)
        if phase == "lost_ingress":
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            pending = None
    finally:
        release.set()
        for gate in provider.release.values():
            gate.set()
        await asyncio.wait_for(first, 10)
        if pending:
            await asyncio.wait_for(pending, 10)
    recovered = True
    await database.close()
    reopened = Database(database.url)
    try:
        resumed, router = _reopen(reopened, settings, provider, env)
        await _drain(reopened, resumed, router)
        redelivery = await resumed.processor.handle(second, MemorySender())
        admission = await resumed.processor.ordinary_admissions.get(event)
        rows = await scene._rows(reopened, work)
        (original_after,) = [r for r in rows if r["id"] == original["id"]]
        (after,) = await scene._rows(reopened, inputs, inputs.c.event_id == event)
        sends = [
            row
            for row in await scene._rows(reopened, effects)
            if json.loads(row["receipt_json"]).get("invocation", {}).get("tool_id") == "send"
        ]
        FACTS[f"cancel/{scope}/{phase}"] = {
            "before": [before["state"], before["ready"]],
            "disposition": after.get("disposition"),
            "admission": admission.route if admission else None,
            "work_states": sorted(row["state"] for row in rows),
            "A_paid": original_after["model_requests"],
            "send_owners": ["A" if r["work_id"] == original["id"] else "B" for r in sends],
            "outbound_count": _outbound(env),
        }
        assert redelivery.reason == "duplicate_delivery"
        assert original_after["state"] == "cancelled"
        assert original_after["model_requests"] >= current["model_requests"]
        assert admission is not None
        if before["ready"]:
            assert admission.work_id == original["id"] and admission.input_id == before["id"]
        assert after["work_id"] == original["id"]
        assert _outbound(env) == int(phase not in {"withdrawn", "adopted", "sending"})
        if phase in {"before_publish", "answer_sent", "withdrawn", "adopted", "sending"}:
            assert len(rows) == 1
        else:
            (new,) = [r for r in rows if r["id"] != original["id"]]
            assert new["state"] == "completed" and new["parent_work_id"] is None
            source = json.loads(new["source_json"])
            assert source["trigger_event_id"] == event and source["actor_person_id"] == env.person
            assert [r["work_id"] for r in sends] == [new["id"]]
    finally:
        await reopened.close()


@pytest.mark.parametrize("active", [False, True])
async def test_passive_group_observation(database, tmp_path, active):
    def respond(_):
        return (
            scene._call("manage_task", {"action": "start", "goal": A}, "open")
            if len(provider.entered) == 1
            else "done"
        )

    provider = scene.ScriptedProvider(respond, pauses={2})
    env, harness, _, _ = await scene._private_scene(
        database, tmp_path, provider, conversation_auto_reply_enabled=False
    )

    async def send(item):
        return await harness.processor.handle(item, MemorySender())

    first = asyncio.create_task(send(scene._group(env, A, "A"))) if active else None
    try:
        if active:
            await provider.wait(2)
        result = await send(replace(scene._group(env, BACKGROUND, "B"), mentions_bot=False))
        event = await scene._event_id(database, "B")
        admitted = await harness.processor.ordinary_admissions.get(event)
        rows = await scene._rows(database, inputs, inputs.c.event_id == event)
    finally:
        provider.release[2].set()
        if first:
            await asyncio.wait_for(first, 10)
    FACTS[f"passive/active={active}"] = {
        "reason": result.reason,
        "inputs": len(rows),
        "admitted": bool(admitted),
    }
    assert not rows and not admitted and result.reason == "group_observed"


@pytest.mark.parametrize("kind", ["correction", "aside", "silent"])
async def test_foreground_final(database, tmp_path, kind):
    returned = False

    def respond(_):
        index = len(provider.entered)
        if index == 1:
            return scene._call("manage_task", {"action": "start", "goal": A}, "open")
        if index == 2:
            return scene._call("set_short_note", {"slot": 1, "text": "stale"}, "stale")
        if returned:
            return "finished original A"
        if index == 3 and kind == "correction":
            return scene._call("manage_task", {"action": "update", "event_id": event}, "adopt")
        if index == 3 and kind == "aside":
            return scene._call("send", {"text": ANSWER, "reply_to": event}, "answer")
        return "internal end"

    provider = scene.ScriptedProvider(respond, pauses={2})
    env, harness, _, _ = await scene._private_scene(database, tmp_path, provider)
    first = asyncio.create_task(
        harness.processor.handle(scene._private(env, A, "A"), MemorySender())
    )
    try:
        await provider.wait(2)
        text = "Change the report, no note needed" if kind == "correction" else B
        await harness.processor.handle(scene._private(env, text, "B"), MemorySender())
        event = await scene._event_id(database, "B")
    finally:
        provider.release[2].set()
        await asyncio.wait_for(first, 10)
    (before,) = await scene._rows(database, work)
    (row,) = await scene._rows(database, inputs, inputs.c.event_id == event)
    stale = scene._tool_results(provider.entered[2])["stale"]
    returned = True
    await _drain(database, harness, env.router)
    (after,) = await scene._rows(database, work)
    FACTS[f"final/{kind}"] = {
        "state_after_final": before["state"],
        "state_after_drain": after["state"],
        "disposition": row.get("disposition"),
        "stale": stale.get("error"),
        "outbound": _outbound(env),
    }
    assert stale["error"] == "new_input_before_execution" and stale["executed"] is False
    assert _outbound(env) == int(kind == "aside")
    assert before["state"] == ("completed" if kind == "correction" else "queued")
    assert after["state"] == "completed"
    assert (
        row["disposition"]
        == {"correction": "adopted", "aside": "answered", "silent": "closed"}[kind]
    )


@pytest.mark.parametrize("scope", ["private", "group"])
@pytest.mark.parametrize(
    "case", ["answered", "local", "continue", "blocked", "silent", "goal", "finish"]
)
async def test_final_after_interjection(database, tmp_path, scope, case):
    """A real dispatch refusal must survive even when A has no named goal."""
    inbound = scene._private if scope == "private" else scene._group
    call = scene._call
    named = case in {"goal", "finish"}
    interrupted = case == "blocked"
    write = {"slot": 1, "text": "blue"}
    resume = False

    def respond(request):
        if resume:
            if interrupted and "retry" not in scene._tool_results(request):
                return call("set_short_note", write, "retry")
            return "A done"
        match len(provider.entered):
            case 1:
                if named:
                    return call("manage_task", {"action": "start", "goal": A}, "start")
                return call("read_chat", {"limit": 2}, "lookup")
            case 2:
                if interrupted:
                    return call("set_short_note", write, "stale")
                if case == "local":
                    return call("set_short_note", write, "local")
                if case == "continue":
                    return call("read_chat", {"limit": 3}, "more")
                return call("send", {"text": "A result"}, "original")
            case 3 if not interrupted:
                return call("read_chat", {"limit": 1}, "check")
            case _:
                if case == "silent":
                    return "no reply"
                if "answer" not in scene._tool_results(request):
                    answer = call("send", {"reply_to": event, "text": ANSWER}, "answer")
                    if case == "finish":
                        finish = call("manage_task", {"action": "finish"}, "finish")
                        return replace(answer, tool_calls=answer.tool_calls + finish.tool_calls)
                    return answer
                if case == "continue" and "write" not in scene._tool_results(request):
                    return call("set_short_note", write, "write")
                return "done"

    pause = 2 if interrupted else 3
    provider = scene.ScriptedProvider(respond, pauses={pause})
    env, harness, chat, _ = await scene._private_scene(
        database, tmp_path, provider, conversation_auto_reply_enabled=False
    )
    handle = harness.processor.handle
    edit = case in {"local", "continue", "blocked"}
    original = "Write blue to the first note" if edit else A
    first = asyncio.create_task(handle(inbound(env, original, "A"), MemorySender()))
    try:
        await provider.wait(pause)
        second = await handle(inbound(env, B, "B"), MemorySender())
        event = await scene._event_id(database, "B")
        assert second.reason == "work_input_queued"
    finally:
        provider.release[pause].set()
        await asyncio.wait_for(first, 10)
    (before,) = await scene._rows(database, work)
    (mail,) = await scene._rows(database, inputs, inputs.c.event_id == event)
    if interrupted:
        refusal = scene._tool_results(provider.entered[pause])["stale"]
        assert refusal["error"] == "new_input_before_execution" and not refusal["executed"]
    resume = True
    calls = len(provider.entered)
    await _drain(database, harness, env.router)
    (after,) = await scene._rows(database, work)
    FACTS[f"final/{scope}/{case}"] = {
        "named": bool(before["goal"]),
        "disposition": mail["disposition"],
        "before": before["state"],
        "after": after["state"],
        "extra_requests": len(provider.entered) - calls,
        "sent": _outbound(env),
    }
    assert before["id"] == after["id"] == mail["work_id"]
    assert bool(before["goal"]) == named
    assert mail["disposition"] == ("closed" if case == "silent" else "answered")
    assert _outbound(env) == (1 if edit or case == "silent" else 2)
    assert after["state"] == "completed"
    if case in {"answered", "local", "continue", "finish"}:
        assert before["state"] == "completed"
        assert len(provider.entered) == calls == after["model_requests"]
    else:
        assert before["state"] == "queued"
        assert len(provider.entered) > calls
    if edit:
        assert chat._tools.short_state.snapshot()[0]["text"] == "blue"


@pytest.mark.parametrize("anchored", [True, False])
async def test_withdraw_only_pending_answer(database, tmp_path, anchored):
    from yuki.client_api.prompts import cancel_scoped
    from yuki.persistence.models import ChatEventModel

    def respond(_):
        index = len(provider.entered)
        if index == 1:
            return scene._call("manage_task", {"action": "start", "goal": A}, "open")
        if index == 2:
            return scene._call("get_tasks", {"status": "all"}, "check")
        if index == 3:
            args = {"text": ANSWER, **({"reply_to": event} if anchored else {})}
            return scene._call("send", args, "answer")
        return "finished original A"

    provider = scene.ScriptedProvider(respond, pauses={2, 3})
    env, harness, _, _ = await scene._private_scene(database, tmp_path, provider)
    identity = client_identity_service(database, env.router)
    issued = await identity.issue_for_operator(env.person, str(uuid4()), str(uuid4()))
    device = await identity.pair(issued["code"], "fixture owner")
    principal = await identity.authenticate(device["token"])
    first = asyncio.create_task(
        harness.processor.handle(scene._private(env, A, "A"), MemorySender())
    )
    try:
        await provider.wait(2)
        await harness.processor.handle(scene._private(env, B, "B"), MemorySender())
        event = await scene._event_id(database, "B")
        provider.release[2].set()
        await provider.wait(3)
        assert B in scene._plain(provider.entered[2])
        async with database.immediate_session() as writer:
            source = await writer.get(ChatEventModel, event)
            assert await cancel_scoped(writer, principal, source) == ([], True)
    finally:
        provider.release[2].set()
        provider.release[3].set()
        await asyncio.wait_for(first, 10)
    await _drain(database, harness, env.router)
    (current,) = await scene._rows(database, work)
    FACTS[f"withdraw/{anchored}"] = {
        "outbound": _outbound(env),
        "state": current["state"],
    }
    assert _outbound(env) == 0
    assert current["state"] == "completed"


@pytest.mark.parametrize("scope", ["private", "group"])
@pytest.mark.parametrize(
    "phase", ["before_validate", "after_validate", "after_commit", "after_publish", "after_write"]
)
async def test_admission_gap(database, tmp_path, phase, scope, monkeypatch):
    db, directory, patch = database, tmp_path, monkeypatch
    inbound = scene._private if scope == "private" else scene._group
    note = "STALE_FIXTURE_VALUE"
    correction = "STOP_NOTE_WRITE. Leave slot one untouched."

    def respond(_request):
        if len(provider.entered) == 1:
            return scene._call("set_short_note", {"slot": 1, "text": note}, "stale")
        return "internal end"

    provider = scene.ScriptedProvider(respond, pauses={2} if phase == "after_write" else ())
    env, harness, chat, _ = await scene._private_scene(db, directory, provider)
    gate, release, admitted = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original_admission = WorkControl.admit_execution
    original_save = WorkSession.save
    original_turn = chat.handle_turn

    async def block():
        gate.set()
        await release.wait()

    async def admission(control, calls):
        if phase == "before_validate":
            await block()
        result = await original_admission(control, calls)
        if phase == "after_publish":
            await block()
        return result

    async def save(session, stage, *args, **kwargs):
        if phase == "after_validate" and stage == "response" and kwargs.get("work_id"):
            await block()
        result = await original_save(session, stage, *args, **kwargs)
        if phase == "after_commit" and stage == "response" and kwargs.get("work_id"):
            await block()
        return result

    async def turn(inbound, *args, **kwargs):
        if inbound.ingress_key == "B":
            admitted.set()
        return await original_turn(inbound, *args, **kwargs)

    patch.setattr(WorkControl, "admit_execution", admission)
    patch.setattr(WorkSession, "save", save)
    patch.setattr(chat, "handle_turn", turn)

    async def send(text, key):
        return await harness.processor.handle(inbound(env, text, key), MemorySender())

    first = asyncio.create_task(send("Write a short note in slot one.", "A"))
    second = None
    try:
        if phase == "after_write":
            await provider.wait(2)
        else:
            await asyncio.wait_for(gate.wait(), 10)
        second = asyncio.create_task(send(correction, "B"))
        if phase in {"after_publish", "after_write"}:
            await asyncio.wait_for(second, 10)
        else:
            await asyncio.wait_for(admitted.wait(), 10)
        before = await scene._rows(db, work)
        event = await scene._event_id(db, "B")
        receipt = await harness.processor.ordinary_admissions.get(event)
        assert receipt
        assert any(r["text"] == note for r in chat._tools.short_state.snapshot()) == (
            phase == "after_write"
        )
    finally:
        release.set()
        for pause in provider.release.values():
            pause.set()
        a = await asyncio.wait_for(first, 10)
        if second:
            b = await asyncio.wait_for(second, 10)
    calls = [
        scene._tool_results(r)["stale"]
        for r in provider.entered
        if "stale" in scene._tool_results(r)
    ]
    facts = FACTS[f"admission/{scope}/{phase}"] = {
        "A_ingress": a.reason,
        "B_ingress": b.reason,
        "B_route_before_A_released": receipt.route,
        "work_count_at_B_admission": len(before),
        "work_states": sorted(row["state"] for row in await scene._rows(db, work)),
        "note_written_after_B": any(r["text"] == note for r in chat._tools.short_state.snapshot()),
        "note_result": calls[0].get("error", "success") if calls else None,
        "requests_with_B": [
            {"request": i + 1, "owned": bool(provider.ownership[i])}
            for i, r in enumerate(provider.entered)
            if correction in scene._plain(r)
        ],
    }

    assert facts["note_written_after_B"] == (phase == "after_write")
    assert len({r["owned"] for r in facts["requests_with_B"]}) == 1
    assert len([r for r in facts["requests_with_B"] if not r["owned"]]) <= 1
