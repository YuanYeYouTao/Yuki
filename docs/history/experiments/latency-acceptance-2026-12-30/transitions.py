"""Aggregate previously recorded search turns. Use an SQLite URI and UTC bounds."""

import gzip
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from contextlib import closing
from datetime import UTC, datetime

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
       h.observed_at AS observed,t.created_at AS stamp,w.created AS work_created,
       t.operation_id AS op,t.parent_operation_id AS parent,t.kind,
       CASE WHEN t.kind IN ('model_phases','turn_end','social_delivery')
         THEN t.payload_gzip END AS metrics,
       r.id AS receipt,r.updated_at AS ack
FROM human h JOIN execution_trace_entries t
  ON t.turn_id=h.turn_id AND t.conversation_id=h.conversation_id
  AND t.source_event_id=h.source_event_id
LEFT JOIN runtime_work w ON t.work_id=w.id AND t.kind='tool_start'
LEFT JOIN chat_events e ON e.id=t.delivered_event_id AND e.direction='outbound'
  AND e.canonical_conversation_id=h.conversation_id AND e.author_kind='yuki'
LEFT JOIN social_operation_receipts r ON r.event_id=e.id AND r.status='succeeded'
  AND r.source_conversation_id=h.conversation_id
  AND r.action IN ('send_message','send_file_caption')
WHERE t.created_at>=:start AND t.created_at<:end
  AND t.kind IN ('chat_processing_start','turn_start','turn_end','tool_start','tool_end',
                 'provider_start','provider_response','model_phases','social_delivery')
ORDER BY t.created_at,t.id
"""


def payload(row):
    return json.loads(gzip.decompress(row["metrics"]))["data"] if row["metrics"] else {}


def ms(t, origin):
    return round(
        (datetime.fromisoformat(t) - datetime.fromisoformat(origin)).total_seconds() * 1000, 3
    )


class Incomplete(Exception):
    """No unambiguous single-attempt timeline for this turn."""


def only(rows):
    if len(rows) != 1:
        raise Incomplete("missing or ambiguous trace")
    return rows[0]


def transitions(turn, models, first):
    entry = only(turn["chat_processing_start"])
    root = only([r for r in turn["turn_start"] if r["parent"] == r["entry"]])
    end = only([r for r in turn["turn_end"] if r["op"] == root["op"]])
    if payload(end).get("record_failures") != 0:
        raise Incomplete("missing diagnostics")
    starts = []
    before_phase = []
    for row, model in models:
        if (
            row["parent"] != root["op"]
            or model["outcome"] != "success"
            or model["physical_attempt_count"] != 1
        ):
            raise Incomplete("not a single complete main attempt")
        start = only([r for r in turn["provider_start"] if r["parent"] == row["op"]])
        reply = only(
            [
                r
                for r in turn["provider_response"]
                if r["parent"] == row["op"] and r["op"] == start["op"]
            ]
        )
        starts.append(start["stamp"])
        before_phase.append(ms(row["stamp"], reply["stamp"]))
    a, b = [], []
    split = None
    for i, (row, model) in enumerate(models):
        following = starts[i + 1] if i + 1 < len(models) else None
        tools = [
            r
            for r in turn["tool_start"]
            if r["parent"] == root["op"] and row["stamp"] <= r["stamp"] < (following or first)
        ]
        if not tools or len(tools) != len(model["tool_calls"]):
            raise Incomplete("no complete batch")
        a.append(ms(tools[0]["stamp"], row["stamp"]))
        if i == 0 and tools[0]["work_created"] is not None:
            created = (
                datetime.fromtimestamp(tools[0]["work_created"], UTC)
                .replace(tzinfo=None)
                .isoformat(sep=" ")
            )
            if row["stamp"] <= created <= tools[0]["stamp"]:
                split = [ms(created, row["stamp"]), ms(tools[0]["stamp"], created)]
        if following:
            ends = []
            for tool in tools:
                finish = only([r for r in turn["tool_end"] if r["op"] == tool["op"]])
                ends.append(finish["stamp"])
            b.append(ms(following, max(ends)))
    return dict(
        processing=ms(entry["stamp"], root["observed"]),
        turn_start=ms(root["stamp"], root["observed"]),
        first_dispatch=ms(starts[0], root["observed"]),
        a=a,
        b=b,
        total=round(sum(a + b), 3),
        physical_to_logical=before_phase,
        first_a_split=split,
    )


def report(db, start, end):
    turns = defaultdict(lambda: defaultdict(list))
    for r in db.execute(SQL, {"start": start, "end": end}):
        turns[r["turn_id"], r["conversation_id"], r["source_event_id"]][r["kind"]].append(r)
    records = []
    omissions = Counter()
    for turn in turns.values():
        marks = [
            r
            for r in turn["social_delivery"]
            if r["receipt"]
            and r["receipt"] == payload(r).get("social_operation_id")
            and r["ack"] >= r["observed"]
        ]
        first = min((r["ack"] for r in marks), default=None)
        models = [(r, payload(r)) for r in turn["model_phases"] if not first or r["stamp"] <= first]
        models = [
            (r, d)
            for r, d in models
            if d.get("task") == "chat_agent" and d.get("request_kind") == "main"
        ]
        if not any(c["name"] == "web_search" for _, d in models for c in d.get("tool_calls", [])):
            continue
        if not first:
            omissions["no_confirmation"] += 1
            continue
        observed = marks[0]["observed"]
        record = dict(
            first=ms(first, observed),
            first_diagnostic=ms(min(r["stamp"] for r in marks), observed),
            last=ms(max(r["ack"] for r in marks), observed),
            main=len(models),
        )
        try:
            record.update(transitions(turn, models, first))
        except Incomplete:
            omissions["incomplete_or_non_single"] += 1
        records.append(record)
    return dict(confirmed_search_ms=sorted(records, key=lambda r: r["first"]), omissions=omissions)


if __name__ == "__main__":
    uri, start, end = sys.argv[1:]
    with closing(sqlite3.connect(uri + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=1")
        db.row_factory = sqlite3.Row
        print(json.dumps(report(db, start, end), indent=2))
