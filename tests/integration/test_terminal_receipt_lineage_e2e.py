"""Terminal receipts through three levels of real Work ownership.

Failures to reproduce before implementation
- A Manager receipt commits before the corresponding pending step and the step
  never learns its terminal status. Reversing that race must have the same result.
- A worker that wakes to a grandchild's finished execution tries to write the
  grandchild's effects with its own lease and fails the activation.
- A completion changes a separate observation, the original mutation flag, a
  Work revision, or a step's version again on redelivery.
- The submit response was lost: the Host has only the original request ID.
  A later terminal receipt is missed or settles an unrelated uncertain call.
- A root activation sees the completion between the receipt commit and step
  settlement. Its partial process summary wins the CAS, losing the exit code.
- A subsequent control on a rediscovered run is left pending until redelivery
  or loses its own request ID. A changed source at write time is ignored.

Only the command and its Manager response are simulated. The Work leases,
Host task registration, effect writers, nested reconciliation and public step
projection run against the real database. The trace records no command output.
"""

import json
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest
from tests.support.work_sources import message_source
from tests.unit.test_work_effect_lifecycle_repository import owned as owned
from tests.unit.test_work_effect_lifecycle_repository import read_receipt, receipt

from yuki.client_api.work_projection import public_step, steps_token
from yuki.runtime.subagent_repository import SubagentRepository
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_source import parse_work_source
from yuki.sandbox.db_models import SandboxTaskRunModel
from yuki.sandbox.task_repository import SandboxTaskRepository

ARTIFACTS = Path(__file__).resolve().parents[2] / "test-results" / "terminal-receipt-lineage"


@pytest.mark.parametrize(
    "order", ["early", "late", "ordinary", "unknown-early", "unknown-late", "race", "source"]
)
async def test_grandchild_terminal_receipt(owned, order, monkeypatch):
    repo, root_lease, root_id = owned
    workers = SubagentRepository(repo)
    tasks = SandboxTaskRepository(repo.database)

    def control(lease, row, source):
        async def validate():
            assert await repo.valid(lease)

        return WorkControl(
            repo,
            lease,
            row["source_key"],
            source,
            validate,
            deployment=WorkDeployment(subagents_enabled=True),
            current=row,
        )

    async def child(parent, label):
        identity = await workers.start(
            parent.lease, parent.current["id"], label, {"goal": label}, admission_enabled=True
        )
        lease = await workers.acquire(identity)
        assert lease
        row = await repo.get(identity)
        return control(lease, row, parse_work_source(row["source_json"]))

    root = control(root_lease, await repo.get(root_id), message_source())
    middle = await child(root, "middle")
    leaf = await child(middle, "leaf")
    owner = leaf.current["id"]
    run = str(uuid4())
    request_id = sha256(b"launch").hexdigest()
    control_id = sha256(b"input").hexdigest()
    token = current_work_control.set(leaf)
    try:
        await tasks.prepare(
            request_id,
            {"tool": "terminal_exec", "arguments": {"tty": order != "ordinary", "command": "demo"}},
            {"conversation_id": leaf.lease.conversation_id, "work_id": owner},
        )
    finally:
        current_work_control.reset(token)
    unknown = order.startswith("unknown")
    if not unknown:
        await tasks.bind_run(request_id, run)
    await repo.prepare_effect(leaf.lease, owner, "launch", "tool")
    pending = {
        "tool": "run_command",
        "side_effecting": True,
        "mutation_committed": None,
        "run_id": run,
        "pending": True,
        "status": "running",
    }
    await receipt(
        (repo, leaf.lease, owner),
        "observation",
        {**pending, "tool": "read_command", "side_effecting": False},
    )
    observation = await read_receipt(repo, "observation")
    if unknown:
        # An independent read can recover the run for a subsequent action.
        await receipt(
            (repo, leaf.lease, owner),
            "input",
            {**pending, "tool": "control_command", "request_id": control_id},
        )
        pending.update(
            run_id=None, pending=False, status="unknown", uncertain=True, request_id=request_id
        )
        await receipt(
            (repo, leaf.lease, owner), "unrelated", {**pending, "request_id": "unrelated"}
        )
        unrelated = await read_receipt(repo, "unrelated")
    rows = [await repo.get(item.current["id"]) for item in (root, middle, leaf)]
    event = {
        "request_id": request_id,
        "run_id": run,
        "result": {
            "run_id": run,
            "status": "failed",
            "pending": False,
            "exit_code": 7,
            "output_lost": True,
            "output": "private-output",
        },
    }
    trace = []

    async def snapshot(phase):
        launch = await read_receipt(repo, "launch")
        async with repo.database.read_session() as session:
            version = await steps_token(session, owner)
        step = public_step(launch, b"test")
        trace.append({"phase": phase, "version": version, "step": step})
        return version, step

    try:
        early = order.endswith("early")
        if early:
            await tasks.receive(event)
        await repo.record_effect("launch", "accepted", {"outcome": pending})
        if order in ("race", "source"):
            original = repo.database.immediate_session
            raced = False

            @asynccontextmanager
            async def interleave():
                nonlocal raced
                if not raced and (await tasks.get(request_id)).status == "completed":
                    raced = True
                    if order == "race":
                        await root.reconcile_completed_children()
                    else:
                        async with original() as writer:
                            task = await writer.get(SandboxTaskRunModel, request_id)
                            source = json.loads(task.source_json)
                            source["generation"] += 1
                            task.source_json = json.dumps(source)
                async with original() as session:
                    yield session

            monkeypatch.setattr(repo.database, "immediate_session", interleave)
        if not early:
            await tasks.receive(event)
        version, step = await snapshot("received")
        await middle.reconcile_completed_children()
        if order == "source":
            assert raced and step["status"] == "running"
            await tasks.receive(event)
            assert await snapshot("obsolete") == (version, step)
        elif order == "ordinary":
            # The scope lease still owns the legacy reconciliation path.
            await root.reconcile_completed_children()
            _, settled = await snapshot("reconciled")
            assert settled["status"] == "failed"
        else:
            assert step["status"] == "failed"
            assert step["detail"]["exit_code"] == 7
            assert step["detail"]["output_lost"] is True
            if unknown:
                action = await read_receipt(repo, "input")
                trace.append({"input": public_step(action, b"test")})
                facts = json.loads(action["receipt_json"])["outcome"]
                assert facts["pending"] is False and facts["status"] == "failed"
                assert facts["request_id"] == control_id
            await tasks.receive(event)
            await root.reconcile_completed_children()
            assert await snapshot("redelivered") == (version, step)
        launch = await read_receipt(repo, "launch")
        assert "private-output" not in launch["receipt_json"]
        assert json.loads(launch["receipt_json"])["outcome"]["mutation_committed"] is None
        assert await read_receipt(repo, "observation") == observation
        if unknown:
            assert await read_receipt(repo, "unrelated") == unrelated
        assert [await repo.get(item.current["id"]) for item in (root, middle, leaf)] == rows
    finally:
        ARTIFACTS.mkdir(parents=True, exist_ok=True)
        (ARTIFACTS / f"{order}.json").write_text(json.dumps(trace, indent=2) + "\n")
