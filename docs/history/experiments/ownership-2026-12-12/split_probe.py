"""One inbound event, two requested roots. Run both cases with pytest -p tests.conftest.

Failure scenarios for the real Main / SQLite experiment:

* Distinct call IDs are mistaken for one repeated call, or the second disappears.
* A first trigger cannot open a second root but reports success.
* After a new user event, two starts report success for different goals yet
  resolve to the same Work, or overwrite the first goal.
* Handoff silently drops the following read-only call or binds it to the new Work.
* Effects lack a durable owner, or admission and later activation disagree.
* Private Host admission changes the result seen for a group trigger.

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
from tests.integration.test_current_material_main_contract import _deployment
from tests.integration.test_execution_continuity_e2e import _private
from tests.integration.test_model_invocation_request_kind_e2e import tool

from yuki.domain.messages import ChatResponse
from yuki.llm.fake import FakeLLMProvider
from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_schema_v1 import effects, work
from yuki.services.agent_runner import AgentRunner

ARTIFACT = Path(__file__).resolve().with_name("split.json")


@pytest.fixture(scope="module")
def results():
    evidence = {}
    yield evidence
    if len(evidence) == 4:
        assert all(
            evidence["private", case] == evidence["group", case] for case in ("first", "later")
        )
        shared = {
            "matched_scopes": ["group", "private"],
            **{case: evidence["group", case] for case in ("first", "later")},
        }
        ARTIFACT.write_text(
            json.dumps(shared, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
            encoding="utf-8",
        )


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
        if case == "later":
            assert admission.reason == "work_input_queued"
            [queued] = await roots()
            assert queued["state"] == "queued" and queued["id"] == old["id"]
            assert await app.work_resumer.resume(queued) is None
        rows = await roots()
        assert all(row["parent_work_id"] is None for row in rows)
        assert [r["goal"] for r in rows] == (["A"] if case == "first" else ["OLD", "A"])
        labels = {row["id"]: row["goal"] for row in rows}
        target = rows[-1]
        first, second, listing = [captured[k][2] for k in ids]
        assert first["id"] == target["id"]
        if case == "first":
            assert first["status"] == "running"
            assert not second["ok"] and second["error"] == "work_already_active_use_update"
            assert target["state"] == "completed"
        else:
            assert (
                first == second
                and first["status"] == "queued"
                and first["current_task"] == old["id"]
            )
            assert rows[0]["state"] == "suspended" and target["state"] == "queued"
            assert json.loads(rows[0]["checkpoint_json"])["handoff_work_id"] == target["id"]
            assert target["model_requests"] == 0
            assert await app.work_resumer.resume(target) is None
        assert not script and tuple(captured) == (*ids, "finish")
        final = await roots()
        assert [row["id"] for row in rows] == [row["id"] for row in final]
        assert final[-1]["state"] == "completed" and captured["finish"][1] == target["id"]
        if case == "later":
            assert final[0]["state"] == "suspended"
        async with database.read_session() as reader:
            owners = dict(
                (await reader.execute(select(effects.c.effect_key, effects.c.work_id))).all()
            )
            event = (
                await reader.scalars(
                    select(ChatEventModel.id).where(ChatEventModel.content == request.text)
                )
            ).one()
        assert json.loads(target["source_json"])["trigger_event_id"] == event
        assert target["source_key"] == f"event:{target['conversation_id']}:{event}"
        keys = {captured[k][0] for k in ids}
        assert len(keys) == len(ids)
        for identity, (key, current, _) in captured.items():
            expected = target["id"] if identity == "finish" else rows[0]["id"]
            assert current == owners[key] == expected
        assert {v["id"] for v in listing["tasks"]} == labels.keys()
        results[scope, case] = {
            "mode": "MessageProcessor, scripted Main, synthetic QQ, explicit resume",
            "ordered_call_ids": list(ids),
            "batch_distinct_effect_keys": len(keys),
            "receipt_owner_by_call": {
                identity: labels[owners[c[0]]] for identity, c in captured.items()
            },
            "start_results": {
                k: {field: labels.get(value, value) for field, value in captured[k][2].items()}
                for k in ids[:2]
            },
            "list_in_same_batch": sorted(
                [
                    {"id": labels[item["id"]], "goal": item["goal"], "status": item["status"]}
                    for item in listing["tasks"]
                ],
                key=lambda item: item["id"],
            ),
            "roots_after_batch_activation": snapshot(rows),
            "roots_after_finish": snapshot(final),
            "target_source_is_inbound_event": json.loads(target["source_json"])["trigger_event_id"]
            == event,
        }
    finally:
        await app.lifecycle._close_entries(app.lifecycle._entries)
