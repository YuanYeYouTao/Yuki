"""Exercise the trace report through the file-backed SQLite and command line boundary.

Missed wake-ups, unrelated deliveries, overlapping tool/model intervals, incomplete spans,
reused operation IDs in different turns, no reply and a cut-off sample must stay distinct.
Identifiers, message data and tool arguments must not appear in the saved artifact.
"""

import gzip
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory


def replay(path):
    start = datetime(2026, 12, 20, tzinfo=UTC)
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE execution_trace_entries (
                id INTEGER PRIMARY KEY, created_at TEXT, conversation_id TEXT, turn_id TEXT,
                source_event_id INTEGER, operation_id TEXT, kind TEXT, payload_gzip BLOB,
                delivered_event_id INTEGER, work_id TEXT, activation_id TEXT
            );
            CREATE TABLE chat_events (id INTEGER PRIMARY KEY,
                canonical_conversation_id TEXT, direction TEXT);
            INSERT INTO chat_events VALUES
                (1,'private','outbound'),(2,'other','outbound'),(3,'private','inbound'),
                (4,'private','outbound');
        """)

        def add(t, turn, kind, op="root", delivery=None, **data):
            moment = (start + timedelta(seconds=t)).replace(tzinfo=None).isoformat(" ")
            blob = gzip.compress(json.dumps({"data": dict(data, secret="private")}).encode())
            db.execute(
                "INSERT INTO execution_trace_entries VALUES (NULL,?,'private',?,5,?,?,?,?,?,?)",
                (moment, turn, op, kind, blob, delivery, "private", "act" + str(turn)),
            )

        add(0, 1, "chat_processing_start")
        add(1, 1, "turn_start")
        add(2, 1, "provider_start", "p", request_bytes=500)
        add(3, 1, "provider_response", "p")
        add(
            3,
            1,
            "model_phases",
            physical_attempt_count=1,
            prompt_tokens=100,
            cached_prompt_tokens=70,
            nested_seconds={"transport": 0.8},
        )
        add(4, 1, "tool_start", "t")
        add(5, 1, "provider_start", "p2")
        add(5, 1, "social_delivery", "t", 2)
        add(6, 1, "provider_response", "p2")
        add(6, 1, "social_delivery", "t", 3)
        add(7, 1, "social_delivery", "t", 1)
        add(8, 1, "tool_end", "t")
        add(8.1, 1, "social_delivery", "t2", 4)
        add(8.3, 1, "social_delivery", "t2", 4)
        add(9, 1, "turn_end", record_failures=0)
        add(10, 2, "turn_start")
        add(11, 2, "provider_start", "p")
        add(12, 2, "social_delivery", "t", 1)
        add(13, 2, "turn_end", record_failures=1)
        add(14, 3, "turn_start")
        add(15, 3, "turn_end", record_failures=0)
        db.commit()
    cmd = [
        sys.executable,
        str(Path(__file__).with_name("trace.py")),
        str(path),
        "--since",
        start.isoformat(),
    ]
    raw = subprocess.check_output(cmd, text=True)
    assert "private" not in raw
    result = json.loads(raw)
    a, b, c = result["turns"]
    assert a["entry"] == "chat" and a["to_delivery_ms"] == 6000
    assert (a["deliveries"], a["last_delivery_ms"], a["turn_end_ms"]) == (2, 7100, 8000)
    assert b["deliveries"] == 1 and b["last_delivery_ms"] is None
    assert c["deliveries"] == 0 and c["last_delivery_ms"] is None
    assert (a["provider_ms"], a["tool_only_ms"], a["outside_ms"]) == (2000, 2000, 2000)
    assert a["requests"][0]["cached"] == 70 and a["requests"][0]["transport_ms"] == 800
    assert b["entry"] == "activation" and b["unpaired"] == 1 and b["outside_ms"] is None
    assert c["to_delivery_ms"] is None and c["outside_ms"] is None
    assert all(x["work"] == a["work"] for x in (b, c))
    tail = json.loads(subprocess.check_output([*cmd, "--limit", "3"]))
    assert tail["truncated"] and len(tail["turns"]) == 1
    return result


if __name__ == "__main__":
    with TemporaryDirectory() as tmp:
        print(json.dumps(replay(Path(tmp) / "sample.db"), indent=2))
