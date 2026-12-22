"""#921 — what Main saw is hers; the backend takes over only what she did not.

Root A works on its own goal while the same person keeps writing. Each case
runs the real ingress, Main loop, Work settlement, scheduler and restart. The
model is scripted; the runtime never reads message text to decide anything.

Failure cases written before the change (2026-12-22):

* S1 A saw two follow-ups and ended its round with a wait, a finish, a cancel
     or a plain final. Each follow-up still becomes another root and buys at
     least one more request (six roots for one upgrade on 12-22).
* S2 The same, with A waiting for a person, a run or a timer: only the timer
     used to be exempt.
* S3 A follow-up arrives after the last request was sent and A parks. It is
     lost, starts another root, or waits for A's own condition. A must wake
     once, see it once and go back to its wait without spinning.
* S4 The woken round dies before an answer. A is woken by the same input
     again and again, each time buying a request.
* S5 A finished, failed or was cancelled before it could read the follow-up.
     The follow-up is lost instead of getting its own root.
* S6 A's round failed after the follow-up was shown. It counts as seen and
     nobody answers it.
* S7 A handed one of two shown follow-ups to a new Work, which ends the round
     for the system's reasons. The other one counts as seen although A never
     got to act on it.
* S8 A saw a correction, waited, and public history was compacted. The
     correction is gone from A's private material.
* S9 A answers or hands over a follow-up in a later round than the one that
     showed it. The answer loses its recipient or the handover is refused.
* S10 An answer to a shown follow-up was refused by the platform in the same
     batch that ends the round. The request counts as handled although the
     person received nothing.
* S11 A restart between the decision and settlement reopens what was handled.

Artifact: ``test-results/work-seen-inputs-921.json`` lists, per case, roots,
model requests, sends and the final record of every follow-up.
Run: ``uv run pytest -q tests/integration/test_work_seen_inputs_e2e.py``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from pathlib import Path

import pytest
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_work_foreground_e2e import _drain, _outbound, _reopen
from tests.unit.test_history_dispatch_ownership import retry_due_now

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.conversation.frozen_fragments import FrozenFragments
from yuki.conversation.projections import PromptProjectionRepository
from yuki.domain.messages import ChatResponse
from yuki.llm.base import LLMTimeoutError, LLMUnavailableError
from yuki.persistence.database import Database
from yuki.runtime import work_supervisor
from yuki.runtime.foreground import repair_foreground
from yuki.runtime.work_control import WorkControl
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_source import parse_work_source
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "work-seen-inputs-921.json"
FACTS: dict[str, dict] = {}
GOAL = "把客户端升级到新版"
FIRST = "记得用新版的并行功能"
SECOND = "进度怎么样了"


@pytest.fixture(scope="module", autouse=True)
def _artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(FACTS, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


class Refused(RuntimeError):
    """The platform rejected the message outright; nothing was delivered."""

    uncertain = False


class Room:
    """One person's private chat with a Work that is already under way."""

    def __init__(self, database, provider):
        self.db, self.provider, self.events, self.said = database, provider, {}, 0

    @classmethod
    async def open(cls, database, tmp_path, provider):
        room = cls(database, provider)
        room.env, room.harness, room.chat, room.settings = await scene._private_scene(
            database, tmp_path, provider
        )
        return room

    async def say(self, text):
        self.said += 1
        key = f"message-{self.said}"
        result = await self.harness.processor.handle(
            scene._private(self.env, text, key), MemorySender()
        )
        self.events[text] = await scene._event_id(self.db, key)
        return result.reason

    async def start(self, *follow_ups, at=2):
        """Say the goal, then the follow-ups while request ``at`` is in flight."""
        runner = asyncio.create_task(self.say(GOAL))
        try:
            await self.provider.wait(at)
            for text in follow_ups:
                assert await self.say(text) == "work_input_queued"
        finally:
            self.provider.release[at].set()
            await asyncio.wait_for(runner, 20)
        self.first = (await scene._rows(self.db, work))[0]["id"]

    async def restart(self):
        await self.db.close()
        self.db = Database(self.db.url)
        self.harness, self.env.router = _reopen(self.db, self.settings, self.provider, self.env)

    async def drain(self, *, failing=False):
        # ``_drain`` asserts a clean pass; a round scripted to break reports its error.
        with contextlib.suppress(AssertionError) if failing else contextlib.nullcontext():
            await _drain(self.db, self.harness, self.env.router)

    async def repair(self):
        await repair_foreground(WorkRepository(self.db))

    async def records(self):
        rows = await scene._rows(self.db, inputs)
        names = {identity: text for text, identity in self.events.items()}
        return {
            names[row["event_id"]]: row["disposition"]
            for row in rows
            if row["work_id"] == self.first and row["disposition"] is not None
        }

    async def roots(self):
        return await scene._rows(self.db, work)

    async def fact(self, case, **extra):
        FACTS[case] = {
            "roots": len(await self.roots()),
            "requests": len(self.provider.entered),
            "sends": _outbound(self.env),
            "follow_ups": await self.records(),
            **extra,
        }
        return FACTS[case]


def _script(*steps, pauses=(2,)):
    """The first call registers the Work; the second is in flight as follow-ups arrive."""
    opening = [
        scene._call("manage_task", {"action": "start", "goal": GOAL}, "goal"),
        scene._call("get_tasks", {}, "look"),
    ]
    script = [*opening, *steps]

    def respond(request):
        step = script[len(provider.entered) - 1]
        if callable(step):
            step = step(request)
        if isinstance(step, BaseException):
            raise step
        return step

    provider = scene.ScriptedProvider(respond, pauses=set(pauses))
    return provider


ENDINGS = {
    "message": ("wait", {"for": [{"message": True}]}, "waiting_user"),
    "timer": ("wait", {"for": [{"seconds": 3600}]}, "waiting_external"),
    "fallback": (
        "wait",
        {"for": [{"message": True}], "deadline": "2099-07-01T00:00:00Z"},
        "waiting_user",
    ),
    "all": ("wait", {"all": True, "for": [{"seconds": 60}, {"message": True}]}, "waiting_external"),
    "finish": ("manage_task", {"action": "finish"}, "completed"),
    "fail": ("manage_task", {"action": "fail", "text": "no"}, "failed"),
    "cancel": ("manage_task", {"action": "cancel"}, "cancelled"),
    "pause": ("manage_task", {"action": "pause"}, "suspended"),
}


@pytest.mark.parametrize("ending", ENDINGS)
@pytest.mark.parametrize("restart", [False, True])
async def test_seen_follow_ups_stay_with_their_work(database, tmp_path, ending, restart):
    """S1, S2: however the round ends, what it showed starts no other root."""
    name, arguments, state = ENDINGS[ending]
    provider = _script(scene._call(name, arguments, "end"))
    room = await Room.open(database, tmp_path, provider)
    await room.start(FIRST, SECOND)
    try:
        if restart:
            await room.restart()
        await room.repair()
        await room.drain()
        (only,) = await room.roots()
        facts = await room.fact(f"seen_{ending}{'_restart' if restart else ''}")
        assert only["state"] == state
        assert facts["follow_ups"] == {FIRST: "closed", SECOND: "closed"}
        assert facts["requests"] == 3
    finally:
        await room.db.close()


async def test_final_after_unanswered_follow_up_continues_the_goal(database, tmp_path):
    """S1: a plain final settles what was shown and still leaves the goal its next round."""
    provider = _script("", scene._call("manage_task", {"action": "finish"}, "end"))
    room = await Room.open(database, tmp_path, provider)
    await room.start(FIRST)
    await room.repair()
    await room.drain()
    (only,) = await room.roots()
    facts = await room.fact("seen_final")
    assert only["state"] == "completed" and facts["requests"] == 4
    assert facts["follow_ups"] == {FIRST: "closed"}


@pytest.mark.parametrize("wait", ["message", "timer", "fallback", "all"])
@pytest.mark.parametrize("reaction", ["answer", "silent", "wait_again", "lost", "refused"])
async def test_unread_follow_up_wakes_its_waiting_work(
    database, tmp_path, monkeypatch, wait, reaction
):
    """S3, S4: one wake, one presentation, then back to the original wait."""
    entered, release = asyncio.Event(), asyncio.Event()
    register = WorkWaitRepository.register

    async def slow(self, *args, **kwargs):
        # The follow-up lands after dispatch and before the wait is registered.
        if not entered.is_set():
            entered.set()
            await release.wait()
        return await register(self, *args, **kwargs)

    monkeypatch.setattr(WorkWaitRepository, "register", slow)
    _, arguments, state = ENDINGS[wait]

    def react(request):
        assert FIRST in scene._plain(request)
        return {
            "answer": scene._call("send", {"reply_to": room.events[FIRST], "text": "好"}, "say"),
            "silent": "",
            "wait_again": scene._call("wait", arguments, "again"),
            "lost": LLMTimeoutError("lost response"),
            "refused": LLMUnavailableError("provider refused"),
        }[reaction]

    provider = _script(
        scene._call("wait", arguments, "wait"),
        react,
        scene._call("manage_task", {"action": "finish"}, "f") if reaction == "refused" else "",
        "",
        "",
    )
    room = await Room.open(database, tmp_path, provider)
    runner = asyncio.create_task(room.say(GOAL))
    try:
        await provider.wait(2)
        provider.release[2].set()
        await asyncio.wait_for(entered.wait(), 10)
        assert await room.say(FIRST) == "work_input_queued"
    finally:
        provider.release[2].set()
        release.set()
        await asyncio.wait_for(runner, 20)
    (owner,) = await room.roots()
    room.first = owner["id"]
    assert owner["state"] == state and len(provider.entered) == 3
    await room.restart()
    try:
        for _ in range(4):
            await room.repair()
            await room.drain(failing=reaction in {"lost", "refused"})
        rows = {row["id"]: row for row in await room.roots()}
        facts = await room.fact(f"unread_{wait}_{reaction}")
        if reaction in {"lost", "refused"}:
            # The original was woken once. A second try belongs to one ordinary
            # root with its own recovery, never to another wake of this wait.
            assert len(rows) == 2 and facts["follow_ups"] == {FIRST: "transferred"}
            assert rows[owner["id"]]["state"] == state
            assert rows[owner["id"]]["model_requests"] == 4
            assert facts["requests"] == 5
            return
        assert list(rows) == [owner["id"]]
        assert rows[owner["id"]]["state"] == state
        assert facts["follow_ups"] == {FIRST: "answered" if reaction == "answer" else "closed"}
        assert facts["requests"] == (5 if reaction == "answer" else 4)
        active = [row for row in await scene._rows(room.db, waits) if row["status"] == "active"]
        assert len(active) == 1
    finally:
        await room.db.close()


@pytest.mark.parametrize("ending", ["finish", "fail", "cancel", "pause"])
async def test_unread_follow_up_gets_its_own_root_after_the_end(
    database, tmp_path, monkeypatch, ending
):
    """S5: a decided end cannot swallow a message nobody read."""
    entered, release = asyncio.Event(), asyncio.Event()
    accept = WorkControl._accept

    async def slow(self, *args, **kwargs):
        await accept(self, *args, **kwargs)
        if not entered.is_set():
            entered.set()
            await release.wait()

    monkeypatch.setattr(WorkControl, "_accept", slow)
    name, arguments, state = ENDINGS[ending]

    def react(request):
        assert FIRST in scene._plain(request)
        return scene._call("send", {"text": "看到了"}, "say")

    provider = _script(scene._call(name, arguments, "end"), react, "")
    room = await Room.open(database, tmp_path, provider)
    runner = asyncio.create_task(room.say(GOAL))
    try:
        await provider.wait(2)
        provider.release[2].set()
        await asyncio.wait_for(entered.wait(), 10)
        assert await room.say(FIRST) == "work_input_queued"
    finally:
        provider.release[2].set()
        release.set()
        await asyncio.wait_for(runner, 20)
    room.first = (await room.roots())[0]["id"]
    for _ in range(2):
        await room.repair()
        await room.drain()
    rows = {row["id"]: row for row in await room.roots()}
    facts = await room.fact(f"unread_after_{ending}")
    assert rows.pop(room.first)["state"] == state
    (other,) = rows.values()
    assert json.loads(other["source_json"])["trigger_event_id"] == room.events[FIRST]
    assert facts["follow_ups"] == {FIRST: "transferred"} and facts["sends"] == 1


@pytest.mark.parametrize("failure", ["lost", "budget"])
async def test_shown_but_failed_round_is_not_seen(database, tmp_path, failure):
    """S6: a round that broke after showing the message leaves it to someone."""
    provider = _script(
        LLMTimeoutError("lost response") if failure == "lost" else ValueError("broken"),
        scene._call("send", {"text": "看到了"}, "say"),
        "",
        "",
    )
    room = await Room.open(database, tmp_path, provider)
    try:
        await room.start(FIRST)
    except ValueError:
        room.first = (await room.roots())[0]["id"]
    for _ in range(2):
        await retry_due_now(database)
        await room.repair()
        await room.drain()
    facts = await room.fact(f"failed_round_{failure}")
    assert facts["sends"] == 1
    assert "open" not in facts["follow_ups"].values()


async def test_handoff_keeps_the_other_follow_up_open(database, tmp_path):
    """S7: the round ended for the handoff; the same Work still gets to the rest."""

    def split(request):
        return scene._call(
            "manage_task",
            {"action": "start", "goal": "另一件事", "event_id": room.events[SECOND]},
            "split",
        )

    def respond(request):
        text = scene._plain(request)
        number = len(provider.entered)
        if number == 1:
            return scene._call("manage_task", {"action": "start", "goal": GOAL}, "goal")
        if number == 2:
            return scene._call("get_tasks", {}, "look")
        if number == 3:
            return split(request)
        if provider.ownership[-1] != room.first:
            return scene._call("manage_task", {"action": "finish"}, f"other-{number}")
        assert FIRST in text
        return scene._call("manage_task", {"action": "finish"}, f"own-{number}")

    provider = scene.ScriptedProvider(respond, pauses={2})
    room = await Room.open(database, tmp_path, provider)
    await room.start(FIRST, SECOND)
    for _ in range(2):
        await room.repair()
        await room.drain()
    rows = await room.roots()
    facts = await room.fact("handoff_keeps_other")
    assert facts["follow_ups"] == {FIRST: "closed", SECOND: "transferred"}
    assert sorted(row["goal"] for row in rows) == sorted([GOAL, "另一件事"])
    assert all(row["state"] == "completed" for row in rows)


@pytest.mark.parametrize("answered", [False, True])
async def test_compacted_correction_stays_in_material(database, tmp_path, answered):
    """S8: a seen message that left public history is still a requirement of the Work."""
    steps = []
    if answered:
        steps.append(
            lambda request: scene._call(
                "send", {"reply_to": room.events[FIRST], "text": "好"}, "say"
            )
        )
    steps += [
        scene._call("wait", {"for": [{"seconds": 60}]}, "wait"),
        scene._call("manage_task", {"action": "finish"}, "end"),
    ]
    provider = _script(*steps)
    room = await Room.open(database, tmp_path, provider)
    await room.start(FIRST)
    # A real public checkpoint now covers the correction; its summary dropped it.
    async with room.db.read_session() as reader:
        conversation = await reader.get(
            CanonicalConversationModel, (await room.roots())[0]["conversation_id"]
        )
    projections = PromptProjectionRepository(room.db)
    current = await projections.read(conversation.id)
    publication = await projections.prepare_commit(
        view_key=conversation.id,
        conversation_id=conversation.id,
        generation=conversation.generation,
        expected_source_revision=conversation.prompt_source_revision,
        starts_after_event_id=conversation.starts_after_event_id,
        context_key="seen-inputs",
        fragments=FrozenFragments.load([]),
        expected_epoch=current.epoch_id,
        expected_revision=current.revision,
        rebuild_reason="compact",
        selected_summary_text="此前在做客户端升级。",
        selected_summary_coverage=conversation.last_event_id,
        selected_summary_kind="compact",
        selected_summary_renderer=2,
    )
    async with room.db.immediate_session() as writer:
        await publication(writer)
    assert await WorkWaitRepository(WorkRepository(room.db)).deliver_due(time.time() + 61) == 1
    await room.drain()
    request = provider.entered[-1]
    materials = [
        json.loads(message.content)
        for message in request.messages
        if message.role == "user" and '"work_current_material"' in str(message.content)
    ]
    (kept,) = [
        item for item in materials[-1]["original_inputs"] if item["event_id"] == room.events[FIRST]
    ]
    await room.fact(f"compacted_{'answered' if answered else 'closed'}", kept=kept["text"])
    assert FIRST in kept["text"]
    assert kept.get("answered", False) is answered


@pytest.mark.parametrize("later", ["reply", "resume", "start"])
async def test_a_later_round_can_still_answer_or_hand_over(database, tmp_path, later):
    """S9: ending a round never takes the message away from Main."""
    other = None
    provider = _script(
        scene._call("wait", {"for": [{"seconds": 60}]}, "wait"),
        lambda request: {
            "reply": lambda: scene._call(
                "send", {"reply_to": room.events[FIRST], "text": "现在答"}, "say"
            ),
            "resume": lambda: scene._call(
                "manage_task",
                {"action": "resume", "id": other, "event_id": room.events[FIRST]},
                "hand",
            ),
            "start": lambda: scene._call(
                "manage_task",
                {"action": "start", "goal": "另做", "event_id": room.events[FIRST]},
                "new",
            ),
        }[later](),
        scene._call("manage_task", {"action": "finish"}, "end"),
        scene._call("manage_task", {"action": "finish"}, "end-2"),
        scene._call("manage_task", {"action": "finish"}, "end-3"),
    )
    room = await Room.open(database, tmp_path, provider)
    await room.start(FIRST)
    assert await room.records() == {FIRST: "closed"}
    repo = WorkRepository(room.db)
    if later == "resume":
        first = await repo.get(room.first)
        lease = await repo.acquire(first["conversation_id"], first["generation"])
        accepted = await repo.accept(
            lease,
            source_key="second",
            source=parse_work_source(first["source_json"]),
            goal="另一个工作",
            initial_state="waiting_external",
        )
        other = accepted["id"]
        await repo.release(lease)
    assert await WorkWaitRepository(repo).deliver_due(time.time() + 61) == 1
    await room.drain()
    await room.drain()
    facts = await room.fact(f"later_{later}")
    assert facts["follow_ups"] == {FIRST: "answered" if later == "reply" else "transferred"}
    assert all(row["state"] == "completed" for row in await room.roots())


async def test_refused_answer_is_not_handled(database, tmp_path, monkeypatch):
    """S10: the platform refused the only answer in the batch that ended the round."""

    def end(request):
        reply = scene._call("send", {"reply_to": room.events[FIRST], "text": "好"}, "say")
        wait = scene._call("wait", {"for": [{"seconds": 3600}]}, "wait")
        return ChatResponse("", 0, tool_calls=(*reply.tool_calls, *wait.tool_calls))

    provider = _script(end, scene._call("send", {"text": "补上"}, "again"), "")
    room = await Room.open(database, tmp_path, provider)
    api = room.env.bot.call_api

    async def refuse(action, **params):
        if action == "send_private_msg":
            raise Refused
        return await api(action, **params)

    monkeypatch.setattr(room.env.bot, "call_api", refuse)
    await room.start(FIRST)
    monkeypatch.setattr(room.env.bot, "call_api", api)
    for _ in range(2):
        await room.repair()
        await room.drain()
    facts = await room.fact("refused_answer")
    assert facts["follow_ups"] == {FIRST: "transferred"}
    assert facts["roots"] == 2 and facts["sends"] == 1


@pytest.mark.parametrize("crash", ["error", "killed"])
async def test_restart_between_decision_and_settlement(database, tmp_path, monkeypatch, crash):
    """S11: the accepted decision already covers what its round had shown."""
    settle = work_supervisor.settle
    crashed = False

    async def interrupted(control, **kwargs):
        nonlocal crashed
        if not crashed and control.accepted is not None:
            crashed = True
            raise RuntimeError("lost") if crash == "error" else asyncio.CancelledError
        return await settle(control, **kwargs)

    monkeypatch.setattr(work_supervisor, "settle", interrupted)
    provider = _script(scene._call("wait", {"for": [{"seconds": 3600}]}, "wait"))
    room = await Room.open(database, tmp_path, provider)
    with contextlib.suppress(RuntimeError, asyncio.CancelledError):
        await room.start(FIRST)
    room.first = (await room.roots())[0]["id"]
    await room.restart()
    try:
        for _ in range(2):
            await retry_due_now(room.db)
            await room.repair()
            await room.drain()
        facts = await room.fact(f"restart_before_settlement_{crash}", crashed=crashed)
        assert crashed and facts["roots"] == 1 and facts["requests"] == 3
        assert facts["follow_ups"] == {FIRST: "closed"}
    finally:
        await room.db.close()
