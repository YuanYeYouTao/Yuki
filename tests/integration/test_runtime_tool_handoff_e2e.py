"""R07/R16 — mixed stretch, barrier, refusal and lost diagnostics.

A control or refused-only batch must not look like idle time. Waiting for a
permit must not be charged to execution, completion order must not reorder
results, and dropping every trace must not change real calls or receipts.
The process-crash and settlement suites inject cancellation and unavailable T3.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager

import pytest
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_runtime_dispatch_cost_e2e import save

from yuki.capabilities import coordinator
from yuki.domain.messages import ChatResponse
from yuki.execution_trace.recorder import TraceRecorder
from yuki.persistence.diagnostic_writer import DiagnosticWriter
from yuki.runtime.work_budget_schema import budgets
from yuki.services.agent_runner import AgentRunner


@pytest.mark.parametrize("diagnostics", ["off", "overflow"])
async def test_permits_control_and_rejection(database, tmp_path, monkeypatch, diagnostics):
    # Inputs are synthetic and only their ordinal IDs are recorded.
    def call(identity, name, **args):
        return scene._call(name, args, identity).tool_calls[0]

    mixed = (
        *(call(f"read-{i}", "read_chat") for i in range(4)),
        call("note", "set_short_note", slot=1, text="synthetic"),
        call("tasks", "get_tasks"),
        call("deliver", "send", text="once"),
    )
    turns = iter(
        [
            ChatResponse("", 0, tool_calls=mixed),
            scene._call("get_tasks", {}, "control"),
            scene._call("undeclared_fixture", {}, "refused"),
            "done",
        ]
    )
    provider = scene.ScriptedProvider(lambda _: next(turns))
    env, harness, chat, _ = await scene._private_scene(
        database, tmp_path, provider, tooling_max_parallel_calls=2
    )
    writer = DiagnosticWriter(max_bytes=1)
    if diagnostics == "overflow":
        await writer.start()
        chat.runtime.runner._models.traces = TraceRecorder(database, writer=writer)
    clock = time.perf_counter()
    timeline = []
    batch = AgentRunner._execute_tool_batch
    stretch = coordinator._execute_stretch
    span = coordinator.trace_span
    running = set()
    overlapped = asyncio.Event()

    def mark(stage, *keys):
        timeline.append(
            dict(at_us=round((time.perf_counter() - clock) * 1e6), stage=stage, ids=keys)
        )

    async def measured_batch(runner, calls, *args, **kwargs):
        keys = tuple(call.id for call in calls)
        mark("batch", *keys)
        result = await batch(runner, calls, *args, **kwargs)
        paired = tuple(call.id for call, _, _ in result.calls)
        mark("paired", *paired)
        assert paired == keys
        return result

    async def measured_stretch(calls, execute):
        async def queued(call):
            mark("queued", call.id)
            await execute(call)

        await stretch(calls, queued)

    @asynccontextmanager
    async def measured_span(family, payload, **kwargs):
        key = payload["call"]["id"]
        running.add(key)
        assert len(running) <= 2
        mark("admitted", key)
        if key == "read-0":
            await asyncio.wait_for(overlapped.wait(), 5)
        try:
            async with span(family, payload, **kwargs) as body:
                yield body
        finally:
            mark("completed", key)
            running.remove(key)
            if key == "read-1":
                overlapped.set()

    monkeypatch.setattr(AgentRunner, "_execute_tool_batch", measured_batch)
    monkeypatch.setattr(coordinator, "_execute_stretch", measured_stretch)
    monkeypatch.setattr(coordinator, "trace_span", measured_span)
    try:
        result = await harness.processor.handle(
            scene._private(env, "mixed", "steps"), MemorySender()
        )
    finally:
        if diagnostics == "overflow":
            await writer.close()
    (budget,) = await scene._rows(database, budgets)
    save(
        f"mixed-{diagnostics}",
        dict(
            events=timeline,
            models=budget["models"],
            tools=budget["tools"],
            dropped=writer.dropped,
            sends=len(scene._private_sends(env)),
        ),
    )
    assert result.reason == "chat" and len(scene._private_sends(env)) == 1
    assert (budget["models"], budget["tools"]) == (4, 6)
    assert (writer.dropped > 0) == (diagnostics == "overflow")
    assert scene._tool_results(provider.requests[-1])["refused"]["error"] == "tool_not_declared"
    stages = [(entry["stage"], entry["ids"][0]) for entry in timeline]
    assert stages.index(("queued", "read-2")) < stages.index(("completed", "read-1"))
    assert stages.index(("completed", "read-1")) < stages.index(("admitted", "read-2"))
    assert stages.index(("completed", "read-0")) < stages.index(("admitted", "note"))
    assert stages.index(("paired", "tasks")) < stages.index(("admitted", "deliver"))
    for key in ("control", "refused"):
        assert ("paired", key) in stages and ("admitted", key) not in stages
