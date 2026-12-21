"""Offline WorkSession recovery baseline for a saved legacy read-only alias.

Failure cases identified before writing the probe:
* The original read never settles, has another owner, is missing its signature,
  or its short or hashed operation key cannot be found in the saved response.
* A supposed alias is a fresh read, points to the wrong call, or does not
  survive saving and reading the Work journal.
* Recovery of an unchanged contract loses the alias result, exposes a pending
  call for dispatch or silently switches to the wrong receipt.
* With only the contract changed, recovery rejects an intact old alias using
  the new chain or sequence, misses the original receipt or treats a settled
  read as permission to dispatch. A direct pending read is the control.
* Either restore rewrites the old effect, repeats the handler or changes output
  when fixture UUIDs and timestamps change.

Synthetic SQLite fixture following tests/integration/test_new_call_read_facts.py.
Real tool admission, receipt, journal and WorkSession restore. The read handler
is a stub. Only the contract string changes. No live model, billing, deployment,
process restart, real data or measurement of how many old aliases exist.

Run from the repository root with the development environment:
probe=docs/architecture/experiments/work-rewrite-2026-12-12/contract_probe.py
python -B -m pytest -q -p tests.conftest "$probe"
Set RECORD_CONTRACT_PROBE=1 to replace contract.json. Otherwise compare it.
"""

import json
import os
import shutil
from itertools import product
from pathlib import Path
from unittest.mock import AsyncMock

from sqlalchemy import select
from tests.support.work_session import WorkSession, invoke_tool
from tests.unit.test_work_journal_source_retry import _saved, _session

from yuki.domain.messages import ChatMessage, ToolCall, ToolFunction
from yuki.persistence.database import Database
from yuki.runtime.effect_outcomes import readonly_call_signature
from yuki.runtime.work_journal import JournalUnavailable
from yuki.runtime.work_schema_v1 import effects
from yuki.services.turn_transcript import TurnTranscript

ARTIFACT = Path(__file__).with_name("contract.json")


async def effect(db):
    async with db.read_session() as reader:
        return (await reader.execute(select(effects))).mappings().one()


async def observe(db, *, hashed, alias, changed):
    control, session, _, _ = await _session(db)
    function = ToolFunction("read_fixture", '{"query":"same"}')
    original = ToolCall("original-read" + ("x" * 256 if hashed else ""), function)
    key = session.call_key(original.id)
    assert key.startswith("invocation:v1:") == hashed
    session.transcript.append(ChatMessage("assistant", "", tool_calls=(original,)))
    await session.save("response", (original,))
    read = AsyncMock(return_value='{"ok":true,"data":{"original":"paid fact"}}')
    result = await invoke_tool(session, original, read, side_effecting=False)
    pending = original
    if alias:
        session.transcript.append_result(original.id, result)
        await session.save("paired")
        session.sequence += 1
        pending = ToolCall("old-saved-alias", function)
        session.transcript.append(ChatMessage("assistant", "", tool_calls=(pending,)))
        session.pending_readonly_keys[pending.id] = key
        await session.save("response", (pending,))

    before = await effect(db)
    assert before["state"] == "accepted" and before["work_id"] == control.current["id"]
    assert before["effect_key"] == key
    receipt = json.loads(before["receipt_json"])
    assert receipt["result"] == result
    assert receipt["outcome"]["readonly_call_signature"] == readonly_call_signature(
        function.name, function.arguments
    )
    saved = await _saved(db, control)
    assert saved["phase"] == "response" and saved["contract"] == session.contract
    restored = WorkSession(control, "changed-contract" if changed else session.contract)
    control.session = restored
    snapshot = await restored.journal.load(
        control.lease, control.current["id"], restored.contract, source_control=control
    )
    if changed:
        assert snapshot.reason == "contract_changed"
        assert snapshot.previous_chain == saved["chain_id"]
        assert snapshot.pending_sequence == session.sequence
        (entry,) = snapshot.pending_calls
    else:
        (entry,) = json.loads(snapshot.record["payload_json"])["pending"]
    assert entry["id"] == pending.id
    assert entry.get("readonly_result_key") == (key if alias else None)

    initial = TurnTranscript((ChatMessage("user", "original task"),))
    assert initial.chain_id != saved["chain_id"]
    try:
        transcript = await restored.restore(initial)
    except JournalUnavailable as exc:
        if str(exc) != "work_readonly_reuse_corrupt":
            raise
        outcome = str(exc)
    else:
        assert not restored.pending
        messages = [m.content for m in transcript.entries() if isinstance(m, ChatMessage)]
        if changed:
            audit = next(s for s in messages if s and "旧模型链未配对调用" in s)
            (item,) = json.loads(audit.split("\n", 1)[1])
            assert item["effect_key"] == key and item["replay_forbidden"]
            outcome = f"audit_{item['status']}"
        else:
            seen = next(s for s in messages if s and "work_unobserved_tool_round" in s)
            (item,) = json.loads(seen)["calls"]
            assert item["call_id"] == pending.id and item["result"] == result
            outcome = "paired_original_result"
    assert await effect(db) == before
    read.assert_awaited_once()
    return outcome


async def test_contract_probe(tmp_path, _database_template):
    results = {}
    for form, mode, contract in product(
        ("short", "hashed"), ("direct", "legacy_alias"), ("same", "changed")
    ):
        path = tmp_path / f"{form}-{mode}-{contract}.db"
        shutil.copyfile(_database_template, path)
        db = Database(f"sqlite+aiosqlite:///{path}")
        try:
            results.setdefault(f"{form}_{mode}", {})[contract] = await observe(
                db,
                hashed=form == "hashed",
                alias=mode == "legacy_alias",
                changed=contract == "changed",
            )
        finally:
            await db.close()
    data = {
        "scope": "Synthetic WorkSession restore with one accepted, unchanged read receipt per case",
        "handler_calls_per_fixture_including_setup": 1,
        "results": results,
    }
    encoded = json.dumps(data, sort_keys=True, indent=2) + "\n"
    if os.environ.get("RECORD_CONTRACT_PROBE") == "1":
        ARTIFACT.write_text(encoded, encoding="utf-8")
    assert ARTIFACT.read_text(encoding="utf-8") == encoded
