"""Summarize a bounded, local trace window. Export counts and relative timings only."""

import argparse
import gzip
import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path


def timestamp(value):
    parsed = datetime.fromisoformat(value)
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def union(spans):
    end = total = 0
    for begin, stop in sorted(spans):
        total += max(0, stop - max(begin, end))
        end = max(end, stop)
    return round(total, 3)


def describe(rows, works):
    root = next(e for e in rows if e["kind"] == "turn_start")
    start = timestamp(root["created_at"])
    events = [
        (round((timestamp(e["created_at"]) - start).total_seconds() * 1000, 3), e) for e in rows
    ]
    deliveries = {}
    for t, e in events:
        if t >= 0 and e["confirmed"]:
            deliveries.setdefault(e["delivered_event_id"], t)
    first = next(iter(deliveries.values()), None)
    ended = None
    ends = {}
    requests = []
    dropped = None
    for t, e in events:
        if e["kind"] in ("provider_response", "provider_error", "tool_end", "tool_error"):
            ends[(e["operation_id"], e["kind"].split("_")[0])] = t
        if not e["metrics"]:
            continue
        data = json.loads(gzip.decompress(e["metrics"]))["data"]
        if e["kind"] == "turn_end":
            ended = t
            dropped = data.get("record_failures")
        else:
            transport = data.get("nested_seconds", {}).get("transport")
            requests.append(
                dict(
                    end_ms=t,
                    transport_ms=None if transport is None else round(transport * 1000, 3),
                    physical=data.get("physical_attempt_count"),
                    tokens=data.get("prompt_tokens"),
                    cached=data.get("cached_prompt_tokens"),
                )
            )
    models = []
    tools = []
    unpaired = 0
    for t, e in events:
        if (
            t < 0
            or first is None
            or t >= first
            or e["kind"] not in ("provider_start", "tool_start")
        ):
            continue
        family = e["kind"].split("_")[0]
        stop = ends.get((e["operation_id"], family))
        if stop is None or stop < t:
            unpaired += 1
            continue
        (models if family == "provider" else tools).append((t, min(stop, first)))
    complete = first is not None and not unpaired and dropped == 0
    model = union(models)
    both = union(models + tools)
    incoming = any(e["kind"] == "chat_processing_start" for e in rows)
    return dict(
        entry="chat" if incoming else ("activation" if root["activation_id"] else "other"),
        work=works.setdefault(root["work_id"], len(works)) if root["work_id"] else None,
        deliveries=len(deliveries),
        to_delivery_ms=first,
        last_delivery_ms=max(deliveries.values()) if deliveries and dropped == 0 else None,
        turn_end_ms=ended,
        provider_ms=model if complete else None,
        tool_only_ms=round(both - model, 3) if complete else None,
        outside_ms=round(first - both, 3) if complete else None,
        unpaired=unpaired,
        record_failures=dropped,
        requests=requests,
    )


def sample(db, since, limit):
    # Use a look-behind row to flag a clipped window.
    data = db.execute(
        """
        SELECT t.created_at,t.kind,t.conversation_id,t.turn_id,t.source_event_id,
               t.work_id,t.activation_id,t.operation_id,t.delivered_event_id,
               CASE WHEN t.kind='social_delivery' THEN EXISTS (
                 SELECT 1 FROM chat_events c WHERE c.id=t.delivered_event_id
                   AND c.direction='outbound' AND c.canonical_conversation_id=t.conversation_id
               ) END AS confirmed,
               CASE WHEN t.kind IN ('model_phases','turn_end') THEN t.payload_gzip END AS metrics
        FROM execution_trace_entries t ORDER BY t.id DESC LIMIT ?
    """,
        (limit + 1,),
    ).fetchall()
    truncated = len(data) > limit and timestamp(data[-1]["created_at"]) >= since
    turns = defaultdict(list)
    works = {}
    for row in reversed(data[:limit]):
        if timestamp(row["created_at"]) >= since:
            turns[row["conversation_id"], row["turn_id"], row["source_event_id"]].append(row)
    samples = []
    for entries in turns.values():
        if sum(e["kind"] == "turn_start" for e in entries) == 1:
            samples.append(
                describe(sorted(entries, key=lambda e: timestamp(e["created_at"])), works)
            )
    return dict(
        truncated=truncated, groups_without_unique_start=len(turns) - len(samples), turns=samples
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--since", required=True, type=timestamp)
    parser.add_argument("--limit", type=int, default=8000, help="Trace rows, newest first")
    args = parser.parse_args()
    if args.limit <= 0:
        parser.error("row count must be positive")
    with closing(
        sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True)
    ) as connection:
        connection.row_factory = sqlite3.Row
        print(json.dumps(sample(connection, args.since, args.limit), indent=2))
