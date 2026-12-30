"""Concurrent private chat with 16 real authenticated SSE streams.

Simultaneous independent arrivals must produce their own replies and Work completions.
A wake for a dormant reader, another person's Work, missing receipt, duplicate charge
or dispatch, or a subscriber left after a stream closes invalidates the experiment.
"""

import asyncio
import time
from collections import Counter
from contextvars import ContextVar
from dataclasses import replace

import pytest
from sqlalchemy import event
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_personal_notifications_e2e import capture
from tests.integration.test_runtime_dispatch_cost_e2e import save
from tests.integration.test_work_notification_scope_e2e import readers

from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_recovery_schema import deliveries
from yuki.runtime.work_schema_v1 import work


@pytest.mark.parametrize("active", [1, 4, 8])
async def test_private_arrivals(database, tmp_path, monkeypatch, active):
    actor = ContextVar("actor")
    ticks = [dict() for _ in range(active)]
    counts = Counter()

    def mark(stage):
        ticks[actor.get()].setdefault(stage, round((time.perf_counter() - start) * 1000, 2))

    def answer(request):
        if "next_model" in ticks[actor.get()]:
            mark("settlement_model")
            return "done"
        if any(m.role == "tool" for m in request.messages):
            mark("next_model")
            return scene._call("send", {"text": "once"}, "say")
        mark("first_model")
        return scene._call("set_short_note", {"slot": 1, "text": "one"}, "note")

    provider = scene.ScriptedProvider(answer)
    env, harness, _, _ = await scene._private_scene(database, tmp_path, provider)
    case = await readers(database, env, extra=12)
    names = list(case.readers)[:active]
    for name in names[1:]:
        assert await env.router.cas_takeover_person(case.people[name]) == "taken"
    receipt_result = env.service._receipt_result

    async def delivered(receipt, context):
        result = await receipt_result(receipt, context)
        mark("receipt_read")
        return result

    async def chat(index, name):
        actor.set(index)
        inbound = scene._private(env, "request", f"start-{index}")
        inbound = replace(
            inbound,
            sender=replace(inbound.sender, user_id=str(10001 + index)),
            person_id=case.people[name],
        )
        result = await harness.processor.handle(inbound, MemorySender())
        mark("return")
        assert result.reason == "chat", result

    def checkout(*_):
        counts["checkout"] += 1

    def statement(*_):
        counts["sql"] += 1

    monkeypatch.setattr(env.service, "_receipt_result", delivered)
    engine = database.engine.sync_engine
    async with capture(case) as observers:
        event.listen(engine, "checkout", checkout)
        event.listen(engine, "before_cursor_execute", statement)
        try:
            start = time.perf_counter()
            async with asyncio.TaskGroup() as tasks:
                for index, name in enumerate(names):
                    tasks.create_task(chat(index, name))
        finally:
            event.remove(engine, "checkout", checkout)
            event.remove(engine, "before_cursor_execute", statement)
    roots = await scene._rows(database, work)
    expenses = await scene._rows(database, budgets)
    delivered_rows = await scene._rows(database, deliveries)
    wakes = [observers[name]["wakes"] for name in case.readers]
    save(
        f"simultaneous-{active}",
        dict(
            timeline_ms=ticks,
            wakes=wakes,
            counts=counts,
            models=len(provider.requests),
            sends=len(scene._private_sends(env)),
        ),
    )
    assert all(wakes[:active]) and not any(wakes[active:])
    assert not database.commit_hints.subscribers
    assert (
        len(roots)
        == len(expenses)
        == len(delivered_rows)
        == len(scene._private_sends(env))
        == active
    )
    assert len(provider.requests) == active * 3
    assert all(row["state"] == "completed" for row in roots)
    assert all(row["state"] == "accepted" for row in delivered_rows)
    assert (
        {row["root_id"] for row in expenses}
        == {row["work_id"] for row in delivered_rows}
        == {row["id"] for row in roots}
    )
    assert all((row["models"], row["tools"]) == (3, 2) for row in expenses)
    assert all(
        set(row) == {"first_model", "next_model", "receipt_read", "return", "settlement_model"}
        for row in ticks
    )
    assert {str(row["user_id"]) for row in scene._private_sends(env)} == {
        str(10001 + i) for i in range(active)
    }
