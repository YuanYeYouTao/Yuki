"""Summarize the anonymous measurements from both passes in test-results."""

import csv
import json
import math
from pathlib import Path
from statistics import median

root = Path("test-results/issue984-closeout")


def save(name, rows):
    with (root / name).open("w", newline="", encoding="utf-8") as out:
        writer = csv.DictWriter(out, fieldnames=rows[0], lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def report(view, samples, timeline):
    for group in ("idle", "refresh"):
        print(view, group)
        for field in (
            "first_http_ms",
            "first_A_ms",
            "sum_A_ms",
            "sum_B_ms",
            "first_confirmation_ms",
            "first_delivery_trace_ms",
            "response_to_phase_ms",
            "A_ms",
            "B_ms",
        ):
            rows = timeline if field in timeline[0] else samples
            values = sorted(r[field] for r in rows if r["group"] == group and r[field] is not None)
            print(
                field,
                len(values),
                round(median(values), 3),
                values[math.ceil(len(values) * 0.95) - 1],
            )
    for field in ("first_A_ms", "sum_A_ms", "sum_B_ms", "first_confirmation_ms"):
        idle = [r[field] for r in samples if r["group"] == "idle"]
        loaded = [r[field] for r in samples if r["group"] == "refresh"]
        print(field, "increases", sum(y > x for x, y in zip(idle, loaded, strict=True)))


samples, timeline = [], []
for view, directory in (("cold", root), ("warm", root / "warm")):
    runs, events = [], []
    for pair, group in ((1, "idle"), (1, "refresh"), (2, "refresh"), (2, "idle")):
        for size in (64, 8192):
            for rounds in (2, 4, 8, 16):
                folder = directory / f"{pair}-{group}"
                row = json.loads((folder / f"{rounds}-{size}.json").read_text())
                points = row["timeline"]
                assert len(points) == rounds + 1
                key = dict(view=view, pair=pair, group=group, size=size, rounds=rounds)
                for i, point in enumerate(points, 1):
                    events.append({**key, "batch": i, **point})
                fields = (
                    "first_http_ms first_confirmation_ms first_delivery_trace_ms "
                    "gets requests tools sends saves verified read_bytes encoded_bytes "
                    "unique_bytes new_objects published_bytes manifest_bytes "
                    "complete_manifest_bytes wire_bytes source_sha256"
                ).split()
                runs.append(
                    {
                        **key,
                        "first_A_ms": points[0]["A_ms"],
                        "sum_A_ms": round(sum(t["A_ms"] for t in points), 3),
                        "sum_B_ms": round(sum(t["B_ms"] for t in points[:-1]), 3),
                        **{k: row[k] for k in fields},
                        **{f"journal_{k}_ms": v for k, v in row["journal_ms"].items()},
                    }
                )
    report(view, runs, events)
    samples.extend(runs)
    timeline.extend(events)

save("samples.csv", samples)
save("timeline.csv", timeline)
