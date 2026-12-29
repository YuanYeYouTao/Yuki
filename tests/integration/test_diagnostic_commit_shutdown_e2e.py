"""Close during the actual usage commit after an HTTP fallback.

Before changing settlement: cancellation after a confirmed INSERT undercounts
commits, reports a drop, or loses the fallback wakeup. A zero-row privacy guard
must never wake it. A missing commit acknowledgement remains unknown even when
a later reader can see a row. No re-dispatch or replay. The timeout reports the
whole live reservation, which releases only when the consumer really exits.
"""

import asyncio

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from tests.integration import test_model_fallback_chain_e2e as chain
from tests.integration.test_diagnostic_burst_e2e import evidence

from yuki.execution_trace.db_models import ExecutionTraceStateModel
from yuki.execution_trace.recorder import TraceRecorder
from yuki.persistence.diagnostic_writer import DiagnosticWriter


@pytest.mark.parametrize("outcome", ["accepted", "erased", "unknown"])
async def test_shutdown_while_recording_the_successful_fallback(
    database, monkeypatch, caplog, outcome
):
    writer = DiagnosticWriter()
    entered, release = asyncio.Event(), asyncio.Event()
    head, backup = chain._Upstream(401), chain._Upstream(chain.CHAT_REPLY)
    async with head as primary, backup as fallback:
        executor = chain._executor(
            database, chain._profile("head", primary), chain._profile("fallback", fallback)
        )
        executor.traces = TraceRecorder(database, writer=writer)
        executor.fallback_event = asyncio.Event()
        repository = executor._invocations
        repository.writer = writer
        prepare = repository._prepare_write
        commit = AsyncSession.commit

        async def hold_ack(session):
            await commit(session)
            entered.set()
            await release.wait()
            if outcome == "unknown":
                raise RuntimeError("commit_ack_lost")

        async def hold_success(frozen, generation, on_commit):
            prepared = await prepare(frozen, generation, on_commit)
            if on_commit:
                if outcome == "erased":
                    async with database.immediate_session() as session:
                        session.add(ExecutionTraceStateModel(id=1, privacy_generation=1))
                monkeypatch.setattr(AsyncSession, "commit", hold_ack)
            return prepared

        expired = asyncio.Event()

        async def expire_drain():
            expired.set()
            raise TimeoutError

        monkeypatch.setattr(writer, "drain", expire_drain)
        monkeypatch.setattr(repository, "_prepare_write", hold_success)
        await writer.start()
        closing = None
        try:
            error, response = await chain._outcome(executor)
            assert error is None and response.content == "ok"
            await asyncio.wait_for(entered.wait(), 5)
            assert not executor.fallback_event.is_set()
            in_flight = await writer.health()
            closing = asyncio.create_task(writer.close())
            await asyncio.wait_for(expired.wait(), 5)
            assert not closing.done()
        finally:
            release.set()
            if closing:
                await closing
            else:
                await writer.close()
            await executor.close()
    rows = await chain._rows(database)
    closed = await writer.health()
    awake = executor.fallback_event.is_set()
    evidence(
        f"shutdown-{outcome}",
        rows=rows,
        before=in_flight,
        after=closed,
        woke=awake,
        head=head.requests,
        fallback=backup.requests,
    )
    assert head.requests == backup.requests == 1
    assert sum(row["success"] for row in rows) == int(outcome != "erased")
    assert awake == (outcome == "accepted")
    assert writer.committed == in_flight["committed"] + int(outcome == "accepted")
    assert writer.failures == int(outcome == "erased")
    assert writer.dropped == in_flight["pending"] + int(outcome == "unknown")
    assert closed["bytes"] == 0
    assert f"bytes={in_flight['bytes']}" in caplog.text
