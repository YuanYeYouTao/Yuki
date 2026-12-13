"""R3/R4. Direct inputs across the actual Main, timer, restart and scheduler.

Failure cases defined before the fix:
* Several documents shown together each spawn another root during a timer.
  A dispatch racing two further documents sleeps before reading them.
* A cold wake loses the displayed internal IDs, replays the material as new
  inputs, adopts an unseen item, or adopts part of a withdrawn batch.
* A timer hidden behind another unmet condition, a fallback deadline, an
  explicit pause, or a cancelled owner keeps an independent question forever.
* A separate request selected after the wake disappears, gets the origin
  of the original goal or is queued twice by foreground repair.
* Direct requests arriving after dispatch but on either side of the wait
  registration spawn extra roots, end on a lookup before the reply, wait
  behind a long timer, retire it, or spin while the first file is unready.
* A restart at a paired provider pause loses the input IDs shown to the
  same paid chain, accepts a later unseen event or repeats the pause.

Run pytest -q tests/integration/test_waiting_foreground_e2e.py.
Observations in test-results/work-rewrite/waiting-foreground.json.
"""

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration import test_work_foreground_e2e as foreground
from tests.support.client_identity import client_identity_service
from tests.unit.test_history_dispatch_ownership import retry_due_now

from yuki.client_api.prompts import cancel_scoped
from yuki.domain.messages import ChatResponse, ModelResponseStatus, ProviderContinuation
from yuki.llm.base import LLMUnavailableError
from yuki.persistence.database import Database
from yuki.persistence.models import ChatEventModel
from yuki.runtime.foreground import repair_foreground
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_session import WorkSession
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits


@pytest.fixture(scope="module")
def evidence():
    facts = {}
    yield facts
    path = Path("test-results/work-rewrite/waiting-foreground.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(facts, sort_keys=True, indent=2) + "\n")


async def _incoming(database, tmp_path, provider, documents, *, late=False):
    env, harness, _, settings = await scene._private_scene(database, tmp_path, provider)

    async def send(key, text):
        return await harness.processor.handle(scene._private(env, text, key), MemorySender())

    runner = asyncio.create_task(send("main", "Prepare the exhibition booklet."))
    try:
        await provider.wait(2)
        for i, text in enumerate(documents):
            if late and i == 4:
                provider.release[2].set()
                await provider.wait(3)
            key = f"part-{i}"
            assert (await send(key, text)).reason == "work_input_queued"
            documents[text] = await scene._event_id(database, key)
    finally:
        for pause in provider.release.values():
            pause.set()
        await asyncio.wait_for(runner, 10)
    return env, settings


def _opening(number):
    if number == 1:
        return scene._call("manage_task", {"action": "start", "goal": "booklet"}, "goal")
    return scene._call("get_tasks", {}, "list")


@pytest.mark.parametrize(
    "phase", ["before_register", "after_register", "still_preparing", "prepared_before_settle"]
)
async def test_unread_during_wait(database, tmp_path, monkeypatch, phase, evidence):
    """An accepted timer survives a real foreground request up to its original due date."""
    arrived = asyncio.Event()
    release = asyncio.Event()
    register = WorkWaitRepository.register

    async def intercept(self, *args, **kwargs):
        if phase == "before_register":
            arrived.set()
            await release.wait()
            return await register(self, *args, **kwargs)
        result = await register(self, *args, **kwargs)
        arrived.set()
        await release.wait()
        return result

    monkeypatch.setattr(WorkWaitRepository, "register", intercept)
    ids = []

    def respond(request):
        n = len(provider.entered)
        if n <= 2:
            return _opening(n)
        if n == 3:
            return scene._call("wait", {"for": [{"seconds": 3600}]}, "timer")
        if n == 4:
            return scene._call("get_tasks", {}, "check")
        if n == 5:
            return scene._call("send", {"reply_to": ids[-1], "text": "Yes."}, "answer")
        if n == 6:
            return "answered the question"
        if n == 7:
            return scene._call("manage_task", {"action": "update", "event_ids": ids[:-1]}, "adopt")
        return "booklet complete"

    provider = scene.ScriptedProvider(respond, pauses={2})
    env, harness, chat, settings = await scene._private_scene(database, tmp_path, provider)

    async def send(key, text):
        return await harness.processor.handle(scene._private(env, text, key), MemorySender())

    preparing = asyncio.Event()
    prepared = asyncio.Event()
    publish = chat.ready_work_input

    async def prepare_first(*args, **kwargs):
        if not preparing.is_set():
            preparing.set()
            await prepared.wait()
        return await publish(*args, **kwargs)

    blocked = None
    runner = asyncio.create_task(send("main", "Prepare the exhibition booklet."))
    try:
        await provider.wait(2)
        for index, text in enumerate(("Exhibit A", "Exhibit B", "Exhibit C", "Is it open?")):
            if index == 1:
                provider.release[2].set()
                await asyncio.wait_for(arrived.wait(), 10)
            key = f"part-{index}"
            if phase in {"still_preparing", "prepared_before_settle"} and index == 1:
                monkeypatch.setattr(chat, "ready_work_input", prepare_first)
                blocked = asyncio.create_task(send(key, text))
                await asyncio.wait_for(preparing.wait(), 10)
            else:
                assert (await send(key, text)).reason == "work_input_queued"
            ids.append(await scene._event_id(database, key))
    finally:
        provider.release[2].set()
        release.set()
        await asyncio.wait_for(runner, 10)
    (owner,) = await scene._rows(database, work)
    (timer,) = await scene._rows(database, waits)
    states = {r["event_id"]: r["state"] for r in await scene._rows(database, inputs)}
    assert states == {ids[0]: "consumed", **dict.fromkeys(ids[1:], "pending")}
    if blocked is not None:
        transition = WorkRepository.transition

        async def finish_preparation(self, *args, **kwargs):
            if kwargs.get("reason") == "work_input_preparing":
                prepared.set()
                await asyncio.wait_for(blocked, 10)
            return await transition(self, *args, **kwargs)

        if phase == "prepared_before_settle":
            monkeypatch.setattr(WorkRepository, "transition", finish_preparation)
        try:
            draining, router = foreground._reopen(database, settings, provider, env)
            await foreground._drain(database, draining, router)
            stable = await scene._rows(database, work)
            await foreground._drain(database, draining, router)
            assert await scene._rows(database, work) == stable
            assert len(provider.entered) == (3 if phase == "still_preparing" else 6)
        finally:
            prepared.set()
            assert (await asyncio.wait_for(blocked, 10)).reason == "work_input_queued"
    await database.close()
    reopened = Database(database.url)
    try:
        repo = WorkRepository(reopened)
        await repair_foreground(repo)
        resumed, router = foreground._reopen(reopened, settings, provider, env)
        await foreground._drain(reopened, resumed, router)
        facts = evidence[phase] = {
            "roots_before_timer": len(await scene._rows(reopened, work)),
            "calls_before_timer": len(provider.entered),
            "sends_before_timer": foreground._outbound(env),
        }
        assert facts == {"roots_before_timer": 1, "calls_before_timer": 6, "sends_before_timer": 1}
        assert await scene._rows(reopened, waits) == [timer]
        assert (await repo.get(owner["id"]))["state"] == "waiting_external"
        assert await WorkWaitRepository(repo).deliver_due(timer["created"] + 3601) == 1
        await foreground._drain(reopened, resumed, router)
        (final,) = await scene._rows(reopened, work)
        items = await scene._rows(reopened, inputs, inputs.c.event_id.in_(ids))
        facts["decisions"] = {item["event_id"]: item["disposition"] for item in items}
        assert facts["decisions"] == {**dict.fromkeys(ids[:-1], "adopted"), ids[-1]: "answered"}
        assert final["id"] == owner["id"] and final["state"] == "completed"
        assert final["model_requests"] == len(provider.entered) == 8
        assert foreground._outbound(env) == 1
    finally:
        await reopened.close()


@pytest.mark.parametrize("restart", [False, True])
async def test_paired_pause(database, tmp_path, monkeypatch, restart, evidence):
    docs = {"North wing map": None, "South wing map": None}
    checkpoint = ProviderContinuation("fake", "responses", ({"id": "paid-state"},))

    def respond(request):
        n = len(provider.entered)
        if n <= 2:
            return _opening(n)
        if n == 3:
            return ChatResponse(
                "",
                0,
                status=ModelResponseStatus.INCOMPLETE,
                incomplete_reason="pause_turn",
                continuation=checkpoint,
            )
        if n == 4:
            return scene._call(
                "manage_task", {"action": "update", "event_ids": list(docs.values())}, "adopt"
            )
        return "booklet complete"

    save = WorkSession.save

    async def interrupt(self, phase, *args, **kwargs):
        await save(self, phase, *args, **kwargs)
        if phase == "paired" and self.progress.get("provider_pause_replay"):
            raise LLMUnavailableError("restart after paired provider pause")

    if restart:
        monkeypatch.setattr(WorkSession, "save", interrupt)
    provider = scene.ScriptedProvider(respond, pauses={2})
    env, settings = await _incoming(database, tmp_path, provider, docs)
    assert len(provider.entered) == (3 if restart else 5)
    await database.close()
    reopened = Database(database.url)
    try:
        resumed, router = foreground._reopen(reopened, settings, provider, env)
        await retry_due_now(reopened)
        await foreground._drain(reopened, resumed, router)
        items = await scene._rows(reopened, inputs)
        facts = evidence[f"paired_pause_restart_{restart}"] = {
            "decisions": {row["event_id"]: row["disposition"] for row in items},
            "roots": len(await scene._rows(reopened, work)),
            "calls": len(provider.entered),
        }
        assert facts["decisions"] == dict.fromkeys(docs.values(), "adopted")
        assert facts["roots"] == 1 and facts["calls"] == 5
        assert provider.entered[3].continuation == checkpoint
    finally:
        await reopened.close()


@pytest.mark.parametrize("case", ["timer", "late", "withdrawn", "withdraw_race", "independent"])
async def test_cold_batch(database, tmp_path, case, evidence):
    documents = {f"Exhibit {i} description": None for i in range(6)}
    if case == "independent":
        documents["Prepare a separate invoice."] = None
    resumed = False
    decisions = []
    timed = {"for": [{"seconds": 8}]}
    if case == "withdrawn":
        timed["for"].append({"message": True})
    if case == "independent":
        timed["all"] = True

    def respond(request):
        n = len(provider.entered)
        if n <= 2:
            return _opening(n)
        if not resumed:
            return scene._call("wait", timed, f"timer-{n}")
        if decisions:
            return decisions.pop(0)
        return "booklet complete"

    late = case == "late"
    pauses = {2, 3} if late else {2}
    if case == "withdraw_race":
        pauses.add(4)
    provider = scene.ScriptedProvider(respond, pauses=pauses)
    env, settings = await _incoming(database, tmp_path, provider, documents, late=late)
    (owner,) = await scene._rows(database, work)
    (timer,) = await scene._rows(database, waits)
    ids = list(documents.values())
    facts = evidence[case] = {"original_events": ids, "calls_before_sleep": len(provider.entered)}
    identity = client_identity_service(database, env.router)
    ticket = await identity.issue_for_operator(env.person, str(uuid4()), str(uuid4()))
    device = await identity.pair(ticket["code"], "test")
    principal = await identity.authenticate(device["token"])
    await database.close()
    reopened = Database(database.url)
    try:
        if case == "withdrawn":
            async with reopened.immediate_session() as writer:
                event = await writer.get(ChatEventModel, ids[-1])
                assert await cancel_scoped(writer, principal, event) == ([], True)
        repo = WorkRepository(reopened)
        await repair_foreground(repo)
        await repair_foreground(repo)
        facts["roots_while_asleep"] = len(await scene._rows(reopened, work))
        assert facts["roots_while_asleep"] == 1
        if late:
            rejected = scene._tool_results(provider.entered[3])["timer-3"]
            assert rejected["error"] == "new_input_before_execution"
        assert owner["state"] == "waiting_external"
        assert await WorkWaitRepository(repo).deliver_due(timer["created"] + 9) == 1
        assert await WorkWaitRepository(repo).deliver_due(timer["created"] + 9) == 0
        assert len(provider.entered) == facts["calls_before_sleep"]
        withdrawing = case in {"withdrawn", "withdraw_race"}
        adopted = ids[:-1] if withdrawing or case == "independent" else ids
        if withdrawing:
            decisions.append(
                scene._call("manage_task", {"action": "update", "event_ids": ids}, "stale")
            )
        decisions.append(
            scene._call("manage_task", {"action": "update", "event_ids": adopted}, "adopt")
        )
        if case == "independent":
            decisions.append(
                scene._call(
                    "manage_task",
                    {"action": "start", "goal": "invoice", "event_id": ids[-1]},
                    "separate",
                )
            )
        resumed = True
        harness, router = foreground._reopen(reopened, settings, provider, env)
        drain = asyncio.create_task(foreground._drain(reopened, harness, router))
        if case == "withdraw_race":
            try:
                await provider.wait(4)
                async with reopened.immediate_session() as writer:
                    event = await writer.get(ChatEventModel, ids[-1])
                    assert await cancel_scoped(writer, principal, event) == ([], True)
            finally:
                provider.release[4].set()
        await drain
        await foreground._drain(reopened, harness, router)
        rows = await scene._rows(reopened, work)
        items = await scene._rows(reopened, inputs, inputs.c.event_id.in_(ids))
        states = {r["event_id"]: r["disposition"] for r in items}
        facts.update(
            states=states,
            goals={r["goal"]: r["state"] for r in rows},
            calls=len(provider.entered),
        )
        assert not decisions
        assert all(states[i] == "adopted" for i in adopted)
        assert len({r["effect_key"] for r in items if r["event_id"] in adopted}) == 1
        if withdrawing:
            assert states[ids[-1]] == "withdrawn"
            result = scene._tool_results(provider.entered[facts["calls_before_sleep"] + 1])
            assert result["stale"]["error"] == (
                "independent_work_source_invalid" if case == "withdrawn" else "work_input_not_open"
            )
        if case == "independent":
            assert states[ids[-1]] == "transferred"
            (invoice,) = [r for r in rows if r["goal"] == "invoice"]
            assert json.loads(invoice["source_json"])["trigger_event_id"] == ids[-1]
        assert len(rows) == 1 + (case == "independent")
        assert all(row["state"] == "completed" for row in rows)
        assert any(row["id"] == owner["id"] for row in rows)
        assert sum(row["model_requests"] for row in rows) == len(provider.entered)
    finally:
        await reopened.close()


@pytest.mark.parametrize("case", ["waiting_user", "blocked_all", "deadline", "cancel", "pause"])
async def test_unhandled_question(database, tmp_path, case, evidence):
    def respond(request):
        n = len(provider.entered)
        if n <= 2:
            return _opening(n)
        if n == 3:
            args = {"for": [{"message": True}]}
            if case == "blocked_all":
                args = {"all": True, "for": [{"seconds": 8}, {"message": True}]}
            if case == "deadline":
                args["deadline"] = "2099-07-01T00:00:00Z"
            if case in {"cancel", "pause"}:
                args = {"for": [{"seconds": 8}]}
            return scene._call("wait", args, "wait")
        return "done"

    documents = {"Prepare a separate invoice.": None}
    provider = scene.ScriptedProvider(respond, pauses={2})
    env, _ = await _incoming(database, tmp_path, provider, documents)
    (question,) = documents.values()
    (original,) = await scene._rows(database, work)
    if case == "cancel":
        await foreground._cancel(database, env, original)
    if case == "pause":
        from yuki.runtime.work_management import manage_work

        async with database.immediate_session() as session:
            await manage_work(session, original["id"], original["revision"], "pause")
    repo = WorkRepository(database)
    await repair_foreground(repo)
    await repair_foreground(repo)
    rows = await scene._rows(database, work)
    evidence[case] = {"roots": len(rows)}
    (question_work,) = [row for row in rows if row["id"] != original["id"]]
    assert json.loads(question_work["source_json"])["trigger_event_id"] == question
    assert question_work["state"] == "queued"
    (item,) = await scene._rows(database, inputs, inputs.c.event_id == question)
    assert item["disposition"] == "transferred"
