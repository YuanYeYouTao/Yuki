"""Collect the paired replay outcomes. Compare bytes per added byte, not elapsed thresholds."""

import csv
import json
import sys
from pathlib import Path
from statistics import median

source = Path(sys.argv[1])
rows = []
for turn in (2, 4, 8, 16):
    for build in ("old", "new"):
        for index in range(1, 5):
            directory = source / f"{build}-{index}"
            small, large = (
                json.loads((directory / f"{turn}-{size}.json").read_text()) for size in (64, 8192)
            )
            assert small["source_sha256"] == large["source_sha256"]
            row = {"build": build, "run": index, "source": large["source_sha256"]}
            for field in ("rounds", "requests", "tools", "sends", "objects"):
                assert small[field] == large[field]
                row[field] = large[field]
            for field in ("encoded_bytes", "unique_bytes", "manifest_bytes", "wire_bytes"):
                row[field + "_64"] = small[field]
                row[field + "_8192"] = large[field]
            row["model_to_batch_ms"], row["batch_to_http_ms"] = large["medians_ms"]
            row["first_http_ms"] = large["first_http_ms"]
            row["confirm_ms_64"] = small["first_confirmation_ms"]
            row["confirm_ms_8192"] = large["first_confirmation_ms"]
            row["elapsed_ms_64"] = small["elapsed_ms"]
            row["elapsed_ms_8192"] = large["elapsed_ms"]
            rows.append(row)
        stats = {
            key: median(r[key] for r in rows[-4:])
            for key in row
            if isinstance(row[key], int | float)
        }
        print(turn, build, stats)

old, new = ({r["source"] for r in rows if r["build"] == name} for name in ("old", "new"))
assert len(old) == len(new) == 1 and old != new

with Path("samples.csv").open("w", newline="") as target:
    writer = csv.DictWriter(target, fieldnames=rows[0].keys(), lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
