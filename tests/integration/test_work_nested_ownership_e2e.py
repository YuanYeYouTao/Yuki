"""I31–33. Exercise local workers and external delegations of one real parent.

Failure matrix before constructing the scenario:

* One mixed response silently assigns a new root or loses a child. The first
  all-wait wakes on D alone or ignores questions from Y and the peer.
* Y2 asks Y, Y asks A, and C requests permission. One reply goes to the wrong
  edge, the retransmission causes a second native answer or an answer loses
  its original message_id. Ordinary progress is mistaken for an answer.
* An early D completion is lost after two re-arms, or a stale completion
  satisfies the next wait after the same Y accepts a changed requirement.
* A resumed Y forks, resets its budget or revives its earlier private answer.
  An internal result appears in the outgoing ledger, or A repeats Y's send.
* Serial versus concurrent workers change the ownership or bill. A completed
  ancestor reopens on a late notice, an old result overwrites a new revision,
  or the parent cannot retrieve the earlier result before final synthesis.
* A child directory page omits available result revisions, includes full result
  text, lists a grandchild, or leaks local/private and native receipts to another
  person. Same-person native access must still work across conversations.
* An explicitly transferred instruction disappears when its original event is
  already public, or exposes another request from the same source in a private
  handoff. An ordinary unsplit event repeats unnecessarily.

The App, Work/child schedulers, tool invocations, delivery and SQLite are real.
The Main/worker responses are scripted. D and C are two distinct sessions on
one local protocol peer, not actual third-party models. No production traffic.
"""

import asyncio
import json
from collections import Counter
from pathlib import Path

import pytest
from sqlalchemy import select
from tests.integration.test_desktop_native_work_fixture import eventually
from tests.integration.test_desktop_native_work_fixture import native_app as native_app
from tests.integration.test_external_agent_prompt_prefix_e2e import send_prompt
from tests.integration.test_work_reply_ownership_e2e import _control, _event, _move, _scope
from tests.support import soul_reference_server
from tests.support.desktop_native_work_fixture import DesktopNativeWorkScenario, call

from yuki.domain.messages import ChatMessage, ChatResponse
from yuki.external_agents.db_models import AgentOperationModel
from yuki.external_agents.delegation import waiting_on_parent
from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_replies import forward_input
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_wait_schema import waits
from yuki.services.turn_transcript import TurnTranscript
from yuki.services.work_resume import WorkResumer

OUTPUT = Path(__file__).resolve().parents[2] / "test-results/work-rewrite"
MARKERS = ("D-early", "C-final", "Y-private", "Y-changed", "Y2-private")
MERGED = "merged D-early C-final Y-changed"


@pytest.fixture(params=[1, 3], ids=["one-worker", "three-workers"])
def capacity(request, monkeypatch):
    make = soul_reference_server.make_settings

    def enabled(*args, **kwargs):
        return make(*args, subagents_enabled=True, subagent_concurrency=request.param, **kwargs)

    monkeypatch.setattr(soul_reference_server, "make_settings", enabled)
    return request.param


def batch(*responses):
    return ChatResponse("", 0, tool_calls=tuple(c for r in responses for c in r.tool_calls))


def wait(*ids):
    return call("wait", {"for": [{"run": child} for child in ids], "all": True})


def finish(text):
    return call("manage_task", {"action": "finish", "result": text})


class Scenario:
    def __init__(self, peer, agent):
        self.peer = peer
        self.agent = agent
        self.db = None
        self.scheduler = None
        self.identities = {}
        self.operations = {}
        self.questions = {}
        self.requests = Counter()
        self.observed = {}
        self.ask = asyncio.Event()
        self.reply = asyncio.Event()
        self.amend = asyncio.Event()
        self.first = asyncio.Event()
        self.errors = []
        self.references = {}

    async def states(self):
        if self.db is None:
            return {}
        async with self.db.read_session() as reader:
            rows = (await reader.execute(select(work))).mappings().all()
            self.identities.update({row["goal"]: row["id"] for row in rows})
            bindings = await reader.execute(
                select(work.c.goal, AgentOperationModel.id)
                .join(AgentOperationModel, AgentOperationModel.work_id == work.c.id)
                .where(AgentOperationModel.action == "prompt")
            )
            self.operations.update(dict(bindings.all()))
            return {row["goal"]: row["state"] for row in rows}

    async def subscriptions(self):
        async with self.db.read_session() as reader:
            rows = await reader.execute(
                select(waits.c.status, waits.c.conditions_json)
                .where(waits.c.work_id == self.identities["A"])
                .order_by(waits.c.created)
            )
            return [(status, json.loads(body)) for status, body in rows]

    async def emit(self, name, question=False):
        op = self.operations[name]
        self.peer.native_session = self.peer.results[op]["session_id"]
        self.peer.native_execution = self.peer.results[op]["execution_id"]
        if question:
            return await self.peer.event(
                op,
                "permission",
                {"native_request_id": "permission-C", "tool": "OnlyC", "options": ["deny"]},
                event_id="question-C",
            )
        return await self.peer.event(
            op,
            "completed",
            {"status": "completed", "text": "C-final" if name == "C" else "D-early"},
            event_id="done-" + name,
        )

    async def answer(self, child, text):
        async with self.db.read_session() as reader:
            payloads = await reader.scalars(
                select(inputs.c.payload_json).where(inputs.c.kind == "subagent")
            )
            for item in payloads:
                raw = json.loads(item)
                if (
                    raw.get("child_id") == self.identities[child]
                    and "subagent_question" in raw["text"]
                ):
                    question = json.loads(raw["text"])
                    assert question["message_id"] in text and question["text"] in text
                    self.questions[child] = question["message_id"]
                    return call(
                        "message_task",
                        {
                            "id": self.identities[child],
                            "reply_to": question["message_id"],
                            "text": f"reply-{child}-only",
                        },
                    )
        raise AssertionError(f"missing question from {child}")

    async def respond(self, app, request):
        control = current_work_control.get()
        text = "\n".join(m.content or "" for m in request.messages)
        brief = next(
            (
                json.loads(m.content)
                for m in request.messages
                if m.role == "user" and '"cwd": "/workspace/tasks/' in m.content
            ),
            None,
        )
        if control is None and brief is None:
            return None
        self.db = app.container.database
        self.scheduler = app.container.subagent_scheduler
        if control is not None and control.current is not None and brief is None:
            app.work_id = control.current["id"]
        actor = brief["goal"] if brief else "A"
        self.requests[actor] += 1
        step = f"{actor}.{self.requests[actor]}"
        self.observed[step] = [key for key in MARKERS if key in text]
        await self.states()
        if step == "A.9":
            reply = next(m.content for m in reversed(request.messages) if m.role == "tool")
            page = json.loads(reply)
            assert all(marker not in reply for marker in MARKERS)
            self.references = {item["goal"]: item.get("result_ref") for item in page["tasks"]}
        try:
            return await self.choose(step, text)
        except Exception as exc:
            self.errors.append((step, str(exc)[:150]))
            raise

    async def choose(self, step, text):
        ids = self.identities
        if step == "A.1":
            return call("manage_task", {"action": "start", "goal": "A"})
        if step == "A.2":
            return batch(
                call("start_subtask", {"goal": "Y"}),
                *(
                    call(
                        "start_subtask",
                        {
                            "executor": {"agent": self.agent},
                            "goal": name,
                            "cwd": f"/isolated/{name}",
                        },
                    )
                    for name in ("C", "D")
                ),
            )
        if step == "A.3":
            return wait(ids["Y"], ids["D"], ids["C"])
        if step == "Y.1":
            return call("start_subtask", {"goal": "Y2"})
        if step == "Y.2":
            return wait(ids["Y2"])
        if step == "Y2.1":
            await self.ask.wait()
            return call("message_task", {"text": "nested-question", "ask": True})
        if step == "Y.3":
            assert "nested-question" in text
            return call("message_task", {"text": "worker-question", "ask": True})
        if step == "A.4":
            async with self.db.read_session() as reader:
                (item,) = await waiting_on_parent(reader, ids["C"])
            assert "OnlyC" in text and "D-early" in text
            return batch(
                call(
                    "message_task",
                    {"id": ids["C"], "reply_to": item["permission_id"], "answer": "deny"},
                ),
                await self.answer("Y", text),
            )
        if step == "A.5":
            return wait(ids["Y"], ids["C"])
        if step == "Y.4":
            assert "reply-Y-only" in text
            return batch(await self.answer("Y2", text), wait(ids["Y2"]))
        if step == "Y2.2":
            assert "reply-Y2-only" in text and "reply-Y-only" not in text
            await self.reply.wait()
            return finish("Y2-private")
        if step == "Y.5":
            assert "Y2-private" in text
            return batch(call("send", {"text": "worker-delivery"}), finish("Y-private"))
        if step == "A.6":
            assert "Y-private" in text and "C-final" in text
            return call("manage_task", {"action": "resume", "id": ids["Y"], "text": "amend-Y"})
        if step == "A.7":
            return wait(ids["Y"])
        if step == "Y.6":
            assert "amend-Y" in text
            await self.amend.wait()
            return finish("Y-changed")
        if step == "A.8":
            assert "Y-changed" in text and ids["A"] in text
            return call("get_tasks", {"parent": ids["A"], "status": "done"})
        if step == "A.9":
            assert ids["D"] in text and ids["C"] in text
            missing = [
                call("get_tasks", {"id": ids[name]})
                for name, marker in (("C", "C-final"), ("D", "D-early"))
                if marker not in text
            ]
            if missing:
                return batch(*missing)
        if step in {"A.9", "A.10"}:
            assert all(item in text for item in MERGED.split()[1:])
            return batch(call("send", {"text": MERGED}), finish("merged"))
        raise AssertionError(f"unexpected response {step}")


async def test_local_nested_and_external_results_keep_their_owners(
    capacity, native_app, monkeypatch
):
    f = native_app
    agent = (await f.client.get("agents/v1/devices", headers=f.headers)).json()["instances"][0]
    scenario = Scenario(f.peer, agent["id"])
    original_reply = f.peer.reply
    original_resume = WorkResumer._resume

    async def session(command, result, **kwargs):
        if command["action"] == "prompt":
            result.update(session_id="s-" + command["id"], execution_id="t-" + command["id"])
        await original_reply(command, result, **kwargs)

    async def respond(app, request):
        return await scenario.respond(app, request)

    async def resume(owner, item, source):
        await scenario.first.wait()
        return await original_resume(owner, item, source)

    monkeypatch.setattr(f.peer, "reply", session)
    monkeypatch.setattr(WorkResumer, "_resume", resume)
    monkeypatch.setattr(DesktopNativeWorkScenario, "respond", respond)
    try:
        await send_prompt(f, "One parent, three children")
        # The reference server starts only Main's scheduler by default.
        await eventually(scenario.states, lambda rows: "A" in rows)
        assert scenario.scheduler.max_concurrency == capacity
        await scenario.scheduler.start()
        await eventually(
            scenario.states,
            lambda t: t.get("A") == t.get("Y") == "waiting_external" and len(f.peer.results) == 2,
        )
        await scenario.emit("D")
        await eventually(
            scenario.subscriptions,
            lambda rows: any(
                c["matched"] for c in rows[-1][1] if c["run_id"] == scenario.identities["D"]
            ),
        )
        assert scenario.requests["A"] == 3
        if capacity == 1:
            await scenario.emit("C", True)
        scenario.ask.set()
        await eventually(scenario.states, lambda t: t.get("Y") == "waiting_user")
        if capacity > 1:
            await scenario.emit("C", True)
        await scenario.emit("C", True)
        scenario.first.set()
        await eventually(
            scenario.states,
            lambda t: (
                scenario.requests["A"] >= 5 and t.get("A") == t.get("Y") == "waiting_external"
            ),
        )
        await scenario.emit("D")
        if capacity == 1:
            await scenario.emit("C")
        scenario.reply.set()
        if capacity > 1:
            await eventually(scenario.states, lambda t: t.get("Y") == "completed")
            await scenario.emit("C")
        await eventually(
            scenario.states,
            lambda t: scenario.requests["A"] >= 7 and t.get("A") == "waiting_external",
        )
        assert not (await scenario.subscriptions())[-1][1][0]["matched"]
        scenario.amend.set()
        final = await eventually(scenario.states, lambda t: t.get("A") == "completed")
    except TimeoutError as exc:
        raise AssertionError((await scenario.states(), scenario.observed, scenario.errors)) from exc
    finally:
        for gate in (scenario.ask, scenario.first, scenario.reply, scenario.amend):
            gate.set()
        if scenario.scheduler is not None:
            await scenario.scheduler.close()

    assert set(final.values()) == {"completed"}
    assert len(set(scenario.questions.values())) == 2
    replies = [c["arguments"] for c in f.peer.commands if c["action"] == "respond"]
    assert [r["native_request_id"] for r in replies] == ["permission-C"]
    assert replies[0]["operation_id"] == scenario.operations["C"]
    statuses = [status for status, _ in await scenario.subscriptions()]
    assert statuses == ["cancelled", "delivered", "delivered"]
    async with scenario.db.read_session() as reader:
        usage = (await reader.execute(select(budgets))).mappings().one()
        workers = (await reader.execute(select(work))).mappings().all()
        payloads = list(
            await reader.scalars(select(inputs.c.payload_json).where(inputs.c.kind == "subagent"))
        )
        outgoing = list(
            await reader.scalars(
                select(ChatEventModel.content).where(ChatEventModel.direction == "outbound")
            )
        )
    assert usage["root_id"] == scenario.identities["A"]
    assert usage["models"] == sum(scenario.requests.values())
    assert len(workers) == 5 and all(
        row["parent_work_id"] == scenario.identities[parent]
        for child, parent in (("Y2", "Y"), ("C", "A"), ("D", "A"), ("Y", "A"))
        for row in workers
        if row["goal"] == child
    )
    assert usage["tools"] == sum(row["tool_calls"] for row in workers)
    answers = [json.loads(json.loads(item)["text"]) for item in payloads if "reply_to" in item]
    for child in ("Y", "Y2"):
        (answer,) = [msg for msg in answers if msg["reply_to"] == scenario.questions[child]]
        assert answer["target_work_id"] == scenario.identities[child]
        assert answer["sender_work_id"] == scenario.identities["A" if child == "Y" else "Y"]
    assert outgoing.count("worker-delivery") == outgoing.count(MERGED) == 1
    assert not any("-private" in message for message in outgoing)
    root = next(row for row in workers if row["goal"] == "A")
    reads = {}
    for platform, person in (
        ("qq", None),
        ("telegram", json.loads(root["source_json"])["actor_person_id"]),
    ):
        scope = await _scope(scenario.db, platform, person)
        event = await _event(scenario.db, scope, f"read-{platform}")
        repository = WorkRepository(scenario.db)
        observer = await _control(repository, event, "reader", start=False)
        try:
            by_id = await observer._get_tasks({"view": "timeline", "id": scenario.identities["D"]})
            visible = await observer._get_tasks({"parent": root["id"], "status": "done"})
            reads[platform] = {
                "has_native_timeline": "timeline" in by_id,
                "result_refs": sorted(t["goal"] for t in visible["tasks"] if "result_ref" in t),
            }
        finally:
            await repository.release(observer.lease)
    expected = {
        row["goal"]: {"revision": row["revision"], "get_tasks": {"id": row["id"]}}
        for row in workers
        if row["parent_work_id"] == root["id"]
    }
    assert reads["qq"] == {"has_native_timeline": False, "result_refs": []}
    assert reads["telegram"] == {"has_native_timeline": True, "result_refs": ["C", "D"]}
    assert scenario.references == expected
    OUTPUT.mkdir(parents=True, exist_ok=True)
    artifact = {
        "capacity": capacity,
        "models": usage["models"],
        "tools": usage["tools"],
        "models_by_worker": scenario.requests,
        "worker_answers": len(scenario.questions),
        "merged": outgoing.count(MERGED),
        "external_reads": reads,
        "result_revisions": {key: item["revision"] for key, item in scenario.references.items()},
        "steps": scenario.observed,
        "waits": statuses,
        "native_answers": len(replies),
        "worker_sends": outgoing.count("worker-delivery"),
        "final": final,
    }
    (OUTPUT / f"nested-workers-{capacity}.json").write_text(
        json.dumps(artifact, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )


@pytest.mark.parametrize("case", ["public", "hidden", "moved", "whole"])
async def test_reading_a_split_instruction_after_its_first_dispatch(database, case):
    repo = WorkRepository(database)
    qq = await _scope(database, "qq")
    original = await _event(database, qq, "original")
    owner = await _control(repo, original, "A")
    identity = owner.current["id"]
    scope = qq
    if case == "moved":
        scope = await _scope(database, "telegram", original.author_person_id)
        await _move(repo, identity, await _event(database, scope, "move"))
    await repo.release(owner.lease)
    source = await _event(database, scope, "whole request and a separate obligation")
    actor = await _control(repo, source, "forward", start=False)
    assignment = source.content if case == "whole" else "only the selected instruction"
    try:
        receipt = await forward_input(actor, identity, source.id, assignment, "part-A")
    finally:
        await repo.release(actor.lease)
    resumed = await _control(repo, original, "A", start=False)
    resumed.current = await repo.get(identity)
    visible = frozenset({source.id}) if case in {"public", "whole"} else frozenset()
    initial = (ChatMessage("user", source.content if visible else "fresh"),)
    first = resumed.open_session("before")
    await first.restore(TurnTranscript(initial), visible_event_ids=visible)
    added = await resumed.take_inputs("first", observed_event_ids=visible)
    assert (assignment in repr(added)) == (case != "whole")
    for message in added:
        first.transcript.append(message)
    await first.save("paired")
    await resumed.confirm_inputs()
    second = resumed.open_session("after")
    restored = await second.restore(TurnTranscript(initial), visible_event_ids=visible)
    request = restored.request()
    projected = json.loads(request.messages[-1].content)["original_inputs"]
    await repo.release(resumed.lease)
    if case == "whole":
        assert not projected
    else:
        (item,) = projected
        assert item["input_id"] == receipt["input_id"] and item["event_id"] == source.id
        assert item["text"] == assignment
    assert repr(request).count(source.content) == int(bool(visible))
    OUTPUT.mkdir(parents=True, exist_ok=True)
    (OUTPUT / f"assigned-part-{case}.json").write_text(
        json.dumps({"public": bool(visible), "assigned_inputs": len(projected)}) + "\n"
    )
