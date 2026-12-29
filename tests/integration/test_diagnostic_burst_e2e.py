"""Burst admission, original privacy and real overload with one active encoder.

Failure scenarios before changing the queue:
- A paused consumer that owns an encoder forces unrelated small traces and usage
  beyond the byte limit even though the consumer only runs one encoder at a time.
- A real byte or record overload goes unreported, bypasses the pre-copy bound,
  or refuses the next legitimate record after the queue drains.
- An old privacy generation is persisted, or an independent fresh result is lost.
- A blocked writer delays the foreground, a replay consumes a second physical
  request, or a successful response loses its usage. Shutdown, original source
  and unknown-commit cases run with test_diagnostic_writer and source_privacy.
- A synchronous uncorrelated usage record borrows a reader for an absent source.
"""

import asyncio
import json
import os
from pathlib import Path

import pytest
from sqlalchemy import event, func, select
from tests.integration import test_memory_background_priority_e2e as memory

from yuki.execution_trace.db_models import ExecutionTraceEntryModel, ExecutionTraceStateModel
from yuki.execution_trace.recorder import TraceRecorder, TraceScope
from yuki.model_runtime.db_models import ModelInvocationModel
from yuki.persistence.diagnostic_writer import DiagnosticWriter


def evidence(name, **data):
    root = Path(os.environ.get("YUKI_RUNTIME_SAMPLE", "test-results/phase3-followup/overlap"))
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{name}.json").write_text(json.dumps(data, indent=2) + "\n")


@pytest.mark.parametrize("erase", [False, True])
async def test_model_burst_behind_a_busy_consumer(database, monkeypatch, erase):
    upstream = memory._Upstream()
    writer = DiagnosticWriter()
    executor = memory._executor(database, upstream, writer=writer)
    entered, release = asyncio.Event(), asyncio.Event()
    prepare = executor.traces._prepare_write

    async def hold(*args, **kwargs):
        entered.set()
        await release.wait()
        return await prepare(*args, **kwargs)

    monkeypatch.setattr(executor.traces, "_prepare_write", hold)
    count = 20
    await writer.start()
    try:
        async with asyncio.timeout(15):
            await memory._chat(executor)
            await entered.wait()
            for _ in range(count - 1):
                await memory._chat(executor)
            stalled = await writer.health()
            if erase:
                async with database.immediate_session() as session:
                    session.add(ExecutionTraceStateModel(id=1, privacy_generation=1))
            release.set()
            await writer.drain()
            flushed = await writer.health()
            await memory._chat(executor)
            await writer.drain()
    finally:
        release.set()
        await writer.close()
        await executor.close()
    async with database.read_session() as reader:
        usage = list(await reader.scalars(select(ModelInvocationModel)))
        records = await reader.scalar(select(func.count(ExecutionTraceEntryModel.id)))
    evidence(
        f"burst-{'erase' if erase else 'retain'}",
        sent=upstream.counts,
        persisted=len(usage),
        traces=records,
        stalled=stalled,
        flushed=flushed,
        closed=await writer.health(),
    )
    assert upstream.counts == {"chat": count + 1}
    assert stalled["bytes"] > 0 and not stalled["committed"]
    assert not writer.dropped and not flushed["bytes"]
    assert len(usage) == (1 if erase else count + 1)
    assert all(row.total_tokens == 15 and row.physical_request_count == 1 for row in usage)
    assert records and writer.committed == records + len(usage)
    assert flushed["failures"] == (stalled["pending"] + 1 if erase else 0)
    assert flushed["committed"] == (0 if erase else stalled["pending"] + 1)


@pytest.mark.parametrize("resource", ["bytes", "records"])
async def test_real_capacity_marks_only_the_overflowing_diagnostic(database, resource):
    writer = DiagnosticWriter(**({"max_records": 1} if resource == "records" else {}))
    recorder = TraceRecorder(database, writer=writer)
    scope = TraceScope(
        recorder, await recorder.coverage(), "turn", "op", None, None, None, None, None
    )
    await writer.start()
    try:
        await recorder.append(scope, "first", {"value": 1})
        body = "x" * (2 * 1024 * 1024) if resource == "bytes" else "small"
        await recorder.append(scope, "overflow", {"value": body})
        await writer.drain()
        await recorder.append(scope, "last", {"value": 2})
    finally:
        await writer.close()
    async with database.read_session() as reader:
        kinds = list(
            await reader.scalars(
                select(ExecutionTraceEntryModel.kind).order_by(ExecutionTraceEntryModel.id)
            )
        )
    evidence(f"overflow-{resource}", kinds=kinds, writer=await writer.health())
    assert kinds == ["first", "last"]
    assert writer.dropped == scope.coverage.failures == 1
    assert (await writer.health())["bytes"] == 0


async def test_uncorrelated_usage_does_not_open_an_empty_read_snapshot(database):
    upstream = memory._Upstream()
    executor = memory._executor(database, upstream)
    transactions = []

    def capture(_conn, _cursor, sql, *_):
        if sql.startswith("BEGIN"):
            transactions.append(sql)

    engine = database.engine.sync_engine
    event.listen(engine, "before_cursor_execute", capture)
    try:
        await memory._chat(executor)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
        await executor.close()
    async with database.read_session() as reader:
        (usage,) = (await reader.scalars(select(ModelInvocationModel))).all()
    evidence("uncorrelated", transactions=transactions, metered=usage.total_tokens)
    assert usage.canonical_conversation_id is None and usage.total_tokens == 15
    assert "BEGIN" not in transactions
