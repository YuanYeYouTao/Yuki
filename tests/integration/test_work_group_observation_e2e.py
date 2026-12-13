"""A conversation subscription observes a direct request without owning it.

Failure cases before implementation: a private request or a group mention
is swallowed if the observer is cancelled, or is answered as the observer's
request on wake. Splitting those paths must not reply twice, lose the original
signal, turn passive speech into work or split an exact answer to a sent question.
Exercise direct admission, wait matching, scheduler, cancellation and Social
receipts using a local QQ peer and a scripted model. Reproduce with
pytest -q tests/integration/test_work_group_observation_e2e.py.
"""

import asyncio
import json
import time
from dataclasses import replace
from pathlib import Path

import pytest
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_work_foreground_e2e import _drain
from tests.support.canonical_identity import ensure_person

from yuki.domain.messages import SenderIdentity
from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_management import manage_work
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits


@pytest.fixture
def evidence(request):
    facts = {}
    yield facts
    root = Path(__file__).resolve().parents[2] / "test-results" / "work-group-observation"
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{request.node.name}.json").write_text(
        json.dumps(facts, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )


@pytest.mark.parametrize(
    ("case", "scope"),
    [
        (case, scope)
        for scope in ("private", "member", "other")
        for case in ("cancel", "resume", "delayed", "race", "passive", "question")
        if scope != "private" or case != "passive"
    ],
)
async def test_observer_and_direct_request(database, tmp_path, case, scope, evidence, monkeypatch):
    private = scope == "private"
    same_member = scope != "other"
    inbound = scene._private if private else scene._group
    question = None
    answers = []
    signals = []

    def respond(request):
        nonlocal question
        step = len(provider.entered)
        if step == 1:
            return scene._call("manage_task", {"action": "start", "goal": "A"}, "open")
        if step == 2:
            if case == "question":
                return scene._call("send", {"text": "A question?"}, "ask")
            if case == "delayed":
                return scene._call(
                    "wait", {"for": [{"message": True}, {"seconds": 600}], "all": True}, "watch"
                )
            return scene._call("wait", {"for": [{"message": True}]}, "watch")
        if step == 3 and case == "question":
            question = scene._tool_results(request)["ask"]["event_id"]
            return scene._call("wait", {"for": [{"question_event_id": question}]}, "watch")
        if "answer" in scene._tool_results(request):
            return "done"
        for message in request.messages:
            if (message.content or "").startswith("[Work 信号 "):
                signal = json.loads(message.content.split("\n", 1)[1])
                signals.append(signal)
                if not signal["events"]:
                    return "observation only"
        if case != "passive":
            answers.append(provider.ownership[-1] == owner)
            return scene._call("send", {"text": "B answer"}, "answer")
        return "passive observation only"

    provider = scene.ScriptedProvider(respond)
    env, harness, _, _ = await scene._private_scene(
        database, tmp_path, provider, conversation_auto_reply_enabled=False
    )
    processor = harness.processor
    await processor.handle(inbound(env, "A", "A"), MemorySender())
    (original,) = await scene._rows(database, work)
    assert original["state"] == ("waiting_external" if case == "delayed" else "waiting_user")
    owner = original["id"]
    message = inbound(env, "B", "B")
    if case == "passive":
        message = replace(message, mentions_bot=False)
    if not same_member:
        async with database.immediate_session() as writer:
            other = await ensure_person(writer, "10002")
        message = replace(
            message, sender=SenderIdentity("10002", nickname="Other"), person_id=other
        )
    if question:
        async with database.read_session() as reader:
            sent = await reader.get(ChatEventModel, question)
        message = replace(
            message, reply_to_event_id=question, reply_to_message_id=sent.native_message_id
        )
    if case == "race":
        match = WorkWaitRepository.match_input

        async def race_scheduler(self, *args, **kwargs):
            result = await match(self, *args, **kwargs)
            # The observer is already queued, but B has not published its admission.
            await asyncio.create_task(_drain(database, harness, env.router))
            return result

        monkeypatch.setattr(WorkWaitRepository, "match_input", race_scheduler)
    before = len(env.bot.calls)
    result = await processor.handle(message, MemorySender())
    assert (await processor.handle(message, MemorySender())).reason == "duplicate_delivery"
    event = await scene._event_id(database, "B")
    admission = await processor.ordinary_admissions.get(event)
    if case == "delayed":
        timer = WorkWaitRepository(WorkRepository(database))
        assert (await timer.describe(owner))["status"] == "active"
        assert await timer.deliver_due(time.time() + 700) == 1
    (binding,) = await scene._rows(database, waits, waits.c.work_id == owner)
    condition = json.loads(binding["conditions_json"])[0]
    rows = await scene._rows(database, inputs, inputs.c.work_id == owner)
    if case == "cancel":
        (current,) = await scene._rows(database, work, work.c.id == owner)
        async with database.immediate_session() as writer:
            await manage_work(writer, owner, current["revision"], "cancel")
    await _drain(database, harness, env.router)
    send = "send_private_msg" if private else "send_group_msg"
    sent_count = sum(action == send for action, _ in env.bot.calls[before:])
    evidence.update(
        reason=result.reason,
        observer_owns_admission=admission is not None and admission.work_id == owner,
        observer_inputs=[[item["kind"], item["event_id"]] for item in rows],
        event=event,
        wait=binding["status"],
        matched=condition["matched"] and condition["matched"]["event_id"],
        signal_bodies=[len(signal["events"]) for signal in signals],
        answered_by_observer=answers,
        sent=sent_count,
    )
    exact = case == "question" and same_member
    assert admission is not None and admission.actor_person_id == message.person_id
    assert sent_count == (0 if case == "passive" else 1)
    assert answers == ([] if case == "passive" else [exact])
    assert evidence["observer_owns_admission"] == (case == "passive" or exact)
    if case == "question" and not same_member:
        assert binding["status"] == "active" and not rows
        return
    assert binding["status"] == "delivered" and evidence["matched"] == event
    if exact:
        assert evidence["observer_inputs"] == [["message", event]] and not signals
    elif case == "passive":
        assert evidence["signal_bodies"] == [1]
        assert signals[0]["events"] == [{"event_id": event, "text": "B"}]
    else:
        assert evidence["observer_inputs"] == [["control", None]]
        assert evidence["signal_bodies"] == ([] if case == "cancel" else [0])
