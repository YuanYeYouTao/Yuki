"""One inbound event, two requested roots. Run both cases with pytest -p tests.conftest.

Failure scenarios for the real Main / SQLite experiment:

* Distinct call IDs are mistaken for one repeated call, or the second disappears.
* A first trigger cannot open a second root but reports success.
* After a new user event, two starts report success for different goals yet
  resolve to the same Work, or overwrite the first goal.
* Handoff silently drops the following read-only call or binds it to the new Work.
* Effects lack a durable owner, or admission and later activation disagree.
* Updating a goal and its note may commit just the name, or lose a later
  start in the same paid batch after the initial update.
* Naming a host after an initial tool moves its receipt to B, creates a third
  task, or replays the tool after an interruption in this or a later response.
* Private Host admission changes the result seen for a group trigger.
* Interrupt before the second start in a paid response: the first admission
  disappears on restart, so B gets rejected as a duplicate of A or A never
  resumes. Interrupt after B: recovery reissues an already committed handoff.
  The same payment must own both start receipts across either interruption.

The second case releases an actual message wait and explicitly invokes the
production resumer. Model replies and the QQ gateway are local test fixtures.
The artifact labels generated Work UUIDs by goal after proving the row count.
It keeps the rendered start results and the ID/goal/state of each listed row.
"""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_current_material_main_contract import _deployment
from tests.integration.test_execution_continuity_e2e import _private
from tests.integration.test_model_invocation_request_kind_e2e import tool
from tests.unit.test_history_dispatch_ownership import retry_due_now
from tests.unit.test_work_owner_recovery import original_scheduler

from yuki.domain.messages import ChatResponse
from yuki.llm.base import LLMUnavailableError
from yuki.llm.fake import FakeLLMProvider
from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import effects, journal, work
from yuki.services.agent_runner import AgentRunner

OUTPUT = Path("test-results/work-rewrite/independent-roots.json")


def save(facts):
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(facts, indent=2, sort_keys=True) + "\n", encoding="utf-8")


@pytest.fixture(scope="module")
def results():
    evidence = {}
    yield evidence
    save(evidence)


@pytest.mark.parametrize("case", ["first", "later"])
@pytest.mark.parametrize("scope", ["group", "private"])
async def test_split(case, scope, database, tmp_path, monkeypatch, results):
    def start(goal):
        return tool("manage_task", {"action": "start", "goal": goal}, "start-" + goal)

    ids = ("start-A", "start-B", "list")
    parts = [start("A"), start("B"), tool("get_tasks", {"status": "all"}, "list")]
    batch = ChatResponse("", 0, tool_calls=tuple(part.tool_calls[0] for part in parts))
    script = [batch, tool("manage_task", {"action": "finish"}, "finish")]
    if case == "later":
        script[:0] = [start("OLD"), tool("wait", {"for": [{"message": True}]}, "pause")]
    captured = {}
    execute = AgentRunner._execute_tool_batch

    async def observe(runner, calls, tools, runtime, **kwargs):
        result = await execute(runner, calls, tools, runtime, **kwargs)
        if len(calls) == 1 and calls[0].id in (*ids, "finish"):
            control = runtime.work_control
            [(call, output, _)] = result.calls
            captured[call.id] = (
                control.session.call_key(call.id),
                control.current["id"],
                json.loads(output),
            )
        return result

    async def roots():
        async with database.read_session() as reader:
            return (await reader.execute(select(work).order_by(work.c.created))).mappings().all()

    def snapshot(rows):
        return [{key: row[key] for key in ("goal", "state", "model_requests")} for row in rows]

    monkeypatch.setattr(AgentRunner, "_execute_tool_batch", observe)
    model = FakeLLMProvider(lambda _: script.pop(0))
    app, env, message, sender = await _deployment(database, tmp_path, model)
    try:
        if scope == "private":
            assert await env.router.cas_takeover_person(env.person) == "taken"
            message = _private(env, message.text, message.ingress_key)
        request = replace(message, text="Start independent projects A and B.")
        if case == "later":
            await app.processor.handle(replace(message, text="OLD"), sender)
            [old] = await roots()
            assert old["state"] == "waiting_user"
            request = replace(
                request,
                ingress_key="new-request",
                native_message_id="new-request",
                mentions_bot=False,
            )
        admission = await app.processor.handle(request, sender)
        if case == "later" and scope == "group":
            # Passive group speech goes directly to its observer.
            assert admission.reason == "work_input_queued"
            [queued] = await roots()
            assert queued["state"] == "queued" and queued["id"] == old["id"]
            assert await app.work_resumer.resume(queued) is None
        elif case == "later":
            # A private request has its own admission. OLD receives the
            # observation signal and cannot own A's and B's dispatch.
            assert admission.reason == "chat"
            assert (await roots())[0]["state"] == "queued"
        rows = await roots()
        assert all(row["parent_work_id"] is None for row in rows)
        expected = ["A", "B"] if case == "first" else ["OLD", "A", "B"]
        assert [r["goal"] for r in rows] == expected
        labels = {row["id"]: row["goal"] for row in rows}
        first, second, listing = [captured[k][2] for k in ids]
        assert [first["id"], second["id"]] == [r["id"] for r in rows[-2:]]
        assert second["status"] == "queued"
        assert {v["id"] for v in listing["tasks"]} == labels.keys()
        async with database.read_session() as reader:
            owners = dict(
                (await reader.execute(select(effects.c.effect_key, effects.c.work_id))).all()
            )
            event = (
                await reader.scalars(
                    select(ChatEventModel.id).where(ChatEventModel.content == request.text)
                )
            ).one()
        assert all(json.loads(r["source_json"])["trigger_event_id"] == event for r in rows[-2:])
        assert len({captured[k][0] for k in ids}) == len(ids)
        processor = rows[0] if scope == "group" else rows[-2]
        assert all(captured[k][1] == owners[captured[k][0]] == processor["id"] for k in ids)
        # Running either new request cannot change the other's state.
        await app.work_resumer.resume(dict(rows[-1]))
        final = await roots()
        assert final[-1]["state"] == "completed" and final[-2]["state"] == rows[-2]["state"]
        assert captured["finish"][1] == final[-1]["id"]
        results[f"{scope}/{case}"] = {
            "ordered_call_ids": list(ids),
            "receipt_owners": [labels[owners[captured[k][0]]] for k in ids],
            "after_batch": snapshot(rows),
            "after_B": snapshot(final),
        }
    finally:
        await app.lifecycle._close_entries(app.lifecycle._entries)


@pytest.mark.parametrize("stage", ["before_B", "after_B"])
@pytest.mark.parametrize("prefix", ["direct", "same", "prior", "update"])
async def test_interrupted_split_keeps_the_first_admission(
    stage, prefix, database, tmp_path, monkeypatch, results
):
    starts = tuple(
        tool("manage_task", {"action": "start", "goal": name}, name).tool_calls[0]
        for name in ("A", "B")
    )
    first = tool("set_short_note", {"slot": 1, "text": "one"}, "prior")
    if prefix == "update":
        name = tool(
            "manage_task",
            {
                "action": "update",
                "goal": "A",
                "note": {"next_steps": [{"text": "first step", "refs": ["goal"]}]},
            },
            "A",
        )
        starts = (*name.tool_calls, starts[1])
    if prefix in {"same", "update"}:
        starts = (*first.tool_calls, *starts)
    before = [first] if prefix == "prior" else []
    script = iter([*before, ChatResponse("", 0, tool_calls=starts)])
    provider = scene.ScriptedProvider(lambda _: next(script, "finished"))
    env, harness, chat, _ = await scene._private_scene(database, tmp_path, provider)
    runner = chat.runtime.runner
    execute = runner._execute_control_call
    dispatched = []
    interrupted = False

    async def stop(call, *args, **kwargs):
        nonlocal interrupted
        boundary = call.id == "B" and not interrupted
        if boundary:
            interrupted = True
            if stage == "before_B":
                raise LLMUnavailableError("before second admission")
        dispatched.append(call.id)
        result = await execute(call, *args, **kwargs)
        if boundary:
            raise LLMUnavailableError("after second admission")
        return result

    monkeypatch.setattr(runner, "_execute_control_call", stop)
    await harness.processor.handle(
        _private(env, "Start independent projects A and B.", "paired-request"), MemorySender()
    )
    (pending,) = await scene._rows(database, journal)
    assert pending["phase"] == "response"
    repo = WorkRepository(database)
    await retry_due_now(database)
    scheduler = original_scheduler(repo, env, harness, chat)
    await scheduler.drain_once()
    rows = {row["goal"]: row for row in await scene._rows(database, work)}
    assert set(rows) == {"A", "B"}
    if prefix == "update":
        note = json.loads(rows["A"]["checkpoint_json"])["context_note"]
        assert note["payload"]["next_steps"] == [{"text": "first step", "refs": ["goal"]}]
    assert rows["A"]["state"] == "queued"
    assert rows["A"]["model_requests"] == 1 + len(before)
    assert dispatched == ["A", "B"]
    receipts = await scene._rows(database, effects)
    if prefix != "direct":
        assert json.loads(rows["A"]["checkpoint_json"])["admission"] == "host_execution"
        earlier = [
            r
            for r in receipts
            if json.loads(r["receipt_json"])["invocation"]["provider_call_id"] == "prior"
        ]
        assert len(earlier) == 1 and earlier[0]["work_id"] == rows["A"]["id"]
        receipts = [r for r in receipts if r not in earlier]
    assert len(receipts) == 2
    assert {item["work_id"] for item in receipts} == {rows["A"]["id"]}
    assert {json.loads(json.loads(item["receipt_json"])["result"])["id"] for item in receipts} == {
        item["id"] for item in rows.values()
    }
    await scheduler.drain_once()
    await scheduler.drain_once()
    final = await scene._rows(database, work)
    assert len(final) == 2 and all(item["state"] == "completed" for item in final)
    assert (
        sum(item["model_requests"] for item in final) == len(provider.requests) == 3 + len(before)
    )
    results[f"retry/{prefix}/{stage}"] = {
        "admissions": dispatched,
        "models": {item["goal"]: item["model_requests"] for item in final},
        "receipt_owners": ["A"] * len(receipts),
    }


@pytest.mark.parametrize("case", ["separate", "ambiguous", "retry_update", "finish", "wait"])
async def test_named_interjection(case, database, tmp_path, monkeypatch, results):
    """B is followed by C during the same live call.

    Wrong source, lost post-crash adoption, natural completion of A by answering
    a different request, and overriding an explicit finish/wait are independent
    failures. Only scripted model responses name the real event selected by the user.
    """
    import asyncio

    from yuki.runtime.work_schema_v1 import inputs

    def respond(request):
        n = len(provider.entered)
        if n == 1:
            return tool("manage_task", {"action": "start", "goal": "A"}, "original")
        if n == 2:
            return tool("set_short_note", {"slot": 1, "text": "obsolete"}, "stale")
        if n == 3:
            args = {"action": "start", "goal": "B", "event_id": b}
            if case == "ambiguous":
                args.pop("event_id")
            calls = [tool("manage_task", args, "second").tool_calls[0]]
            if case == "retry_update":
                calls.append(
                    tool("manage_task", {"action": "update", "event_id": c}, "adopt").tool_calls[0]
                )
            if case == "finish":
                calls.append(
                    tool(
                        "manage_task", {"action": "finish", "result": "finished A"}, "done"
                    ).tool_calls[0]
                )
            if case == "wait":
                calls.append(tool("wait", {"for": [{"message": True}]}, "pause").tool_calls[0])
            return ChatResponse("", 0, tool_calls=tuple(calls))
        if case == "ambiguous" and n == 4:
            assert scene._tool_results(request)["second"]["error"] == "work_input_event_required"
            return tool("manage_task", {"action": "start", "goal": "B", "event_id": b}, "resolved")
        return "finished"

    provider = scene.ScriptedProvider(respond, pauses={2})
    env, harness, chat, _ = await scene._private_scene(database, tmp_path, provider)
    execute = chat.runtime.runner._execute_control_call
    interrupted = False

    async def stop(call, *args, **kwargs):
        nonlocal interrupted
        if call.id == "adopt" and not interrupted:
            interrupted = True
            raise LLMUnavailableError("before adoption")
        return await execute(call, *args, **kwargs)

    monkeypatch.setattr(chat.runtime.runner, "_execute_control_call", stop)

    async def send(key):
        return await harness.processor.handle(_private(env, "work " + key, key), MemorySender())

    active = asyncio.create_task(send("A"))
    try:
        await provider.wait(2)
        await send("B")
        b = await scene._event_id(database, "B")
        if case not in {"wait", "finish"}:
            await send("C")
            c = await scene._event_id(database, "C")
    finally:
        provider.release[2].set()
        await asyncio.wait_for(active, 10)
    if case == "retry_update":
        assert interrupted
        await retry_due_now(database)
        scheduler = original_scheduler(WorkRepository(database), env, harness, chat)
        await scheduler.drain_once()
        await scheduler.drain_once()
    rows = {r["goal"]: r for r in await scene._rows(database, work)}
    assert set(rows) == {"A", "B"}
    assert json.loads(rows["B"]["source_json"])["trigger_event_id"] == b
    dispositions = {r["event_id"]: r["disposition"] for r in await scene._rows(database, inputs)}
    assert dispositions[b] == "transferred"
    if case == "retry_update":
        assert dispositions[c] == "adopted"
        assert rows["A"]["model_requests"] == 4
    assert rows["A"]["state"] == {
        "wait": "waiting_user",
        "finish": "completed",
        "retry_update": "completed",
    }.get(case, "queued")
    results["named/" + case] = {
        "selected": "B",
        "state_of_A": rows["A"]["state"],
        "decisions": list(dispositions.values()),
    }


async def test_name_and_note_rollback_together(database, tmp_path, monkeypatch, results):
    """A failed note CAS must not leave a name or a positive domain receipt."""
    from yuki.runtime.work_repository import WorkConflict

    script = iter(
        [
            tool("set_short_note", {"slot": 1, "text": "temp"}, "temp"),
            tool(
                "manage_task",
                {
                    "action": "update",
                    "goal": "A",
                    "note": {"next_steps": [{"text": "first step", "refs": ["goal"]}]},
                },
                "name",
            ),
        ]
    )
    provider = scene.ScriptedProvider(lambda _: next(script, "done"))
    env, harness, _, _ = await scene._private_scene(database, tmp_path, provider)
    reached = []

    async def reject(*args, **kwargs):
        reached.append(True)
        raise WorkConflict("work_context_note_source_changed")

    monkeypatch.setattr(WorkRepository, "patch_context_note", reject)
    await harness.processor.handle(_private(env, "登记目标和依据", "metadata"), MemorySender())
    (row,) = await scene._rows(database, work)
    assert reached and row["goal"] == ""
    checkpoint = json.loads(row["checkpoint_json"])
    assert "context_note" not in checkpoint and "admission_call" not in checkpoint
    (effect,) = await scene._rows(database, effects, effects.c.effect_key.like("%:name"))
    invocation = json.loads(effect["receipt_json"])["invocation"]
    assert not invocation.get("original_domain_ref")
    results["failed_combined_update"] = {"goal": row["goal"], "effect": effect["state"]}
