"""Corrections at the Main prompt / Work / Social boundary.

Failure cases before implementation:
* A task needs the recipient clarified but the system asks Main to finish or
  watch the next message. A probe reaches a possible recipient, or the wait
  uses an inbound ID, a platform ID or an unconfirmed send.
* An unquoted correction arrives without a current Work. A business lookup
  auto-admits another root before the directory/hand-off, update has no
  owner, or resuming changes the original request, work ID or recipient.
* An uncertain send is retried or described as confirmed. The specific
  operation must remain available to the original Work for verification.
* The first lookup auto-registers B. A clarification must retain that B
  while A is active. Resuming by ID alone wakes B but drops the correction.
  A migrated destination also needs explicit forwarding of the original input.
* Multiple new messages arrive during A. Adopting them wholesale swallows
  independent B, or a correction creates a third root. Each decision needs
  its own presented internal event, not a guess at the most recent request.

Exercise actual private QQ processing, model requests, SQLite, scheduler,
and Social with scripted decisions and a fake gateway. This checks visible
guidance and the routes it describes, not model choice rates. Run with
pytest -q tests/integration/test_work_followup_prompt_e2e.py. Each attempt
writes test-results/tool-result-delivery/<node digest>/attempt-*/evidence.json.
"""

import asyncio
import json
import re

from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_work_foreground_e2e import _drain
from tests.support.canonical_identity import ensure_person
from tests.support.event_seed import seed_scoped_event

from yuki.domain.conversations import ConversationScope
from yuki.domain.messages import ChatResponse
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_wait_schema import waits


def _system(request):
    return "\n".join(message.content for message in request.messages if message.role == "system")


def _guidance(request, *words):
    return [
        sentence
        for sentence in re.split(r"[。\n]", _system(request))
        if all(word in sentence for word in words)
    ]


async def test_unquoted_recipient_correction(
    database, tmp_path, monkeypatch, tool_delivery_evidence
):
    _, facts = tool_delivery_evidence
    call = scene._call
    correction = "改成发给林小夏，不是另一个小林"
    goal = "把明天改到三点的通知转告小林"

    def respond(request):
        tools = scene._tool_results(request)
        match len(provider.entered):
            case 1:
                return call("manage_task", {"action": "start", "goal": goal}, "open")
            case 2:
                return call("send", {"text": "你指的是哪位小林？"}, "ask")
            case 3:
                facts["question"] = tools["ask"]["event_id"]
                return call("wait", {"for": [{"question_event_id": facts["question"]}]}, "wait")
            case 4:
                assert provider.ownership[-1] is None and correction in scene._plain(request)
                facts["correction"] = scene._shown_event(request, correction)
                return call("get_tasks", {}, "directory")
            case 5:
                (candidate,) = tools["directory"]["tasks"]
                assert candidate["goal"] == goal and candidate["id"] == original["id"]
                args = {"action": "resume", "id": candidate["id"], "event_id": facts["correction"]}
                return call("manage_task", args, "route")
            case 6:
                assert correction in scene._plain(request)
                return call("find_contacts", {"name": "林小夏"}, "contact")
            case 7:
                (contact,) = tools["contact"]["items"]
                assert contact["id"] == recipient
                args = {"target": {"person_id": contact["id"]}, "text": "明天改到三点"}
                return call("send", args, "deliver")
            case 8:
                facts["sent"] = tools["deliver"]["status"]
                target = {"operation_id": tools["deliver"]["operation_id"]}
                return call("read_chat", {"target": target}, "check")
            case 9:
                checked = tools["check"]["receipt"]
                facts["checked"] = checked["receipt_status"]
                assert checked["operation_id"] == tools["deliver"]["operation_id"]
                return call("send", {"text": "发给林小夏的消息尚未确认送达。"}, "report")
            case _:
                return "done"

    provider = scene.ScriptedProvider(respond)
    env, harness, _, _ = await scene._private_scene(database, tmp_path, provider)
    async with database.immediate_session() as writer:
        recipient = await ensure_person(writer, "11022", display_name="林小夏")
        await ensure_person(writer, "11023", display_name="林小秋")
    for peer in ("11022", "11023"):
        await seed_scoped_event(
            env.service.writer,
            scope=ConversationScope.private(env.bot.self_id, peer),
            origin_key=f"known-{peer}",
            sender_user_id=peer,
            direction="inbound",
            content="你好",
        )
    assert await env.router.cas_takeover_person(recipient) == "taken"
    api = env.bot.call_api

    async def lose_confirmation(action, **params):
        result = await api(action, **params)
        if action == "send_private_msg" and str(params["user_id"]) == "11022":
            raise TimeoutError
        return result

    monkeypatch.setattr(env.bot, "call_api", lose_confirmation)
    handle = harness.processor.handle
    await handle(scene._private(env, goal, "ask-owner"), MemorySender())
    (original,) = await scene._rows(database, work)
    assert original["state"] == "waiting_user"
    (waiting,) = await scene._rows(database, waits)
    (condition,) = json.loads(waiting["conditions_json"])
    assert condition["question_event_id"] == facts["question"]
    assert [str(msg["user_id"]) for msg in scene._private_sends(env)] == ["10001"]
    await handle(scene._private(env, correction, "correction"), MemorySender())
    (queued,) = await scene._rows(database, work)
    assert queued["id"] == original["id"] and queued["state"] == "queued"
    await _drain(database, harness, env.router)
    (finished,) = await scene._rows(database, work)
    assert finished["id"] == original["id"] and finished["source_json"] == original["source_json"]
    assert finished["state"] == "completed"
    assert set(provider.ownership[5:]) == {original["id"]}
    facts["recipients"] = [str(msg["user_id"]) for msg in scene._private_sends(env)]
    assert facts["recipients"] == ["10001", "11022", "10001"]
    assert facts["sent"] == "unknown" and facts["checked"] in {"unknown", "uncertain"}

    facts["original_work_resumed"] = finished["id"] == original["id"]
    neutral = provider.entered[3]
    facts["guidance"] = {
        "ask_by_receipt": _guidance(neutral, "send", "wait", "question_event_id"),
        "explicit": _guidance(neutral, "整条", "resume", "event_id"),
        "wake_only": _guidance(neutral, "唤醒", "不", "交回"),
        "no_probe": _guidance(neutral, "试发"),
        "verify_uncertain": _guidance(neutral, "operation_id", "read_chat", "不重发"),
    }
    assert "wait 等待 message" not in _system(neutral)
    assert all(facts["guidance"].values()), facts


async def test_split_corrections_from_independent_request(
    database, tmp_path, tool_delivery_evidence
):
    _, facts = tool_delivery_evidence
    call = scene._call
    goal = "整理项目周报"
    other = "另开一项，整理差旅票据"

    def respond(request):
        match len(provider.entered):
            case 1:
                return call("manage_task", {"action": "start", "goal": goal}, "open")
            case 2:
                return call("get_tasks", {}, "check")
            case 3:
                assert all(f"event_id={event}" in scene._plain(request) for event in events)
                facts["batch_guidance"] = scene._plain(request).count("只答插话用")
                adopt = {"action": "update", "event_ids": [events[0], events[2]]}
                split = {"action": "start", "event_id": events[1], "goal": other}
                return ChatResponse(
                    "",
                    0,
                    tool_calls=(
                        *call("manage_task", adopt, "adopt").tool_calls,
                        *call("manage_task", split, "split").tool_calls,
                    ),
                )
            case _:
                return "done"

    provider = scene.ScriptedProvider(respond, pauses={2})
    env, harness, _, _ = await scene._private_scene(database, tmp_path, provider)
    handle = harness.processor.handle
    events = []
    active = asyncio.create_task(handle(scene._private(env, goal, "original"), MemorySender()))
    try:
        await provider.wait(2)
        for key, text in (("first", "周报写中文"), ("new", other), ("last", "周报附上数据")):
            await handle(scene._private(env, text, key), MemorySender())
            events.append(await scene._event_id(database, key))
    finally:
        provider.release[2].set()
        await asyncio.wait_for(active, 10)
    await _drain(database, harness, env.router)
    roots = {row["goal"]: row for row in await scene._rows(database, work)}
    assert set(roots) == {goal, other}
    assert json.loads(roots[other]["source_json"])["trigger_event_id"] == events[1]
    rows = await scene._rows(database, inputs, inputs.c.work_id == roots[goal]["id"])
    decisions = {row["event_id"]: row["disposition"] for row in rows}
    facts["decisions"] = [decisions[event] for event in events]
    assert facts["decisions"] == ["adopted", "transferred", "adopted"]
    request = provider.entered[2]
    facts["adopt_related"] = _guidance(request, "update", "event_ids")
    facts["split_by_event"] = _guidance(request, "独立", "event_id", "start")
    assert facts["adopt_related"] and facts["split_by_event"]
    assert facts["batch_guidance"] == 1


async def test_forward_recipient_to_auto_admitted_work_while_busy(
    database, tmp_path, tool_delivery_evidence
):
    _, facts = tool_delivery_evidence
    call = scene._call
    question = "你指的是哪位收件人？"
    correction = "通知发给小夏"
    goal = "通知小林明天开会"
    independent = "核对周报的数据"

    def respond(request):
        results = scene._tool_results(request)
        match len(provider.entered):
            case 1:
                return call("find_contacts", {"name": "小林"}, "lookup")
            case 2:
                return call("send", {"text": question}, "ask")
            case 3:
                event = results["ask"]["event_id"]
                return call("wait", {"for": [{"question_event_id": event}]}, "wait")
            case 4:
                return call("manage_task", {"action": "start", "goal": independent}, "start")
            case 5:
                return call("get_tasks", {}, "inspect")
            case 6:
                assert correction in scene._plain(request)
                args = {
                    "action": "resume",
                    "id": original["id"],
                    "event_id": reply,
                    "text": correction,
                }
                return call("manage_task", args, "forward")
            case _:
                return "done"

    provider = scene.ScriptedProvider(respond, pauses={5})
    env, harness, _, _ = await scene._private_scene(database, tmp_path, provider)
    handle = harness.processor.handle
    await handle(scene._private(env, goal, "notify"), MemorySender())
    (original,) = await scene._rows(database, work)
    assert json.loads(original["checkpoint_json"])["admission"] == "host_execution"
    assert original["state"] == "waiting_user"
    active = asyncio.create_task(handle(scene._private(env, independent, "weekly"), MemorySender()))
    try:
        await provider.wait(5)
        await handle(scene._private(env, correction, "reply"), MemorySender())
        reply = await scene._event_id(database, "reply")
    finally:
        provider.release[5].set()
        await asyncio.wait_for(active, 10)
    await _drain(database, harness, env.router)
    roots = await scene._rows(database, work)
    assert len(roots) == 2 and all(row["state"] == "completed" for row in roots)
    by_owner = {
        row["work_id"]: row
        for row in await scene._rows(database, inputs, inputs.c.event_id == reply)
    }
    other = next(row["id"] for row in roots if row["goal"] == independent)
    assert by_owner[other]["disposition"] == "transferred"
    facts["forwarded"] = json.loads(by_owner[original["id"]]["payload_json"])["text"]
    assert facts["forwarded"] == correction
    facts["resumed_with_correction"] = any(
        owner == original["id"] and correction in scene._plain(request)
        for owner, request in zip(provider.ownership, provider.entered, strict=True)
    )
    assert facts["resumed_with_correction"]
    facts["explicit_forward"] = _guidance(
        provider.entered[5], "移动", "另一", "resume", "event_id", "text"
    )
    assert facts["explicit_forward"]
