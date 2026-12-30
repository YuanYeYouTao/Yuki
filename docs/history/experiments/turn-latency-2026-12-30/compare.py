"""Replay the same 512 visible SQLite rows with the two encoders, alternating the order."""

import asyncio
import gc
import json
import math
import statistics
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from original_guard import _source_digest as old
from tests.conftest import _seed_database
from tests.integration.test_prompt_scale_e2e import conversation

from yuki.identity.write_settings import IdentityWriteSettings, configure_identity_write_settings
from yuki.persistence.database import Database
from yuki.persistence.event_repository import EventLedgerRepository
from yuki.runtime import work_source_guard as sources


async def compare(db):
    await db.create_schema()
    await _seed_database(db)
    scope, _, _ = await conversation(db, "1001", 512)
    version, records = await EventLedgerRepository(db).read_scope_context(scope, limit=512)
    version = replace(version, visible_event_ids=tuple(i.id for i in records))
    fns = {"before": old, "after": sources._source_digest}
    results = {name: [] for name in fns}
    fp = set()
    for index in range(26):
        for name in fns if index % 2 else reversed(fns):
            with patch.object(sources, "_source_digest", fns[name]):
                before = [stat["collections"] for stat in gc.get_stats()]
                started = time.perf_counter_ns()
                guard = sources.WorkSourceGuard(version)
                valid = await guard.check(None, database=db)
                duration = round((time.perf_counter_ns() - started) / 1e6, 3)
                after = [stat["collections"] for stat in gc.get_stats()]
                if not valid:
                    raise RuntimeError("source validation failed")
                fp.add(guard.fingerprint)
                if index > 1:
                    counts = [new - prior for new, prior in zip(after, before, strict=True)]
                    results[name].append([duration, *counts])
    metrics = {}
    for label, observations in results.items():
        data = sorted(r[0] for r in observations)
        metrics[label] = {
            "median_ms": statistics.median(data),
            "p90_ms": data[math.ceil(0.9 * len(data)) - 1],
            "max_ms": max(data),
            "gc_per_generation": [sum(col) for col in list(zip(*observations, strict=True))[1:]],
        }
    return {
        "rows": len(records),
        "same_digest": len(fp) == 1,
        "metrics": metrics,
        "observations_ms_and_gc": results,
    }


async def run():
    configure_identity_write_settings(IdentityWriteSettings())
    with tempfile.TemporaryDirectory() as temp:
        db = Database("sqlite+aiosqlite:///" + temp + "/test.db")
        try:
            return await compare(db)
        finally:
            await db.close()


if __name__ == "__main__":
    out = asyncio.run(run())
    print({k: v for k, v in out.items() if k != "observations_ms_and_gc"})
    Path("test-results/turn-latency/comparison.json").write_text(json.dumps(out, indent=2) + "\n")
