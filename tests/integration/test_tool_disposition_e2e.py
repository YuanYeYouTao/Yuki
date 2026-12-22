"""Runner, Work journal and trace. Failure cases fixed before implementation.

* A successful direct get_tasks and an authority refusal both look like replay.
* Validation refusal, domain error, unavailable control and undeclared tool lose
  their distinct codes or become indistinguishable in a mixed batch.
* A failed control closes the batch and the trailing query is called or marked
  as a replay. Control calls charge the business budget.
* Pairing a paid response after interruption re-executes a settled read, hides
  the resumed refusal or treats a new call as an original receipt.
* Logs or diagnostics copy arguments/results. Ordinary business tool spans get
  duplicated. Evidence lives in test-results/tool-disposition/*.json.
* Portable model observations mislabel a successful uncharged query or show a
  validation refusal as executed. Replaying an operation looks like new work.
* If all calls have receipts before a crash, WorkSession can finish pairing
  locally without a pending batch. Its sole receipt must still be visible once.
"""

from __future__ import annotations

import gzip
import json
import logging
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select
from tests.conftest import MemorySender
from tests.integration.test_execution_continuity_e2e import (
    ScriptedProvider,
    _private,
    _private_scene,
    _tool_results,
)
from tests.support.work_runner_helpers import case, run, tool

from yuki.domain.messages import ChatMessage, ChatResponse
from yuki.execution_trace.db_models import ExecutionTraceEntryModel
from yuki.execution_trace.recorder import TraceRecorder
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_schema_v1 import effects
from yuki.services.turn_execution import TurnExecution

DIRECTORY = Path(__file__).resolve().parents[2] / "test-results" / "tool-disposition"
MARKER = "NEVER_COPY_INTO_DIAGNOSTICS"


def _expected(identity, name, *, error=None, executed=True, reused=False):
    return {
        "call_id": identity,
        "tool": name,
        "ok": error is None,
        "error_code": error,
        "executed": executed,
        "reused": reused,
    }


async def _check(database, caplog, scenario, expected, *, logged=None):
    async with database.read_session() as reader:
        entries = list(
            await reader.scalars(
                select(ExecutionTraceEntryModel)
                .where(ExecutionTraceEntryModel.kind == "tool_disposition")
                .order_by(ExecutionTraceEntryModel.id)
            )
        )
    facts = [json.loads(gzip.decompress(row.payload_gzip))["data"] for row in entries]
    logs = [message for message in caplog.messages if message.startswith("agent_tool_complete ")]
    assert MARKER not in json.dumps([logs, facts])
    DIRECTORY.mkdir(parents=True, exist_ok=True)
    (DIRECTORY / f"{scenario}.json").write_text(
        json.dumps({"trace": facts, "logs": logs}, indent=2) + "\n", encoding="utf-8"
    )
    assert facts == expected
    assert logs == [
        f"agent_tool_complete tool={fact['tool']} ok={fact['ok']} error={fact['error_code']} "
        f"reused={fact['reused']} executed={fact['executed']}"
        for fact in (logged if logged is not None else expected)
    ]


async def test_live_private_queries_preserve_the_pre_dispatch_decision(
    database, tmp_path, caplog, monkeypatch
):
    from yuki.services.main_agent_backend import MainAgentBackend

    caplog.set_level(logging.INFO)
    calls = (
        tool("get_tasks", {}, "list"),
        tool("get_tasks", {"id": MARKER}, "denied"),
        tool("get_tasks", {"limit": 0}, "invalid"),
        tool("get_tasks", {"id": MARKER}, "missing"),
    )
    replies = iter((ChatResponse("", 0, tool_calls=calls), "done"))
    provider = ScriptedProvider(lambda request: next(replies))
    env, harness, chat, _ = await _private_scene(database, tmp_path, provider)
    chat.runtime.runner._models.traces = TraceRecorder(database)
    allowed = MainAgentBackend.work_query_allowed
    decisions = iter((True, False, True, True))
    monkeypatch.setattr(
        MainAgentBackend,
        "work_query_allowed",
        lambda self, name: next(decisions) and allowed(self, name),
    )
    await harness.processor.handle(_private(env, "列出任务", "read"), MemorySender())
    pairs = _tool_results(provider.requests[-1])
    assert pairs["list"]["tasks"] == []
    assert pairs["denied"]["executed"] is False
    assert pairs["invalid"]["executed"] is False
    assert all(owner is None for owner in provider.ownership)
    expected = [
        _expected("list", "get_tasks"),
        _expected("denied", "get_tasks", error="work_query_not_authorized", executed=False),
        _expected("invalid", "get_tasks", error="tool_input_validation_failed", executed=False),
        _expected("missing", "get_tasks", error="work_not_found_or_not_authorized"),
    ]
    assert [pairs[row["call_id"]].get("error") for row in expected] == [
        row["error_code"] for row in expected
    ]
    await _check(database, caplog, "direct", expected)


async def test_mixed_controls_preserve_business_receipts_and_order(
    database, tmp_path, caplog, monkeypatch
):
    caplog.set_level(logging.INFO)
    calls = (
        tool("get_tasks", {}, "first"),
        tool("write_fixture", {}, "write"),
        tool("undeclared", {"text": MARKER}, "unknown"),
        tool("message_task", {"text": MARKER}, "unavailable"),
        tool("manage_task", {"action": "bad"}, "invalid"),
        tool("manage_task", {"action": "fail", "result": MARKER}, "fail"),
        tool("get_tasks", {}, "closed"),
    )
    probe = await case(database, tmp_path, [ChatResponse("", 0, tool_calls=calls)])
    probe.runner._models.traces = TraceRecorder(database)
    monkeypatch.setattr(probe.backend, "work_control_allowed", lambda name: name != "message_task")
    result = await run(probe)
    assert probe.observed == ["write_fixture"]
    assert result.tool_calls_used == 1
    assert result.work_state == "failed"
    expected = [
        _expected("first", "get_tasks"),
        _expected("unknown", "undeclared", error="tool_not_declared", executed=False),
        _expected("unavailable", "message_task", error="work_control_unavailable", executed=False),
        _expected("invalid", "manage_task", error="tool_input_validation_failed", executed=False),
        _expected("fail", "manage_task"),
        _expected("closed", "get_tasks", error="work_control_closed", executed=False),
    ]
    logged = [expected[0], _expected("write", "write_fixture"), *expected[1:]]
    observed = probe.control.session.progress["model_observations"][-1]["results"]
    assert [(entry["call_id"], entry["executed"]) for entry in observed] == [
        (entry["call_id"], entry["executed"]) for entry in logged
    ]
    await _check(
        database,
        caplog,
        "mixed",
        expected,
        logged=logged,
    )


async def test_paid_response_replays_only_the_original_receipt(
    database, tmp_path, caplog, monkeypatch
):
    class Interrupted(BaseException):
        pass

    calls = (
        tool("get_tasks", {}, "settled"),
        tool("get_tasks", {"id": MARKER}, "denied"),
        tool("manage_task", {"action": "finish", "result": MARKER}, "finish"),
    )
    probe = await case(database, tmp_path, [ChatResponse("", 0, tool_calls=calls)])
    probe.runner._models.traces = TraceRecorder(database)
    control = probe.control
    execute = probe.runner._execute_tool_batch

    async def stop(pending, *args, **kwargs):
        if pending[0].id == "denied":
            raise Interrupted
        return await execute(pending, *args, **kwargs)

    async def receipt():
        async with database.read_session() as reader:
            return await reader.scalar(
                select(effects.c.receipt_json).where(
                    effects.c.effect_key == control.session.call_key("settled")
                )
            )

    with monkeypatch.context() as patch:
        patch.setattr(probe.runner, "_execute_tool_batch", stop)
        with pytest.raises(Interrupted):
            await run(probe)
    original = await receipt()
    assert json.loads(original)["outcome"]["ok"] is True
    caplog.set_level(logging.INFO)
    caplog.clear()
    recovered = WorkControl(
        probe.repository,
        control.lease,
        control.source_key,
        control.source,
        control.validate,
        deployment=WorkDeployment(),
    )
    recovered.current = await probe.repository.get(control.current["id"])
    monkeypatch.setattr(probe.backend, "work_query_allowed", lambda name: False)
    result = await probe.runner.run(
        (ChatMessage("user", "resume"),),
        replace(probe.runtime, work_control=recovered),
        probe.backend,
    )
    assert result.work_state == "completed" and result.text == MARKER
    assert result.tool_calls_used == 0 and len(probe.provider.requests) == 1
    assert await receipt() == original
    await _check(
        database,
        caplog,
        "recovery",
        [
            _expected("settled", "get_tasks", executed=False, reused=True),
            _expected("denied", "get_tasks", error="work_query_not_authorized", executed=False),
            _expected("finish", "manage_task"),
        ],
    )


async def test_repeat_of_same_operation_reads_receipt_and_budget_refusal_is_not_replay(
    database, tmp_path, caplog, monkeypatch
):
    """Retry the same Host operation before pairing, then refuse a new business call."""
    caplog.set_level(logging.INFO)
    calls = (
        tool("get_tasks", {}, "same"),
        tool("write_fixture", {}, "over"),
        tool("manage_task", {"action": "finish", "result": MARKER}, "finish"),
    )
    probe = await case(database, tmp_path, [ChatResponse("", 0, tool_calls=calls)])
    probe.runner._models.traces = TraceRecorder(database)
    execute = probe.runner._execute_tool_batch

    async def retry(pending, *args, **kwargs):
        first = await execute(pending, *args, **kwargs)
        if len(pending) != 1 or pending[0].id != "same":
            return first
        replay = await execute(pending, *args, **kwargs)
        assert first.calls == replay.calls
        return replay

    async def exhausted(self):
        return 0

    monkeypatch.setattr(WorkControl, "remaining_tools", exhausted)
    monkeypatch.setattr(probe.runner, "_execute_tool_batch", retry)
    result = await run(probe)
    assert result.work_state == "completed"
    assert result.tool_calls_used == 0 and not probe.observed
    observed = probe.control.session.progress["model_observations"][-1]["results"]
    assert [entry["executed"] for entry in observed] == [False, False, True]
    await _check(
        database,
        caplog,
        "same-operation",
        [
            _expected("same", "get_tasks", executed=False, reused=True),
            _expected("over", "write_fixture", error="work_total_budget_exhausted", executed=False),
            _expected("finish", "manage_task"),
        ],
    )


@pytest.mark.parametrize(
    ("arguments", "error"),
    [({}, None), ({"limit": 0}, "tool_input_validation_failed")],
    ids=["accepted-query", "accepted-refusal"],
)
async def test_all_settled_before_pairing_has_one_recovery_observation(
    database, tmp_path, monkeypatch, caplog, arguments, error
):
    class Interrupted(BaseException):
        pass

    calls = (
        tool("get_tasks", arguments, "only"),
        tool("manage_task", {"action": "finish", "result": MARKER}, "finish"),
    )
    probe = await case(
        database, tmp_path, [ChatResponse("", 0, tool_calls=(call,)) for call in calls]
    )
    probe.runner._models.traces = TraceRecorder(database)
    control = probe.control

    async def stop_before_pairing(*args, **kwargs):
        raise Interrupted

    with monkeypatch.context() as patch:
        patch.setattr(TurnExecution, "finish_tool_turn", stop_before_pairing)
        with pytest.raises(Interrupted):
            await run(probe)
    key = control.session.call_key("only")

    async def receipt():
        async with database.read_session() as reader:
            return await reader.scalar(
                select(effects.c.receipt_json).where(
                    effects.c.effect_key == key, effects.c.state == "accepted"
                )
            )

    original = await receipt()
    assert json.loads(original)["outcome"]["error_code"] == error
    recovered = WorkControl(
        probe.repository,
        control.lease,
        control.source_key,
        control.source,
        control.validate,
        deployment=WorkDeployment(),
    )
    recovered.current = await probe.repository.get(control.current["id"])

    async def should_not_dispatch(*args, **kwargs):
        pytest.fail("no pending dispatch or new read after every original call has settled")

    monkeypatch.setattr(probe.runner, "_resume_tool_response", should_not_dispatch)
    monkeypatch.setattr(WorkControl, "_get_tasks", should_not_dispatch)
    caplog.set_level(logging.INFO)
    caplog.clear()
    result = await probe.runner.run(
        (ChatMessage("user", "resume"),),
        replace(probe.runtime, work_control=recovered),
        probe.backend,
    )
    assert result.work_state == "completed" and result.text == MARKER
    assert result.tool_calls_used == 0 and len(probe.provider.requests) == 2
    assert await receipt() == original
    await _check(
        database,
        caplog,
        "fully-paired-refusal" if error else "fully-paired-query",
        [
            _expected("only", "get_tasks", error=error, executed=False, reused=True),
            _expected("finish", "manage_task"),
        ],
    )
