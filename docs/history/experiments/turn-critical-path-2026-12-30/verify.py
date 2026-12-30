import json
import os
import sqlite3
import sys
from pathlib import Path

root = Path(sys.argv[1])
turns = json.load(sys.stdin)
calls = json.loads((root / "calls.json").read_text())
db = sqlite3.connect(f"file:{root}/yuki.sqlite3?mode=ro", uri=True)
samples = []
for i, turn in enumerate(turns, 1):
    entry, *answers = turn["rows"]
    mode = (i - 1) % 3
    assert len(answers) == (2 if mode else 1)
    [(observed, conversation, tid)] = db.execute(
        """
    SELECT unixepoch(c.observed_at,'subsec')*1000,c.canonical_conversation_id,t.turn_id
    FROM chat_events c JOIN execution_trace_entries t ON c.id=t.source_event_id
     AND t.conversation_id=c.canonical_conversation_id AND t.kind='turn_start'
    WHERE c.id=? AND c.direction='inbound'""",
        (entry["id"],),
    ).fetchall()
    [(ended,)] = db.execute(
        """
       SELECT unixepoch(created_at,'subsec')*1000 FROM execution_trace_entries
       WHERE turn_id=? AND conversation_id=? AND kind='turn_end'
    """,
        (tid, conversation),
    ).fetchall()
    links = db.execute(
        """
    SELECT t.delivered_event_id,unixepoch(t.created_at,'subsec')*1000
    FROM execution_trace_entries t JOIN social_operation_receipts o
      ON o.event_id=t.delivered_event_id AND o.status='succeeded'
    JOIN chat_events e ON e.id=o.event_id AND e.direction='outbound'
    WHERE t.kind='social_delivery' AND t.turn_id=? AND t.conversation_id=?
      AND e.canonical_conversation_id=t.conversation_id ORDER BY t.created_at,t.id
    """,
        (tid, conversation),
    ).fetchall()
    wanted = [int(a["id"]) for a in answers]
    assert [r[0] for r in links] == ([] if os.getenv("BEFORE") else wanted)
    rows = [
        db.execute(
            """
        SELECT o.event_id,unixepoch(o.updated_at,'subsec')*1000
        FROM social_operation_receipts o JOIN chat_events c ON c.id=o.event_id
        WHERE o.status='succeeded' AND o.event_id=? AND c.direction='outbound'
          AND o.source_conversation_id=? AND c.canonical_conversation_id=?
        """,
            (event_id, conversation, conversation),
        ).fetchone()
        for event_id in wanted
    ]
    assert [r[0] for r in rows] == wanted
    assert sum(k == i for k, p in calls) == mode
    samples.append(
        dict(
            mode=["direct", "search", "read"][mode],
            calls=mode,
            links=len(links),
            end=round(ended - observed, 1),
            first_link=round(links[0][1] - observed, 1) if links else None,
            click_to_observed=round(observed - turn["started"], 1),
            first=round(rows[0][1] - observed, 1),
            last=round(rows[-1][1] - observed, 1),
            answer_visible=round(answers[0]["at"] - observed, 1),
            all_visible=round(max(a["at"] for a in answers) - observed, 1),
        )
    )
print(json.dumps(samples, indent=2))
