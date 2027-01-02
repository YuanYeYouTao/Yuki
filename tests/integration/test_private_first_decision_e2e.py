"""Ordinary private decisions across a provider outage, with real admission, waits and sends.

Failure cases specified before implementation (#1053):
* Two waiting roots, then an unquoted answer or a reply quoting a different line.
  No model decision, restart, another failed message, then the speaker follows up.
  The owner loses their original event, gets an invented answer, or a second input.
* A quoted answer is already in Work. The next ordinary turn claims it again.
* The speaker changes, their message is withdrawn or edited, the conversation resets,
  or the message is cancelled. An earlier authorization cannot be reused.
* A later provider error after an action, a silent decision or a group failure is
  mistaken for a private answer interrupted before the first decision.
* Migration invents decisions from old records or scans the historical mailbox.
* Someone else's Work asked the speaker. A lost first decision erases their
  answer or promotes it to an instruction. A later question or a different
  addressee incorrectly makes the interrupted message eligible. A withdrawal
  after checking who was asked consumes the wait without an answer.
* An incomplete response or a crash before the tool batch makes the earlier
  unanswered event disappear even though the model turn never settled.

Run pytest -q tests/integration/test_private_first_decision_e2e.py. The fixture saves
the original event, source, work input, wait and delivery receipts in
test-results/private-first-decision. Scripted responses isolate host behavior.
"""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_asked_person_answers_e2e import ASKED, BYSTANDER, REQUESTER, Cast
from tests.integration.test_work_completion_lookup_e2e import Script, start
from tests.integration.test_work_completion_lookup_e2e import evidence as evidence
from tests.integration.test_work_foreground_e2e import _drain, _outbound, _reopen
from tests.integration.test_work_receipt_wait_e2e import arm, quoted
from tests.support.canonical_identity import ensure_person

from yuki.conversation.hydrate import bump_canonical_generation
from yuki.domain.messages import ChatResponse, ModelResponseStatus, SenderIdentity
from yuki.llm.base import LLMQuotaExhaustedError
from yuki.persistence.models import ChatEventModel
from yuki.runtime import work_replies
from yuki.runtime.work_schema_v1 import inputs, prompt_cancellations, work
from yuki.runtime.work_wait_schema import waits

OUTPUT = Path("test-results/private-first-decision")


@pytest.fixture(autouse=True)
def _directory(monkeypatch):
    monkeypatch.setenv("YUKI_COMPLETION_DIR", str(OUTPUT))


def _reject(_results):
    raise LLMQuotaExhaustedError("fixture refusal")


async def _outage(harness, script, message, *steps):
    script.queue.extend((*steps, _reject))
    result = await harness.processor.handle(message, MemorySender())
    assert result.reason == "llm_failure", result
    assert not script.queue


def _interrupted(script, offset=-1):
    runtime = scene._runtime_context(script.provider.entered[offset])
    return [item["event_id"] for item in runtime.get("interrupted_private_inputs", [])]


async def _wait(script, env, harness, label):
    await script.turn(
        harness,
        scene._private(env, f"核对{label}", label),
        start(f"核对{label}", label),
        ("send", {"text": label + " 要哪份？"}, "ask-" + label),
        lambda results: arm(results, label),
    )
    return script.results[label]["id"]


@pytest.mark.parametrize("quote", ["none", "wrong", "exact"])
async def test_resume_only_the_original_answer(database, tmp_path, evidence, quote):
    script = Script(evidence)
    env, harness, _, _ = await scene._private_scene(database, tmp_path, script.provider)
    await script.turn(
        harness, scene._private(env, "先聊", "aside"), ("send", {"text": "收到"}, "ack"), "NO_REPLY"
    )
    first = await _wait(script, env, harness, "甲")
    second = await _wait(script, env, harness, "乙")
    answer = scene._private(env, "甲用荞麦那份", "answer")
    if quote != "none":
        key = "ask-甲" if quote == "exact" else "ack"
        answer = await quoted(database, answer, script.results[key]["event_id"])
    if quote == "exact":
        await harness.processor.handle(answer, MemorySender())
    else:
        await _outage(harness, script, answer)
    event = await scene._event_id(database, "answer")
    assert (await harness.processor.handle(answer, MemorySender())).reason == "duplicate_delivery"
    if quote != "exact":
        assert [r["status"] for r in await scene._rows(database, waits)] == ["active", "active"]
        await _outage(harness, script, scene._private(env, "那份呢？", "other"))
        assert _interrupted(script) == [event]
        another = await scene._event_id(database, "other")
        # A new chat runtime must reconstruct the offer entirely from SQLite.
        harness, router = _reopen(database, harness.settings, script.provider, env)
        transfer = ("manage_task", {"action": "resume", "id": first, "event_id": event}, "hand")
        await script.turn(harness, scene._private(env, "接着做甲", "again"), transfer)
        evidence["offered"] = _interrupted(script)
        assert evidence["offered"] == [event, another]
        script.queue.append("完成甲")
        await _drain(database, harness, router)
        assert script.provider.ownership[-1] == first
        assert answer.text in scene._plain(script.provider.entered[-1])
    else:
        script.queue.append("完成甲")
        await _drain(database, harness, env.router)
    (received,) = await scene._rows(database, inputs, inputs.c.event_id == event)
    assert received["work_id"] == first
    states = {r["id"]: r["state"] for r in await scene._rows(database, work)}
    assert states == {first: "completed", second: "waiting_user"}
    await script.turn(harness, scene._private(env, "明白", "done"), "NO_REPLY")
    assert not _interrupted(script)
    assert _outbound(env) == 3


@pytest.mark.parametrize(
    "case",
    [
        "quiet",
        "after_send",
        "edited",
        "withdrawn",
        "changed",
        "other_person",
        "group",
        "silence_after",
    ],
)
async def test_present_only_undecided_and_still_authorized(database, tmp_path, evidence, case):
    script = Script(evidence)
    env, harness, _, _ = await scene._private_scene(database, tmp_path, script.provider)
    message = (scene._group if case == "group" else scene._private)(env, "原始材料", "interrupted")
    if case == "quiet":
        await script.turn(harness, message, "NO_REPLY")
    elif case == "after_send":
        await _outage(harness, script, message, ("send", {"text": "确认收到"}, "ack"))
    else:
        await _outage(harness, script, message)
    event_id = await scene._event_id(database, "interrupted")
    follow = scene._private(env, "接下来呢？", "next")
    async with database.immediate_session() as writer:
        event = await writer.get(ChatEventModel, event_id)
        if case == "edited":
            event.content = "已更改的内容"
        if case == "withdrawn":
            await writer.execute(
                prompt_cancellations.insert().values(
                    event_id=event_id, affected_json="[]", withdrawn=True
                )
            )
        if case == "changed":
            await bump_canonical_generation(
                writer, event.canonical_conversation_id, event_id=event_id
            )
        if case == "other_person":
            peer = await ensure_person(writer, "10002")
            follow = replace(follow, sender=SenderIdentity("10002", nickname="乙"), person_id=peer)
    await script.turn(harness, follow, "NO_REPLY")
    evidence["offered"] = _interrupted(script)
    if case == "silence_after":
        assert evidence["offered"] == [event_id]
        await script.turn(harness, scene._private(env, "另一件", "later"), "NO_REPLY")
    assert _interrupted(script) == []
    assert not await scene._rows(database, work)
    assert _outbound(env) == int(case == "after_send")


@pytest.mark.parametrize("case", ["asked", "different_person", "asked_later", "withdrawn_late"])
async def test_interrupted_answer_respects_the_original_question(
    database, tmp_path, evidence, case, monkeypatch
):
    script = Script(evidence)
    env, harness, _, _ = await scene._private_scene(database, tmp_path, script.provider)
    cast = await Cast(database).open()
    original = await cast.say(REQUESTER, "请代问", cast.scope(REQUESTER))
    control = await cast.control(original, start=True)
    answer = scene._private(env, "我同意甲方案", "answer")
    if case == "asked_later":
        await _outage(harness, script, answer)
    recipient = BYSTANDER if case == "different_person" else ASKED
    question = await cast.ask(control, "同意甲方案吗？", cast.scope(recipient))
    owner = await cast.park(control, question)
    if case != "asked_later":
        await _outage(harness, script, answer)
    event_id = await scene._event_id(database, "answer")
    harness, _ = _reopen(database, harness.settings, script.provider, env)
    if case == "withdrawn_late":
        was_asked = work_replies.was_asked

        async def withdraw_after_check(reader, owner, person):
            allowed = await was_asked(reader, owner, person)
            assert allowed and owner.event_id == question
            async with database.immediate_session() as writer:
                await writer.execute(
                    prompt_cancellations.insert().values(
                        event_id=event_id, affected_json="[]", withdrawn=True
                    )
                )
            evidence["withdrawn"] = event_id
            return allowed

        monkeypatch.setattr(work_replies, "was_asked", withdraw_after_check)
    await script.turn(
        harness,
        scene._private(env, "刚才的答复呢？", "again"),
        ("manage_task", {"action": "resume", "id": owner, "event_id": event_id}, "hand"),
        "NO_REPLY",
    )
    evidence["question"] = question
    if case == "withdrawn_late":
        assert evidence["withdrawn"] == event_id
    assert _interrupted(script, -2) == [event_id]
    assert not await scene._rows(database, inputs, inputs.c.event_id == event_id)
    if case == "asked":
        assert script.results["hand"]["answered"] == [question]
        assert await cast.state(owner) == "queued"
    else:
        assert script.results["hand"]["error"] == "resume_work_not_authorized"
        assert await cast.state(owner) == "waiting_user"


@pytest.mark.parametrize("failure", ["truncated", "before_tool"])
async def test_unsettled_turn_keeps_the_prior_event(
    database, tmp_path, evidence, failure, monkeypatch
):
    script = Script(evidence)
    env, harness, chat, _ = await scene._private_scene(database, tmp_path, script.provider)
    await _outage(harness, script, scene._private(env, "同意", "original"))
    original = await scene._event_id(database, "original")

    async def interrupt(*args, **kwargs):
        raise LLMQuotaExhaustedError("fixture before dispatch")

    with monkeypatch.context() as cut:
        if failure == "truncated":
            cut.setattr(
                script.provider,
                "_responder",
                lambda _: ChatResponse("", 0, status=ModelResponseStatus.INCOMPLETE),
            )
        else:
            cut.setattr(chat.runtime.runner, "_execute_tool_batch", interrupt)
            script.queue.append(("send", {"text": "未送达"}, "send"))
        result = await harness.processor.handle(
            scene._private(env, "继续", "retry"), MemorySender()
        )
        assert result.reason == "llm_failure", result
    assert _interrupted(script) == [original]
    assert _outbound(env) == 0
    harness, _ = _reopen(database, harness.settings, script.provider, env)
    await script.turn(harness, scene._private(env, "收到没？", "again"), "NO_REPLY")
    evidence["offered"] = _interrupted(script)
    expected = [original]
    if failure == "truncated":
        expected.append(await scene._event_id(database, "retry"))
    assert evidence["offered"] == expected


def test_existing_admissions_are_not_reclassified(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{path}")
    config = Config("alembic.ini")
    command.upgrade(config, "0193")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""INSERT INTO ordinary_turn_admissions(
           event_id, conversation_id,generation,source_revision,actor_person_id,presence_id,
           activation_id,coordinator_version,basis_json,route,created)
           VALUES(1,'c',1,'r','a','p','x',1,'[]','ordinary',0)""")
    command.upgrade(config, "head")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT decision_failure FROM ordinary_turn_admissions").fetchall() == [
            (None,)
        ]
        plan = db.execute("""EXPLAIN QUERY PLAN SELECT event_id FROM ordinary_turn_admissions
            WHERE conversation_id='c' AND generation=1 AND decision_failure IS NOT NULL
            ORDER BY event_id""").fetchall()
        assert all("SCAN" not in row[3] for row in plan), plan
    command.downgrade(config, "0193")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT activation_id FROM ordinary_turn_admissions").fetchall() == [
            ("x",)
        ]
    OUTPUT.mkdir(parents=True, exist_ok=True)
    (OUTPUT / "migration.json").write_text(json.dumps(plan), encoding="utf8")
