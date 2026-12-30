"""Interleave the existing 16-round loopback replay in one process.

Run against the baseline tree with only protocol_store and work_journal replaced.
Keep the first pair for startup effects. Each invocation gets a fresh database.
"""

import csv
import importlib.util
import json
import os
import sys
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import pytest

from yuki.runtime import protocol_store, work_journal

OUT = Path("test-results/checkpoint-cost/trace").resolve()
SUITE = "docs/history/experiments/checkpoint-2026-12-30/replay.py"


def archived(root, name):
    path = root / "src/yuki/runtime" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"baseline_{name}", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class Profile:
    def __init__(self, root):
        self.old_store = archived(root, "protocol_store")
        self.old_journal = archived(root, "work_journal")
        self.old_journal.ProtocolStore = self.old_store.ProtocolStore
        self.rows = []

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_call(self, item):
        # Only WorkJournal.save differs. Its other methods use the module's
        # ProtocolStore constructor. Keep the replay's counters on that store.
        index = len(self.rows)
        build = ("old", "new", "new", "old")[index % 4]
        store, journal = (
            (self.old_store, self.old_journal) if build == "old" else (protocol_store, work_journal)
        )
        original = journal.collect_phase_metrics
        totals = Counter()

        def observe(**fields):
            totals.update(fields)
            totals["saves"] += "journal_publication_seconds" in fields
            original(**fields)

        directory = OUT / f"{index}-{build}"
        with (
            patch.dict(os.environ, SAMPLE=str(directory)),
            patch.object(item.module, "protocol_store", store),
            patch.object(item.module, "ProtocolStore", store.ProtocolStore),
            patch.object(work_journal, "ProtocolStore", store.ProtocolStore),
            patch.object(work_journal.WorkJournal, "save", journal.WorkJournal.save),
            patch.object(journal, "collect_phase_metrics", observe),
        ):
            yield

        result = json.loads((directory / "16-8192.json").read_text())
        phases = ["preparation", "preflight", "publication"]
        self.rows.append(
            {
                "pair": index // 2,
                "build": build,
                "source": result["source_sha256"],
                "saves": totals["saves"],
                **{p + "_ms": round(1000 * totals["journal_" + p + "_seconds"], 3) for p in phases},
                **{
                    k: result[k]
                    for k in (
                        "first_http_ms",
                        "first_confirmation_ms",
                        "elapsed_ms",
                        "requests",
                        "tools",
                        "sends",
                        "manifest_bytes",
                        "wire_bytes",
                    )
                },
            }
        )


profile = Profile(Path(sys.argv[1]))
count = 18
status = pytest.main(
    ["-q", "-x", "--tb=short", "-k", "8192-16", *([SUITE] * count)], plugins=[profile]
)
if status:
    raise SystemExit(status)
with (OUT / "stages.csv").open("w", newline="") as target:
    writer = csv.DictWriter(target, fieldnames=profile.rows[0], lineterminator="\n")
    writer.writeheader()
    writer.writerows(profile.rows)
