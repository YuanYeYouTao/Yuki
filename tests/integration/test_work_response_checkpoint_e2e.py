"""First paid response through dispatch and the next request (#982, #984).

Failure cases recorded before changing the runtime:
- A direct send acquires Work or records a checkpoint for an owner that never existed.
- Host admission loses the pending batch, commits an unpaid owner, or publishes the
  same response twice before dispatch. A later response reusing a call ID is lost.
- A mixed control barrier, a recovered response or a changed declaration skips a
  necessary save. Readonly result keys may only be reused in their own batch.
- An interrupted publication loses the original budget, result, journal or refs, or
  retries an effect. Recovery, mixed admission, contract cutover, media, GC and
  write contention also run in their dedicated E2E suites.
- Non-media results rewalk the transcript for media. Parallel lookups, bounded
  tools, old media and privileged dispatch still require their original checks.
- Measurements add diagnostic writes per stage, count tool time as handoff time,
  or expose prompt arguments. Retain only phases, aggregate counts and timings.

Real private chat with isolated storage, scripted provider and synthetic platform.
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest
from sqlalchemy import event, select
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene

from yuki.execution_trace.db_models import ExecutionTraceEntryModel
from yuki.execution_trace.recorder import TraceRecorder
from yuki.persistence.diagnostic_writer import DiagnosticWriter
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_schema_v1 import journal, work

OUTPUT = Path("test-results/work-response-checkpoint")


def save(steps, publications, metrics):
    OUTPUT.mkdir(parents=True, exist_ok=True)
    (OUTPUT / f"steps-{steps}.json").write_text(
        json.dumps({"journal": publications, "phase_metrics": metrics}, indent=2) + "\n"
    )


@pytest.mark.parametrize("steps", [0, 1, 3])
async def test_first_publication_carries_the_response(database, tmp_path, steps):
    # Reuse an ID in different model responses. Only within a response is it unique.
    calls = [
        scene._call("set_short_note", {"slot": i + 1, "text": "example"}, "same")
        for i in range(steps)
    ]
    replies = iter([*calls, scene._call("send", {"text": "test reply"}, "say"), "done"])
    provider = scene.ScriptedProvider(lambda _: next(replies))
    env, harness, chat, _ = await scene._private_scene(database, tmp_path, provider)
    writer = DiagnosticWriter()
    await writer.start()
    chat.runtime.runner._models.traces = TraceRecorder(database, writer=writer)
    engine = database.engine.sync_engine
    publications = []
    previous = None
    checkouts = 0

    def checkout(*_):
        nonlocal checkouts
        checkouts += 1

    def observe(_conn, _cursor, _statement, _args, context, _many):
        nonlocal previous
        if not context.isinsert or context.compiled.statement.table.name != journal.name:
            return
        current = {k: context.compiled_parameters[0][k] for k in journal.c.keys() if k != "updated"}
        publications.append(
            {
                "phase": current["phase"],
                "same": previous == current,
                "bytes": len(current["payload_json"].encode()),
                "checkouts": checkouts,
            }
        )
        previous = current

    event.listen(engine, "checkout", checkout)
    event.listen(engine, "after_cursor_execute", observe)
    try:
        result = await harness.processor.handle(
            scene._private(env, "fixture request", "fixture-event"), MemorySender()
        )
    finally:
        await writer.close()
        event.remove(engine, "after_cursor_execute", observe)
        event.remove(engine, "checkout", checkout)

    async with database.read_session() as reader:
        metrics = [
            json.loads(gzip.decompress(payload))["data"]
            for payload in await reader.scalars(
                select(ExecutionTraceEntryModel.payload_gzip).where(
                    ExecutionTraceEntryModel.kind == "phase_metrics"
                )
            )
        ]
    save(steps, publications, metrics)
    assert result.reason == "chat" and len(scene._private_sends(env)) == 1
    assert len(provider.requests) == steps + 2 and not writer.dropped and not writer.failures
    roots = await scene._rows(database, work)
    if not steps:
        assert not roots and not publications
        return
    (root,) = roots
    (budget,) = await scene._rows(database, budgets)
    assert root["state"] == "completed"
    assert budget["models"] == root["model_requests"] == len(provider.requests)
    assert not any(row["same"] for row in publications)
    # Every new response containing calls is durable before its results are paired.
    phases = [row["phase"] for row in publications if row["phase"] != "dispatched"]
    assert phases[: 2 * (steps + 1)] == ["response", "paired"] * (steps + 1)
    (timings,) = metrics
    for key in (
        "journal_response_seconds",
        "journal_paired_seconds",
        "journal_preparation_seconds",
        "journal_preflight_seconds",
        "journal_publication_seconds",
        "tool_budget_read_seconds",
        "turn_observation_seconds",
        "turn_inputs_seconds",
    ):
        assert timings[key] >= 0
