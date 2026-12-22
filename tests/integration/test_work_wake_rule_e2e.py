"""One wake rule for notices, and deferred completions re-settled by every child exit.

Issues #770, #775 and #811 (root-cause part). Failure cases, written before the change:

W1 (#770) A parent accepted complete while its worker was running, so the writer
   deferred it (``waiting_external/work_owned_execution_pending``). The worker then
   settles into its own ``wait`` (``waiting_external`` with an active timer). Failure:
   the parent stays deferred, and nothing (``deliver_due``, ``maintain``, scheduler
   drain) ever moves it. It must end ``completed``.
W2 (#770) Re-settling that parent buys a model request. It must not: the accepted
   complete is committed by the writer with no new paid request.
W3 (#770) Completing the parent touches the waiting worker. It must not: the worker
   keeps ``waiting_external`` and its own active wait ("没有活动执行的等待子目标保留
   自身状态，不否决父目标完成").
W4 (#775) A management cancel of worker A (the ``/ai admin work cancel`` writer,
   ``manage_work``) inserts A's result notice but leaves ``notified_revision`` behind.
   Failure: a later ``SubagentRepository.maintain(None)`` re-selects A, re-inserts nothing
   (same source key) and still flips the parent from ``waiting_external`` to
   ``queued``, so the next scheduler pass buys a model request with no new fact.
   After maintain the parent must keep its state and revision, its mailbox must stay
   empty and the next drain must make no request.
W5 (#775) The cancelled worker's result must be the published one: ``notified_revision``
   equals its cancelled revision and ``result_json`` records ``cancelled`` with the
   management reason, in the same writer as the parent notice.
W6 (#811) A duplicate notice (same source key) never wakes anyone, on every notice path;
   a new notice wakes a ``waiting_external`` Work only when it has no active wait.
W7 (#811) A native execution the Work owns reports a decision fact (here a stream gap)
   while the Work is not waiting on that run. The same wake rule applies:
   a. ``waiting_external`` without an active wait (its completion deferred on the run):
      failure is staying parked. It must be ``queued`` once, reason
      ``external_agent_requires_action``, revision +1.
   b. An active wait that does not name the run (a clock wait): failure is waking the
      Work. State, revision and the active wait must stay.
   c. The Work is running in its own activation: failure is any state or revision change.
W8 (#924) A worker returns its result to a parent whose completion waits for it. The model
   has not seen that result: it is asked exactly once more, then the parent completes.
   ``test_unread_subtask_result_e2e.py`` covers the rule itself.

Main, Work, the worker executor, WorkScheduler, SubagentRepository.maintain, the wait
clock and SQLite are real; only model replies are scripted (no paid call). W7 drives the
real device event writer (``AgentRepository.receive_events``) of a registered device. Each run
appends its step-by-step Work facts to ``test-results/work-wake-rule-e2e.json``, written
even when an assertion fails and reproducible run to run.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_model_invocation_request_kind_e2e import chained
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.runtime_execution import make_child_executor
from tests.support.social_identity_cases import social_env
from tests.unit.test_external_agent_supervision import push
from tests.unit.test_external_agent_work import case as case
from tests.unit.test_external_agent_writer_contract import owned
from tests.unit.test_work_owner_recovery import original_scheduler

from yuki.domain.messages import ChatRequest, ChatResponse, ToolCall, ToolFunction
from yuki.llm.fake import FakeLLMProvider
from yuki.runtime.subagent_repository import SubagentRepository
from yuki.runtime.subagent_schema import children
from yuki.runtime.work_management import manage_work
from yuki.runtime.work_repository import WorkRepository, deliver_notices
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "work-wake-rule-e2e.json"
RESULTS: dict[str, Any] = {}
WORKER_MARK = '"cwd": "/workspace/tasks/'
DEFERRED = ("waiting_external", "work_owned_execution_pending")


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "test": "tests/integration/test_work_wake_rule_e2e.py",
                "issues": [770, 775, 811],
                "source_revision": subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
                ).strip(),
                "runs": RESULTS,
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


def _calls(*calls: tuple[str, dict[str, Any], str]) -> ChatResponse:
    return ChatResponse(
        "",
        0,
        tool_calls=tuple(
            ToolCall(call_id, ToolFunction(name, json.dumps(arguments)))
            for name, arguments, call_id in calls
        ),
    )


def _is_worker(request: ChatRequest) -> bool:
    return any(WORKER_MARK in (message.content or "") for message in request.messages)


class GatedProvider(FakeLLMProvider):
    """Worker requests wait on a gate so a parent can settle while one is in flight."""

    def __init__(self, responder):
        super().__init__(responder)
        self.gate = asyncio.Event()
        self.worker_in_flight = asyncio.Event()

    async def _complete(self, request: ChatRequest) -> ChatResponse:
        if _is_worker(request):
            self.worker_in_flight.set()
            await self.gate.wait()
        return await super()._complete(request)


async def _stack(database, tmp_path, respond):
    env = await social_env(database, tmp_path)
    provider = GatedProvider(respond)
    settings = make_settings(
        database.url,
        runtime_work_enabled=True,
        enabled_groups_csv="20001",
        subagents_enabled=True,
    )
    harness = build_harness(database, settings, provider)
    bind_main_contract(harness, tmp_path)
    chat = harness.processor._chat
    chat._tools.social_service = env.service
    env.service.runtime_config = chat._runtime_config
    repository = WorkRepository(database)
    return env, provider, harness, chat, repository


async def _facts(database, identity: str) -> dict[str, Any]:
    async with database.read_session() as reader:
        row = (await reader.execute(select(work).where(work.c.id == identity))).mappings().one()
        pending = list(
            await reader.scalars(
                select(inputs.c.source_key).where(
                    inputs.c.work_id == identity, inputs.c.state.in_(("pending", "staged"))
                )
            )
        )
        active_waits = await reader.scalar(
            select(waits.c.id).where(waits.c.work_id == identity, waits.c.status == "active")
        )
        child = (
            (await reader.execute(select(children).where(children.c.work_id == identity)))
            .mappings()
            .first()
        )
    return {
        "state": row["state"],
        "reason": row["reason"],
        "revision": row["revision"],
        "model_requests": row["model_requests"],
        "pending_inputs": sorted(key.split(":", 1)[0] for key in pending),
        "active_wait": active_waits is not None,
        **(
            {
                "notified_revision": child["notified_revision"],
                "result": json.loads(child["result_json"] or "{}"),
            }
            if child is not None
            else {}
        ),
    }


async def _works(database) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    async with database.read_session() as reader:
        rows = [dict(row) for row in (await reader.execute(select(work))).mappings()]
    parent = next(row for row in rows if row["parent_work_id"] is None)
    workers = sorted(
        (row for row in rows if row["parent_work_id"] == parent["id"]), key=lambda r: r["goal"]
    )
    return parent, workers


async def test_deferred_parent_completes_once_its_worker_waits(database, tmp_path):
    """W1, W2, W3."""
    timeline: list[dict[str, Any]] = []
    RESULTS["deferred_parent_worker_waits"] = timeline
    parent_requests = 0

    def respond(request):
        nonlocal parent_requests
        if _is_worker(request):
            return _calls(("wait", {"for": [{"seconds": 3600}]}, "worker-wait"))
        parent_requests += 1
        if parent_requests == 1:
            return _calls(
                ("manage_task", {"action": "start", "goal": "PARENT: delegate and finish"}, "a"),
                ("start_subtask", {"goal": "WORKER: wait for an hour"}, "spawn"),
            )
        if parent_requests == 2:
            return _calls(("wait", {"for": [{"seconds": 60}]}, "parent-wait"))
        if parent_requests == 3:
            return _calls(("manage_task", {"action": "finish", "result": "done"}, "finish"))
        raise AssertionError(f"unexpected parent request {parent_requests}")

    env, provider, harness, chat, repository = await _stack(database, tmp_path, respond)
    executor = make_child_executor(
        repository,
        chat=chat,
        config=chat._runtime_config,
        runner=chat.runtime.runner,
        load_tools=chat.runtime.runner.main_contract.definitions,
    )
    scheduler = original_scheduler(repository, env, harness, chat)
    waits_repository = WorkWaitRepository(repository)

    async def record(step: str) -> tuple[dict[str, Any], dict[str, Any]]:
        parent, (worker,) = await _works(database)
        facts = (await _facts(database, parent["id"]), await _facts(database, worker["id"]))
        timeline.append(
            {
                "step": step,
                "parent": facts[0],
                "worker": facts[1],
                "requests": len(provider.requests),
            }
        )
        return facts

    await harness.processor.handle(chained(env, "Delegate, then finish.", "start"), MemorySender())
    parent_facts, _ = await record("parent_waits_60s")
    assert parent_facts["state"] == "waiting_external" and parent_facts["active_wait"]
    # W6: a notice, new or repeated, leaves an active wait to its own conditions.
    parent, _ = await _works(database)
    notice = {
        "conversation_id": parent["conversation_id"],
        "generation": parent["generation"],
        "work_id": parent["id"],
        "source_key": f"subagent:{parent['id']}:progress-probe",
        "kind": "subagent",
        "payload_json": json.dumps({"text": "progress"}),
    }
    for step in ("notice_during_active_wait", "duplicate_notice_during_active_wait"):
        async with database.immediate_session() as writer:
            await deliver_notices(writer, [notice])
        probe, _ = await record(step)
        assert {key: probe[key] for key in ("state", "revision", "active_wait")} == {
            key: parent_facts[key] for key in ("state", "revision", "active_wait")
        }, timeline

    _, (worker,) = await _works(database)
    running = asyncio.create_task(executor.run(worker["id"]))
    try:
        await asyncio.wait_for(provider.worker_in_flight.wait(), 5)
        assert await waits_repository.deliver_due(now=time.time() + 61) == 1
        await scheduler.drain_once()
        parent_facts, worker_facts = await record("parent_finished_while_worker_runs")
        assert (parent_facts["state"], parent_facts["reason"]) == DEFERRED
        assert worker_facts["state"] == "running"
        provider.gate.set()
        await asyncio.wait_for(running, 5)
    finally:
        provider.gate.set()
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    _, worker_facts = await record("worker_entered_wait")
    assert worker_facts["state"] == "waiting_external" and worker_facts["active_wait"]
    requests = len(provider.requests)

    # Every existing driver gets its chance; none may leave the parent deferred.
    await SubagentRepository(repository).maintain(None)
    await waits_repository.deliver_due(now=time.time() + 120)
    await scheduler.drain_once()
    parent_facts, worker_facts = await record("after_maintain_clock_and_drain")

    assert parent_facts["state"] == "completed", timeline  # W1
    assert len(provider.requests) == requests, timeline  # W2
    assert worker_facts["state"] == "waiting_external", timeline  # W3
    assert worker_facts["active_wait"], timeline


async def test_management_cancel_does_not_wake_parent_twice(database, tmp_path):
    """W4, W5, W6, W8."""
    timeline: list[dict[str, Any]] = []
    RESULTS["management_cancel_single_wake"] = timeline
    parent_requests = 0

    def respond(request):
        nonlocal parent_requests
        if _is_worker(request):
            return _calls(("manage_task", {"action": "finish", "result": "W done"}, "w-finish"))
        parent_requests += 1
        if parent_requests == 1:
            return _calls(
                ("manage_task", {"action": "start", "goal": "PARENT: two subtasks"}, "a"),
                ("start_subtask", {"goal": "WORKER A: never runs"}, "spawn-a"),
                ("start_subtask", {"goal": "WORKER W: runs"}, "spawn-w"),
            )
        if parent_requests == 2:
            return _calls(("wait", {"for": [{"seconds": 60}]}, "parent-wait"))
        if parent_requests == 3:
            return _calls(("manage_task", {"action": "finish", "result": "done"}, "finish"))
        if parent_requests == 4:  # W8
            return _calls(("manage_task", {"action": "finish", "result": "W read"}, "finish-w"))
        raise AssertionError(f"unexpected parent request {parent_requests}")

    env, provider, harness, chat, repository = await _stack(database, tmp_path, respond)
    executor = make_child_executor(
        repository,
        chat=chat,
        config=chat._runtime_config,
        runner=chat.runtime.runner,
        load_tools=chat.runtime.runner.main_contract.definitions,
    )
    scheduler = original_scheduler(repository, env, harness, chat)

    async def record(step: str) -> dict[str, Any]:
        parent, (worker_a, worker_w) = await _works(database)
        facts = {
            "parent": await _facts(database, parent["id"]),
            "worker_a": await _facts(database, worker_a["id"]),
            "worker_w": await _facts(database, worker_w["id"]),
            "requests": len(provider.requests),
        }
        timeline.append({"step": step, **facts})
        return facts

    await harness.processor.handle(chained(env, "Start two subtasks.", "start"), MemorySender())
    _, (worker_a, worker_w) = await _works(database)
    running = asyncio.create_task(executor.run(worker_w["id"]))
    try:
        await asyncio.wait_for(provider.worker_in_flight.wait(), 5)
        assert await WorkWaitRepository(repository).deliver_due(now=time.time() + 61) == 1
        await scheduler.drain_once()
        facts = await record("parent_deferred_on_running_worker")
        assert (facts["parent"]["state"], facts["parent"]["reason"]) == DEFERRED, timeline

        async with database.immediate_session() as writer:
            cancelled_revision, state = await manage_work(
                writer, worker_a["id"], worker_a["revision"], "cancel"
            )
        assert state == "cancelled"
        facts = await record("management_cancelled_worker_a")
        assert facts["parent"]["state"] == "queued", timeline
        assert facts["worker_a"]["notified_revision"] == cancelled_revision, timeline  # W5
        assert facts["worker_a"]["result"] == {
            "child_id": worker_a["id"],
            "state": "cancelled",
            "text": "operator_cancelled",
        }, timeline

        await scheduler.drain_once()
        facts = await record("parent_resettled_while_worker_runs")
        assert (facts["parent"]["state"], facts["parent"]["reason"]) == DEFERRED, timeline
        settled = facts["parent"]
        requests = facts["requests"]

        await SubagentRepository(repository).maintain(None)
        facts = await record("after_maintain")
        assert facts["parent"] == settled, timeline  # W4: no second wake
        await scheduler.drain_once()
        facts = await record("after_second_drain")
        assert facts["parent"] == settled, timeline  # W4: no spurious activation
        assert facts["requests"] == requests, timeline

        provider.gate.set()
        await asyncio.wait_for(running, 5)
    finally:
        provider.gate.set()
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
    await scheduler.drain_once()
    facts = await record("worker_w_completed_and_parent_drained")
    assert facts["worker_w"]["state"] == "completed", timeline
    assert facts["parent"]["state"] == "completed", timeline
    assert facts["parent"]["model_requests"] == settled["model_requests"] + 1, timeline  # W8


@pytest.mark.parametrize("parked", ["deferred_completion", "clock_wait", "running"])
async def test_owned_execution_fact_follows_the_notice_wake_rule(case, parked):
    """W7: a native decision fact on a run the Work is not waiting for."""
    timeline: list[dict[str, Any]] = []
    RESULTS[f"owned_execution_fact_{parked}"] = timeline
    env, operation = await owned(case)
    control = case.control
    if parked == "deferred_completion":
        await control.execute("manage_task", {"action": "finish", "result": "done"}, "finish")
        await control.settle(pending_inputs=False)
    elif parked == "clock_wait":
        await control.execute("wait", {"for": [{"seconds": 3600}]}, "clock-wait")
        await control.settle(pending_inputs=False)
    before = await _facts(case.db, operation.work_id)
    timeline.append({"step": "before_fact", **before})
    await push(env, operation, 1, "unknown", observation_error="native_stream_lost")
    after = await _facts(case.db, operation.work_id)
    timeline.append({"step": "after_fact", **after})
    lifecycle = ("state", "reason", "revision", "active_wait")
    held = {key: before[key] for key in lifecycle}
    seen = {key: after[key] for key in lifecycle}
    if parked == "deferred_completion":
        assert (held["state"], held["reason"], held["active_wait"]) == (*DEFERRED, False), timeline
        assert seen == {
            "state": "queued",
            "reason": "external_agent_requires_action",
            "revision": before["revision"] + 1,
            "active_wait": False,
        }, timeline  # W7a
    elif parked == "clock_wait":
        assert before["state"] == "waiting_external" and before["active_wait"], timeline
        assert seen == held, timeline  # W7b
    else:
        assert before["state"] == "running", timeline
        assert seen == held, timeline  # W7c
