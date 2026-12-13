"""I05/I23. Lost foreground selection between a paid response and dispatch.

Failure matrix before implementation, with and without explicit reply_to:

* Main saw B on A. The answer is durable, but B is withdrawn while the
  processor is down. A restart dispatches a cancelled answer or cancels A.
* A adopted B before answering. Reconstructing recipients only from open
  inputs silently reassigns the answer to A's original client request.
* A send with no reply target and an untouched B still belongs to A.
  A quoted answer belongs to B. After restart either can be misattributed
  or a later scheduler pass can buy a replacement or duplicate a delivery.
* Resumption loses the actual user event selected at the paid boundary,
  or later business on A reuses the previous selection.

Real processor, Social and SQLite. Scripted provider and local platform sink.
Interrupt at execute_batch, reopen the database and run the scheduler twice.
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
from yuki.llm.base import LLMUnavailableError
from yuki.persistence.database import Database
from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_reply_receipts import temporary_answers
from yuki.runtime.work_schema_v1 import inputs, journal, work


@pytest.fixture(scope="module")
def evidence():
    records = {}
    yield records
    path = Path("test-results/work-rewrite/foreground-response.json")
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(json.dumps(records, sort_keys=True, indent=2) + "\n", encoding="utf-8")


@pytest.mark.parametrize("anchored", [False, True])
@pytest.mark.parametrize("scenario", ["withdrawn", "adopted", "open"])
async def test_pending_reply_recovers_its_original_input(
    database, tmp_path, monkeypatch, scenario, anchored, evidence
):
    sent_at = 4 if scenario == "adopted" else 3

    def respond(_):
        index = len(provider.entered)
        if index == 1:
            return scene._call("manage_task", {"action": "start", "goal": foreground.A}, "open")
        if index == 2:
            return scene._call("get_tasks", {"status": "all"}, "check")
        if index == sent_at:
            args = {"text": foreground.ANSWER, **({"reply_to": event} if anchored else {})}
            return scene._call("send", args, "answer")
        if index == 3:
            return scene._call("manage_task", {"action": "update", "event_id": event}, "adopt")
        return "finished original A"

    provider = scene.ScriptedProvider(respond, pauses={2})
    env, harness, chat, settings = await scene._private_scene(database, tmp_path, provider)
    identity = client_identity_service(database, env.router)
    issued = await identity.issue_for_operator(env.person, str(uuid4()), str(uuid4()))
    device = await identity.pair(issued["code"], "fixture owner")
    principal = await identity.authenticate(device["token"])
    coordinator = chat.runtime.runner._tool_coordinator
    execute = coordinator.execute_batch

    async def interrupt(*args, **kwargs):
        if len(provider.entered) == sent_at:
            raise LLMUnavailableError("fixture interruption before send registration")
        return await execute(*args, **kwargs)

    monkeypatch.setattr(coordinator, "execute_batch", interrupt)
    first = asyncio.create_task(
        harness.processor.handle(scene._private(env, foreground.A, "A"), MemorySender())
    )
    try:
        await provider.wait(2)
        await harness.processor.handle(scene._private(env, foreground.B, "B"), MemorySender())
        event = await scene._event_id(database, "B")
    finally:
        provider.release[2].set()
        await asyncio.wait_for(first, 10)
    (saved,) = await scene._rows(database, journal)
    assert saved["phase"] == "response"
    assert foreground.B in scene._plain(provider.entered[2])
    assert len(provider.entered) == sent_at
    assert foreground._outbound(env) == 0
    await database.close()
    reopened = Database(database.url)
    try:
        if scenario == "withdrawn":
            async with reopened.immediate_session() as writer:
                source = await writer.get(ChatEventModel, event)
                assert await cancel_scoped(writer, principal, source) == ([], True)
        resumed, router = foreground._reopen(reopened, settings, provider, env)
        await retry_due_now(reopened)
        await foreground._drain(reopened, resumed, router)
        (owner,) = await scene._rows(reopened, work)
        (item,) = await scene._rows(reopened, inputs, inputs.c.event_id == event)
        async with reopened.read_session() as reader:
            answers = await temporary_answers(reader, [owner["id"]], include_adopted=True)
        outbound = foreground._outbound(env)
        evidence[f"{scenario}/{anchored}"] = {
            "outbound": outbound,
            "linked_to_B": list(answers.values()).count(event),
            "state": owner["state"],
            "input": item["disposition"],
            "models": owner["model_requests"],
        }
        expected = int(scenario != "withdrawn")
        assert outbound == expected
        attributed = expected and (scenario == "adopted" or anchored)
        assert list(answers.values()) == ([event] if attributed else [])
        expected_open = "answered" if anchored else "closed"
        assert item["disposition"] == (expected_open if scenario == "open" else scenario)
        assert owner["state"] == "completed"
        assert owner["model_requests"] == len(provider.entered)
    finally:
        await reopened.close()
