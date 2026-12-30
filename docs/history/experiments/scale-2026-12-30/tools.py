"""J. Reproduce the paired private-chat measurements from tools.md, using existing E2E fixtures.

Hold the manifest, SQL, lease, model budget and tools constant. Count only work
from a real paid batch's arrival to the next model entry. Keep original IDs,
ordered pairings and one receipt per invocation. For cold recovery, admission
failures and unowned queries use tests/integration/test_tool_batch_scale_e2e.py.
"""

import json
import os
import socket
from collections import Counter
from pathlib import Path
from time import perf_counter_ns

import pytest
from old_j import AgentRunner as Original
from sqlalchemy import event
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene

from yuki.domain.messages import ChatResponse
from yuki.runtime.protocol_store import ProtocolStore
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_journal import WorkJournal
from yuki.runtime.work_schema_v1 import effects, journal
from yuki.services.agent_runner import AgentRunner
from yuki.services.invocation_service import InvocationService


def batch(kind, n):
    def call(tool, key):
        return scene._call(tool, {}, key).tool_calls[0]

    head = (call("read_chat", "head"),) if kind == "mix" else ()
    return head + tuple(
        call("read_chat" if kind == "alt" and i % 2 == 0 else "get_tasks", f"id{i:04d}")
        for i in range(n)
    )


@pytest.mark.parametrize("kind", ["plain", "mix", "alt"])
@pytest.mark.parametrize("n", [1, 4, 8, 16])
async def test_probe(database, tmp_path, monkeypatch, kind, n):
    def offline(*_):
        raise AssertionError("network blocked")

    monkeypatch.setattr(socket.socket, "connect", offline)
    if os.environ["RUN"].endswith("A"):
        monkeypatch.setattr(AgentRunner, "_execute_tool_batch", Original._execute_tool_batch)
    calls = batch(kind, n)
    script = iter(
        [
            scene._call("set_short_note", {"slot": 1, "text": "note"}, "prime"),
            ChatResponse("", 0, tool_calls=calls),
            "done",
        ]
    )
    provider = scene.ScriptedProvider(lambda _: next(script))
    env, harness, chat, _ = await scene._private_scene(
        database, tmp_path, provider, tooling_max_parallel_calls=4
    )
    await chat.runtime.runner.main_contract.definitions()
    metrics = Counter()
    previous = None
    start = None
    models = type(chat.runtime.runner._models)
    execute, save = models.execute, WorkJournal.save
    invoke, put = InvocationService.invoke, ProtocolStore.put

    async def model(*args, **kwargs):
        nonlocal start
        if start is not None:
            metrics["next_us"] = (perf_counter_ns() - start) // 1000
            start = None
        result = await execute(*args, **kwargs)
        if len(provider.requests) == 2:
            start = perf_counter_ns()
        return result

    async def invocation(*args, **kwargs):
        result = await invoke(*args, **kwargs)
        if start is not None:
            metrics.setdefault("first_us", (perf_counter_ns() - start) // 1000)
        return result

    async def publication(*args, **kwargs):
        before = perf_counter_ns()
        result = await save(*args, **kwargs)
        if start is not None and kwargs["phase"] == "response":
            metrics["response_us"] += (perf_counter_ns() - before) // 1000
        return result

    async def store(self, value, **kwargs):
        key = await put(self, value, **kwargs)
        if start is not None and isinstance(value, list):
            metrics["visits"] += len(value)
            metrics["pending_bytes"] += self.prepared_sizes[key]
        return key

    def query(_conn, _cursor, _stmt, _args, context, _many):
        nonlocal previous
        if start is None:
            return
        metrics["sql"] += 1
        if context.isinsert and context.compiled.statement.table.name == journal.name:
            row = {k: context.compiled_parameters[0][k] for k in journal.c.keys() if k != "updated"}
            if row["phase"] == "response":
                metrics["writes"] += 1
                metrics["duplicates"] += int(previous == row)
            previous = row

    monkeypatch.setattr(models, "execute", model)
    monkeypatch.setattr(WorkJournal, "save", publication)
    monkeypatch.setattr(InvocationService, "invoke", invocation)
    monkeypatch.setattr(ProtocolStore, "put", store)
    engine = database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", query)
    try:
        result = await harness.processor.handle(
            scene._private(env, "hello", "start"), MemorySender()
        )
    finally:
        event.remove(engine, "before_cursor_execute", query)
    assert result.reason == "chat" and len(provider.requests) == 3
    shown = scene._tool_results(provider.requests[-1])
    assert list(shown)[1:] == [c.id for c in calls]
    assert all(
        not isinstance(v, dict) or ("error" not in v and v.get("ok") is not False)
        for v in shown.values()
    )
    assert not scene._private_sends(env)
    (root,) = await scene._rows(database, budgets)
    assert root["models"] == 3
    assert root["tools"] == 1 + sum(c.function.name != "get_tasks" for c in calls)
    metrics["receipts"] = len(await scene._rows(database, effects))
    assert metrics["receipts"] == len(calls) + 1
    write_sample(kind, n, metrics)


def write_sample(kind, n, metrics):
    folder = Path(os.environ["RUN"])
    folder.mkdir(exist_ok=True)
    (folder / f"{kind}-{n}.json").write_text(json.dumps(metrics, indent=2))
