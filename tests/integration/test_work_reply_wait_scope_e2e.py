"""A quote must not settle an unrelated wait, even during a pause.

Failure matrix before implementation:
* A sent update is quoted after registering a wait on a Yuki worker.
  Before the activation commits, or during an explicit pause, the quote
  incorrectly consumes the wait without the run finishing.
* In any(run, time) the same old quote produces a spurious signal instead.
* An ordinary conversation wait accepts an event already present before
  registration. Later quoted traffic still needs to reach that waiter.

Use the real Work tools, Social receipt ledger, event admission and SQLite
writers, with the same private-person fixture as reply ownership. The
control cases prove the original child/time or a later user reply can still
deliver the original wait exactly once.
"""

import json
import os
import time
from dataclasses import replace
from pathlib import Path

import pytest
from tests.integration.test_work_reply_ownership_e2e import (
    _control,
    _event,
    _match,
    _park,
    _question,
    _scope,
)

from yuki.runtime.work_management import manage_work
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_wait import WorkWaitRepository


@pytest.fixture
def evidence(tmp_path, request):
    directory = Path(os.environ.get("YUKI_REPLY_SCOPE_DIR", tmp_path))
    directory.mkdir(parents=True, exist_ok=True)
    facts = {}
    yield facts
    (directory / f"{request.node.name}.json").write_text(
        json.dumps(facts, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )


@pytest.mark.parametrize("phase", ["arming", "paused"])
@pytest.mark.parametrize("mixed", [False, True])
async def test_only_a_matching_wait_receives_the_quote(database, phase, mixed, evidence):
    repo = WorkRepository(database)
    waits = WorkWaitRepository(repo)
    scope = await _scope(database, "qq")
    original = await _event(database, scope, "start")
    control = await _control(repo, original, "owner")
    control.deployment = replace(control.deployment, subagents_enabled=True)
    sent = await _question(control, scope, "older")
    owner = control.current["id"]
    started = await control.tool_outcome("start_subtask", {"goal": "Review"}, "worker")
    assert started.ok, started
    worker = started.data["id"]
    conditions = [{"run": worker}]
    if mixed:
        conditions.append({"seconds": 600})
    wait = await control.tool_outcome("wait", {"for": conditions}, "original")
    assert wait.ok, wait
    try:
        if phase == "paused":
            await control.settle(pending_inputs=False)
            current = await repo.get(owner)
            async with database.immediate_session() as writer:
                await manage_work(writer, owner, current["revision"], "pause")
        reply = await _event(database, scope, "related comment", quote=sent)
        match = await _match(repo, reply)
        status = await waits.describe(owner)
        evidence.update(
            intercepted=bool(match),
            state=(await repo.get(owner))["state"],
            wait=status["status"],
            matches=sum(bool(c["matched"]) for c in status["conditions"]),
        )
        assert not match
        assert evidence["wait"] == "active" and evidence["matches"] == 0
        if phase == "arming":
            await control.settle(pending_inputs=False)
        if not mixed:
            current = await repo.get(worker)
            async with database.immediate_session() as writer:
                await manage_work(writer, worker, current["revision"], "cancel")
        now = time.time() + 700
        evidence["deliveries"] = [await waits.deliver_due(now), await waits.deliver_due(now)]
        assert evidence["deliveries"] == [1, 0]
        assert (await repo.get(owner))["state"] == ("suspended" if phase == "paused" else "queued")
    finally:
        await repo.release(control.lease)


async def test_ordinary_wait_keeps_its_registration_watermark(database, evidence):
    repo = WorkRepository(database)
    scope = await _scope(database, "app")
    original = await _event(database, scope, "start")
    control = await _control(repo, original, "owner")
    previous = await _question(control, scope, "earlier")
    before = await _event(database, scope, "old answer", quote=previous)
    owner = await _park(control)
    evidence["old_intercepted"] = bool(await _match(repo, before))
    assert not evidence["old_intercepted"]
    after = await _event(database, scope, "current answer", quote=previous)
    evidence["new_matched"] = (await _match(repo, after))["work_id"] == owner
    assert evidence["new_matched"]


# An exact answer to an active conversation subscription with another any
# branch is represented once as a message. Its signal must not copy that body.
async def test_conversation_quote_has_one_admission_and_one_signal(database, evidence):
    repo = WorkRepository(database)
    scope = await _scope(database, "qq")
    original = await _event(database, scope, "start")
    control = await _control(repo, original, "owner")
    sent = await _question(control, scope, "earlier")
    owner = control.current["id"]
    result = await control.tool_outcome(
        "wait", {"for": [{"message": True}, {"seconds": 600}]}, "mixed"
    )
    assert result.ok, result
    await control.settle(pending_inputs=False)
    await repo.release(control.lease)
    reply = await _event(database, scope, "quote", quote=sent)
    row = await _match(repo, reply)
    assert row and row["work_id"] == owner
    binding = await WorkWaitRepository(repo).describe(owner)
    evidence.update(status=binding["status"], kind=binding["conditions"][0]["matched"]["kind"])
    assert evidence == {"status": "delivered", "kind": "question"}
