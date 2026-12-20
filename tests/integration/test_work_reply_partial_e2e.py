"""A matched question and the right to handle the whole request are distinct.

Failure matrix before implementation:
* A direct quote of A also asks to stop B. With just a timer left, A wakes
  early or the direct turn disappears until the timer. Early answers (before
  registration), a cold repair and a second repair must behave identically.
* Main gets the request again if the timer won. A consumes an entire transferred
  instruction again, loses its answer, or reads withdrawn evidence.
* An ordinary group observation starts its own foreground turn. A moved
  question borrows the original entry instead of the actual speaker's.
* A uses the evidence of an already transferred question to open another
  assignment implicitly, explicitly, or after a journal restore. A moved
  answer makes an otherwise valid independent assignment ambiguous.
* Registration or settlement overtakes a quote being transcribed. The
  original answer is lost, a second reply claims the question before wait(),
  or the question becomes invalid during transcription.
* App/ACP choose from all waiting users before excluding quote-only and stale
  watermarks. During attachment preparation, a second eligible waiter appears.
  The original candidate can no longer accept an unquoted message.
"""

import json
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import insert, select, update
from tests.integration import test_work_reply_ownership_e2e as scene

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.conversation.ordinary_admission import OrdinaryAdmissionRepository
from yuki.domain.conversations import ConversationScope
from yuki.domain.messages import ChatMessage
from yuki.identity.canonical_repository import create_space_binding
from yuki.persistence.models import ChatEventModel as Event
from yuki.runtime.foreground import repair_foreground
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, prompt_cancellations, work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.services.turn_transcript import TurnTranscript

OUTPUT = Path(__file__).resolve().parents[2] / "test-results" / "work-reply-partial-e2e.json"
FACTS = {}


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(FACTS, sort_keys=True, indent=2) + "\n", encoding="utf-8")


async def _offer(repo, reply, *, direct=True, prepare_source=None, prepare_reply_media=None):
    admissions = OrdinaryAdmissionRepository(repo.database)
    return await WorkWaitRepository(repo).match_input(
        reply.id,
        direct=direct,
        on_delivery=admissions.publisher(admissions.prepare(reply, 1, 1)),
        prepare_source=prepare_source,
        prepare_reply_media=prepare_reply_media,
    )


async def _handover(repo, reply, owner):
    await repair_foreground(repo)
    await repair_foreground(WorkRepository(repo.database))
    async with repo.database.read_session() as reader:
        roots = (await reader.execute(select(work).where(work.c.id != owner))).mappings().all()
        row = (await reader.execute(select(inputs).where(inputs.c.event_id == reply.id))).one()
    admission = await OrdinaryAdmissionRepository(repo.database).get(reply.id)
    assert admission and admission.input_id == row.id and admission.work_id == owner
    assert row.ready and row.work_id == owner
    if roots:
        (root,) = roots
        source = json.loads(root["source_json"])
        assert source["trigger_event_id"] == reply.id
        assert source["actor_person_id"] == reply.author_person_id
        assert (
            root["conversation_id"] == admission.conversation_id == reply.canonical_conversation_id
        )
        assert root["state"] == "queued" and row.disposition == "transferred"
    return len(roots)


@pytest.mark.parametrize(
    "case",
    [
        "before",
        "register",
        "settle",
        "timer",
        "race",
        "during",
        "last",
        "passive",
        "moved",
        "withdrawn",
        "cancelled",
        "reset",
    ],
)
async def test_partial_reply_during_all(database, case):
    repo = WorkRepository(database)
    scope = await scene._scope(database, "qq")
    if case in {"passive", "timer"}:
        async with database.immediate_session() as writer:
            await create_space_binding(
                writer,
                external_space_id="9001",
                name="group",
                enabled=True,
                autonomous_enabled=True,
                require_mention=True,
                now=datetime.now(UTC),
                platform="qq",
            )
        scope = ConversationScope.group(scene.BOT, "9001")
    original = await scene._event(database, scope, "start")
    control = await scene._control(repo, original, "A")
    owner = control.current["id"]
    if case in {"moved", "reset"}:
        scope = await scene._scope(database, "telegram", original.author_person_id)
        await scene._move(repo, owner, await scene._event(database, scope, "move"))
    question = await scene._question(control, scope, "package")
    body = "yes, stop B and tell me the size"

    async def timer_wins():
        assert await waiting.deliver_due(now) == 0
        return True

    async def register():
        outcome = json.loads(
            await control.execute(
                "wait",
                {"all": True, "for": [{"question_event_id": question}, {"seconds": 600}]},
                "combine",
            )
        )
        assert outcome["status"] == "waiting"

    async def settle():
        await control.settle(pending_inputs=False)
        await repo.release(control.lease)

    async def transcribe():
        await register()
        if case == "settle":
            await settle()
        return "voice: " + body

    async def answer():
        event = await scene._event(database, scope, body, quote=question)
        match = await _offer(
            repo,
            event,
            direct=case != "passive",
            prepare_source=timer_wins if case == "during" else None,
            prepare_reply_media=transcribe if case in {"register", "settle"} else None,
        )
        assert match and match.kind == "reply"
        return event

    if case in {"before", "register", "settle"}:
        reply = await answer()
    if case not in {"register", "settle"}:
        await register()
    if case != "settle":
        await settle()
    waiting = WorkWaitRepository(WorkRepository(database))
    now = time.time() + 900
    if case == "last":
        await waiting.deliver_due(now)
    if case not in {"before", "register", "settle"}:
        reply = await answer()
    if case == "race":
        assert await waiting.deliver_due(now) == 1
    if case == "cancelled":
        async with database.immediate_session() as writer:
            await writer.execute(
                insert(prompt_cancellations).values(
                    event_id=reply.id, affected_json="[]", withdrawn=True
                )
            )
    initial = await waiting.describe(owner)
    roots = await _handover(WorkRepository(database), reply, owner)
    after = await waiting.describe(owner)
    assert initial["conditions"] == after["conditions"]
    assert roots == int(case not in {"race", "during", "last", "passive", "cancelled"})
    if case not in {"race", "during", "last"}:
        assert after["status"] == "active"
        assert (await repo.get(owner))["state"] == "waiting_external"
        if case == "reset":
            async with database.immediate_session() as writer:
                await writer.execute(
                    update(CanonicalConversationModel)
                    .where(CanonicalConversationModel.id == reply.canonical_conversation_id)
                    .values(generation=2)
                )
        if case == "withdrawn":
            async with database.immediate_session() as writer:
                await writer.execute(
                    insert(prompt_cancellations).values(
                        event_id=reply.id, affected_json="[]", withdrawn=True
                    )
                )
        assert await waiting.deliver_due(now) == 1
    assert await waiting.deliver_due(now) == 0
    runner = await scene._control(repo, original, "resume", start=False)
    try:
        row = await repo.get(owner)
        assert row["state"] == "queued"
        runner.adopt(await repo.transition(runner.lease, owner, row["revision"], "running"))
        if roots and case not in {"withdrawn", "reset"}:
            initial = (ChatMessage("user", original.content),)
            session = runner.open_session("initial")
            await session.restore(TurnTranscript(initial))
        messages = await runner.take_inputs("after-timer")
        rendered = "\n".join(m.content for m in messages)
        assert not await runner.take_inputs("again")
        if roots and case not in {"withdrawn", "reset"}:
            for message in messages:
                session.transcript.append(message)
            await session.save("paired")
            await runner.confirm_inputs()
            if case == "before":
                session = runner.open_session("initial")
                await session.restore(TurnTranscript(initial))
            assert reply.id in session.event_ids  # retained as a verified read dependency
            implicit = await runner.tool_outcome(
                "manage_task", {"action": "start", "goal": "duplicate"}, "implicit"
            )
            assert not implicit.ok and implicit.error_code == "work_already_active_use_update", (
                implicit
            )
            explicit = await runner.tool_outcome(
                "manage_task",
                {"action": "start", "goal": "duplicate", "event_id": reply.id},
                "explicit",
            )
            assert not explicit.ok and explicit.error_code == "independent_work_source_invalid", (
                explicit
            )
            async with database.read_session() as reader:
                assert len(list(await reader.scalars(select(work.c.id)))) == 2
            FACTS[f"evidence/{case}"] = {
                "implicit": implicit.error_code,
                "explicit": explicit.error_code,
            }
    finally:
        await repo.release(runner.lease)
    if case in {"register", "settle"}:
        assert "voice: " + body in rendered
        async with database.read_session() as reader:
            payload = await reader.scalar(
                select(inputs.c.payload_json).where(inputs.c.event_id == reply.id)
            )
        assert json.loads(payload)["wait_id"] == after["wait_id"]
    assert rendered.count(body) == int(case not in {"withdrawn", "cancelled", "reset"})
    if roots and case not in {"withdrawn", "reset"}:
        assert "另行处理" in rendered and "已归入当前任务" not in rendered
    FACTS[case] = {"handoffs": roots, "answers": rendered.count(body), "before": after["status"]}


@pytest.mark.parametrize("platform", ["app", "acp"])
@pytest.mark.parametrize("case", ["quoted_only", "watermark", "ambiguous", "race"])
async def test_local_waiter_eligibility(database, platform, case):
    repo = WorkRepository(database)
    scope = await scene._scope(database, platform)
    original = await scene._event(database, scope, "start")
    a = await scene._park(await scene._control(repo, original, "A"))
    if case == "watermark":
        reply = await scene._event(database, scope, "first")
    if case == "race":
        second = await scene._park(await scene._control(repo, original, "B"))
        async with database.immediate_session() as writer:
            await writer.execute(update(work).where(work.c.id == second).values(state="suspended"))
    else:
        b = await scene._control(repo, original, "B")
        question = await scene._question(b, scope, "B") if case == "quoted_only" else None
        await scene._park(b, question)
    if case != "watermark":
        reply = await scene._event(database, scope, "first")

    async def prepare():
        # B existed as a suspended waiter when this event arrived.
        if case == "race":
            async with database.immediate_session() as writer:
                await writer.execute(
                    update(work).where(work.c.id == second).values(state="waiting_user")
                )
        return True

    result = await _offer(repo, reply, prepare_source=prepare)
    expected = case in {"quoted_only", "watermark"}
    assert bool(result) == expected
    accepted = await OrdinaryAdmissionRepository(database).get(reply.id)
    assert bool(accepted) == expected
    if expected:
        assert accepted.work_id == a and (await repo.get(a))["state"] == "queued"
    FACTS[f"{platform}/{case}"] = {"matched": bool(result)}


@pytest.mark.parametrize("case", ["winner", "suppressed", "withdrawn", "move", "reset", "other"])
async def test_first_quote_owns_question_during_preparation(database, case):
    repo = WorkRepository(database)
    scope = await scene._scope(database, "qq")
    original = await scene._event(database, scope, "start")
    control = await scene._control(repo, original, "A")
    owner = control.current["id"]
    question = await scene._question(control, scope, "package")
    first = await scene._event(database, scope, "first", quote=question)
    other = await scene._question(control, scope, "other") if case == "other" else question
    second = await scene._event(database, scope, "second", quote=other)
    calls = []

    async def prepare():
        calls.append(first.id)
        if case in {"winner", "other"}:
            assert await _offer(repo, second)
        elif case == "move":
            destination = await scene._scope(database, "telegram", original.author_person_id)
            await scene._move(repo, owner, await scene._event(database, destination, "move"))
        else:
            async with database.immediate_session() as writer:
                if case == "suppressed":
                    await writer.execute(
                        update(Event)
                        .where(Event.id == question)
                        .values(suppression_status="duplicate", utterance_fingerprint="f" * 64)
                    )
                elif case == "withdrawn":
                    await writer.execute(
                        insert(prompt_cancellations).values(
                            event_id=first.id, affected_json="[]", withdrawn=True
                        )
                    )
                else:
                    await writer.execute(
                        update(CanonicalConversationModel)
                        .where(CanonicalConversationModel.id == first.canonical_conversation_id)
                        .values(generation=2)
                    )
        return True

    result = await _offer(repo, first, prepare_source=prepare)
    assert calls == [first.id]
    assert bool(result) == (case == "other")
    if case in {"winner", "other"}:
        assert await _offer(repo, second) is None
    await repo.release(control.lease)
    async with database.read_session() as reader:
        accepted = list(
            await reader.scalars(
                select(inputs.c.event_id).where(inputs.c.work_id == owner).order_by(inputs.c.id)
            )
        )
    assert accepted == {"winner": [second.id], "other": [second.id, first.id]}.get(case, [])
    for event_id in (first.id, second.id):
        admission = await OrdinaryAdmissionRepository(database).get(event_id)
        assert bool(admission) == (event_id in accepted)
    FACTS[f"claim/{case}"] = {"accepted": accepted}
