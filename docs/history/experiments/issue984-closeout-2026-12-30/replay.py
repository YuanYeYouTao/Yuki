"""Run the original #997 chain with real trace boundaries and concurrent reads.

See README.md for the preflight failure cases. All identities and responses are fixtures.
"""

import asyncio
import json
import os
import runpy
from collections import Counter, defaultdict
from contextvars import Context
from pathlib import Path
from time import perf_counter

import pytest
from sqlalchemy import event
from tests.integration import test_chatgpt_plan_e2e as plan
from tests.unit.test_admin_api import admin as admin_fixture
from tests.unit.test_app_messages import app_env as app_fixture
from tests.unit.test_client_api import bearer
from tests.unit.test_client_management import management as management_fixture
from tests.unit.test_client_views import setup_views

from yuki.execution_trace.recorder import TraceRecorder
from yuki.persistence.diagnostic_writer import DiagnosticWriter
from yuki.runtime import work_journal
from yuki.runtime.protocol_store import ProtocolStore
from yuki.runtime.work_schema_v1 import journal
from yuki.services.processor import MessageProcessor

pytest_plugins = ["tests.conftest"]
admin = admin_fixture
app_env = app_fixture
management = management_fixture

BASE = Path(__file__).resolve().parents[1] / "checkpoint-2026-12-30/replay.py"
chain = runpy.run_path(str(BASE))["test_chain"]
OUT = Path("test-results/issue984-closeout").resolve()
WARM = os.environ.get("WARM_VIEWS") == "1"


@pytest.mark.parametrize("rounds", [2, 4, 8, 16])
@pytest.mark.parametrize("size", [64, 8192])
@pytest.mark.parametrize("pair,refresh", [(1, False), (1, True), (2, True), (2, False)])
async def test_replay(database, tmp_path, monkeypatch, management, rounds, size, pair, refresh):
    folder = (OUT / "warm" if WARM else OUT) / f"{pair}-{'refresh' if refresh else 'idle'}"
    folder.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SAMPLE", str(folder))
    device, _, principal, _ = await setup_views(management.env, database)
    urls = ["me", "character/status", f"conversations/{principal.conversation_id}/events"]
    headers = bearer(device["token"])
    tasks, loads = [], []
    stamps = defaultdict(list)
    totals = Counter()
    manifests = []
    stages = Counter()
    collect = work_journal.collect_phase_metrics
    writer = DiagnosticWriter()
    recorder = TraceRecorder(database, writer=writer)
    factory, append = plan._executor, recorder.append
    replace, read, verify = os.replace, Path.read_bytes, ProtocolStore._verify
    root = ProtocolStore(database).root
    handle = MessageProcessor.handle
    engine = database.engine.sync_engine

    async def read_views():
        begin = perf_counter()
        pages = await asyncio.gather(
            *(management.client.get("/client/v1/" + path, headers=headers) for path in urls)
        )
        assert all(r.status_code == 200 for r in pages), [r.status_code for r in pages]
        loads.append((begin, perf_counter()))

    def executor(*args, **kwargs):
        result = factory(*args, **kwargs)
        result.traces = recorder
        return result

    async def observe(scope, kind, payload, **kwargs):
        stamps[kind].append((perf_counter(), scope.operation_id, scope.parent_operation_id))
        await append(scope, kind, payload, **kwargs)
        if kind == "model_phases":
            assert payload["task"] == "chat_agent" and payload["physical_attempt_count"] == 1
            assert payload["outcome"] == "success"
            if refresh and payload["tool_calls"]:
                tasks.append(asyncio.create_task(read_views(), context=Context()))

    def published(src, dst, *args, **kwargs):
        replace(src, dst, *args, **kwargs)
        if Path(dst).is_relative_to(root):
            totals["new_objects"] += 1
            totals["published_bytes"] += Path(dst).stat().st_size

    def read_file(path):
        raw = read(path)
        if path.is_relative_to(root):
            totals["read_bytes"] += len(raw)
        return raw

    def verified(store, digest):
        totals["verified"] += 1
        return verify(store, digest)

    def phases(**values):
        stages.update(values)
        collect(**values)

    def statement(conn, cursor, sql, params, ctx, many):
        if ctx.isinsert and ctx.compiled.statement.table is journal:
            for values in ctx.compiled_parameters:
                manifests.append(len(values["payload_json"].encode()))

    async def main(*args, **kwargs):
        # Drop the probes before the separate cold reader runs.
        with monkeypatch.context() as probe:
            probe.setattr(work_journal, "collect_phase_metrics", phases)
            probe.setattr(os, "replace", published)
            probe.setattr(Path, "read_bytes", read_file)
            probe.setattr(ProtocolStore, "_verify", verified)
            event.listen(engine, "after_cursor_execute", statement)
            try:
                stamps["entry"].append((perf_counter(), None, None))
                return await handle(*args, **kwargs)
            finally:
                event.remove(engine, "after_cursor_execute", statement)

    if WARM:
        await read_views()
        loads.clear()
    monkeypatch.setattr(plan, "_executor", executor)
    monkeypatch.setattr(recorder, "append", observe)
    monkeypatch.setattr(MessageProcessor, "handle", main)
    await writer.start()
    try:
        await chain(database, tmp_path, monkeypatch, rounds, size)
    finally:
        await writer.close()
        await asyncio.gather(*tasks)
    assert writer.dropped == writer.failures == recorder.record_failures == 0
    assert len(loads) == (rounds + 1 if refresh else 0)
    path = folder / f"{rounds}-{size}.json"
    evidence = json.loads(path.read_text())
    assert totals["published_bytes"] >= evidence["unique_bytes"]
    assert sum(manifests) >= evidence["manifest_bytes"]
    assert len(stamps["entry"]) == len(stamps["social_delivery"]) == 1
    assert len(stamps["model_phases"]) == rounds + 2
    assert len(stamps["tool_start"]) == rounds + 1
    zero = stamps["entry"][0][0]
    timeline = []
    for i, ((start, op, parent), (reply, reply_op, _), (phase, model_op, _)) in enumerate(
        zip(
            stamps["provider_start"],
            stamps["provider_response"],
            stamps["model_phases"],
            strict=True,
        )
    ):
        assert op == reply_op and parent == model_op and start <= reply <= phase
        if i > rounds:
            break
        tool, key, _ = stamps["tool_start"][i]
        finished, paired, _ = stamps["tool_end"][i]
        following = stamps["provider_start"][i + 1][0]
        assert key == paired and phase <= tool <= finished <= following
        timeline.append(
            {
                "phase_ms": round((phase - zero) * 1000, 3),
                "response_to_phase_ms": round((phase - reply) * 1000, 3),
                "A_ms": round((tool - phase) * 1000, 3),
                "B_ms": round((following - finished) * 1000, 3) if i < rounds else None,
                "overlap": any(lo < tool and hi > phase for lo, hi in loads),
            }
        )
    evidence.update(
        pair=pair,
        refresh=refresh,
        gets=len(loads) * len(urls),
        timeline=timeline,
        complete_manifest_bytes=sum(manifests),
        saves=len(manifests),
        first_delivery_trace_ms=round((stamps["social_delivery"][0][0] - zero) * 1000, 3),
        journal_ms={
            name: round(1000 * stages[f"journal_{name}_seconds"], 3)
            for name in ("preparation", "preflight", "publication")
        },
        **totals,
    )
    assert all(row["overlap"] is refresh for row in timeline)
    path.write_text(json.dumps(evidence, indent=2) + "\n")
