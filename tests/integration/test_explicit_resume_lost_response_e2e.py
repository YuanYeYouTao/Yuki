"""E2E: a person who asks a stopped task to go on gets one new request, not the same failure.

Production fact (Work 8b51b40e): the process was killed in the middle of a model request,
so the journal stayed ``dispatched`` and the Work failed with ``work_response_not_persisted``.
The person asked for it to go on. ``manage_task(resume)`` with only an ID answered
``queued``, no input was added, and 11 seconds later the Work failed the same way again,
while the person had been told it was running.

Failure cases written before the change:

R1 an explicit ``manage_task(resume, id)`` answers ``queued`` and the Work then fails again
   with ``work_response_not_persisted``: nothing continues;
R2 the management entry's resume does the same (it is the same writer);
R3 a repeated resume (twice in one round, then once more from management) sends more than
   one request or leaves more than one instruction;
R4 without a request to resume, any later scheduler pass buys something. The process is
   killed again after the resume: the second lost request is bought again on its own;
R5 the continued Work loses its ID, goal or request count, revives the lost request's
   chain, or does not record the ``lost_response`` chain change;
R6 a stopped task whose last response *was* stored gets the extra instruction too, so its
   next request changes for no reason;
R7 a subtask resumed by its parent with only an ID ends the same way as R1.

Unchanged and covered elsewhere: a wake, a notice or an already sent input never buys a lost
response (``test_lost_response_work_material_e2e``); a request Yuki cancelled herself is sent
again (``test_interrupted_request_resumes_e2e``).

Processor, Main, Work tools, management operation, WorkScheduler and SQLite are the
product's own; only model replies are scripted. No paid call.
Artifact: ``test-results/explicit-resume-lost-response-e2e.json``, written even when an
assertion fails.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_execution_continuity_e2e import (
    ScriptedProvider,
    _call,
    _private,
    _private_scene,
    _rows,
)
from tests.integration.test_interrupted_request_resumes_e2e import _scheduler, _settled, _text
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.runtime_execution import make_child_executor
from tests.unit.test_history_dispatch_ownership import retry_due_now
from tests.unit.test_self_initiative_runtime import self_source
from tests.unit.test_work_owner_recovery import public_action

from yuki.admin.authority.command_types import ControlCommandError
from yuki.runtime.subagent_repository import SubagentRepository
from yuki.runtime.subagent_schema import children
from yuki.runtime.work_journal import WorkJournal
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, journal, work

ARTIFACT = (
    Path(__file__).resolve().parents[2] / "test-results" / "explicit-resume-lost-response-e2e.json"
)
RESULTS: dict[str, Any] = {}
GOAL = "整理三份材料并写一页结论"
LOST = ("failed", "work_response_not_persisted")


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {"suite": "tests/integration/test_explicit_resume_lost_response_e2e.py", **RESULTS},
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


def _task(action: str, key: str, **arguments: Any):
    return _call("manage_task", {"action": action, **arguments}, key)


class Lab:
    """One private chat, a scripted model and the real scheduler."""

    def __init__(self, database, tmp_path):
        self.database, self.tmp_path = database, tmp_path
        self.script: list[Any] = []
        self.provider = ScriptedProvider(self._respond)

    async def open(self) -> Lab:
        self.env, self.harness, self.chat, _ = await _private_scene(
            self.database, self.tmp_path, self.provider
        )
        return self

    def _respond(self, request):
        assert self.script, "a request nobody asked for: " + _text(request)[-400:]
        step = self.script.pop(0)
        return step(request) if callable(step) else step

    async def say(self, text: str, key: str, *script: Any) -> None:
        self.script.extend(script)
        await self.harness.processor.handle(_private(self.env, text, key), MemorySender())
        assert not self.script

    async def drain(self) -> int:
        """Two scheduler passes; how many requests they sent."""
        before = len(self.provider.entered)
        await retry_due_now(self.database)
        scheduler = _scheduler(self.database, self.env, self.harness, self.chat)
        for _ in range(2):
            await scheduler.drain_once()
        return len(self.provider.entered) - before

    async def killed(self, running: asyncio.Task[Any], number: int) -> None:
        """The process dies while request ``number`` is out: no answer is stored."""
        await self.provider.wait(number)
        running.cancel()
        await _settled([running])
        async with self.database.immediate_session() as writer:
            # What a killed process leaves: the running owner and its dispatched record.
            await writer.execute(update(work).values(state="running", reason=None))
            await writer.execute(update(journal).values(phase="dispatched"))

    def pause(self, ahead: int) -> int:
        """Hold the ``ahead``-th request from now while it is out."""
        number = len(self.provider.ownership) + ahead
        self.provider.arrived[number] = asyncio.Event()
        self.provider.release[number] = asyncio.Event()
        return number

    async def lost_task(self) -> dict[str, Any]:
        """A named task whose second request was lost; one scheduler pass has failed it."""
        number = self.pause(2)
        self.script.append(_task("start", "start", goal=GOAL))
        running = asyncio.create_task(
            self.harness.processor.handle(_private(self.env, GOAL, "goal"), MemorySender())
        )
        await self.killed(running, number)
        assert await self.drain() == 0
        row = await self.row()
        assert (row["state"], row["reason"]) == LOST, row
        return row

    async def row(self) -> dict[str, Any]:
        (row,) = await _rows(self.database, work)
        return row

    async def instructions(self, identity: str) -> list[dict[str, Any]]:
        return await _rows(self.database, inputs, inputs.c.work_id == identity)

    async def journal(self) -> dict[str, Any]:
        (row,) = await _rows(self.database, journal)
        payload = await WorkJournal(WorkRepository(self.database)).objects.hydrate(
            json.loads(row["payload_json"])
        )
        return {
            "chain": row["chain_id"],
            "phase": row["phase"],
            "links": payload["metadata"].get("progress", {}).get("chain_links", []),
        }

    async def facts(self, identity: str, lost: dict[str, Any]) -> dict[str, Any]:
        row, saved = await self.row(), await self.journal()
        owned = [
            request
            for owner, request in zip(self.provider.ownership, self.provider.entered, strict=True)
            if owner == identity
        ]
        return {
            "same_work": row["id"] == identity,
            "state": [row["state"], row["reason"]],
            "requests_counted": row["model_requests"],
            # The first one registered the task before it had an owner.
            "requests_sent": len(owned) + 1,
            "goal_in_last_request": GOAL in _text(owned[-1]),
            "new_chain": saved["chain"] != lost["chain"],
            "chain_links": [link["reason"] for link in saved["links"]],
            "links_from_lost_chain": bool(saved["links"])
            and saved["links"][0]["from"] == lost["chain"],
            "instructions": [item["state"] for item in await self.instructions(identity)],
        }


CONTINUED = {
    "same_work": True,
    "state": ["completed", "completed"],
    "requests_counted": 3,
    "requests_sent": 3,
    "goal_in_last_request": True,
    "new_chain": True,
    "chain_links": ["lost_response"],
    "links_from_lost_chain": True,
    "instructions": ["consumed"],
}


@pytest.mark.parametrize("entry", ["chat", "management"])
async def test_an_explicit_resume_continues_with_one_new_request(database, tmp_path, entry):
    """R1, R2, R4 (nobody asks), R5."""
    lab = await Lab(database, tmp_path).open()
    identity = (await lab.lost_task())["id"]
    lost = await lab.journal()
    untouched = await lab.drain()  # R4: nobody asked, nothing is bought

    if entry == "chat":
        await lab.say("继续刚才那个", "go", _task("resume", "go", id=identity), "好，继续了")
    else:
        result = await public_action(database, await lab.row(), "resume")
        assert result.effective_state["status"] == "queued", result
    queued = (await lab.row())["state"]
    asked = len(lab.provider.entered)
    lab.script.append(_task("finish", "done", result="写好了"))
    sent = await lab.drain()
    facts = {
        **await lab.facts(identity, lost),
        "bought_without_being_asked": untouched,
        "after_resume": queued,
        "requests_after_resume": sent,
        "told_to_continue": _text(lab.provider.entered[-1]).count("收到明确的恢复要求")
        if len(lab.provider.entered) > asked
        else 0,
    }
    RESULTS[f"resume_{entry}"] = facts
    assert facts == {
        **CONTINUED,
        "bought_without_being_asked": 0,
        "after_resume": "queued",
        "requests_after_resume": 1,
        "told_to_continue": 1,
    }


async def test_repeated_resumes_send_one_request(database, tmp_path):
    """R3."""
    lab = await Lab(database, tmp_path).open()
    identity = (await lab.lost_task())["id"]
    lost = await lab.journal()
    await lab.say(
        "继续，继续",
        "go",
        _task("resume", "go", id=identity),
        _task("resume", "go-again", id=identity),
        "好",
    )
    with pytest.raises(ControlCommandError) as refused:
        await public_action(database, await lab.row(), "resume")
    lab.script.append(_task("finish", "done", result="写好了"))
    sent = await lab.drain()
    facts = {
        **await lab.facts(identity, lost),
        "management_on_a_queued_task": refused.value.problem.code.value,
        "requests_after_resume": sent,
    }
    RESULTS["repeated_resume"] = facts
    assert facts == {
        **CONTINUED,
        "management_on_a_queued_task": "precondition_failed",
        "requests_after_resume": 1,
    }


async def test_a_second_crash_waits_for_the_next_request_to_resume(database, tmp_path):
    """R4: the resume bought exactly one request; losing that one buys nothing by itself."""
    lab = await Lab(database, tmp_path).open()
    identity = (await lab.lost_task())["id"]
    await lab.say("继续", "go", _task("resume", "go", id=identity), "好")
    await retry_due_now(database)
    number = lab.pause(1)
    scheduler = _scheduler(database, lab.env, lab.harness, lab.chat)
    started = await scheduler.dispatch_once()
    waiter = asyncio.create_task(lab.provider.wait(number))
    await asyncio.wait({waiter, *started}, timeout=10, return_when="FIRST_COMPLETED")
    reached = waiter.done()
    waiter.cancel()
    if reached:
        await lab.killed(asyncio.gather(*started, return_exceptions=True), number)
    lab.provider.release[number].set()
    again = await lab.drain() + await lab.drain()
    stopped = await lab.row()
    lost = await lab.journal()

    await lab.say("再继续", "go-2", _task("resume", "go-2", id=identity), "好")
    lab.script.append(_task("finish", "done", result="写好了"))
    sent = await lab.drain()
    facts = {
        "resumed_request_was_sent": reached,
        "after_second_crash": [stopped["state"], stopped["reason"]],
        "bought_without_being_asked": again,
        "requests_after_second_resume": sent,
        "final": await lab.facts(identity, lost),
    }
    RESULTS["second_crash"] = facts
    assert facts == {
        "resumed_request_was_sent": True,
        "after_second_crash": list(LOST),
        "bought_without_being_asked": 0,
        "requests_after_second_resume": 1,
        "final": {
            **CONTINUED,
            "requests_counted": 4,
            "requests_sent": 4,
            "instructions": ["consumed", "consumed"],
        },
    }


async def test_a_stored_response_gets_no_extra_instruction(database, tmp_path):
    """R6: the task the model itself gave up resumes exactly as before."""
    lab = await Lab(database, tmp_path).open()
    await lab.say(
        GOAL,
        "goal",
        _task("start", "start", goal=GOAL),
        _task("fail", "give-up", text="缺一份材料"),
    )
    identity = (await lab.row())["id"]
    await lab.say("继续", "go", _task("resume", "go", id=identity), "好")
    lab.script.append(_task("finish", "done", result="写好了"))
    sent = await lab.drain()
    row = await lab.row()
    facts = {
        "state": row["state"],
        "requests_after_resume": sent,
        "instructions": await lab.instructions(identity),
        "told_to_continue": "收到明确的恢复要求" in _text(lab.provider.entered[-1]),
    }
    RESULTS["stored_response"] = facts
    assert facts == {
        "state": "completed",
        "requests_after_resume": 1,
        "instructions": [],
        "told_to_continue": False,
    }


async def test_a_subtask_resumed_by_its_parent_continues(database, tmp_path):
    """R7: the parent names the child only by ID."""

    def respond(request):
        if len(provider.requests) == 1:
            return _call("set_short_note", {"slot": 1, "text": "CHILD_NOTE"}, "note")
        return "CHILD_RESULT"

    provider = ScriptedProvider(respond, pauses=(2,))
    source, _admissions, _binding = await self_source(database)
    harness = build_harness(
        database,
        make_settings(
            database.url,
            runtime_work_enabled=True,
            enabled_groups_csv="2001",
            subagents_enabled=True,
        ),
        provider,
    )
    bind_main_contract(harness, tmp_path)
    chat = harness.processor._chat
    repository = WorkRepository(database)
    workers = SubagentRepository(repository)
    lease = await repository.acquire(source.conversation_id, source.generation)
    root = await repository.accept(
        lease,
        source_key=f"initiative:{source.initiative_run_id}",
        source=source,
        goal="PARENT_GOAL",
    )
    child = await workers.start(
        lease, root["id"], "child", {"goal": "CHILD_GOAL"}, admission_enabled=True
    )
    executor = make_child_executor(
        repository,
        chat=chat,
        config=chat._runtime_config,
        runner=chat.runtime.runner,
        load_tools=chat.runtime.runner.main_contract.definitions,
    )

    async def free():
        await retry_due_now(database)
        async with database.immediate_session() as writer:
            await writer.execute(update(children).values(lease_until=0))

    running = asyncio.create_task(executor.run(child))
    await provider.wait(2)
    running.cancel()
    await _settled([running])
    async with database.immediate_session() as writer:
        await writer.execute(
            update(work).where(work.c.id == child).values(state="running", reason=None)
        )
        await writer.execute(update(journal).values(phase="dispatched"))
    await free()
    lost = await executor.run(child)
    await free()
    await workers.resume(lease, root["id"], child, key="resume-child")
    outcome = await executor.run(child)
    final = await repository.get(child)
    async with database.read_session() as reader:
        states = list(await reader.scalars(select(inputs.c.state).where(inputs.c.work_id == child)))
    await repository.release(lease)
    facts = {
        "lost": lost,
        "outcome": outcome,
        "final": [final["state"], final["reason"]],
        "requests_sent": len(provider.ownership),
        "requests_counted": final["model_requests"],
        "goal_in_last_request": "CHILD_GOAL" in _text(provider.entered[-1]),
        "instructions": states,
    }
    RESULTS["subtask"] = facts
    assert facts == {
        "lost": "work_response_not_persisted",
        "outcome": None,
        "final": ["completed", "completed"],
        "requests_sent": 3,
        "requests_counted": 3,
        "goal_in_last_request": True,
        "instructions": ["consumed"],
    }
