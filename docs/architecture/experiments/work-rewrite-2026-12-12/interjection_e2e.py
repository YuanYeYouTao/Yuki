"""Observe I01-I03 in the rewrite brief. This is an old-build baseline only.

Failure cases before implementation:
* Queued inbound text disappears, is seen twice as new work, or steals another
  action. An in-flight decision executes a stale write after the new message.
* A correction cannot finish A, or an unrelated answer/discretionary final
  closes A despite producing no report. Check both sends and current state.
* Starting B with a later aside C selects C's event, reports success without a
  new root, loses the old plan, or receives a different result on a clean run.
* The ledger, source, tool owner and returned state disagree. No synthetic UUID,
  clock, local directory or other private information should enter the comparison.

Synthetic private QQ via the real processor, Work, model loop and SQLite.
Scripted responses and fake gateway. Stop after A yields. No real edits, models,
dispatch to a physical device, actual restart or independent scheduler. The mock
plans differ according to the chosen case. This does not test language quality.
Run with pytest -p tests.conftest. Set RECORD_INTERJECTION=1 to replace baseline.
"""

import asyncio
import json
import os
import shutil
from pathlib import Path

from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene

from yuki.persistence.database import Database
from yuki.runtime.work_schema_v1 import effects, inputs, work

ARTIFACT = Path(__file__).with_name("interjection.json")
MESSAGES = {
    "A": "Collect data for report A and deliver it.",
    "correction": "Change of plan. Just confirm you stopped. No report needed.",
    "aside": "Only tell me the sum of two and three. Keep working on A.",
    "B": "Also open a separate assignment to investigate installer B.",
    "C": "Unrelated aside C. I am getting coffee.",
}
CASES = {
    "correction": ["correction"],
    "aside": ["aside"],
    "B": ["B"],
    "B_then_C": ["B", "C"],
}


async def observe(database, tmp_path, case):
    def respond(_request):
        number = len(provider.requests)
        if number == 1:
            return scene._call("manage_task", {"action": "start", "goal": MESSAGES["A"]}, "A")
        if number == 2:
            return scene._call("set_short_note", {"slot": 1, "text": "stale"}, "stale")
        if number == 3 and "B" in CASES[case]:
            return scene._call("manage_task", {"action": "start", "goal": "Investigate B"}, "B")
        if number == 3:
            text = "5" if case == "aside" else "Stopped"
            return scene._call("send", {"text": text}, "answer")
        return ""

    provider = scene.ScriptedProvider(respond, pauses=(2,))
    env, harness, _, _ = await scene._private_scene(database, tmp_path, provider)

    async def send(label):
        item = scene._private(env, MESSAGES[label], label)
        return await harness.processor.handle(item, MemorySender())

    first = asyncio.create_task(send("A"))
    await provider.wait(2)
    admissions = []
    try:
        for label in CASES[case]:
            admissions.append((await asyncio.wait_for(send(label), 10)).reason)
    finally:
        provider.release[2].set()
        await asyncio.wait_for(first, 10)

    rows = await scene._rows(database, work)
    events = {await scene._event_id(database, k): k for k in ["A", *CASES[case]]}
    assert len(events) == 1 + len(CASES[case])
    labels = {r["id"]: {"Investigate B": "B", MESSAGES["A"]: "A"}[r["goal"]] for r in rows}
    assert len(set(labels.values())) == len(rows)
    roots = {
        labels[row["id"]]: {
            "state": row["state"],
            "requests": row["model_requests"],
            "trigger": events[json.loads(row["source_json"])["trigger_event_id"]],
        }
        for row in rows
    }
    request = provider.entered[2]
    refusal = scene._tool_results(request)["stale"]
    assert refusal["executed"] is False and refusal["error"] == "new_input_before_execution"
    notes = await scene._rows(database, inputs, inputs.c.kind == "message")
    ledger = await scene._rows(database, effects)
    return {
        "admissions": admissions,
        "model_saw": [k for k in CASES[case] if MESSAGES[k] in scene._plain(request)],
        "stale_write": refusal["error"],
        "roots": roots,
        "owners_at_request_start": [labels.get(key) for key in provider.ownership],
        "message_rows": sorted(
            [events[n["event_id"]], labels.get(n["work_id"]), n["state"]] for n in notes
        ),
        "sends": len(scene._private_sends(env)),
        "send_effect_owners": sorted(
            labels[r["work_id"]]
            for r in ledger
            if json.loads(r["receipt_json"]).get("invocation", {}).get("tool_id") == "send"
        ),
    }


async def test_interjection(tmp_path, _database_template):
    results = {}
    for case in CASES:
        folder = tmp_path / case
        folder.mkdir()
        path = folder / "test.db"
        shutil.copyfile(_database_template, path)
        db = Database(f"sqlite+aiosqlite:///{path}")
        try:
            results[case] = await observe(db, folder, case)
        finally:
            await db.close()
    data = json.dumps(results, sort_keys=True, indent=2) + "\n"
    if os.environ.get("RECORD_INTERJECTION") == "1":
        ARTIFACT.write_text(data, encoding="utf-8")
    assert ARTIFACT.read_text(encoding="utf-8") == data
