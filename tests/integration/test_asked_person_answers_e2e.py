"""E2E: whoever a Work asked can answer it, wherever the question was sent.

Production 2026-12-26: a private Work asked somebody else for a decision by mentioning them
in a group. They quoted the question and agreed, twice. Neither answer reached the Work (only
its own person's quote counted), so it sat until its timer, about five minutes each time. One
answer came 12 seconds before the wait on that question was registered. Another quoted the
wrong message, and handing it over was refused with ``resume_work_not_authorized``.

Failure cases, written before the implementation:

A1  The asked person quotes the question and the Work keeps waiting for its timer; the same
    when a group Work asked them in private.
A2  The Work wakes without the words, without who said them, or with text from the other
    conversation it may not check, so its request is refused as an unknown source.
A3  Their message loses its own turn: it becomes an input of the asking Work.
A4  Somebody who was not asked answers for them, or an answer counts for a question that
    named nobody.
A5  The answer came before the wait was registered and is lost, or registering a wait on the
    same question again reads the old answer again, for ever.
A6  An all-of wait ends at the first of two answers, or forgets it.
A7  They quoted the wrong message: handing it over is refused, wakes the Work twice, or lets
    the message of somebody who was not asked through.
A8  An answer handed over after it already arrived is refused, so the person is told it
    did not work.
A9  A recalled answer is still quoted to the Work, or an answer resumes a paused one.
A10 The Work's own person quotes the question at home; while their message is still being
    prepared the wait is registered and takes it as somebody's answer, so their instruction
    is lost (``test_work_reply_partial_e2e.py``, cases ``register`` and ``settle``).

A11 A paired client cannot open a Work while it waits for an answer, the projection
    exposes the internal event identifier, or reading the wait consumes it.

Real QQ normalization, admission, Social sends, Work scheduling and SQLite in the scene; the
scripted model fixes the choices. The other cases use the same ledger and wait code directly.
Reproduce with ``pytest -q tests/integration/test_asked_person_answers_e2e.py``. The artifact
``test-results/asked-person-answers/result.json`` is byte-identical for identical input.
"""

import json
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from nonebot.adapters.onebot.v11 import Message
from nonebot.adapters.onebot.v11.event import Sender
from sqlalchemy import insert, select
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_group_work_attribution_e2e import _drain, _qq, _start
from tests.integration.test_group_work_attribution_e2e import room as room
from tests.integration.test_turn_drop_e2e import _replies
from tests.support.canonical_identity import ensure_person, ensure_presence, ensure_space
from tests.support.event_seed import seed_scoped_event
from tests.support.work_sources import message_source
from tests.unit.test_normalizer import private_event

from yuki.capabilities.invocation import direct_invocations
from yuki.client_api.http import attach_client_api
from yuki.domain.conversations import ConversationScope
from yuki.domain.messages import ToolCall, ToolFunction
from yuki.persistence.models import ChatEventModel
from yuki.persistence.scoped_event_uow import ScopedEventLedgerUnitOfWork
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_management import manage_work
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, prompt_cancellations, work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.social.db_models import SocialOperationModel

OUTPUT = Path(__file__).resolve().parents[2] / "test-results" / "asked-person-answers"
FACTS = {}
BOT, ASKED, REQUESTER, BYSTANDER, GROUP = "80001", "10001", "10002", "10003", "20001"


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    OUTPUT.mkdir(parents=True, exist_ok=True)
    (OUTPUT / "result.json").write_text(
        json.dumps(FACTS, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )


class Cast:
    """Three people, a group and their private chats, over the real ledger."""

    def __init__(self, database):
        self.db, self.repo = database, WorkRepository(database)
        self.people = {}

    async def open(self):
        async with self.db.immediate_session() as writer:
            await ensure_presence(writer, BOT)
            self.space = await ensure_space(writer, GROUP)
            for user in (ASKED, REQUESTER, BYSTANDER):
                self.people[user] = await ensure_person(writer, user)
        return self

    @staticmethod
    def scope(user=None):
        return ConversationScope.private(BOT, user) if user else ConversationScope.group(BOT, GROUP)

    async def say(self, user, text, scope=None, *, quote=None):
        return (
            await seed_scoped_event(
                ScopedEventLedgerUnitOfWork(self.db),
                scope=scope or self.scope(),
                origin_key=f"{user}:{text}",
                sender_user_id=user,
                sender_nickname=f"n{user}",
                direction="inbound",
                content=text,
                reply_to_event_id=quote,
            )
        ).event

    async def control(self, event, *, start=False, current=None):
        cid = event.canonical_conversation_id
        lease = await self.repo.acquire(cid, 1)
        assert lease is not None

        async def validate():
            assert await self.repo.valid(lease)

        source = message_source(
            actor_person_id=event.author_person_id,
            actor_user_id=event.sender_user_id,
            principal_kind="person",
            trigger_event_id=event.id,
            presence_id=event.ingress_presence_id,
            bot_user_id=BOT,
            conversation_id=cid,
            generation=1,
        )
        control = WorkControl(
            self.repo,
            lease,
            f"asked:{event.id}",
            source,
            validate,
            current=current,
            deployment=WorkDeployment(),
        )
        if start:
            await control.admit_goal("merge after they agree")
        return control

    async def ask(self, control, text, scope, *, mentions=()):
        """One delivered send of this Work, with the mentions its entry resolved."""
        owner = control.current["id"]
        call = ToolCall(f"ask-{text}", ToolFunction("send", json.dumps({"text": text})))
        (invocation,) = direct_invocations(
            (call,), SimpleNamespace(execution_id=owner), request_sequence=1
        )
        key = invocation.identity.operation_id
        metadata = invocation.durable_metadata()
        assert await self.repo.prepare_effect(
            control.lease, owner, key, "tool", invocation=metadata
        )
        assert await self.repo.admit_dispatch(control.lease, owner, key)
        sent = (
            await seed_scoped_event(
                ScopedEventLedgerUnitOfWork(self.db),
                scope=scope,
                origin_key=text,
                sender_user_id=BOT,
                direction="outbound",
                content=text,
                segments=(
                    {"type": "text", "data": {"text": text}},
                    *(
                        {
                            "type": "mention",
                            "data": {
                                "kind": "member",
                                "display_name": f"n{user}",
                                "person_id": self.people[user],
                                "text_start": 0,
                                "text_end": 1,
                            },
                        }
                        for user in mentions
                    ),
                ),
            )
        ).event
        now, receipt = datetime.now(UTC), str(uuid4())
        private = scope.private_peer_user_id
        async with self.db.immediate_session() as writer:
            writer.add(
                SocialOperationModel(
                    id=receipt,
                    tool_call_id=key,
                    action="send_message",
                    status="succeeded",
                    event_id=sent.id,
                    source_turn_id=f"{owner}:{key}",
                    source_conversation_id=control.lease.conversation_id,
                    payload_hash=metadata["arguments_digest"],
                    target_kind="person" if private else "space",
                    target_id=self.people[private] if private else self.space,
                    created_at=now,
                    updated_at=now,
                )
            )
            await self.repo.bind_domain_receipt(writer, owner, key, f"social:{receipt}")
        await self.repo.record_effect(key, "accepted", {"outcome": {"tool": "send", "ok": True}})
        return sent.id

    async def park(self, control, *questions, key="arm", **options):
        try:
            outcome = json.loads(
                await control.execute(
                    "wait",
                    {"for": [{"question_event_id": q} for q in questions], **options},
                    key,
                )
            )
            assert outcome["status"] == "waiting", outcome
            await control.settle(pending_inputs=False)
        finally:
            await self.repo.release(control.lease)
        return control.current["id"]

    async def hear(self, event):
        """What the processor does with a direct message before its own turn."""
        return await WorkWaitRepository(self.repo).match_input(event.id, direct=True)

    async def state(self, owner):
        return (await self.repo.get(owner))["state"]

    async def matched(self, owner):
        wait = await WorkWaitRepository(self.repo).describe(owner)
        return [c["matched"] and c["matched"].get("event_id") for c in wait["conditions"]]

    async def owned(self, event, owner):
        async with self.db.read_session() as reader:
            return list(
                await reader.scalars(
                    select(inputs.c.id).where(
                        inputs.c.event_id == event.id, inputs.c.work_id == owner
                    )
                )
            )

    async def read(self, original, owner):
        """The Work's next activation: every signal exactly as the model is shown it."""
        row = await self.repo.get(owner)
        control = await self.control(original, current=row)
        try:
            await self.repo.transition(control.lease, owner, row["revision"], "running")
            control.current = await self.repo.get(owner)
            shown = await control.take_inputs("attempt")
        except BaseException:
            await self.repo.release(control.lease)
            raise
        return control, [json.loads(m.content.split("\n", 1)[1]) for m in shown]


@pytest.fixture
async def cast(database):
    return await Cast(database).open()


def _answers(signals):
    return {
        text: next(
            c["matched"]["from"]
            for c in signal["conditions"]
            if c["matched"] and c["matched"].get("event_id") == int(event_id)
        )
        for signal in signals
        for event_id, text in signal["answers"].items()
    }


@pytest.mark.parametrize("asked_in", ["group", "private"])
async def test_the_asked_person_wakes_the_work(cast, asked_in):
    home, where = (
        (cast.scope(REQUESTER), cast.scope())
        if asked_in == "group"
        else (cast.scope(), cast.scope(ASKED))
    )
    await cast.say(ASKED, "hello", where)
    original = await cast.say(REQUESTER, "please merge", home)
    control = await cast.control(original, start=True)
    question = await cast.ask(
        control, "@owner ok?", where, mentions=(ASKED,) if asked_in == "group" else ()
    )
    owner = await cast.park(control, question)
    reply = await cast.say(ASKED, "agreed", where, quote=question)
    assert await cast.hear(reply) is None
    assert await cast.owned(reply, owner) == []
    assert await cast.state(owner) == "queued"
    assert await cast.matched(owner) == [reply.id]
    control, signals = await cast.read(original, owner)
    await cast.repo.release(control.lease)
    FACTS[f"woken/{asked_in}"] = _answers(signals)
    assert _answers(signals) == {"agreed": f"n{ASKED}"}


@pytest.mark.parametrize("case", ["not_asked", "nobody_named"])
async def test_only_the_asked_person_answers(cast, case):
    original = await cast.say(REQUESTER, "please merge", cast.scope(REQUESTER))
    await cast.say(ASKED, "hello")
    control = await cast.control(original, start=True)
    question = await cast.ask(
        control, "ok?", cast.scope(), mentions=(ASKED,) if case == "not_asked" else ()
    )
    owner = await cast.park(control, question)
    speaker = BYSTANDER if case == "not_asked" else ASKED
    reply = await cast.say(speaker, "agreed", quote=question)
    assert await cast.hear(reply) is None
    FACTS[f"nobody_asked/{case}"] = await cast.state(owner)
    assert await cast.state(owner) == "waiting_user"
    assert await cast.matched(owner) == [None]


async def test_an_answer_before_the_wait_is_read_once(cast):
    original = await cast.say(REQUESTER, "please merge", cast.scope(REQUESTER))
    await cast.say(ASKED, "hello")
    control = await cast.control(original, start=True)
    question = await cast.ask(control, "@owner ok?", cast.scope(), mentions=(ASKED,))
    reply = await cast.say(ASKED, "agreed", quote=question)
    assert await cast.hear(reply) is None
    owner = await cast.park(control, question)
    early = await cast.state(owner)
    control, signals = await cast.read(original, owner)
    assert _answers(signals) == {"agreed": f"n{ASKED}"}
    await cast.park(control, question, key="again")
    again = await cast.state(owner)
    second = await cast.say(ASKED, "and squash it", quote=question)
    assert await cast.hear(second) is None
    FACTS["before_the_wait"] = {
        "first": early,
        "registered_again": again,
        "a_new_answer": await cast.state(owner),
    }
    assert FACTS["before_the_wait"] == {
        "first": "queued",
        "registered_again": "waiting_user",
        "a_new_answer": "queued",
    }
    assert await cast.matched(owner) == [second.id]


@pytest.mark.parametrize("early", [False, True], ids=["after", "one_before"])
async def test_all_of_needs_every_answer(cast, early):
    original = await cast.say(REQUESTER, "please merge", cast.scope(REQUESTER))
    await cast.say(ASKED, "hello")
    await cast.say(BYSTANDER, "hello too")
    control = await cast.control(original, start=True)
    first = await cast.ask(control, "@owner ok?", cast.scope(), mentions=(ASKED,))
    second = await cast.ask(control, "@other ok?", cast.scope(), mentions=(BYSTANDER,))
    one = await cast.say(ASKED, "agreed", quote=first)
    if early:
        assert await cast.hear(one) is None
    owner = await cast.park(control, first, second, all=True)
    if not early:
        assert await cast.hear(one) is None
    between = await cast.state(owner)
    two = await cast.say(BYSTANDER, "fine", quote=second)
    assert await cast.hear(two) is None
    control, signals = await cast.read(original, owner)
    await cast.repo.release(control.lease)
    FACTS[f"all_of/{'one_before' if early else 'after'}"] = {
        "between": between,
        "answers": _answers(signals),
    }
    assert between == "waiting_external"
    assert _answers(signals) == {"agreed": f"n{ASKED}", "fine": f"n{BYSTANDER}"}


@pytest.mark.parametrize("case", ["wrong_quote", "already_arrived", "not_asked"])
async def test_an_answer_can_be_handed_over(cast, case):
    original = await cast.say(REQUESTER, "please merge", cast.scope(REQUESTER))
    other = await cast.say(ASKED, "hello")
    control = await cast.control(original, start=True)
    question = await cast.ask(control, "@owner ok?", cast.scope(), mentions=(ASKED,))
    owner = await cast.park(control, question)
    reply = await cast.say(
        BYSTANDER if case == "not_asked" else ASKED,
        "agreed",
        quote=question if case == "already_arrived" else other.id,
    )
    assert await cast.hear(reply) is None
    before = await cast.state(owner)
    turn = await cast.control(reply)
    try:
        results = [
            json.loads(
                await turn.execute(
                    "manage_task",
                    {"action": "resume", "id": owner, "event_id": reply.id, "text": "agreed"},
                    key,
                )
            )
            for key in ("hand", "hand-again")
        ]
    finally:
        await cast.repo.release(turn.lease)
    FACTS[f"handed_over/{case}"] = {
        "before": before,
        "after": await cast.state(owner),
        "receipts": [result.get("error") or result["status"] for result in results],
    }
    assert await cast.owned(reply, owner) == []
    if case == "not_asked":
        assert FACTS[f"handed_over/{case}"] == {
            "before": "waiting_user",
            "after": "waiting_user",
            "receipts": ["resume_work_not_authorized"] * 2,
        }
        return
    assert before == ("queued" if case == "already_arrived" else "waiting_user")
    assert results[0] == results[1] and results[0]["answered"] == [question]
    control, signals = await cast.read(original, owner)
    await cast.repo.release(control.lease)
    assert len(signals) == 1 and _answers(signals) == {"agreed": f"n{ASKED}"}


@pytest.mark.parametrize("case", ["recalled", "paused"])
async def test_recalled_answers_and_paused_works(cast, case):
    original = await cast.say(REQUESTER, "please merge", cast.scope(REQUESTER))
    await cast.say(ASKED, "hello")
    control = await cast.control(original, start=True)
    question = await cast.ask(control, "@owner ok?", cast.scope(), mentions=(ASKED,))
    owner = await cast.park(control, question)
    if case == "paused":
        async with cast.db.immediate_session() as writer:
            await manage_work(writer, owner, (await cast.repo.get(owner))["revision"], "pause")
    reply = await cast.say(ASKED, "agreed", quote=question)
    assert await cast.hear(reply) is None
    FACTS[f"kept/{case}"] = await cast.state(owner)
    if case == "paused":
        assert await cast.state(owner) == "suspended"
        assert await cast.matched(owner) == [reply.id]
        return
    async with cast.db.immediate_session() as writer:
        await writer.execute(
            insert(prompt_cancellations).values(
                event_id=reply.id, affected_json="[]", withdrawn=True
            )
        )
    control, [signal] = await cast.read(original, owner)
    await cast.repo.release(control.lease)
    assert "agreed" not in json.dumps(signal)
    assert signal["answers"] == {str(reply.id): "原事件正文不可读"}


def _dm(number, user, text):
    event = private_event(Message(text), message_id=number, user_id=user)
    event.self_id = int(BOT)
    event.sender = Sender(user_id=user, nickname=f"群友{user}")
    return event


async def test_the_production_case_end_to_end(database, room):
    """A private request, a question to somebody else in the group, their quoted answer."""
    seen = {}

    def respond(request):
        owner, results = provider.ownership[-1], scene._tool_results(request)
        if len(provider.requests) == 1:
            return _start("撤掉那条审查")
        seen.setdefault("work", owner)
        if owner != seen["work"]:
            return "done" if "ack" in results else scene._call("send", {"text": "好"}, "ack")
        if "可以撤" in scene._plain(request) and "tell" not in results:
            seen["wake"] = scene._plain(request)
            return scene._call("send", {"text": "已经同意，撤掉了"}, "tell")
        if "tell" in results:
            return "done"
        if "ask" not in results:
            target = {"space_id": room.space}
            return scene._call(
                "send", {"text": "@test-10001 那条审查能撤吗？", "target": target}, "ask"
            )
        question = results["ask"]["event_id"]
        return scene._call("wait", {"for": [{"question_event_id": question}]}, "arm")

    provider = scene.ScriptedProvider(respond)
    app = await room.start(provider)
    await room.receive(_qq(1, 10001, "在"))
    await room.receive(_qq(2, 10002, "也在"))
    await room.receive(_dm(3, 10002, "帮我撤掉那条审查，先问机主"))
    [asking] = await scene._rows(database, work)
    assert asking["state"] == "waiting_user", asking
    requester = json.loads(asking["source_json"])["actor_person_id"]
    code = await app.client_identity.issue_for_operator(requester, str(uuid4()), str(uuid4()))
    paired = await app.client_identity.pair(code["code"], "Desktop")
    server = FastAPI()
    attach_client_api(server, lambda: app.client_api)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=server),
        base_url="http://test/client/v1/",
        headers={"Authorization": "Bearer " + paired["token"]},
    ) as client:
        for suffix in ("/steps", ""):
            detail = await client.get(f"works/{asking['id']}{suffix}")
            detail.raise_for_status()
            conditions = detail.json()["data"]["wait"]["conditions"]
            assert conditions == [{"kind": "question"}]
            FACTS[suffix or "detail"] = {"status": detail.status_code, "conditions": conditions}
    async with database.read_session() as db:
        native = await db.scalar(
            select(ChatEventModel.native_message_id).where(
                ChatEventModel.content.contains("那条审查能撤吗")
            )
        )
    quote = (int(native), 80001, "@test-10001 那条审查能撤吗？")
    await room.receive(_qq(4, 10001, "可以撤，撤完告诉我", quote=quote))
    await _drain(app)
    rows = {row["id"]: row for row in await scene._rows(database, work)}
    FACTS["production_case"] = {
        "asking_work": rows[asking["id"]]["state"],
        "answer_in_its_wake": "可以撤，撤完告诉我" in seen.get("wake", ""),
        "sent": _replies(room),
    }
    assert FACTS["production_case"] == {
        "asking_work": "completed",
        "answer_in_its_wake": True,
        "sent": [" 那条审查能撤吗？", "好", "已经同意，撤掉了"],
    }
