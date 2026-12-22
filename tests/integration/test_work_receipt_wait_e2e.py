"""S5, S7, S8, S12, S19 at real SQLite, Work, Social and local protocol boundaries.

Failure conditions recorded before changes:
* An early correction committed late is lost, mutates a completed root,
  or only changes its label. A temporary answer replaces the original goal.
* A crash after sending a question repeats it, forgets the already paid wait,
  or invents a wait where only the question text had been submitted.
* Two members wait on their own questions. A foreign quote or redelivery
  consumes the wrong wait, creates another input, or repeats a send.
* After a withdrawal, a later part still leaves the gateway. A late success
  or lost confirmation of a claimed part is hidden, or replay tries it again.
* Worker/peer completions replace a person's answer, wake the wrong owner,
  strand an early answer after restart, or reopen a completed root.

Group messages explicitly set mentions_bot. The provider fixes the decisions.
Use YUKI_COMPLETION_DIR=test-results/work-receipt-wait pytest -q <this file>.
"""

import asyncio
import json
from contextvars import Context
from dataclasses import replace

import pytest
from tests.conftest import MemorySender, make_settings
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_external_agent_bridge import NativeComputer, directory, settled
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_work_completion_lookup_e2e import Script, start
from tests.integration.test_work_completion_lookup_e2e import evidence as evidence
from tests.integration.test_work_foreground_e2e import _drain, _outbound, _reopen
from tests.support.canonical_identity import ensure_person
from tests.support.runtime_execution import make_child_executor
from tests.support.work_deployment import redeploy
from tests.unit.test_history_dispatch_ownership import retry_due_now

from yuki.domain.messages import SenderIdentity
from yuki.identity.db_models import PresenceModel
from yuki.llm.base import LLMUnavailableError
from yuki.persistence.database import Database
from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits
from yuki.social.db_models import SocialOperationModel
from yuki.social.repository import model_status


def arm(results, label):
    target = results["ask-" + label]["event_id"]
    return "wait", {"for": [{"question_event_id": target}]}, "wait-" + label


async def quoted(database, message, question):
    async with database.read_session() as reader:
        sent = await reader.get(ChatEventModel, question)
    return replace(
        message,
        reply_to_event_id=question,
        reply_to_message_id=sent.native_message_id,
        reply_sender_user_id=message.bot_user_id,
    )


@pytest.mark.parametrize("paid_wait", [False, True])
async def test_restart_in_question_gap(database, tmp_path, monkeypatch, evidence, paid_wait):
    script = Script(evidence)
    env, harness, chat, settings = await scene._private_scene(database, tmp_path, script.provider)
    runner = chat.runtime.runner
    execute = runner._execute_control_call

    async def interrupt(call, *args, **kwargs):
        if call.id == "wait-A":
            raise LLMUnavailableError("after wait response, before registration")
        return await execute(call, *args, **kwargs)

    def stop(results):
        if paid_wait:
            return arm(results, "A")
        raise LLMUnavailableError("before wait response")

    monkeypatch.setattr(runner, "_execute_control_call", interrupt)
    message = scene._private(env, "文件发给小林", "request")
    evidence["inputs"].append(message.text)
    script.queue.extend([start("传文件", "start"), ("send", {"text": "哪位小林？"}, "ask-A"), stop])
    await harness.processor.handle(message, MemorySender())
    assert _outbound(env) == 1 and not await scene._rows(database, waits)
    (root,) = await scene._rows(database, work)
    question = script.results["ask-A"]["event_id"]
    await database.close()
    reopened = Database(database.url)
    try:
        await retry_due_now(reopened)
        new, router = _reopen(reopened, settings, script.provider, env)
        if not paid_wait:
            script.queue.append("NO_REPLY")
        await _drain(reopened, new, router)
        rows = await scene._rows(reopened, waits)
        assert len(rows) == int(paid_wait)
        (after,) = await scene._rows(reopened, work)
        assert after["id"] == root["id"] and _outbound(env) == 1
        assert after["state"] == ("waiting_user" if paid_wait else "completed")
        if paid_wait:
            (condition,) = json.loads(rows[0]["conditions_json"])
            assert condition["question_event_id"] == question
            assert after["model_requests"] == root["model_requests"]
    finally:
        await reopened.close()


async def test_two_group_questions_ignore_wrong_speaker_and_duplicate(database, tmp_path, evidence):
    script = Script(evidence)
    env, harness, _, _ = await scene._private_scene(database, tmp_path, script.provider)
    async with database.immediate_session() as writer:
        peer = await ensure_person(writer, "10002")

    def message(label, text, key):
        m = scene._group(env, text, key)
        return m if label == "A" else replace(m, person_id=peer, sender=SenderIdentity("10002"))

    for label in ("A", "B"):
        await script.turn(
            harness,
            message(label, "请帮忙", label),
            start(label, label),
            ("send", {"text": label + " 要发给谁？"}, "ask-" + label),
            lambda r, name=label: arm(r, name),
        )
    before = await scene._rows(database, waits)
    assert len(before) == 2 and all(item["status"] == "active" for item in before)
    question = script.results["ask-A"]["event_id"]
    foreign = await quoted(database, message("B", "发给小明", "foreign"), question)
    await script.turn(harness, foreign, "NO_REPLY")
    assert await scene._rows(database, waits) == before
    answer = await quoted(database, message("A", "发给小林", "answer"), question)
    evidence["inputs"].append({"text": answer.text, "quote": question, "person": answer.person_id})
    await harness.processor.handle(answer, MemorySender())
    repeat = await harness.processor.handle(answer, MemorySender())
    assert repeat.reason == "duplicate_delivery"
    rows = {row["work_id"]: row for row in await scene._rows(database, waits)}
    a, b = (script.results[key]["id"] for key in ("A", "B"))
    assert rows[b]["status"] == "active" and rows[a]["status"] == "delivered"
    event = await scene._event_id(database, "answer")
    (received,) = await scene._rows(database, inputs, inputs.c.event_id == event)
    assert received["work_id"] == a and _outbound(env) == 2
    assert not await scene._rows(database, inputs, inputs.c.work_id == b)


@pytest.mark.parametrize("boundary", ["before_claim", "in_flight_success", "in_flight_timeout"])
async def test_revoke_between_send_parts(database, tmp_path, monkeypatch, evidence, boundary):
    """Disable the sending presence at a controlled physical dispatch boundary."""
    script = Script(evidence)
    env, harness, _, _ = await scene._private_scene(database, tmp_path, script.provider)
    effect, api = env.service._effect, env.bot.call_api
    attempts = []

    async def revoke():
        evidence["at_revocation"] = await scene._rows(database, SocialOperationModel.__table__)
        async with database.immediate_session() as writer:
            presence = await writer.get(PresenceModel, env.presence)
            presence.enabled = False

    async def after_part(*args, **kwargs):
        result = await effect(*args, **kwargs)
        if boundary == "before_claim" and len(attempts) == 1:
            await revoke()
        return result

    async def remote(action, **kwargs):
        if action == "send_group_msg":
            attempts.append(kwargs)
            if len(attempts) == 2 and boundary.startswith("in_flight"):
                await revoke()
                if boundary == "in_flight_timeout":
                    raise TimeoutError("lost physical receipt")
        return await api(action, **kwargs)

    monkeypatch.setattr(env.service, "_effect", after_part)
    monkeypatch.setattr(env.bot, "call_api", remote)
    evidence["attempts"] = attempts
    await script.turn(
        harness,
        scene._group(env, "分三条发", "dispatch"),
        ("send", {"text": "first report\nsecond report\nthird report"}, "publish"),
        "NO_REPLY",
    )
    result = script.results["publish"]
    rows = await scene._rows(database, SocialOperationModel.__table__)
    (parent,) = [row for row in rows if row["planned_parts"]]
    assert parent["planned_parts"] == 3 and parent["id"] == result["operation_id"]
    expected = [
        "succeeded",
        {
            "before_claim": "prepared",
            "in_flight_success": "succeeded",
            "in_flight_timeout": "uncertain",
        }[boundary],
        "prepared",
    ]
    assert len(attempts) == (1 if boundary == "before_claim" else 2)
    parts = sorted(
        (row for row in rows if row["action"] == "send_message"),
        key=lambda row: row["tool_call_id"],
    )
    assert [row["status"] for row in parts] == expected
    assert [part["status"] for part in result["parts"]] == [
        model_status(status) for status in expected
    ]
    assert result["status"] != "succeeded"
    assert sum(row["event_id"] is not None for row in rows) == expected.count("succeeded")
    assert len([r for r in evidence["at_revocation"] if r["status"] == "executing"]) == int(
        boundary != "before_claim"
    )
    # Restoring the connection does not turn a technical replay into a new send.
    async with database.immediate_session() as writer:
        presence = await writer.get(PresenceModel, env.presence)
        presence.enabled = True
    replay = replace(env.context, turn_id=parent["source_turn_id"], call_id=parent["tool_call_id"])
    evidence["replay"] = await env.service.execute(
        "send", {"text": "first report\nsecond report\nthird report"}, replay
    )
    assert [part["status"] for part in evidence["replay"]["parts"]] == expected
    assert len(attempts) == (1 if boundary == "before_claim" else 2)


def steer(results):
    return (
        "message_task",
        {"id": results["remote"]["id"], "mode": "steer", "text": "顺手检查格式"},
        "steer",
    )


async def reject(bridge, peer, evidence, parent):
    (command,) = peer.held
    await peer.answer(command, {"error": "native_busy", "executed": False, "pending": False})
    await settled(bridge)
    (failure,) = await scene._rows(
        bridge.database, inputs, inputs.c.source_key == f"control:{command}"
    )
    evidence["rejection"] = failure
    assert failure["work_id"] == parent and "native_busy" in failure["payload_json"]


@pytest.mark.parametrize(
    "case", ["permission", "question", "message", "run", "deferred", "mixed", "remaining_run"]
)
async def test_control_refusal_and_new_requests_follow_their_own_waits(
    database, bridge, evidence, case
):
    """Urgent requests still interrupt. Only an unanswered question protects a wait."""
    script = Script(evidence)
    env = bridge.env
    settings = make_settings(database.url, runtime_work_enabled=True, enabled_groups_csv="20001")
    harness, _ = _reopen(database, settings, script.provider, env)
    redeploy(harness.processor._chat, subagents_enabled=True, external_agents=bridge.service)
    peer = await NativeComputer(bridge).start()
    request = case in {"permission", "question"}
    if not request:
        peer.hold.add("steer")

    def park(results):
        if request:
            return arm(results, "A")
        if case == "deferred":
            return "manage_task", {"action": "finish"}, "end"
        if case == "message":
            return "wait", {"for": [{"message": True}]}, "watch"
        signals = [{"run": results["remote"]["id"]}]
        if case in {"mixed", "remaining_run"}:
            signals.append({"question_event_id": results["ask-A"]["event_id"]})
        return "wait", {"for": signals, "all": True}, "watch"

    try:
        instance, session = await directory(bridge)
        delegate = {"goal": "校对", "executor": {"agent": instance}, "session": session}
        await script.turn(
            harness,
            scene._group(env, "核对格式", "parent"),
            start("设计", "parent"),
            ("start_subtask", delegate, "remote"),
            ("send", {"text": "要什么颜色？"}, "ask-A"),
            *([] if request else [steer]),
            park,
        )
        await settled(bridge)
        parent = script.results["parent"]["id"]
        (prompt,) = [item for item in peer.commands if item["action"] == "prompt"]
        if case == "remaining_run":
            question = script.results["ask-A"]["event_id"]
            message = await quoted(database, scene._group(env, "蓝色", "answer"), question)
            evidence["inputs"].append({"text": message.text, "quote": question})
            await harness.processor.handle(message, MemorySender())
        (original,) = await scene._rows(database, work, work.c.id == parent)
        before = await scene._rows(database, waits)
        evidence.update(original=original, before=before)
        assert original["state"] in {"waiting_external", "waiting_user"}
        assert len(before) == int(case != "deferred")
        if request:
            payload = (
                {"tool": "Write", "options": ["allow", "deny"]}
                if case == "permission"
                else {"question": "Which format?"}
            )
            event = await peer.event(prompt["id"], case, {"native_request_id": case, **payload})
            evidence["external_event"] = event
            (card,) = await scene._rows(database, inputs, inputs.c.work_id == parent)
            assert json.loads(json.loads(card["payload_json"])["text"])["permission_id"]
        else:
            await reject(bridge, peer, evidence, parent)
        (current,) = await scene._rows(database, work, work.c.id == parent)
        after = await scene._rows(database, waits)
        if case == "mixed":
            assert current == original and before == after
        else:
            assert current["state"] == "queued"
            assert all(row["status"] == "cancelled" for row in after)
    finally:
        await peer.close()


@pytest.mark.parametrize("order", ["correct", "settled", "aside"])
async def test_interjection_before_settlement_commits_either_side(
    database, tmp_path, monkeypatch, evidence, order
):
    """Hold B before the SQLite writer while A has an outstanding model request."""
    script = Script(evidence)
    provider = script.provider = scene.ScriptedProvider(script.respond, pauses={2})
    env, harness, chat, _ = await scene._private_scene(database, tmp_path, provider)
    processor = harness.processor
    append = processor._canonical_uow.append_inbound
    arrived, publish = asyncio.Event(), asyncio.Event()
    original = "把第一条短记写成蓝色"
    correction = "刚才那条改写成绿色"
    aside = order == "aside"
    followup = "先告诉我蓝色的英文是什么" if aside else correction

    async def hold(message, *args, **kwargs):
        if message.ingress_key == "B":
            arrived.set()
            await publish.wait()
        return await append(message, *args, **kwargs)

    async def receive(text, key):
        evidence["inputs"].append(text)
        return await processor.handle(scene._private(env, text, key), MemorySender())

    def write(text, key):
        return "set_short_note", {"slot": 1, "text": text}, key

    monkeypatch.setattr(processor._canonical_uow, "append_inbound", hold)
    script.queue.extend([start(original, "open"), write("蓝色", "blue")])
    async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
        first = tasks.create_task(receive(original, "A"))
        await provider.wait(2)
        second = tasks.create_task(receive(followup, "B"))
        await arrived.wait()
        (root,) = await scene._rows(database, work)
        assert root["state"] == "running" and root["goal"] == original
        evidence["at_arrival"] = root
        if order == "settled":
            script.queue.append("蓝色已写入")
            provider.release[2].set()
            await first
            (settled_root,) = await scene._rows(database, work)
            assert settled_root["state"] == "completed"
            assert chat._tools.short_state.snapshot()[0]["text"] == "蓝色"
            evidence["before_publish"] = settled_root
            script.queue.extend([start(correction, "new"), write("绿色", "green"), "已改"])
            publish.set()
        else:
            publish.set()
            assert (await second).reason == "work_input_queued"
            event = await scene._event_id(database, "B")
            if aside:
                script.queue.extend(
                    [("send", {"reply_to": event, "text": "Blue"}, "answer"), "结束插话"]
                )
            else:
                change = {"action": "update", "goal": correction}
                script.queue.extend(
                    [
                        ("manage_task", change, "change"),
                        write("绿色", "green"),
                        ("manage_task", {"action": "finish"}, "finish"),
                    ]
                )
            provider.release[2].set()

    assert first.result().reason == "chat"
    event = await scene._event_id(database, "B")
    assert followup in scene._plain(provider.entered[3 if order == "settled" else 2])
    if order == "settled":
        assert second.result().reason == "chat"
        receipt = await processor.ordinary_admissions.get(event)
        assert receipt.route == "ordinary"
        assert await scene._rows(database, work, work.c.id == root["id"]) == [settled_root]
        (owner,) = await scene._rows(database, work, work.c.id != root["id"])
        assert json.loads(owner["source_json"])["trigger_event_id"] == event
    else:
        (row,) = await scene._rows(database, inputs, inputs.c.event_id == event)
        assert row["work_id"] == root["id"] and row["state"] == "consumed"
        assert row["disposition"] == ("answered" if aside else "closed")
        assert script.results["blue"]["executed"] is False
        (owner,) = await scene._rows(database, work)
        if aside:
            assert owner["state"] == "queued" and owner["goal"] == original
            script.queue.extend([write("蓝色", "resume"), "蓝色已写入"])
            await _drain(database, harness, env.router)
            (owner,) = await scene._rows(database, work)
    assert not script.queue and provider.ownership[-1] == owner["id"]
    assert owner["state"] == "completed"
    assert owner["goal"] == (original if aside else correction)
    (note,) = chat._tools.short_state.snapshot()
    evidence.update(tool_results=script.results, note=note, sent=_outbound(env))
    assert note["text"] == ("蓝色" if aside else "绿色")
    assert note["revision"] == (2 if order == "settled" else 1)
    assert _outbound(env) == int(aside)


@pytest.mark.parametrize("early,rejected", [(False, False), (True, False), (False, True)])
async def test_worker_and_external_results_do_not_answer_for_the_user(
    database, bridge, evidence, monkeypatch, early, rejected
):
    """Restart Main and scheduler with both child notices and the genuine answer."""
    script = Script(evidence)
    env = bridge.env
    settings = make_settings(database.url, runtime_work_enabled=True, enabled_groups_csv="20001")
    harness, router = _reopen(database, settings, script.provider, env)
    chat = harness.processor._chat
    redeploy(chat, subagents_enabled=True, external_agents=bridge.service)
    peer = await NativeComputer(bridge).start()

    async def answer():
        question = script.results["ask-A"]["event_id"]
        message = await quoted(database, scene._group(env, "同意使用蓝色", "answer"), question)
        evidence["inputs"].append({"text": message.text, "quote": question})
        await harness.processor.handle(message, MemorySender())

    register = WorkWaitRepository.register

    async def answer_first(self, *args, **kwargs):
        # Independent ingress must not inherit Main's current execution context.
        await asyncio.wait_for(asyncio.create_task(answer(), context=Context()), 10)
        return await register(self, *args, **kwargs)

    if early:
        monkeypatch.setattr(WorkWaitRepository, "register", answer_first)
    if rejected:
        # A control's refusal must reach the original issuer without consuming
        # an unrelated wait for this person's reply to an exact outbound event.
        peer.hold.add("steer")
    try:
        instance, session = await directory(bridge)
        delegate = {"goal": "校对", "executor": {"agent": instance}, "session": session}
        await script.turn(
            harness,
            scene._group(env, "核对后等我确认颜色", "parent"),
            start("设计", "parent"),
            ("start_subtask", {"goal": "准备候选"}, "local"),
            ("start_subtask", delegate, "remote"),
            ("send", {"text": "要什么颜色？"}, "ask-A"),
            *([steer] if rejected else []),
            lambda r: arm(r, "A"),
        )
        parent, local, remote = (script.results[k]["id"] for k in ("parent", "local", "remote"))
        await settled(bridge)
        (prompt,) = [item for item in peer.commands if item["action"] == "prompt"]
        (before,) = await scene._rows(database, waits)
        assert before["status"] == ("delivered" if early else "active")
        executor = make_child_executor(
            WorkRepository(database),
            chat=chat,
            config=chat._runtime_config,
            runner=chat.runtime.runner,
            load_tools=chat.runtime.runner.main_contract.definitions,
            router=router,
        )
        script.queue.append(("manage_task", {"action": "finish", "result": "本地候选"}, "done"))
        assert await executor.run(local) is None
        if rejected:
            evidence["original_wait"] = before
            await reject(bridge, peer, evidence, parent)
            assert await scene._rows(database, waits) == [before]
        payload = {"status": "completed", "text": "外部校对"}
        event = await peer.event(prompt["id"], "completed", payload)
        await peer.event(prompt["id"], "completed", payload, event_id=event["event_id"])
        assert await scene._rows(database, waits) == [before]
        if not early:
            await answer()
        (after,) = await scene._rows(database, waits)
        assert after["status"] == "delivered"
        incoming = await scene._event_id(database, "answer")
        (condition,) = json.loads(after["conditions_json"])
        assert condition["matched"]["event_id"] == incoming
        mail = await scene._rows(database, inputs, inputs.c.work_id == parent)
        evidence.update(at_restart=mail, external_event=event)
        assert [row["event_id"] for row in mail if row["event_id"]] == [incoming]
        notices = [
            json.loads(json.loads(r["payload_json"])["text"])
            for r in mail
            if r["source_key"].startswith("worker-result:")
        ]
        assert sorted(n["child_id"] for n in notices) == sorted([local, remote])
        (remote_result,) = [n for n in notices if n["child_id"] == remote]
        assert json.loads(remote_result["text"])["operation_id"] == prompt["id"]
        reopened = Database(database.url)
        try:
            new, new_router = _reopen(reopened, settings, script.provider, env)
            redeploy(new.processor._chat, subagents_enabled=True, external_agents=bridge.service)
            script.queue.append("同意蓝色，均已核对")
            await _drain(reopened, new, new_router)
            assert script.provider.ownership[-1] == parent
            prompt_text = scene._plain(script.provider.entered[-1])
            assert all(term in prompt_text for term in ("同意使用蓝色", "本地候选", remote))
            if rejected:
                assert "native_busy" in prompt_text
            (finished,) = await scene._rows(reopened, work, work.c.id == parent)
            assert finished["state"] == "completed"
            await peer.event(prompt["id"], "completed", payload, event_id=event["event_id"])
            await peer.event(prompt["id"], "completed", payload)
            assert await scene._rows(reopened, work, work.c.id == parent) == [finished]
            assert len(await scene._rows(reopened, inputs, inputs.c.work_id == parent)) == len(mail)
            assert _outbound(env) == 1
        finally:
            await reopened.close()
    finally:
        await peer.close()
