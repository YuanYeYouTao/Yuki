"""Host terminal lifetime across a committed Work ending.

Failures to reproduce before implementation
- An open PTY keeps an otherwise finished Work waiting forever, or gets killed by default.
- Explicit keep on a pipe still blocks, or explicit wait on a PTY is ignored.
- An ordinary command, an unmarked legacy run or a live native operation stops blocking.
- An explicit close runs on intent, on a deferred completion, or on a different owner's
  completion. Conversely a committed completion leaves the original close target open.
- An explicit wait for the original run is skipped because completion would retain it.
- With no active Work, a standalone command is blocked or an explicit close is silently
  dropped and a process is launched that has no owner to close it.
- A stale or unbound owner can register a close with no way to carry it out.
- After both the startup and lookup replies are lost, an explicit close never reaches
  its still-running process, repeats the launch, or stops an unknown or finished run.
- A scheduler closes an unrelated, retained or finished terminal, or a late receipt reopens
  the Work or loses the original ID.
- A rejected cancellation stops the scan before a separate close can recover by
  request ID, or the scan swallows the rejection, loses the run or repeats a close.

The Manager socket and one authorization refusal are simulated. The Host prepares and binds the
original execution, commits Work state, reconciles commands and stores real terminal receipts
in the test DB.
"""

import asyncio
import json
import os
import tempfile
from dataclasses import replace
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

import pytest
from tests.integration.test_subagent_cancel_ownership import executor
from tests.unit.test_external_agent_work import case as case
from tests.unit.test_external_agent_writer_contract import owned

from yuki.client_api.errors import ClientError
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.sandbox.client import SandboxClient

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Manager uses a Unix socket")
ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "terminal-finish-policy.json"


@pytest.fixture(scope="module")
def evidence():
    runs = {}
    yield runs
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(json.dumps(runs, indent=2, sort_keys=True) + "\n", encoding="utf-8")


class Manager:
    """A synthetic Manager, with one stable process ID per request and no actual shell."""

    def __init__(self, socket, case, trace):
        self.client = SandboxClient(socket, tasks=case.tasks)
        self.scheduler = executor(case.control, self.client)
        self.tasks = case.tasks
        self.trace = trace
        self.results = {}
        self.controls = []
        self.submissions = []
        self.drop_replies = False
        self.lookups = []

    async def serve(self, reader, writer):
        try:
            request = json.loads(await reader.readline())
            method, args = request["method"], request["args"]
            if method == "terminal_exec":
                self.submissions.append(args)
                rid = str(uuid5(NAMESPACE_URL, request["request_id"]))
                self.results.setdefault(rid, {"run_id": rid, "status": "running", "pending": True})
            elif method == "get_code_run_by_request":
                self.lookups.append(args["request_id"])
                rid = str(uuid5(NAMESPACE_URL, args["request_id"]))
            else:
                rid = args["run_id"]
                if method == "terminal_control":
                    self.controls.append((rid, args["action"]))
                    if args["action"] in {"close", "cancel"}:
                        self.results[rid] = {"run_id": rid, "status": "cancelled", "pending": False}
            if self.drop_replies:
                return
            result = self.results.get(rid, {"error": "unknown_request"})
            writer.write(json.dumps(result).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def submit(self, control, key, **options):
        source = {
            **control.source.as_json(),
            "conversation_id": control.lease.conversation_id,
            "work_id": control.current["id"],
        }
        token = current_work_control.set(control)
        try:
            return await self.client.execute(
                "terminal_exec", {"command": "synthetic", **options}, request_id=key, source=source
            )
        finally:
            current_work_control.reset(token)

    async def start(self, control, key, **options):
        result = await self.submit(control, key, **options)
        original = await self.tasks.get(key)
        assert original.status == "waiting" and original.run_id == result["run_id"]
        assert json.loads(original.source_json)["work_id"] == control.current["id"]
        self.trace.append({"started": key, "run_id": original.run_id, "options": options})
        return original.run_id

    async def finish_run(self, rid):
        self.results[rid] = {"run_id": rid, "status": "succeeded", "pending": False, "exit_code": 0}
        result = await self.client.execute(
            "terminal_read", {"run_id": rid}, request_id=f"read:{rid}"
        )
        row = await self.tasks.by_run(rid)
        assert row.status == "completed" and json.loads(row.completion_json) == result
        self.trace.append({"receipt": result})

    async def scan(self, control):
        await self.scheduler.cancel_commands()
        row = await control.repository.get(control.current["id"])
        self.trace.append(
            {"work": row["state"], "reason": row["reason"], "controls": list(self.controls)}
        )
        return row["state"]


@pytest.fixture
async def manager(case, request, evidence):
    trace = evidence[request.node.name] = []
    # Short socket paths work on macOS too.
    with tempfile.TemporaryDirectory(prefix="yk-") as folder:
        path = Path(folder) / "m.sock"
        manager = Manager(path, case, trace)
        async with await asyncio.start_unix_server(manager.serve, str(path)):
            yield manager


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        pytest.param({}, "wait", id="ordinary"),
        pytest.param({"tty": True}, "keep", id="tty"),
        pytest.param({"tty": True, "on_finish": "wait"}, "wait", id="long-tty"),
        pytest.param({"on_finish": "keep"}, "keep", id="keep-pipe"),
        pytest.param({"on_finish": "close"}, "close", id="close-pipe"),
        pytest.param({"tty": True, "on_finish": "close"}, "close", id="close-tty"),
    ],
)
async def test_terminal_completion_policy(case, manager, options, expected):
    control = case.control
    rid = await manager.start(control, "original", **options)
    await control.complete_final("done", "final")
    assert await manager.scan(control) == "running" and not manager.controls
    await control.settle(pending_inputs=False)
    state = await manager.scan(control)
    assert state == ("waiting_external" if expected == "wait" else "completed")
    if expected == "close":
        assert manager.controls in ([(rid, "cancel")], [(rid, "close")])
        await manager.scan(control)
        assert len(manager.controls) == 1
    else:
        assert not manager.controls
        assert (await case.tasks.by_run(rid)).status == "waiting"
        await manager.finish_run(rid)
        assert await manager.scan(control) == ("queued" if expected == "wait" else "completed")
        assert not manager.controls
    row = await case.tasks.get("original")
    assert row.run_id == rid and row.status == "completed"
    receipt = json.loads(row.completion_json)
    manager.trace.append({"original_receipt": receipt})
    assert receipt["run_id"] == rid
    assert receipt["status"] == ("cancelled" if expected == "close" else "succeeded")


async def test_close_waits_for_commit_and_only_stops_its_own_original_run(case, manager):
    control = case.control
    repository = control.repository
    other = await repository.accept(
        control.lease, source_key="another", source=control.source, goal="Independent work"
    )
    unrelated = await manager.start(replace(control, current=other), "unrelated", on_finish="close")
    running = await manager.start(control, "batch")
    close = await manager.start(control, "shell", tty=True, on_finish="close")
    ended = await manager.start(control, "already-done", on_finish="close")
    await manager.finish_run(ended)
    await control.execute("manage_task", {"action": "finish", "result": "done"}, "finish")
    await control.settle(pending_inputs=False)
    assert await manager.scan(control) == "waiting_external"
    assert control.current["reason"] == "work_owned_execution_pending" and not manager.controls
    await manager.finish_run(running)
    queued = await repository.get(control.current["id"])
    assert queued["state"] == "queued"
    resumed = replace(control, current=queued, ending=None, outcome=None)
    assert resumed.accepted_ending() == "completed"
    await resumed.settle(pending_inputs=False)
    assert await manager.scan(resumed) == "completed"
    assert manager.controls in ([(close, "cancel")], [(close, "close")])
    assert (await case.tasks.by_run(unrelated)).status == "waiting"
    assert (await case.tasks.by_run(ended)).status == "completed"


async def test_keep_still_allows_active_wait_for_the_command(case, manager):
    control = case.control
    rid = await manager.start(control, "interactive", tty=True, on_finish="keep")
    await control.execute("wait", {"for": [{"run": rid}]}, "wait-for-it")
    await control.settle(pending_inputs=False)
    waits = WorkWaitRepository(control.repository)
    assert await manager.scan(control) == "waiting_external" and not manager.controls
    assert (await waits.describe(control.current["id"]))["status"] == "active"
    await manager.finish_run(rid)
    await waits.deliver_due()
    assert (await waits.describe(control.current["id"]))["status"] == "delivered"
    assert await manager.scan(control) == "queued" and not manager.controls


@pytest.mark.parametrize("kind", ["legacy", "native"])
async def test_unmarked_runs_and_real_native_operations_still_block(case, manager, kind):
    control = case.control
    if kind == "native":
        await owned(case)
    else:
        await case.tasks.prepare(
            "legacy",
            {"tool": "terminal_exec", "arguments": {"command": "legacy"}},
            {
                **control.source.as_json(),
                "conversation_id": control.lease.conversation_id,
                "work_id": control.current["id"],
            },
            run_id=str(uuid5(NAMESPACE_URL, "legacy")),
        )
    await control.complete_final("done", "final")
    await control.settle(pending_inputs=False)
    assert await manager.scan(control) == "waiting_external"
    assert control.current["reason"] == "work_owned_execution_pending" and not manager.controls


async def test_stale_owner_cannot_dispatch_close_on_finish(case, manager):
    control = case.control
    with pytest.raises(ValueError, match="invalid_task_work_generation"):
        await manager.client.execute(
            "terminal_exec",
            {"command": "unpermitted", "on_finish": "close"},
            request_id="stale",
            source={
                **control.source.as_json(),
                "work_id": control.current["id"],
                "conversation_id": control.lease.conversation_id,
                "generation": control.lease.generation + 1,
            },
        )
    assert not manager.results and await case.tasks.get("stale") is None
    manager.trace.append({"manager_received": len(manager.results)})


async def test_policy_is_local_to_host_and_part_of_the_original_intent(case, manager):
    rid = await manager.start(case.control, "stable", on_finish="keep")
    assert await manager.start(case.control, "stable", on_finish="keep") == rid
    with pytest.raises(ValueError, match="sandbox_task_idempotency_conflict"):
        await manager.start(case.control, "stable", on_finish="close")
    assert len(manager.submissions) == 2
    assert all("on_finish" not in rpc for rpc in manager.submissions)
    assert not manager.controls


async def test_local_device_cannot_be_sent_a_manager_close_policy(case, manager):
    result = await manager.client.execute(
        "terminal_exec",
        {"command": "synthetic", "device_id": "local", "on_finish": "close"},
        request_id="wrong-target",
        source=case.control.source.as_json(),
    )
    manager.trace.append({"error": result.get("error")})
    assert result.get("error") and not manager.submissions
    assert await case.tasks.get("wrong-target") is None


async def test_without_work_only_explicit_close_needs_a_completion_owner(case, manager):
    source = {**case.source.as_json(), "conversation_id": case.control.lease.conversation_id}
    token = current_work_control.set(None)
    try:
        ordinary = await manager.client.execute(
            "terminal_exec", {"command": "ordinary"}, request_id="standalone", source=source
        )
        assert (
            ordinary["pending"]
            and (await case.tasks.get("standalone")).run_id == ordinary["run_id"]
        )
        await manager.finish_run(ordinary["run_id"])
        with pytest.raises(ValueError, match="close_on_finish_requires_work") as error:
            await manager.client.execute(
                "terminal_exec",
                {"command": "interactive", "tty": True, "on_finish": "close"},
                request_id="unowned",
                source=source,
            )
    finally:
        current_work_control.reset(token)
    manager.trace.append({"submissions": manager.submissions, "error": str(error.value)})
    assert [args["command"] for args in manager.submissions] == ["ordinary"]
    assert await case.tasks.get("unowned") is None


async def test_unbound_work_id_cannot_register_an_automatic_close(case, manager):
    source = {
        **case.source.as_json(),
        "conversation_id": case.control.lease.conversation_id,
        "work_id": case.control.current["id"],
    }
    token = current_work_control.set(None)
    try:
        with pytest.raises(ValueError, match="close_on_finish_requires_work"):
            await manager.client.execute(
                "terminal_exec",
                {"command": "synthetic", "on_finish": "close"},
                request_id="unbound",
                source=source,
            )
    finally:
        current_work_control.reset(token)
        manager.trace.append({"submissions": manager.submissions})
    assert not manager.submissions and await case.tasks.get("unbound") is None


async def test_close_after_lost_admission_uses_original_request_only(case, manager):
    control = case.control
    manager.drop_replies = True
    for key in ("running", "unknown", "ended"):
        result = await manager.submit(control, key, tty=True, on_finish="close")
        assert result["uncertain"] and result["request_id"] == key
        assert (await case.tasks.get(key)).run_id is None
    running, unknown, ended = manager.results
    manager.results.pop(unknown)
    manager.results[ended].update(status="succeeded", pending=False, exit_code=0)
    manager.trace.append({"initial_lookups": list(manager.lookups)})
    manager.lookups.clear()
    manager.drop_replies = False
    await control.complete_final("done", "final")
    await control.settle(pending_inputs=False)
    for _ in range(2):
        assert await manager.scan(control) == "completed"
    manager.trace.append({"lookups": manager.lookups, "launches": len(manager.submissions)})
    assert len(manager.submissions) == 3
    assert set(manager.lookups) == {"running", "unknown", "ended"}
    assert manager.controls == [(running, "close")]
    assert (await case.tasks.get("unknown")).run_id is None
    for key, rid, status in [("running", running, "cancelled"), ("ended", ended, "succeeded")]:
        row = await case.tasks.get(key)
        assert row.run_id == rid and json.loads(row.completion_json)["status"] == status


async def test_refused_cancel_does_not_starve_another_work_close(case, manager, monkeypatch):
    control = case.control
    other = await control.repository.accept(
        control.lease, source_key="separate", source=control.source, goal="Independent work"
    )
    failed = replace(control, current=other)
    bound = await manager.start(failed, "bound")
    await failed.execute("manage_task", {"action": "fail"}, "fail")
    await failed.settle(pending_inputs=False)
    assert failed.current["state"] == "failed"

    manager.drop_replies = True
    result = await manager.submit(control, "lost", tty=True, on_finish="close")
    assert result["uncertain"] and (await case.tasks.get("lost")).run_id is None
    original = next(rid for rid in manager.results if rid != bound)
    manager.lookups.clear()
    manager.drop_replies = False
    await control.complete_final("done", "final")
    await control.settle(pending_inputs=False)
    assert control.current["state"] == "completed"

    execute = manager.client.execute

    async def refuse_one_cancel(name, args, **kwargs):
        if name == "terminal_control" and args["run_id"] == bound:
            assert args["action"] == "cancel"
            raise ClientError("unauthenticated")
        return await execute(name, args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(manager.client, "execute", refuse_one_cancel)
        with pytest.raises(ClientError, match="unauthenticated") as refusal:
            await manager.scheduler.cancel_commands()
    waiting = await case.tasks.get("bound")
    closed = await case.tasks.get("lost")
    manager.trace.append(
        {
            "error": refusal.value.code,
            "lookups": list(manager.lookups),
            "controls": list(manager.controls),
            "bound": waiting.status,
            "lost": closed.status,
        }
    )
    assert waiting.status == "waiting" and waiting.run_id == bound
    assert manager.lookups == ["lost"] and manager.controls == [(original, "close")]
    assert closed.status == "completed" and closed.run_id == original
    assert json.loads(closed.completion_json) == manager.results[original]
    assert manager.results[original]["status"] == "cancelled"

    # The next pass can settle the refused cancellation without touching the other Work.
    assert await manager.scan(failed) == "failed"
    assert manager.controls == [(original, "close"), (bound, "cancel")]
    assert (await case.tasks.get("bound")).status == "completed"
    assert (await case.tasks.get("lost")).completion_json == closed.completion_json
    assert len(manager.submissions) == 2
