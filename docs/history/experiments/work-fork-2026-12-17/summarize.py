"""Emit per-wake, normalized non-prefix bytes from the two-protocol local replay."""

import csv
import json
import sys
from pathlib import Path


def summarize(path: Path) -> None:
    report = json.loads(path.read_text(encoding="utf-8"))
    assert report["all_scenarios_passed"]
    writer = csv.writer(sys.stdout, lineterminator="\n")
    writer.writerow(
        (
            "protocol",
            "wake",
            "layout",
            "positions",
            "total",
            "after_adjacent",
            "after_same_root",
            "after_best",
        )
    )
    for kind in ("responses", "gemini"):
        story = report["runs"][kind]["story"]
        for wake in story["wakes"]:
            for layout in ("cur", "physical"):
                item = wake["variants"][layout]
                assert not item["window_receipt_missing"] and not item["unfinished_ids_missing"]
                total = item["wire_bytes"]
                same_root = item.get("prev_root", {}).get("wire", {}).get("bytes", 0)
                writer.writerow(
                    (
                        kind,
                        wake["label"],
                        layout,
                        " ".join(map(str, item.get("fork") or ())),
                        total,
                        total - item["adjacent_wire_bytes"],
                        total - same_root,
                        total - item["best_any_wire_bytes"],
                    )
                )


if __name__ == "__main__":
    summarize(Path("test-results/work-wake-cache-layout-e2e.json"))
