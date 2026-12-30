"""#984. See speed-tools-study.md for the pre-implementation failure matrix.

Use the real private entry point, T1/T2/T3, domain bindings, conversation
gate, management catalog and Social. Barriers under the gate distinguish a
real concurrent read from two tool traces waiting for the same lock.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path

import pytest
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene

from yuki.capabilities.binding import InProcessToolBinding
from yuki.conversation.scope import ConversationTurnSnapshot
from yuki.domain.messages import ChatResponse
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_schema_v1 import effects
from yuki.services.effect_gate import (
    ConversationEffectGate,
    EffectGateTimeoutError,
    EffectPermitRejectedError,
)


def save(case, **events):
    folder = Path("test-results/speed")
    folder.mkdir(exist_ok=True, parents=True)
    (folder / f"tools-{case}.json").write_text(json.dumps(events, indent=2) + "\n")


def call(key, name, **args):
    return scene._call(name, args, key).tool_calls[0]


@pytest.mark.parametrize(("width", "gateway"), [(1, False), (2, False), (8, True)])
async def test_real_read_overlap_and_barriers(database, tmp_path, monkeypatch, width, gateway):
    reads = (
        call("slow", "read_chat"),
        call("next", "yuki", command="help model") if gateway else call("next", "read_chat"),
        call("last", "read_chat"),
    )
    batch = (
        *reads,
        call("change", "yuki", command="config set context.compact_trigger_tokens 90000"),
        call("tasks", "get_tasks"),
        call("send", "send", text="once"),
        call("after", "read_chat"),
    )
    turns = iter([ChatResponse("", 0, tool_calls=batch), "done"])
    provider = scene.ScriptedProvider(lambda _: next(turns))
    env, harness, _, _ = await scene._private_scene(
        database, tmp_path, provider, tooling_max_parallel_calls=width
    )
    timeline = []
    started = time.perf_counter()
    active = set()
    entered = set()
    at_capacity = asyncio.Event()
    last_entered = asyncio.Event()
    invoke = InProcessToolBinding.invoke
    target = min(len(reads), width)
    readers = {c.id for c in reads}

    def mark(key, stage):
        timeline.append(
            dict(
                key=key,
                stage=stage,
                active=len(active),
                us=round((time.perf_counter() - started) * 1e6),
            )
        )

    async def measured(self, arguments, context):
        key = context.invocation_key.rsplit(":", 1)[-1]
        assert context.runtime.turn_snapshot is not None
        active.add(key)
        mark(key, "enter")
        try:
            if key in readers:
                entered.add(key)
                if len(active) == target:
                    at_capacity.set()
                if entered == readers:
                    last_entered.set()
                if width > 1:
                    # Release the fast reader before the final one can enter at k=2.
                    wait = last_entered if key == "slow" else at_capacity
                    try:
                        await asyncio.wait_for(wait.wait(), timeout=3)
                    except TimeoutError:
                        mark(key, "blocked")
            return await invoke(self, arguments, context)
        finally:
            mark(key, "exit")
            active.remove(key)

    monkeypatch.setattr(InProcessToolBinding, "invoke", measured)
    result = await harness.processor.handle(
        scene._private(env, "review", "read-overlap"), MemorySender()
    )
    (budget,) = await scene._rows(database, budgets)
    results = scene._tool_results(provider.requests[-1])
    receipts = [json.loads(row["receipt_json"]) for row in await scene._rows(database, effects)]
    owned = {
        r["invocation"]["provider_call_id"]: r["outcome"]["side_effecting"]
        for r in receipts
        if "invocation" in r
    }
    delivered = len(scene._private_sends(env))
    save(
        f"width-{width}",
        timeline=timeline,
        paired=list(results),
        effects=owned,
        sent=delivered,
        models=budget["models"],
        tools=budget["tools"],
    )
    assert result.reason == "chat" and delivered == 1
    assert list(results) == [item.id for item in batch]
    assert (budget["models"], budget["tools"]) == (2, 6)
    assert not any(event["stage"] == "blocked" for event in timeline)
    assert max(event["active"] for event in timeline) == target
    assert all(owned[i] is False for i in readers)
    assert owned["change"] and owned["send"]
    stages = [(event["key"], event["stage"]) for event in timeline]
    assert all(stages.index((i, "exit")) < stages.index(("change", "enter")) for i in readers)
    assert stages.index(("change", "exit")) < stages.index(("send", "enter"))
    assert stages.index(("send", "exit")) < stages.index(("after", "enter"))
    if width > 1:
        assert stages.index(("last", "enter")) < stages.index(("slow", "exit"))


async def test_invalid_target_cannot_abort_a_batch(database, tmp_path):
    batch = (
        call("invalid", "yuki"),
        call("valid", "yuki", command="help"),
        call("send", "send", text="once"),
    )
    turns = iter([ChatResponse("", 0, tool_calls=batch), "done"])
    provider = scene.ScriptedProvider(lambda _: next(turns))
    env, harness, _, _ = await scene._private_scene(database, tmp_path, provider)
    await harness.processor.handle(scene._private(env, "query", "invalid-query"), MemorySender())
    results = scene._tool_results(provider.requests[-1])
    save("invalid", paired=list(results), sent=len(scene._private_sends(env)))
    assert list(results) == ["invalid", "valid", "send"]
    assert results["invalid"]["ok"] is False
    assert "error" not in results["valid"]
    assert len(scene._private_sends(env)) == 1


async def test_waiting_reset_cannot_be_overtaken():
    # Isolate only waiting-order races. Exercise both original exclusive entry
    # points, failure in validation, cancellation during body/admission and
    # timeout waiting for readers. No lock-state inspection or sleeps for order.
    gate = ConversationEffectGate()
    old = ConversationTurnSnapshot("chat", "scope", 1, 1, 1)
    events = []
    generation = 1

    async def valid(snapshot):
        events.append(f"validate-{generation}")
        return snapshot.generation == generation

    def read():
        return gate.permit(old, validate=valid, timeout_seconds=3, shared=True)

    async def writer(entered):
        nonlocal generation
        entered.set()
        async with gate.hold("scope", timeout_seconds=3):
            events.append("reset")
            generation += 1

    async def reader(entered):
        entered.set()
        async with read():
            events.append("unexpected strong read")

    async with asyncio.timeout(6):
        async with read():
            async with read():
                entered = asyncio.Event()
                reset = asyncio.create_task(writer(entered))
                await entered.wait()
                late = asyncio.Event()
                stale = asyncio.create_task(reader(late))
                await late.wait()
                async with gate.hold("other", timeout_seconds=1):
                    events.append("other")
            assert not reset.done()
        await reset
        with pytest.raises(EffectPermitRejectedError):
            await stale
    save("reset", events=events, rejected=gate.superseded_rejections)
    assert events == ["validate-1", "validate-1", "other", "reset", "validate-2"]
    assert gate.superseded_rejections == 1


async def test_cancelled_reader_and_writer_release_scope():
    gate = ConversationEffectGate()
    snapshot = ConversationTurnSnapshot("chat", "scope", 1, 1, 1)
    events = []

    async def valid(_):
        return True

    def read(validate=valid):
        return gate.permit(snapshot, validate=validate, timeout_seconds=2, shared=True)

    def exclusive(timeout=2):
        return gate.hold("scope", timeout_seconds=timeout)

    async def hold(permit, started):
        started.set()
        async with permit:
            events.append("holding")
            await asyncio.Event().wait()

    async def cancel(permit):
        started = asyncio.Event()
        task = asyncio.create_task(hold(permit, started))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    async def fail(_):
        raise ValueError("validation failed")

    async with asyncio.timeout(6):
        async with read():
            await cancel(exclusive())
            with pytest.raises(EffectGateTimeoutError):
                async with exclusive(0):
                    pytest.fail("writer entered during a read")
            await cancel(read())
            with pytest.raises(ValueError, match="validation failed"):
                async with read(fail):
                    pytest.fail("invalid permit")
        async with exclusive():
            await cancel(read())
            events.append("exclusive")
        async with read():
            events.append("read")
    save("cancel", events=events)
    assert events == ["holding", "exclusive", "read"]


async def test_reverse_polls_preserve_each_observation_and_the_original_run(
    database, tmp_path, monkeypatch
):
    run = "cf832963-d338-48aa-8b01-b996a92c0182"
    calls = (call("early", "read_command", id=run), call("exit", "read_command", id=run))
    turns = iter(
        [
            scene._call("run_command", {"command": "true"}, "launch"),
            ChatResponse("", 0, tool_calls=calls),
            scene._call("send", {"text": "once"}, "delivery"),
            "done",
        ]
    )
    provider = scene.ScriptedProvider(lambda _: next(turns))
    env, harness, chat, _ = await scene._private_scene(database, tmp_path, provider)
    launched = []
    observing = asyncio.Event()
    finished = asyncio.Event()
    order = []

    async def rpc(method, args, *, request_id, source):
        if method == "terminal_exec":
            launched.append(request_id)
            return dict(run_id=run, status="running", pending=True)
        assert method == "terminal_read" and args["run_id"] == run
        from yuki.capabilities.invocation import current_invocation

        key = current_invocation.get().invocation_key.rsplit(":", 1)[-1]
        if key == "early":
            observing.set()
            await asyncio.wait_for(finished.wait(), timeout=3)
            order.append(key)
            return dict(run_id=run, status="running", pending=True)
        await asyncio.wait_for(observing.wait(), timeout=3)
        order.append(key)
        finished.set()
        return dict(run_id=run, status="succeeded", pending=False, exit_code=0)

    monkeypatch.setattr(chat._tools.sandbox_client, "execute", rpc)
    await harness.processor.handle(scene._private(env, "poll", "run"), MemorySender())
    replies = scene._tool_results(provider.requests[-1])
    receipts = [json.loads(row["receipt_json"]) for row in await scene._rows(database, effects)]
    status = {
        r["invocation"]["provider_call_id"]: r["outcome"]["status"]
        for r in receipts
        if r.get("outcome", {}).get("run_id") == run
    }
    save("reverse-polls", status=status, returned=order, starts=len(launched), paired=list(replies))
    assert len(launched) == len(scene._private_sends(env)) == 1
    assert order == ["exit", "early"]
    assert status == {"launch": "succeeded", "early": "running", "exit": "succeeded"}
    assert [replies[item.id]["status"] for item in calls] == ["running", "succeeded"]
