"""Interrupted all-wait. Run from repo root with pytest -p tests.conftest.

Failure scenarios to check before interpreting the experiment:

* The early B completion resumes the parent before all results are in.
* A's parallel questions are collapsed, duplicated by retransmission or routed to B.
* The first all-wait masks a question, or a second wait is accepted with one open.
* Adding C reopens B, drops A, or loses ownership of a native session.
* A stale or duplicate completion wakes the parent twice, or a card goes missing.
* An earlier result exists in storage but is absent at synthesis after a permission
  wake. Check which get_tasks calls recover its ID and text from visible inputs.
* The parent's optional note references a child but cannot recover the early
  finding, or the parent must still reread it despite the saved note.

Scripted Main and loopback device. Hold the first scheduler resume until two
questions have committed, so the interleaving does not depend on machine speed.
No real approvals, device execution, paid model calls or production traffic.
"""

import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import select
from tests.integration.test_desktop_native_work_fixture import eventually
from tests.integration.test_desktop_native_work_fixture import native_app as native_app
from tests.integration.test_external_agent_prompt_prefix_e2e import send_prompt
from tests.support.desktop_native_work_fixture import DesktopNativeWorkScenario, call

from yuki.external_agents.db_models import AgentOperationModel
from yuki.external_agents.delegation import waiting_on_parent
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_wait_schema import waits
from yuki.services.work_resume import WorkResumer

MARKERS = {key: f"RESULT_{key}_ONLY" for key in "ABC"}
ARTIFACT = Path(__file__).resolve().with_name("multi.json")


@pytest.fixture(scope="module")
def results():
    evidence = {}
    yield evidence
    if evidence.keys() == {"lookup", "note"}:
        ARTIFACT.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8")


@pytest.mark.parametrize("strategy", ["lookup", "note"])
async def test_interrupted_all(native_app, monkeypatch, results, strategy):
    f = native_app
    agent = (await f.client.get("agents/v1/devices", headers=f.headers)).json()["instances"][0][
        "id"
    ]
    reply = f.peer.reply
    resume = WorkResumer._resume
    ready = asyncio.Event()
    resumes = []
    children = {}
    requests = []
    database = None

    async def distinct(command, result, **kwargs):
        if command["action"] == "prompt":
            result.update(
                session_id="session-" + command["id"], execution_id="turn-" + command["id"]
            )
        await reply(command, result, **kwargs)

    async def observe_resume(resumer, item, source):
        resumes.append(item["id"])
        await ready.wait()
        return await resume(resumer, item, source)

    async def scripted(scenario, request):
        nonlocal database
        control = current_work_control.get()
        if control is None:
            return None
        database = scenario.container.database
        text = "\n".join(m.content or "" for m in request.messages)

        def respond(step, tool, args):
            requests.append(
                {
                    "step": step,
                    "visible_child_ids": sorted(
                        name for name, (child, _) in children.items() if child in text
                    ),
                    "visible_results": [key for key, marker in MARKERS.items() if marker in text],
                    "visible_questions": [
                        name for name in ("ProbeOne", "ProbeTwo") if name in text
                    ],
                    "wait_refusal_in_context": "run_waiting_for_you" in text,
                }
            )
            return call(tool, args)

        def start(name):
            return respond(
                "start " + name,
                "start_subtask",
                {"executor": {"agent": agent}, "goal": name, "cwd": f"/isolated/{name}"},
            )

        def wait(*names):
            return respond(
                "wait " + "+".join(names),
                "wait",
                {
                    "for": [{"run": children[k][0]} for k in names],
                    "all": True,
                },
            )

        if control.current is None:
            return respond(
                "start root", "manage_task", {"action": "start", "goal": "Three projects"}
            )
        scenario.work_id = control.current["id"]
        async with database.read_session() as reader:
            rows = (
                await reader.execute(
                    select(work.c.goal, work.c.id, AgentOperationModel.id)
                    .join(AgentOperationModel, AgentOperationModel.work_id == work.c.id)
                    .where(
                        work.c.parent_work_id == scenario.work_id,
                        AgentOperationModel.action == "prompt",
                    )
                )
            ).all()
            children.update({goal: (child, op) for goal, child, op in rows})
            if len(rows) < 2:
                return start("AB"[len(rows)])
            pending = await waiting_on_parent(reader, children["A"][0])
        if not resumes:
            return wait("A", "B")
        if pending:
            if len(pending) == 1 and not any(r["step"] == "wait A" for r in requests):
                return wait("A")  # Deliberate deadlock attempt.
            return respond(
                "answer " + pending[0]["tool"],
                "message_task",
                {"id": children["A"][0], "reply_to": pending[0]["permission_id"], "answer": "deny"},
            )
        if "C" not in children:
            return start("C")
        if len(resumes) == 1:
            if strategy == "note" and requests[-1]["step"] == "start C":
                child = children["B"][0]
                assert child in text and MARKERS["B"] in text
                fact = {"text": MARKERS["B"], "refs": [f"child:{child}"]}
                return respond(
                    "save B", "manage_task", {"action": "update", "note": {"facts": [fact]}}
                )
            return wait("A", "C")
        if requests[-1]["step"] == "wait A+C" and MARKERS["B"] not in text:
            assert scenario.work_id in text
            return respond(
                "list children", "get_tasks", {"parent": scenario.work_id, "status": "done"}
            )
        if requests[-1]["step"] == "list children" and MARKERS["B"] not in text:
            assert children["B"][0] in text
            return respond("read B", "get_tasks", {"id": children["B"][0]})
        return respond("finish", "manage_task", {"action": "finish", "result": "Done"})

    async def facts():
        return (await f.client.get("__test/native-facts")).raise_for_status().json()

    async def subscriptions():
        async with database.read_session() as reader:
            return (
                await reader.execute(
                    select(waits.c.status, waits.c.conditions_json)
                    .where(waits.c.work_id == parent)
                    .order_by(waits.c.created)
                )
            ).all()

    async def partial(name):
        rows = await eventually(
            subscriptions,
            lambda rows: (
                rows[-1].status == "active"
                and any(c["matched"] for c in json.loads(rows[-1].conditions_json))
            ),
        )
        matched = [c["run_id"] for c in json.loads(rows[-1].conditions_json) if c["matched"]]
        assert matched == [children[name][0]]

    async def emit(name, question=None):
        _, op = children[name]
        f.peer.native_session = f.peer.results[op]["session_id"]
        f.peer.native_execution = f.peer.results[op]["execution_id"]
        if question:
            return await f.peer.event(
                op,
                "permission",
                {"native_request_id": question, "tool": question, "options": ["deny"]},
                event_id=question,
            )
        return await f.peer.event(
            op, "completed", {"status": "completed", "text": MARKERS[name]}, event_id="done-" + name
        )

    monkeypatch.setattr(f.peer, "reply", distinct)
    monkeypatch.setattr(WorkResumer, "_resume", observe_resume)
    monkeypatch.setattr(DesktopNativeWorkScenario, "respond", scripted)
    await send_prompt(f, "Start projects A and B.")
    initial = await eventually(
        facts,
        lambda v: (
            v["work"] and v["work"]["state"] == "waiting_external" and len(f.peer.results) == 2
        ),
    )
    parent = initial["work"]["id"]
    try:
        await emit("B")
        await partial("B")
        assert not resumes
        await emit("A", "ProbeOne")
        await emit("A", "ProbeOne")  # Exact retransmission after commit.
        await emit("A", "ProbeTwo")
    finally:
        ready.set()
    await eventually(
        facts, lambda v: len(f.peer.results) == 3 and v["work"]["state"] == "waiting_external"
    )
    await emit("B")  # Old result retransmitted while the new wait owns A and C.
    await emit("C")
    await partial("C")
    assert resumes == [parent]
    await emit("A")
    final = await eventually(facts, lambda v: v["work"]["state"] == "completed")
    assert resumes == [parent, parent]
    assert final["work"]["id"] == parent and final["work"]["model_requests"] == len(requests)
    statuses = [r.status for r in await subscriptions()]
    assert statuses == ["cancelled", "delivered"]
    prompts = [c for c in f.peer.commands if c["action"] == "prompt"]
    answers = [c["arguments"] for c in f.peer.commands if c["action"] == "respond"]
    assert len(prompts) == len({r["session_id"] for r in f.peer.results.values()}) == 3
    assert len(answers) == 2 and all(c["operation_id"] == children["A"][1] for c in answers)
    assert {c["native_request_id"] for c in answers} == {"ProbeOne", "ProbeTwo"}
    by_step = {r["step"]: r for r in requests}
    assert by_step["answer ProbeOne"]["visible_questions"] == ["ProbeOne", "ProbeTwo"]
    assert by_step["answer ProbeOne"]["visible_results"] == ["B"]
    assert by_step["answer ProbeTwo"]["wait_refusal_in_context"]
    if strategy == "lookup":
        assert by_step["list children"]["visible_results"] == ["A", "C"]
        assert by_step["list children"]["visible_child_ids"] == ["A", "C"]
        assert by_step["read B"]["visible_child_ids"] == ["A", "B", "C"]
        assert by_step["read B"]["visible_results"] == ["A", "C"]
    else:
        assert "save B" in by_step and "list children" not in by_step
        assert by_step["finish"]["visible_child_ids"] == ["A", "B", "C"]
    assert by_step["finish"]["visible_results"] == ["A", "B", "C"]
    cards = [r for r in final["inputs"] if r["kind"] == "subagent"]
    assert len(cards) == 5
    results[strategy] = {
        "mode": "scripted Main and device, loopback App, real scheduler and wait store",
        "parent_resumes": len(resumes),
        "main_requests": len(requests),
        "native_prompts": len(prompts),
        "native_answers": len(answers),
        "stored_cards": len(cards),
        "waits": statuses,
        "final_state": final["work"]["state"],
        "requests": requests,
    }
