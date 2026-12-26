"""E2E: a task keeps its delegations through Yuki's own failure, and knows them when it wakes.

Production 2026-12-26: a restart lost one model answer, the task failed with
``work_response_not_persisted``, and three delegations still running on somebody's computer
were cancelled with it; each later resume was refused and three new sessions started without
their context. In the same day 180 ``get_tasks`` calls mostly asked which subtasks and agents
a woken task had, 24 of 26 reads of an ACP agent's messages came back empty, and all 162
accepted dispatches were reported as ``unknown``.

Failure cases, written before the implementation:

Yuki fails (F)
F1  A runtime failure of the task cancels its delegations, or sends their computer a stop.
F2  A result that arrives meanwhile is dropped, or starts the failed task by itself.
F3  A result that was already there unread when the task failed is thrown away.
F4  The task's own ``fail``, or a person's cancel or giving up of the failed task, leaves
    the delegations running.
F5  Yuki's own workers of the failed task go on buying model requests for nobody.
F6  The resumed task cannot go on with a delegation it had.

A task wakes (W)
W1  The wake-up names an unfinished subtask without its state, its goal or its agent's name
    and ID, or that ID is refused by ``start_subtask``.
W2  A subtask that ended is missing, so that going on with it needs a lookup.
W3  The list grows with every subtask the task ever had.
W4  A person whose agent was shared with them is given the owner's instance ID, in the
    wake-up or on the record's card, which only the owner can use.

What the tools say (T)
T1  The messages of an agent that reports only its final answer are empty.
T2  An agent that did report messages shows its last one twice, a page repeats or drops one,
    or a text that came after the share was revoked is shown.
T3  An accepted dispatch without a receipt yet is called ``unknown``.

Real SQLite, TLS WebSocket and protocol-5 test device, real wakes; the model is scripted. The
artifact ``test-results/subtask-facts/result.json`` is byte-identical for identical input.
"""

import asyncio
import json
import time
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select, update
from tests.integration.test_delegation_wait_ownership_e2e import _done, _parts, _run, _story
from tests.integration.test_external_agent_bridge import (
    NativeComputer,
    accepted_work,
    directory,
    settled,
)
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_delegation import _delegate, _inputs, _row, _start
from tests.integration.test_shared_local_agent_e2e import _conversation, _person, _work

from yuki.external_agents.sharing import AgentShares
from yuki.runtime.subagent_repository import SubagentRepository
from yuki.runtime.work_journal import JournalUnavailable
from yuki.runtime.work_management import manage_work
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_supervisor import recover_failure

OUTPUT = Path(__file__).resolve().parents[2] / "test-results" / "subtask-facts"
FACTS = {}
HOUR = 3600


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    OUTPUT.mkdir(parents=True, exist_ok=True)
    (OUTPUT / "result.json").write_text(
        json.dumps(FACTS, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )


@pytest.fixture
async def computer(bridge):
    device = await NativeComputer(bridge).start()
    try:
        yield device
    finally:
        await device.close()


async def _set(bridge, identity, **values):
    async with bridge.database.immediate_session() as writer:
        await writer.execute(update(work).where(work.c.id == identity).values(**values))


async def _worker(bridge, control):
    """One of Yuki's own subtasks, queued."""
    return await SubagentRepository(control.repository).start(
        control.lease,
        control.current["id"],
        str(uuid4()),
        {"goal": "Yuki's own part"},
        admission_enabled=True,
    )


async def _manage(bridge, identity, action):
    async with bridge.database.immediate_session() as writer:
        revision = await writer.scalar(select(work.c.revision).where(work.c.id == identity))
        return await manage_work(writer, identity, revision, action)


async def _results(bridge, parent):
    return [
        row["state"]
        for row in await _inputs(bridge, parent)
        if row["kind"] == "subagent" and "worker-result" in row["source_key"]
    ]


async def _retired(bridge, computer):
    """The maintenance scan runs; what the computer was told to stop."""
    await bridge.service.reconcile()
    await asyncio.gather(*bridge.service._retiring.values())
    await settled(bridge)
    return [command["action"] for command in computer.commands if command["action"] == "cancel"]


# --------------------------------------------------------------------- Yuki fails


async def test_a_runtime_failure_keeps_what_runs_elsewhere(bridge, computer):
    instance, session_id = await directory(bridge)
    async with accepted_work(bridge) as control:
        parent = control.current["id"]
        done, first = await _delegate(bridge, control, instance, session_id, key="done")
        await _set(bridge, parent, state="running")
        await computer.event(first.id, "completed", {"status": "completed", "text": "one"})
        await settled(bridge)
        unread = await _results(bridge, parent)
        computer.native_session = "second-session"
        going, second = await _delegate(bridge, control, instance, key="going")
        own = await _worker(bridge, control)
        await recover_failure(control, JournalUnavailable("work_response_not_persisted"))
        failed = {
            "parent": (await _row(bridge, parent))["state"],
            "finished": (await _row(bridge, done))["state"],
            "running": (await _row(bridge, going))["state"],
            "own_worker": (await _row(bridge, own))["state"],
            "stops_sent": await _retired(bridge, computer),
            "unread_result": await _results(bridge, parent),
        }
        await computer.event(second.id, "completed", {"status": "completed", "text": "two"})
        await settled(bridge)
        later = {
            "parent": (await _row(bridge, parent))["state"],
            "running": (await _row(bridge, going))["state"],
            "results": await _results(bridge, parent),
        }
        await _manage(bridge, parent, "resume")
        resumed = {
            "parent": (await _row(bridge, parent))["state"],
            "results": await _results(bridge, parent),
        }
        await _set(bridge, parent, state="running")
        again = await control.tool_outcome(
            "manage_task", {"action": "resume", "id": going, "text": "one more"}, "again"
        )
        await settled(bridge)
        prompts = [c for c in computer.commands if c["action"] == "prompt"]
    FACTS["runtime_failure"] = {
        "failed": failed,
        "later": later,
        "resumed": resumed,
        "continued": {"ok": again.ok, "same_session": prompts[-1]["session_id"]},
    }
    assert unread == ["pending"]
    assert failed == {
        "parent": "failed",
        "finished": "completed",
        "running": "waiting_external",
        "own_worker": "cancelled",
        "stops_sent": [],
        "unread_result": ["pending"],
    }
    assert later == {"parent": "failed", "running": "completed", "results": ["pending"] * 2}
    assert resumed == {"parent": "queued", "results": ["pending"] * 2}
    assert again.ok and prompts[-1]["session_id"] == "second-session"


@pytest.mark.parametrize("ending", ["own_fail", "cancel", "given_up"])
async def test_an_ending_somebody_decided_stops_them(bridge, computer, ending):
    instance, session_id = await directory(bridge)
    async with accepted_work(bridge) as control:
        parent = control.current["id"]
        child, _operation = await _delegate(bridge, control, instance, session_id)
        await _set(bridge, parent, state="running")
        if ending == "own_fail":
            outcome = await control.tool_outcome(
                "manage_task", {"action": "fail", "text": "cannot be done"}, "fail"
            )
            assert outcome.ok, outcome
            await control.settle(pending_inputs=False)
        elif ending == "cancel":
            await _manage(bridge, parent, "cancel")
        else:
            await recover_failure(control, JournalUnavailable("work_response_not_persisted"))
            await _manage(bridge, parent, "cancel")
        FACTS[f"decided/{ending}"] = facts = {
            "parent": (await _row(bridge, parent))["state"],
            "child": (await _row(bridge, child))["state"],
            "stops_sent": await _retired(bridge, computer),
        }
    assert facts == {
        "parent": "failed" if ending == "own_fail" else "cancelled",
        "child": "cancelled",
        "stops_sent": ["cancel"],
    }


# ------------------------------------------------------------------- a task wakes


def _listed(story, who):
    _, live = _parts(story.requests(who)[-1])
    return live.get("subtasks")


async def test_a_woken_task_knows_its_subtasks(database, bridge):
    s = await _story("subtask_facts", database, bridge)

    async def body(s):
        first = await s.delegate(s.wait("p-1", seconds=HOUR))
        assert await s.tick("still_running", time.time() + HOUR + 1) == 1
        assert await s.woken("still_running", P=[s.wait("p-2", "D")]) == {"P": 1}
        running = _listed(s, "P")
        await s.ends(first, "第一轮结果")
        assert await s.tick("ended") == 1
        follow = (
            "start_subtask",
            {"goal": "再查一处", "executor": {"agent": running[0]["agent"]}, "cwd": "/E"},
            "E",
        )
        assert await s.woken("ended", P=[follow, _done("p-done")]) == {"P": 2}
        ended = _listed(s, "P")
        assert s.responder.results["E"].get("id"), s.responder.results["E"]
        for rows in (running, ended):
            for row in rows:
                row["id"] = s.name_of(row["id"])
                row["agent"] = {s.instance: "usable instance"}.get(row["agent"], row["agent"])
        FACTS["woken"] = {"while_running": running, "after_it_ended": ended}
        expected = {
            "id": "D",
            "goal": "修登录",
            "agent": "usable instance",
            "agent_label": "Local Claude",
        }
        assert running == [{**expected, "state": "running"}]
        assert ended == [{**expected, "state": "completed"}]

    await _run(s, body)


async def test_only_the_latest_ended_subtasks_are_listed(bridge, computer):
    instance, session_id = await directory(bridge)
    async with accepted_work(bridge) as control:
        going, _operation = await _delegate(bridge, control, instance, session_id)
        ended = [await _worker(bridge, control) for _ in range(8)]
        for age, identity in enumerate(reversed(ended)):
            await _set(bridge, identity, state="completed", updated=1_000_000.0 - age)
        rows = await SubagentRepository(control.repository).overview(control.current["id"])
    order = {identity: index for index, identity in enumerate([going, *ended])}
    FACTS["bounded"] = [
        {
            "id": order[row["id"]],
            **{k: v for k, v in row.items() if k not in {"id", "agent"}},
        }
        for row in rows
    ]
    assert [row["id"] for row in rows] == [going, *reversed(ended[-5:])]
    assert [row["state"] for row in rows] == ["running", *["completed"] * 5]
    assert rows[0]["agent"] == instance and "agent" not in rows[1]


async def test_a_grantee_is_given_the_agent_they_can_use(bridge, computer):
    instance, _ = await directory(bridge)
    borrower = await _person(bridge, "10002", private=True)
    entry = await _conversation(bridge, "inbound-10002-private")
    grant = await AgentShares(bridge.service).publish(
        bridge.actor, str(uuid4()), instance_id=instance, grantee=borrower, label="Review"
    )
    async with _work(bridge, borrower, entry) as control:
        child, _operation = await _delegate(bridge, control, grant["id"])
        read = await control.tool_outcome("get_tasks", {"id": child}, "read")
        card = read.model_payload()["card"]["executor"]["agent"]
        [listed] = await SubagentRepository(control.repository).overview(control.current["id"])
        computer.native_session = "their-second"
        second = await _start(control, "second", executor={"agent": card})
    FACTS["grantee"] = {
        "card": card == grant["id"],
        "wake_up": listed["agent"] == grant["id"],
        "accepted": second.ok,
    }
    assert FACTS["grantee"] == {"card": True, "wake_up": True, "accepted": True}


# ------------------------------------------------------------- what the tools say


async def _messages(control, child, **more):
    view = await control.tool_outcome(
        "get_tasks", {"id": child, "view": "messages", **more}, str(uuid4())
    )
    assert view.ok, view
    data = view.model_payload()
    return [item["text"] for item in data["recent_messages"]], data.get("next_cursor")


async def test_a_final_answer_is_a_message_once(bridge, computer):
    instance, session_id = await directory(bridge)
    async with accepted_work(bridge) as control:
        silent, first = await _delegate(bridge, control, instance, session_id, key="silent")
        chunk = {"native": {"sessionUpdate": "agent_message_chunk", "content": {"text": "par"}}}
        await computer.event(first.id, "progress", chunk)
        await computer.event(first.id, "completed", {"status": "completed", "text": "answer 1"})
        await settled(bridge)
        await _set(bridge, control.current["id"], state="running")
        again = await control.tool_outcome(
            "manage_task", {"action": "resume", "id": silent, "text": "more"}, "again"
        )
        assert again.ok, again
        await settled(bridge)
        second = [c for c in computer.commands if c["action"] == "prompt"][-1]
        await computer.event(second["id"], "completed", {"status": "completed", "text": "answer 2"})
        await settled(bridge)
        computer.native_session = "talking-session"
        talking, third = await _delegate(bridge, control, instance, key="talking")
        for text in ("step 1", "the end"):
            await computer.event(
                third.id, "progress", {"item": {"type": "agentMessage", "text": text}, "text": text}
            )
        await computer.event(third.id, "completed", {"status": "completed", "text": "the end"})
        await settled(bridge)
        whole, _ = await _messages(control, silent)
        newest, cursor = await _messages(control, silent, limit=1)
        older, last = await _messages(control, silent, limit=1, cursor=cursor)
        spoken, _ = await _messages(control, talking)
    FACTS["messages"] = {"final_only": whole, "pages": [newest, older], "spoken": spoken}
    assert whole == ["answer 2", "answer 1"]
    assert (newest, older, last) == (["answer 2"], ["answer 1"], None)
    assert spoken == ["the end", "step 1"]


async def test_a_final_answer_after_the_revocation_stays_hidden(bridge, computer):
    instance, _ = await directory(bridge)
    borrower = await _person(bridge, "10002", private=True)
    entry = await _conversation(bridge, "inbound-10002-private")
    shares = AgentShares(bridge.service)
    grant = await shares.publish(
        bridge.actor, str(uuid4()), instance_id=instance, grantee=borrower, label="Review"
    )
    async with _work(bridge, borrower, entry) as control:
        child, operation = await _delegate(bridge, control, grant["id"])
        await shares.revoke(bridge.actor, grant["id"], str(uuid4()), stop=False)
        await computer.event(operation.id, "completed", {"status": "completed", "text": "hidden"})
        await settled(bridge)
        FACTS["revoked"], _ = await _messages(control, child)
    assert FACTS["revoked"] == []


async def test_an_accepted_dispatch_is_not_called_unknown(bridge, computer):
    instance, session_id = await directory(bridge)
    computer.hold = {"prompt"}
    async with accepted_work(bridge) as control:
        started = await _start(control, executor={"agent": instance}, session=session_id)
        operation = started.data["dispatch"]["operation_id"]
    FACTS["dispatch"] = {
        key: value for key, value in started.data["dispatch"].items() if key != "operation_id"
    }
    assert started.ok and operation
    assert FACTS["dispatch"] == {"status": "submitted", "pending": True}
