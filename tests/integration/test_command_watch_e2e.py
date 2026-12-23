"""#861 — one Work, scripted decisions, simulated CI and Manager, real dispatch and waits.

Failure cases before implementation:
* Main sees timer and read guidance but no example connecting a watch to its run.
* A long unchanged interval wakes Main, loses the pending run on redeployment,
  or a user update / requested reminder starts a second watcher.
* An exit before wait registration is missed. A duplicate exit signals twice.
* Failure, missing checks, cancellation, loss of the check source or a new HEAD
  are reported as success. A lost submit reply replays the command instead of
  recovering it. An explicit reminder or deadline is early, late or suppressed.
* Losing the Manager completion channel is mistaken for a CI result or loses
  the original run. A run that exits first eats an independent later reminder.

The baseline replays repeated one-shot checks, not an inference about which
tool a model would select. Both strategies observe the same synthetic clock.
"""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_work_foreground_e2e import _drain, _reopen
from tests.support.sandbox_submission_unknown_lifecycle_helpers import socket_receipts

from yuki.persistence.database import Database
from yuki.runtime.other_works import HEADING
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits
from yuki.sandbox.completion_receiver import CompletionReceiver
from yuki.sandbox.task_repository import SandboxTaskRepository

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "command-watch"
GOAL = "跟进当前仓库 PR #17 的 CI，等结果出来或遇到阻塞再告诉我。"
UPDATE = "汇报时请带上提交号。"


@pytest.fixture
def trace(case):
    events = []
    facts = {"case": case, "timeline": events, "uncached_input_tokens": None}
    yield facts
    ARTIFACT.mkdir(parents=True, exist_ok=True)
    (ARTIFACT / f"{case}.json").write_text(
        json.dumps(facts, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


@pytest.mark.parametrize(
    "case",
    [
        "timer",
        "watch",
        "failed",
        "missing",
        "cancelled",
        "offline",
        "transport",
        "manager",
        "changed",
        "early",
        "restart",
        "update",
        "reminder",
        "run-first",
        "deadline",
    ],
)
async def test_command_watch(database, tmp_path, monkeypatch, case, trace):
    timer = case == "timer"
    start = datetime.now(UTC).replace(microsecond=0)
    elapsed = 0
    changed_at = {"early": 0, "missing": 0, "run-first": 120}.get(case, 870)
    final = case if case in {"failed", "missing", "cancelled", "offline"} else "passed"
    run = str(uuid4())
    results = {}
    events = trace["timeline"]
    exit_result = None

    def event(kind, **fields):
        events.append({"t": elapsed, "kind": kind, **fields})

    def at(offset):
        return (start + timedelta(seconds=offset)).isoformat()

    def sample():
        # One external query. The cost of watching is deliberately nonzero.
        state = "pending" if elapsed < changed_at else final
        head = "b" if case == "changed" and elapsed >= changed_at else "a"
        event("query", checked="a", head=head, state=state)
        return {"checked": "a", "head": head, "state": state}

    def receipt(identity, check):
        code = {"passed": 0, "pending": 8, "cancelled": None}.get(check["state"], 1)
        return {
            "run_id": identity,
            "status": "cancelled" if code is None else "failed" if code else "succeeded",
            "exit_code": code,
            "pending": False,
            "output": json.dumps(check),
        }

    def manager():
        if timer:
            while True:
                yield receipt(str(uuid4()), sample())
        if case == "transport":
            yield ConnectionResetError()
        while exit_result is None:
            yield {"run_id": run, "pending": True, "status": "running", "output": ""}
        if case == "manager":
            yield ConnectionResetError()
            yield {"events": [completion()]}
            yield {"run_id": run, "acknowledged": True}
        while True:
            yield {**exit_result, "completion": exit_result}

    wire = socket_receipts(monkeypatch, manager())

    def respond(request):
        results.update(scene._tool_results(request))
        step = steps.pop(0)
        name, args, key = step(request) if callable(step) else step
        if key in {"again", "check"} and not timer:
            assert results["watch"]["id"] in scene._plain(request)
        if key == "self":
            assert args["id"] in scene._plain(request)
        event("main", tool=name, args=args, owner=provider.ownership[-1])
        return scene._call(name, args, key)

    def forward(request):
        args = {
            "action": "resume",
            "id": scene._runtime_context(request)[HEADING][0].split("｜")[0],
            "event_id": scene._shown_event(request, UPDATE),
        }
        return "manage_task", args, "forward"

    def park(_request):
        conditions = [{"run": results["watch"]["id"]}]
        args = {"for": conditions}
        if case in {"reminder", "run-first"}:
            conditions.append({"at": at(300)})
        if case == "deadline":
            args["deadline"] = at(300)
        return "wait", args, "park"

    def report(_request):
        check = json.loads(results["check"]["output"])
        state = check["state"] if check["head"] == check["checked"] else "changed"
        return "send", {"text": f"{check['head']}: {state}"}, "report"

    def rearm(_request):
        (original,) = [c["at"] for c in results["self"]["wait"]["for"] if "at" in c]
        return "wait", {"for": [{"at": original}]}, "rearm"

    steps = []
    if timer:
        for n in range(8):
            steps.extend(
                [
                    ("run_command", {"command": "ci checks 17"}, f"check-{n}"),
                    ("wait", {"for": [{"at": at((n + 1) * 120)}]}, f"timer-{n}"),
                ]
            )
        steps.append(("run_command", {"command": "ci checks 17"}, "check"))
    else:
        steps.extend([("run_command", {"command": "ci checks 17 --watch"}, "watch"), park])
        if case == "update":
            steps.append(forward)
        if case == "reminder":
            steps.append(("send", {"text": "五分钟提醒"}, "remind"))
        if case in {"update", "reminder", "deadline"}:
            steps.append(lambda _: ("wait", {"for": [{"run": results["watch"]["id"]}]}, "again"))
        steps.append(lambda _: ("read_command", {"id": results["watch"]["id"]}, "check"))
    steps.append(report)
    if case == "run-first":
        steps.extend(
            [
                lambda _: ("get_tasks", {"id": owner["id"]}, "self"),
                rearm,
                ("send", {"text": "五分钟提醒"}, "remind"),
            ]
        )
    steps.append(("manage_task", {"action": "finish"}, "done"))

    provider = scene.ScriptedProvider(respond)
    env, harness, chat, settings = await scene._private_scene(database, tmp_path, provider)
    router = env.router
    db = database

    def completion():
        return {"request_id": wire[0]["request_id"], "run_id": run, "result": exit_result}

    async def exit_command(*, replay=False):
        tasks = SandboxTaskRepository(db)
        if case == "manager" and not replay:
            receiver = CompletionReceiver(
                chat._tools.sandbox_client, tasks, external_agents=AsyncMock()
            )
            count = len(provider.entered)
            with pytest.raises(RuntimeError, match="sandbox_completion_read_failed"):
                await receiver.drain_once()
            event("channel_lost", run_id=run)
            assert await tick(elapsed) == 0
            assert (await tasks.by_run(run)).status == "waiting"
            assert len(provider.entered) == count and not scene._private_sends(env)
            assert await receiver.drain_once() == 1
            assert wire[-1]["method"] == "ack_code_completion" and wire[-1]["args"]["run_id"] == run
        else:
            await tasks.receive(completion())
        await WorkRepository(db).route_child_completion(wire[0]["request_id"])
        event("replay" if replay else "exit", **completion())

    if case == "early":
        register = WorkWaitRepository.register

        async def early(self, *args, **kwargs):
            nonlocal exit_result
            exit_result = receipt(run, sample())
            await exit_command()
            return await register(self, *args, **kwargs)

        monkeypatch.setattr(WorkWaitRepository, "register", early)

    goal = GOAL + {
        "reminder": "五分钟后也提醒我。",
        "run-first": "即使提前结束，五分钟后也提醒我。",
        "deadline": "最迟五分钟后回来核对一次。",
    }.get(case, "")
    await harness.processor.handle(scene._private(env, goal, "start"), MemorySender())
    request = provider.entered[0]
    assert goal in scene._plain(request)
    trace["user_request"] = goal
    prompt = scene._plain(request).split("【持续工作】")[-1].split("【工具执行】")[0]
    tools = {t.name: t.description for t in request.tools}
    trace.update(
        prompt=prompt, tools={k: tools[k] for k in ("run_command", "read_command", "wait")}
    )
    (owner,) = await scene._rows(db, work)
    trace["work_id"] = owner["id"]
    assert owner["state"] == "waiting_external", trace

    async def tick(offset):
        count = await WorkWaitRepository(WorkRepository(db)).deliver_due(start.timestamp() + offset)
        await _drain(db, harness, router)
        event("tick", offset=offset, signals=count, requests=len(provider.entered))
        return count

    try:
        interval = 120 if timer else 60
        for elapsed in range(0, changed_at + interval, interval):
            before = len(provider.entered)
            if elapsed == 300 and case == "restart":
                await db.close()
                db = Database(database.url)
                harness, router = _reopen(db, settings, provider, env)
                event("reopen")
            if elapsed == 300 and case == "update":
                await harness.processor.handle(
                    scene._private(env, UPDATE, "update"), MemorySender()
                )
                await _drain(db, harness, router)
                assert UPDATE in scene._plain(provider.entered[-1])
                before = len(provider.entered)
            if elapsed == 300 and case in {"reminder", "deadline"}:
                assert await tick(elapsed - 0.001) == 0
                assert not scene._private_sends(env)
                assert await tick(elapsed) == 1
                assert len(scene._private_sends(env)) == (case == "reminder")
                before = len(provider.entered)
            if not timer and case != "early":
                check = sample()
                if check["state"] != "pending":
                    exit_result = receipt(run, check)
                    await exit_command()
            if elapsed >= changed_at:
                assert await tick(elapsed) == 1
                break
            if timer and elapsed:
                assert await tick(elapsed) == 1
            else:
                assert await tick(elapsed) == 0
                assert len(provider.entered) == before

        deliveries = scene._private_sends(env)
        expected = "b: changed" if case == "changed" else f"a: {final}"
        trace["missed"] = int(not any(expected in str(d) for d in deliveries))
        assert not trace["missed"] and len(deliveries) == 1 + (case == "reminder"), trace
        event("delivery", result=expected)
        count = len(provider.entered)
        if not timer:
            await exit_command(replay=True)
        assert await tick(elapsed) == 0
        assert len(provider.entered) == count and scene._private_sends(env) == deliveries
        delay = elapsed - changed_at
        if case == "run-first":
            elapsed = 300
            assert await tick(elapsed - 0.001) == 0
            assert scene._private_sends(env) == deliveries
            assert await tick(elapsed) == 1
            assert await tick(elapsed) == 0
            after = scene._private_sends(env)
            assert len(after) == 2 and "五分钟提醒" in str(after[-1])
            event("reminder")
        (settled,) = await scene._rows(db, work)
        assert settled["id"] == owner["id"] and settled["state"] == "completed"
        assert not steps
        trace.update(
            main_requests=len(provider.entered),
            external_queries=sum(e["kind"] == "query" for e in events),
            virtual_delay_seconds=delay,
            wire=wire,
            waits=[json.loads(w["conditions_json"]) for w in await scene._rows(db, waits)],
        )
        if not timer:
            if case == "transport":
                assert wire[1]["method"] == "get_code_run_by_request"
                assert wire[1]["args"]["request_id"] == wire[0]["request_id"]
            assert wire[0]["method"] == "terminal_exec"
            assert sum(c["method"] == "terminal_exec" for c in wire) == 1
            reads = [c for c in wire if c["method"] == "terminal_read"]
            assert reads and all(c["args"]["run_id"] == run for c in reads)
            assert results["check"]["status"] == exit_result["status"]
        if case == "watch":
            assert "run_command" in prompt and "--watch" in prompt and "HEAD" in prompt
            assert "wait(for=" in prompt and "run:" in prompt
            assert "wait" in tools["run_command"] and "read_command" in tools["run_command"]
        if case == "run-first":
            assert "提前唤醒" in prompt and "原时间" in prompt
    finally:
        if db is not database:
            await db.close()
