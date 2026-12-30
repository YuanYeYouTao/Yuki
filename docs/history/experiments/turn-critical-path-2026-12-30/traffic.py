"""Human chat latency from retained trace metadata. Print aggregates only."""

import gzip
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import closing
from math import ceil
from statistics import median

SQL = """
WITH human AS (
 SELECT t.turn_id,t.conversation_id,t.source_event_id,t.operation_id,c.observed_at
 FROM execution_trace_entries t JOIN chat_events c
   ON c.id=t.source_event_id AND c.canonical_conversation_id=t.conversation_id
 WHERE t.kind='chat_processing_start' AND t.origin='user_message'
   AND c.direction='inbound' AND c.author_kind='person'
   AND c.observed_at>=:start AND t.created_at>=:start AND t.created_at<:end
)
SELECT h.turn_id,h.conversation_id,h.source_event_id,h.operation_id AS entry,
       unixepoch(h.observed_at,'subsec') AS observed,unixepoch(t.created_at,'subsec') AS at,
       t.operation_id AS op,t.parent_operation_id AS parent,t.kind,
       CASE WHEN t.kind IN ('model_phases','turn_end','turn_error','social_delivery')
         THEN t.payload_gzip END AS metrics,
       e.id AS event,r.id AS receipt,unixepoch(r.updated_at,'subsec') AS ack
FROM human h JOIN execution_trace_entries t
  ON t.turn_id=h.turn_id AND t.conversation_id=h.conversation_id
  AND t.source_event_id=h.source_event_id
LEFT JOIN chat_events e ON e.id=t.delivered_event_id AND e.direction='outbound'
  AND e.canonical_conversation_id=h.conversation_id AND e.author_kind='yuki'
LEFT JOIN social_operation_receipts r ON r.event_id=e.id AND r.status='succeeded'
  AND r.source_conversation_id=h.conversation_id
  AND r.action IN ('send_message','send_file_caption')
WHERE t.created_at>=:start AND t.created_at<:end
  AND t.kind IN ('chat_processing_start','turn_start','turn_end','turn_error','tool_start',
                 'provider_start','provider_response','provider_error','model_phases','social_delivery')
ORDER BY t.created_at,t.id
"""


def data(row):
    return json.loads(gzip.decompress(row["metrics"]))["data"] if row["metrics"] else {}


def union(spans):
    end = total = 0
    for a, b in sorted(spans):
        total += max(0, b - max(a, end))
        end = max(b, end)
    return total


def describe(rows, counts, samples):
    begin = rows[0]["observed"]
    turns = [r["op"] for r in rows if r["kind"] == "turn_start" and r["parent"] == r["entry"]]
    if len(turns) != 1:
        counts["ambiguous_start"] += 1
        return
    ends = [r for r in rows if r["kind"] in ("turn_end", "turn_error") and r["op"] == turns[0]]
    delivered = {
        r["event"]: r["ack"]
        for r in rows
        if r["kind"] == "social_delivery"
        and r["receipt"]
        and r["receipt"] == data(r).get("social_operation_id")
        and r["ack"] >= begin
    }
    counts["receipts"] += len(delivered)
    if len(ends) != 1:
        state = "missing_end"
    elif ends[0]["kind"] == "turn_error":
        state = "cancelled" if data(ends[0]).get("error_category") == "CancelledError" else "error"
    elif (data(ends[0]).get("result") or {}).get("messages_sent") == 0:
        state = "no_send"
    else:
        state = "ended"
    counts[state + ("_confirmed" if delivered else "_without_confirmation")] += 1
    first = min(delivered.values(), default=float("inf"))
    tool_ops = {r["op"] for r in rows if r["kind"] == "tool_start"}
    phases = {
        r["op"]: data(r)
        for r in rows
        if r["kind"] == "model_phases"
        and r["at"] <= first
        and (r["parent"] == turns[0] or r["parent"] in tool_ops)
    }
    chat = [p for p in phases.values() if p.get("task") == "chat_agent"]
    calls = [c["name"] for p in chat for c in p.get("tool_calls", [])]
    searches = calls.count("web_search")
    if not delivered:
        counts["unconfirmed_search_calls"] += searches
        return
    group = "search" if searches else "other"
    counts[group + "_calls"] += searches
    values = samples[group]
    values["first_s"].append(first - begin)
    values["last_s"].append(max(delivered.values()) - begin)
    stops = {r["op"]: r["at"] for r in rows if r["kind"] in ("provider_response", "provider_error")}
    starts = [r for r in rows if r["kind"] == "provider_start" and r["at"] < first]
    attempts = Counter(r["parent"] for r in starts)
    counts[group + "_attempts"] += len(starts)
    counts[group + "_repeat"] += sum(n - 1 for k, n in attempts.items() if k in phases)
    counts[group + "_main"] += len(chat)
    counts[group + "_bridge"] += sum(p.get("task") == "web_search" for p in phases.values())
    counts[group + "_tool_no_phase"] += sum(r["parent"] in tool_ops for r in starts)
    if (
        not starts
        or len(ends) != 1
        or data(ends[0]).get("record_failures") != 0
        or any(stops.get(r["op"], 0) < r["at"] for r in starts)
        or {k: p.get("physical_attempt_count") for k, p in phases.items()} != dict(attempts)
    ):
        counts[group + "_incomplete"] += 1
        return
    intervals = [(r["at"], min(stops[r["op"]], first)) for r in starts]
    main, nested = [], []
    for span, r in zip(intervals, starts, strict=True):
        task = phases[r["parent"]]["task"]
        if task == "chat_agent":
            main.append(span)
        elif task == "web_search":
            nested.append(span)
    values["main_s"].append(union(main))
    if nested:
        values["bridge_s"].append(union(nested))
    covered = union(intervals)
    values["covered_pct"].append(100 * covered / (first - begin))
    values["outside_s"].append(first - begin - covered)
    if len(starts) == 1 and calls == ["send"]:
        direct = samples["single_send"]
        for key in ("first_s", "last_s", "main_s", "covered_pct", "outside_s"):
            direct[key].append(values[key][-1])


def summarize(values):
    return dict(
        n=len(values),
        p50=round(median(values), 3),
        p95=round(sorted(values)[ceil(len(values) * 0.95) - 1], 3),
    )


if __name__ == "__main__":
    uri, start, end = sys.argv[1:]
    groups = defaultdict(list)
    with closing(sqlite3.connect(uri + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=1")
        db.row_factory = sqlite3.Row
        for row in db.execute(SQL, {"start": start, "end": end}):
            groups[row["turn_id"], row["conversation_id"], row["source_event_id"]].append(row)
    counts = Counter(turns=len(groups))
    samples = defaultdict(lambda: defaultdict(list))
    for rows in groups.values():
        describe(rows, counts, samples)
    print(
        json.dumps(
            dict(
                counts=counts,
                summary={
                    group: {metric: summarize(v) for metric, v in values.items()}
                    for group, values in samples.items()
                },
            ),
            sort_keys=True,
        )
    )
