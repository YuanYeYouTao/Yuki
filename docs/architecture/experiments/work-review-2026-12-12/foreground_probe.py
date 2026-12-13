"""What becomes of a separate question B when its temporary host Work A is cancelled?

Failure cases and controls specified before the experiment:

* Cancel only A before B's ordinary admission is published. The unready input
  may disappear, may block forever, or may fall back to B's own foreground.
* Move cancellation to just after B becomes ready, during its model request,
  and after that request has returned a directory lookup only. A pending,
  staged or consumed B may retain a dead owner without ever getting an answer.
* Cancel after the answer. Its receipt may vanish or be sent twice.
* Redeliver exactly B. Its source may be processed twice or may remain linked
  to an unavailable owner. In the no-cancel control B must reach the model.
* Compare direct group address and a same-author, unmentioned aside with new
  automatic replies disabled. Public observation, mailbox delivery and a new
  ordinary activation may be confused. Check both with and without an active A.
* In a separate private turn B says to stop before the first planned write.
  Move its arrival across the initial version check and the first Host admission
  commit. A stale note may be written after B's ordinary admission even though
  the earlier and later arrival controls both prevent that write.

Synthetic QQ inputs and a locally paired client for the same fixture Person.
Real processor, ordinary admission, SQLite, Main, ClientWorks.cancel, model
request boundaries and Work settlement. No HTTP client, real gateway, paid
model, external side effects, disk failure, process restart or elapsed-time
retries. The simulated model lists tasks before answering B. It never creates
or transfers a separate B Work. A model request containing B only demonstrates
visibility. Neither a receipt nor semantic understanding follows from it.
The admission race uses an isolated, temporary short note. Its instrumentation
pauses outside SQLite writers and never alters the returned decisions.

Run from the repository root with the project environment active:
probe=docs/architecture/experiments/work-review-2026-12-12/foreground_probe.py
PYTHONPATH=.:src python -B -m pytest -p tests.conftest -q "$probe"
Set RECORD_FOREGROUND=1 to regenerate foreground.json.
"""

import asyncio
import json
import os
import shutil
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from tests import conftest
from tests.integration import test_execution_continuity_e2e as scene
from tests.support.client_identity import client_identity_service

from yuki.client_api.works import ClientWorks
from yuki.persistence.database import Database
from yuki.runtime.work_control import WorkControl
from yuki.runtime.work_schema_v1 import effects, inputs, work
from yuki.runtime.work_session import WorkSession

OUTPUT = Path(__file__).with_name("foreground.json")
A = "Complete the original report A."
B = "Separate question B. What is 37 plus 2?"
BACKGROUND = "UNMENTIONED_SAME_MEMBER_FOREGROUND_PROBE"
# A's first response starts a task. Its second and third only list tasks.
BOUNDARIES = {
    "before_publish": 2,
    "ready": 2,
    "model_in_flight": 3,
    "directory_returned": 4,
    "answer_sent": 5,
    "no_cancel": 2,
}


async def stop(client, principal, row):
    request = str(uuid4())
    args = (principal, row["id"], request, row["revision"])
    receipt = await client.cancel(*args)
    duplicate = await client.cancel(*args)
    assert receipt["state"] == "cancelled" and duplicate == {**receipt, "replay": True}
    return receipt["state"]


async def mailbox(db, processor, event, owner):
    rows = await scene._rows(db, inputs, inputs.c.event_id == event)
    admission = await processor.ordinary_admissions.get(event)
    return {
        "ordinary_route": admission.route if admission else None,
        "ordinary_reason": admission.reason if admission else None,
        "ordinary_links_A": bool(admission and admission.work_id == owner),
        "inputs": [
            {"state": row["state"], "ready": row["ready"], "owned_by_A": row["work_id"] == owner}
            for row in rows
        ],
    }


async def run_case(db, directory, scope, phase, patch):
    inbound = scene._private if scope == "private" else scene._group
    text = BACKGROUND if scope == "unmentioned" else B
    pause = BOUNDARIES.get(phase, 2)

    def respond(request):
        index = len(provider.entered)
        if index == 1:
            return scene._call("manage_task", {"action": "start", "goal": A}, "open")
        if index == 2:
            return scene._call("get_tasks", {}, "first-check")
        if index == 3 and provider.ownership[-1]:
            return scene._call("get_tasks", {"status": "all"}, "second-check")
        if (
            text == B
            and text in scene._plain(request)
            and "answer" not in scene._tool_results(request)
        ):
            return scene._call("send", {"text": "B answer 39"}, "answer")
        return "internal end"

    provider = scene.ScriptedProvider(respond, pauses={2, pause})
    env, harness, chat, _ = await scene._private_scene(
        db, directory, provider, conversation_auto_reply_enabled=False
    )
    processor = harness.processor
    identity = client_identity_service(db, env.router)
    issued = await identity.issue_for_operator(env.person, str(uuid4()), str(uuid4()))
    device = await identity.pair(issued["code"], "fixture owner")
    principal = await identity.authenticate(device["token"])
    client = ClientWorks(identity, {}, external_agents=None)
    second = inbound(env, text, "B")
    if scope == "unmentioned":
        group = await processor._effective_group_policy(env.space)
        runtime = await chat._runtime_config.snapshot(user_id=env.person, group_id=env.space)
        assert group.enabled and group.require_mention
        assert not runtime.conversation_policy().auto_reply_enabled
        second = replace(second, mentions_bot=False)

    async def send(message):
        return await processor.handle(message, conftest.MemorySender())

    if phase == "idle":
        result = await send(second)
        event = await scene._event_id(db, "B")
        assert event and not await scene._rows(db, work)
        return {
            "B_ingress": result.reason,
            "B_model_requests": len(provider.entered),
            "ordinary_admitted": await processor.ordinary_admissions.get(event) is not None,
        }

    entered = asyncio.Event()
    release = asyncio.Event()
    publish = chat.ready_work_input

    async def pause_publication(*args, **kwargs):
        entered.set()
        await release.wait()
        return await publish(*args, **kwargs)

    if phase == "before_publish":
        patch.setattr(chat, "ready_work_input", pause_publication)
    task = asyncio.create_task(send(inbound(env, A, "A")))
    pending = None
    try:
        await provider.wait(2)
        (original,) = await scene._rows(db, work)
        owner = original["id"]
        pending = asyncio.create_task(send(second))
        if phase == "before_publish":
            await asyncio.wait_for(entered.wait(), 10)
        else:
            await asyncio.wait_for(pending, 10)
        if pause > 2:
            provider.release[2].set()
            await provider.wait(pause)
        event = await scene._event_id(db, "B")
        assert event
        at = await mailbox(db, processor, event, owner)
        if phase in {"directory_returned", "answer_sent"}:
            assert "second-check" in scene._tool_results(provider.entered[3])
        cancelled = None
        if phase != "no_cancel":
            (current,) = await scene._rows(db, work)
            cancelled = await stop(client, principal, current)
    finally:
        release.set()
        for gate in provider.release.values():
            gate.set()
        first = await asyncio.wait_for(task, 10)
        if pending:
            result = await asyncio.wait_for(pending, 10)

    duplicate = await send(second)
    assert duplicate.reason == "duplicate_delivery"
    final = await scene._rows(db, work)
    rows = await scene._rows(db, effects)
    sends = [
        row
        for row in rows
        if json.loads(row["receipt_json"]).get("invocation", {}).get("tool_id") == "send"
    ]
    assert all(row["work_id"] == owner for row in sends)
    seen = []
    for i, request in enumerate(provider.entered):
        if text in scene._plain(request):
            seen.append({"request": i + 1, "owned_by_A": provider.ownership[i] == owner})
    return {
        "at_boundary": at,
        "cancel_only_A": cancelled,
        "A_ingress": first.reason,
        "B_ingress": result.reason,
        "B_redelivery": duplicate.reason,
        "requests_with_B": seen,
        "after_redelivery": await mailbox(db, processor, event, owner),
        "work_states": sorted(row["state"] for row in final),
        "A_send_effects": [row["state"] for row in sends],
        "outbound_count": sum(
            action in {"send_private_msg", "send_group_msg"} for action, _ in env.bot.calls
        ),
    }


async def admission_gap(db, directory, phase, patch):
    note = "STALE_FIXTURE_VALUE"
    correction = "STOP_NOTE_WRITE. Leave slot one untouched."

    def respond(_request):
        if len(provider.entered) == 1:
            return scene._call("set_short_note", {"slot": 1, "text": note}, "stale")
        return "internal end"

    provider = scene.ScriptedProvider(respond)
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
        return await original_save(session, stage, *args, **kwargs)

    async def turn(inbound, *args, **kwargs):
        if inbound.ingress_key == "B":
            admitted.set()
        return await original_turn(inbound, *args, **kwargs)

    patch.setattr(WorkControl, "admit_execution", admission)
    patch.setattr(WorkSession, "save", save)
    patch.setattr(chat, "handle_turn", turn)

    async def send(text, key):
        return await harness.processor.handle(
            scene._private(env, text, key), conftest.MemorySender()
        )

    first = asyncio.create_task(send("Write a short note in slot one.", "A"))
    second = None
    try:
        await asyncio.wait_for(gate.wait(), 10)
        second = asyncio.create_task(send(correction, "B"))
        if phase == "after_publish":
            await asyncio.wait_for(second, 10)
        else:
            await asyncio.wait_for(admitted.wait(), 10)
        before = await scene._rows(db, work)
        event = await scene._event_id(db, "B")
        receipt = await harness.processor.ordinary_admissions.get(event)
        assert receipt and not any(r["text"] == note for r in chat._tools.short_state.snapshot())
    finally:
        release.set()
        a = await asyncio.wait_for(first, 10)
        if second:
            b = await asyncio.wait_for(second, 10)
    calls = [
        scene._tool_results(r)["stale"]
        for r in provider.entered
        if "stale" in scene._tool_results(r)
    ]
    return {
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


async def test_foreground(tmp_path, _database_template, monkeypatch):
    facts = {}
    for scope, phases in (
        ("private", BOUNDARIES),
        ("direct_group", ("ready", "no_cancel")),
        ("unmentioned", ("idle", "ready", "no_cancel")),
        ("admission", ("before_validate", "after_validate", "after_publish")),
    ):
        for phase in phases:
            directory = tmp_path / f"{scope}-{phase}"
            directory.mkdir()
            path = directory / "test.db"
            shutil.copyfile(_database_template, path)
            db = Database(f"sqlite+aiosqlite:///{path}")
            try:
                with monkeypatch.context() as patch:
                    if scope == "admission":
                        facts[f"{scope}/{phase}"] = await admission_gap(db, directory, phase, patch)
                    else:
                        facts[f"{scope}/{phase}"] = await run_case(
                            db, directory, scope, phase, patch
                        )
            finally:
                await db.close()
    rendered = json.dumps(facts, sort_keys=True, indent=2) + "\n"
    if os.environ.get("RECORD_FOREGROUND") == "1":
        OUTPUT.write_text(rendered, encoding="utf-8")
    assert OUTPUT.read_text(encoding="utf-8") == rendered
