"""A worker returns its result while its own interactive terminal remains open.

Failure cases written before the fix:
- A worker leaves a tty open, returns final text or calls manage_task(finish),
  but never delivers the original result to its parent's wait on that worker.
- An ordinary background command stops holding the worker's accepted finish,
  or an explicit wait on an interactive run is silently discarded.
- The command is launched twice, cancelled without an explicit choice, or
  attached to the parent instead of its actual worker.
- The parent's wait is lost, delivers twice or charges another model request.
- During an explicit wait a tree stop can precede a real cancellation receipt.
- A late or duplicate command receipt reopens a finished Work, changes the
  original result or dispatches a new command, model request or delivery.

Late terminal projection failure cases, also listed before implementation:
- The original command step disappears, changes identity or stays pending
  after the real terminal exit reaches an already completed worker.
- Exit status or exit code is lost. A replay changes the settled token,
  appends another step, revives either Work or redelivers the result.

Use the real Main runner, Work and worker schedulers, tool adapter, Manager
socket client, SQLite receipt and wait writers. Only the model and Manager
responses are scripted. No live service or real user account is used.
"""

import asyncio
import json
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select
from tests.conftest import MemorySender
from tests.integration.test_model_invocation_request_kind_e2e import chained
from tests.integration.test_work_wake_rule_e2e import (
    DEFERRED,
    _calls,
    _facts,
    _is_worker,
    _stack,
    _works,
)
from tests.support.runtime_execution import make_child_executor
from tests.unit.test_work_owner_recovery import original_scheduler

from yuki.client_api.work_projection import public_step, steps_token
from yuki.runtime.work_management import manage_work
from yuki.runtime.work_schema_v1 import effects, inputs
from yuki.runtime.work_wait import WorkWaitRepository

RESULT = "result-from-original-worker"
ARTIFACTS = Path(__file__).resolve().parents[2] / "test-results" / "work-terminal-lifetime"


@pytest.fixture
def evidence(request):
    trace = []
    yield trace
    ARTIFACTS.mkdir(exist_ok=True, parents=True)
    (ARTIFACTS / f"{request.node.callspec.id}.json").write_text(json.dumps(trace, indent=2) + "\n")


async def _terminal_step(database, identity, evidence):
    async with database.read_session() as reader:
        rows = (
            await reader.execute(
                select(effects).where(effects.c.work_id == identity, effects.c.kind == "tool")
            )
        ).mappings()
        steps = [(r, public_step(r, identity.encode())) for r in rows]
        ((row, step),) = [pair for pair in steps if pair[1]["tool"] == "run_command"]
        count, token = await steps_token(reader, identity)
    evidence.append({"step": step, "token": token, "count": count})
    return row["effect_key"], step, count, token, json.loads(row["receipt_json"])


@pytest.mark.skipif(not hasattr(asyncio, "start_unix_server"), reason="Unix socket Manager")
@pytest.mark.parametrize(
    "case",
    [
        "tty-final",
        "tty-finish",
        "tty-await",
        "pipe-finish",
        "tty-failed",
        "tty-cancelled",
        "tty-stop",
    ],
)
async def test_worker_terminal_returns_to_original_wait(database, tmp_path, evidence, case):
    tty = case.startswith("tty-")
    status, code = {
        "tty-failed": ("failed", 17),
        "tty-cancelled": ("cancelled", None),
        "tty-stop": ("cancelled", None),
    }.get(case, ("succeeded", 0))
    run = str(uuid4())
    calls = []
    parent_turns = 0
    worker_turns = 0
    observed = []

    async def manager(reader, writer):
        try:
            calls.append(json.loads(await reader.readline()))
            receipt = {"run_id": run, "status": "running", "pending": True}
            writer.write(json.dumps(receipt).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    def respond(request):
        nonlocal worker_turns, parent_turns
        if _is_worker(request):
            worker_turns += 1
            if worker_turns == 1:
                args = {"command": "python -i" if tty else "sleep 60", "tty": tty}
                return _calls(("run_command", args, "command"))
            if case in ("tty-await", "tty-stop") and worker_turns == 2:
                return _calls(("wait", {"for": [{"run": run}]}, "worker-wait"))
            if case == "tty-final":
                return RESULT
            return _calls(("manage_task", {"action": "finish", "result": RESULT}, "return"))

        parent_turns += 1
        if parent_turns == 1:
            return _calls(
                ("manage_task", {"action": "start", "goal": "Gather worker result"}, "root"),
                ("start_subtask", {"goal": "Inspect and return a result"}, "spawn"),
            )
        if parent_turns == 2:
            tool = next(m for m in reversed(request.messages) if m.role == "tool")
            return _calls(("wait", {"for": [{"run": json.loads(tool.content)["id"]}]}, "join"))
        observed.append(any(RESULT in (m.content or "") for m in request.messages))
        return _calls(("manage_task", {"action": "finish", "result": "merged"}, "merge"))

    env, provider, harness, chat, repo = await _stack(database, tmp_path, respond)
    provider.gate.set()
    sandbox = chat._tools.sandbox_client
    tasks = sandbox.tasks
    executor = make_child_executor(
        repo,
        chat=chat,
        config=chat._runtime_config,
        runner=chat.runtime.runner,
        load_tools=chat.runtime.runner.main_contract.definitions,
        sandbox_client=sandbox,
        sandbox_tasks=tasks,
    )
    scheduler = original_scheduler(repo, env, harness, chat)
    waits = WorkWaitRepository(repo)

    async def drain():
        await executor.children.maintain(None)
        await waits.deliver_due()
        await scheduler.drain_once()

    async def record(step):
        parent = await _facts(database, root["id"])
        worker = await _facts(database, child["id"])
        terminal = await tasks.by_run(run)
        evidence.append(
            {
                "step": step,
                "parent": parent,
                "worker": worker,
                "terminal": terminal.status if terminal else None,
                "requests": len(provider.requests),
                "commands": [item["method"] for item in calls],
                "parent_observed_result": list(observed),
            }
        )
        return parent, worker

    async def complete():
        await tasks.receive(
            {
                "request_id": calls[0]["request_id"],
                "run_id": run,
                "result": {
                    "run_id": run,
                    "status": status,
                    "pending": False,
                    "exit_code": code,
                    "output_lost": status == "failed",
                },
            }
        )
        await repo.route_child_completion(calls[0]["request_id"])

    # Keep the socket short enough for macOS even with a long test directory.
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        sandbox.socket = Path(folder) / "manager.sock"
        async with await asyncio.start_unix_server(manager, str(sandbox.socket)):
            await harness.processor.handle(
                chained(env, "Collect the worker's result.", "start"), MemorySender()
            )
            root, (child,) = await _works(database)
            parent, _ = await record("parent-waiting")
            assert parent["active_wait"] and child["parent_work_id"] == root["id"]
            assert await executor.run(child["id"]) is None
            parent, worker = await record("terminal-open")
            task = await tasks.by_run(run)
            assert task and task.status == "waiting"
            assert json.loads(task.source_json)["work_id"] == child["id"]
            assert calls[0]["args"]["tty"] is tty

            if case in ("pipe-finish", "tty-await"):
                if case == "pipe-finish":
                    assert (worker["state"], worker["reason"]) == DEFERRED
                else:
                    assert worker["active_wait"]
                await drain()
                assert (await record("still-waiting")) == (parent, worker)
                await complete()
                await waits.deliver_due()
                assert await executor.run(child["id"]) is None

            if case == "tty-stop":
                # A tree cancellation during an explicit wait can predate the Manager receipt.
                assert worker["active_wait"]
                async with database.immediate_session() as writer:
                    await manage_work(writer, root["id"], parent["revision"], "cancel")
            await drain()
            parent, worker = await record("settled")
            if case == "tty-stop":
                assert worker["state"] == parent["state"] == "cancelled"
                assert not observed
            else:
                assert worker["state"] == parent["state"] == "completed", evidence
                assert worker["result"] == {
                    "child_id": child["id"],
                    "state": "completed",
                    "text": RESULT,
                }
                assert worker["notified_revision"] == worker["revision"]
                assert observed == [True]
                assert parent_turns == 3
                assert worker_turns == (3 if case == "tty-await" else 2)
                await executor.cancel_commands()
            if case not in ("tty-await", "pipe-finish"):
                assert (await tasks.by_run(run)).status == "waiting"
                before = await _terminal_step(database, child["id"], evidence)
                key, original, count, token, initial = before
                assert original["status"] == "running"
                assert initial["outcome"]["pending"] is True
                await complete()
                after = await _terminal_step(database, child["id"], evidence)
                final_key, step, final_count, new_token, receipt = after
                assert final_key == key and step["step_id"] == original["step_id"]
                assert step["status"] == ("succeeded" if status == "succeeded" else "failed")
                assert step["detail"].get("exit_code") == code
                assert step["detail"]["output_lost"] == (status == "failed")
                assert count == final_count and token != new_token
                outcome = receipt["outcome"]
                assert outcome["pending"] is False and outcome["uncertain"] is False
                assert outcome["status"] == outcome["process"]["status"] == status
                assert outcome["run_id"] == run
                assert receipt["result"] == initial["result"]
                for field in ("tool", "mutation_committed", "side_effecting"):
                    assert outcome.get(field) == initial["outcome"].get(field)
            else:
                after = await _terminal_step(database, child["id"], evidence)

            await complete()
            await drain()
            assert await record("duplicate-receipt") == (parent, worker)
            assert await _terminal_step(database, child["id"], evidence) == after
            assert (await tasks.by_run(run)).status == "completed"
            assert [call["method"] for call in calls] == ["terminal_exec"]
            if case == "tty-stop":
                assert not observed
                return
            assert observed == [True]
            async with database.read_session() as session:
                notices = await session.scalars(
                    select(inputs.c.source_key).where(
                        inputs.c.work_id == root["id"],
                        inputs.c.source_key.startswith("worker-result:"),
                    )
                )
                assert list(notices) == [f"worker-result:{child['id']}:{worker['revision']}"]
