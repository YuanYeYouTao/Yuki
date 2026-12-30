"""Observe collection timing around the original simultaneous-chat test."""

import gc
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter

import pytest
from sqlalchemy import event


@pytest.fixture(autouse=True)
def collection_timing(database, monkeypatch, request):
    scenario = request.module
    original = scenario.capture
    engine = database.engine.sync_engine

    @asynccontextmanager
    async def traced(case):
        async with original(case) as observers:
            pauses = []
            gaps = []
            previous = current = 0.0

            def stamp():
                return round(1000 * (perf_counter() - start), 2)

            def collect(phase, info):
                nonlocal current
                if phase == "start":
                    current = stamp()
                elif stamp() - current > 0.5:
                    pauses.append((current, stamp() - current, info["generation"]))

            def execute(conn, cursor, sql, parameters, ctx, many):
                nonlocal previous
                now = stamp()
                if now - previous > 4:
                    gaps.append((now, round(now - previous, 2), sql[:28]))
                previous = now

            if os.getenv("COLLECT"):
                gc.collect()
            start = perf_counter()
            gc.callbacks.append(collect)
            event.listen(engine, "before_cursor_execute", execute)
            try:
                yield observers
            finally:
                gc.callbacks.remove(collect)
                event.remove(engine, "before_cursor_execute", execute)
                save(request.node.callspec.id, pauses, gaps)

    monkeypatch.setattr(scenario, "capture", traced)


def save(case, pauses, gaps):
    output = Path(os.environ["YUKI_RUNTIME_SAMPLE"])
    output.mkdir(parents=True, exist_ok=True)
    path = output / f"gc-{case}.json"
    path.write_text(json.dumps([pauses, gaps]) + "\n")
