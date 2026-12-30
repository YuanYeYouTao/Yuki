"""Real Work ownership and explicit finish at the protocol boundary.

Static replies could hide stale no_active_work, a fabricated or repeated owner, a
broken tool pair or changed request prefix. Also exercise denied admission, loss
of a later wait, partial/unknown receipts, and both orders of send plus finish.
Synthetic model and gateway only. See test-results/work-explicit-finish/.
"""

import json
from itertools import pairwise
from pathlib import Path

import pytest
from sqlalchemy import select
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration import test_send_end_turn_e2e as chat
from tests.integration import test_work_foreground_e2e as foreground
from tests.integration.test_work_wake_rule_e2e import _calls
from tests.support.provider_wire import wire_calls_and_results
from tests.unit.test_history_dispatch_ownership import retry_due_now

from yuki.llm.base import LLMUnavailableError
from yuki.persistence.database import Database
from yuki.runtime.work_schema_v1 import journal, work
from yuki.runtime.work_session import WorkSession
from yuki.runtime.work_wait_schema import waits

OUT = Path("test-results/work-explicit-finish")
FINISH = ("manage_task", {"action": "finish", "result": "checked"}, "complete")
SEND = ("send", {"text": "first"}, "a")
WAIT = ("wait", {"for": [{"seconds": 3600}]}, "wait")
OTHER = ("read_chat", {"limit": 1}, "more")
LOOK = ("get_tasks", {}, "look")
REFUSED = ("manage_task", {"action": "resume", "id": "absent"}, "no")


def _context(payload):
    # Only decode the Host block, not the static developer instructions about it.
    parts = []
    for index, item in enumerate(payload.get("input", payload.get("messages"))):
        content = item.get("content", "")
        if isinstance(content, list):
            content = "".join(p.get("text", "") for p in content)
        for block in (content or "").split("<runtime_context>\n")[1:]:
            body, _, _ = block.partition("\n</runtime_context>")
            if body.startswith("{"):
                parts.append((index, json.loads(body)))
    return parts


@chat.dialects
@pytest.mark.parametrize(
    ("case", "batches"),
    [
        ("send_finish", [[chat.READ], [SEND, FINISH]]),
        ("finish_send", [[chat.READ], [FINISH, SEND]]),
        ("late_finish", [[chat.READ], [chat.FIRST], [FINISH]]),
        ("still_waiting", [[chat.READ], [chat.FIRST], [WAIT]]),
        ("multi", [[LOOK], [chat.READ, OTHER], [SEND, FINISH]]),
        ("refused_then_read", [[REFUSED, chat.READ], [SEND, FINISH]]),
        ("rejected", [[chat.READ], [SEND, FINISH]]),
        ("unknown", [[chat.READ], [SEND, FINISH]]),
        ("partial", [[chat.READ], [("send", {"text": "first\nlost\nnever"}, "a"), FINISH]]),
    ],
)
async def test_automatic_admission_is_visible_without_changing_decisions(
    database, tmp_path, monkeypatch, vendor, protocol, case, batches
):
    monkeypatch.setattr(chat, "OUT", OUT)
    report, wire = await chat._run(database, tmp_path, vendor, protocol, case, batches)
    async with database.read_session() as reader:
        row = (await reader.execute(select(work))).mappings().one()
    bodies = [payload.get("input", payload.get("messages")) for payload in wire]
    contexts = [_context(payload) for payload in wire]
    owners = [
        [(index, state) for index, state in blocks if "work_id" in state] for blocks in contexts
    ]
    report.update(
        admission=[len(items) for items in owners],
        states=[[state.get("state") for _, state in blocks] for blocks in contexts],
        result=json.loads(row["checkpoint_json"]).get("sync_result"),
        goal=row["goal"],
    )
    chat._write(case, protocol, report)
    assert report["requests"] == report["invocations"] == len(batches), report
    assert report["goal"] == ""
    if case == "still_waiting":
        assert report["work"] == ["waiting_external"] and report["waits"] == 1
    else:
        assert report["work"] == ["completed"] and report["result"] == "checked", report
    expected = {
        "partial": ["succeeded", "uncertain"],
        "unknown": ["uncertain"],
        "rejected": ["failed"],
    }.get(case, ["succeeded"])
    assert [s for s, _ in report["receipts"]] == expected
    assert len(report["events"]) == expected.count("succeeded")
    assert report["physical"] == (["first", "lost"] if case == "partial" else ["first"])

    entered = 2 if case == "multi" else 1
    assert contexts[0][0][1]["state"] == "no_active_work"
    assert report["admission"] == [0] * entered + [1] * (len(wire) - entered), report
    for before, after in pairwise(bodies):
        assert after[: len(before)] == before
    position, active = owners[entered][0]
    assert active["state_scope"] == "current_activation"
    assert active["state"] == "running" and active["work_id"] == row["id"]
    assert active["goal"] == row["goal"] and "reply_hint" not in active
    assert position > max(
        i
        for i, item in enumerate(bodies[entered])
        if item.get("role") == "tool" or item.get("type") == "function_call_output"
    )
    _, pairs = wire_calls_and_results(wire[entered], protocol)
    assert [key for key, _ in pairs] == [key for batch in batches[:entered] for _, _, key in batch]


@chat.dialects
@pytest.mark.parametrize("case", ["send_wait", "wait_send", "later_wait", "question"])
async def test_wait_from_actual_receipt(database, tmp_path, monkeypatch, vendor, protocol, case):
    """A known run can share a batch with progress. A new question needs its receipt."""
    monkeypatch.setattr(chat, "OUT", OUT)
    start = ("start_subtask", {"goal": "check"}, "start")
    question = case == "question"

    def decide(payload):
        _, results = wire_calls_and_results(payload, protocol)
        receipts = dict(results)
        if question:
            condition = {"question_event_id": json.loads(receipts["a"])["event_id"]}
        else:
            condition = {"run": json.loads(receipts["start"])["id"]}
        wait = ("wait", {"for": [condition]}, "wait")
        if case == "send_wait":
            return [SEND, wait]
        if case == "wait_send":
            return [wait, SEND]
        return [wait]

    batches = [[chat.READ if question else start]]
    if case in {"later_wait", "question"}:
        batches.append([SEND])
    batches.append(decide)
    report, wire = await chat._run(
        database, tmp_path, vendor, protocol, case, batches, subagents_enabled=True
    )
    async with database.read_session() as reader:
        wait = (
            (await reader.execute(select(waits).where(waits.c.status == "active"))).mappings().one()
        )
        root = (
            (await reader.execute(select(work).where(work.c.id == wait["work_id"])))
            .mappings()
            .one()
        )
        child = await reader.scalar(select(work.c.id).where(work.c.parent_work_id == root["id"]))
    (condition,) = json.loads(wait["conditions_json"])
    report.update(
        child=child,
        condition=condition,
        owner=root["state"],
        descriptions={
            schema["name"]: schema["description"]
            for tool in wire[-1]["tools"]
            if (schema := tool.get("function", tool))["name"] in {"send", "manage_task", "wait"}
        },
    )
    chat._write(case, protocol, report)
    assert report["requests"] == report["invocations"] == len(batches), report
    assert report["physical"] == ["first"]
    assert report["events"] == [[report["receipts"][0][1], "first"]]
    if question:
        assert report["owner"] == "waiting_user"
        assert condition["question_event_id"] == report["events"][0][0]
    else:
        assert report["owner"] == "waiting_external"
        assert condition["run_id"] == child and child


@chat.dialects
async def test_query_and_denied_resume_do_not_create_a_work(
    database, tmp_path, monkeypatch, vendor, protocol
):
    monkeypatch.setattr(chat, "OUT", OUT)
    report, wire = await chat._run(
        database, tmp_path, vendor, protocol, "neutral", [[REFUSED, LOOK], [chat.FIRST]]
    )
    assert report["work"] == [] and len(wire) == 2
    assert all("work_id" not in state for payload in wire for _, state in _context(payload))
    assert report["physical"] == ["first"]


@pytest.mark.parametrize("cut", ["response", "paired"])
async def test_reopened_owner_before_first_followup(database, tmp_path, monkeypatch, cut):
    """Death at either journal boundary must neither hide the owner nor replay the send."""

    def respond(request):
        if len(provider.entered) == 1:
            return _calls(chat.READ, SEND)
        return _calls(FINISH)

    provider = scene.ScriptedProvider(respond)
    env, harness, _, settings = await scene._private_scene(database, tmp_path, provider)
    save = WorkSession.save

    async def die_after_save(session, phase, *args, **kwargs):
        await save(session, phase, *args, **kwargs)
        if phase == cut and len(provider.entered) == 1:
            raise LLMUnavailableError("lost host before followup")

    async def die_before_dispatch(*args, **kwargs):
        raise LLMUnavailableError("lost host after admission")

    with monkeypatch.context() as patch:
        if cut == "response":
            coordinator = harness.processor._chat.runtime.runner._tool_coordinator
            patch.setattr(coordinator, "execute_batch", die_before_dispatch)
        else:
            patch.setattr(WorkSession, "save", die_after_save)
        await harness.processor.handle(scene._private(env, "check", "check"), MemorySender())
    (saved,) = await scene._rows(database, journal)
    assert saved["phase"] == cut
    assert foreground._outbound(env) == int(cut == "paired")
    await database.close()
    reopened = Database(database.url)
    try:
        resumed, router = foreground._reopen(reopened, settings, provider, env)
        await retry_due_now(reopened)
        await foreground._drain(reopened, resumed, router)
        (owner,) = await scene._rows(reopened, work)
        assert len(provider.entered) == owner["model_requests"] == 2, (
            owner["state"],
            owner["reason"],
        )
        contexts = _context(
            {"messages": [{"content": m.content} for m in provider.entered[1].messages]}
        )
        evidence = {
            "owner": [q["work_id"] == owner["id"] for _, q in contexts if "work_id" in q],
            "requests": owner["model_requests"],
            "physical": foreground._outbound(env),
            "state": owner["state"],
        }
        monkeypatch.setattr(chat, "OUT", OUT)
        chat._write(cut, "reopened", evidence)
        assert evidence["owner"] == [True]
        assert evidence["physical"] == 1 and evidence["state"] == "completed"
    finally:
        await reopened.close()
