"""Observe recovery after a dispatched Main response is lost during shutdown.

Failure cases identified before writing the probe:
* The fixture never sends the request, persists the answer, lacks the original
  execution checkpoint, or loses the request count during shutdown.
* The control silently changes its contract, or the modified description never
  reaches the real contract builder and the recovery path.
* In the absence of new input, the recovering scheduler sends a new request
  solely because a tool description changed. The old dispatched head is lost.
* A late business input does not reach a fresh chain exactly once. Recovery
  replays the lost answer, repeats a send, loses the execution checkpoint,
  uses a continuation from the old chain, or double-counts a model request.
* A compact request is mistaken for the recovered Main, or changing test UUIDs
  and clock values changes the artifact.

Reuse the lost-response integration scenario with a synthetic private chat,
real scheduler and SQLite, and an HTTP mock behind the Responses adapter.
Cancel the task after the mock answers but before the response is recorded.
Only change the published manage_task description at the scheduler restart.
This does not test a real binary upgrade, hard power loss, live billing, or
how frequently the problem occurs. No production traffic or credentials.

Run from the repository root with the development environment:
probe=docs/architecture/experiments/work-review-2026-12-12/recovery_probe.py
python -B -m pytest -q -p tests.conftest -p no:cacheprovider "$probe"
Set RECORD_RECOVERY_PROBE=1 to replace recovery.json. Otherwise compare it.
"""

import json
import os
import shutil
from dataclasses import replace
from itertools import product
from pathlib import Path

from sqlalchemy import select
from tests.integration import test_lost_response_work_material_e2e as scene

from yuki.persistence.database import Database
from yuki.runtime.work_schema_v1 import journal, work
from yuki.services.agent_runner import AgentRunner
from yuki.services.main_agent_contract import MainAgentContract
from yuki.social.db_models import SocialOperationModel

ARTIFACT = Path(__file__).with_name("recovery.json")
EDIT = " Synthetic description change."


async def social_receipts(db):
    async with db.read_session() as reader:
        return set(
            await reader.execute(select(SocialOperationModel.id, SocialOperationModel.status))
        )


async def observe(db, folder, patch, scenario, *, changed):
    retry_due_now = scene.retry_due_now
    definitions = MainAgentContract.definitions
    contract = AgentRunner.work_contract
    recovery_contracts = set()
    before = {}

    async def revised_declaration(self):
        tools = await definitions(self)
        assert any(tool.name == "manage_task" for tool in tools)
        return tuple(
            replace(tool, description=tool.description + EDIT)
            if tool.name == "manage_task"
            else tool
            for tool in tools
        )

    def record_contract(*args, **kwargs):
        digest = contract(*args, **kwargs)
        recovery_contracts.add(digest)
        return digest

    async def restart(database):
        # The integration scenario calls this after discarding pooled SQLite
        # connections and before its replacement scheduler reads the old journal.
        async with database.read_session() as reader:
            before["contract"] = await reader.scalar(select(journal.c.contract))
            before["count"] = await reader.scalar(select(work.c.model_requests))
        before["social"] = await social_receipts(database)
        if changed:
            patch.setattr(MainAgentContract, "definitions", revised_declaration)
        patch.setattr(AgentRunner, "work_contract", record_contract)
        await retry_due_now(database)

    patch.setattr(scene, "retry_due_now", restart)
    facts = await scene._run(db, folder, scenario)
    assert facts["after_shutdown"]["journal_phase"] == "dispatched"
    assert before["social"] and await social_receipts(db) == before["social"]
    assert len(recovery_contracts) == 1
    assert (before["contract"] not in recovery_contracts) == changed
    requests = facts["requests"]
    (lost,) = [r for r in requests if r["phase"] == "wake" and r["kind"] == "main"]
    assert lost["task_material"] == {"execution_checkpoint": scene.CHECKPOINT}
    final = facts["final"]
    assert final["model_requests"] == len(requests)
    assert before["count"] == facts["recovered_from"]
    recovered = requests[facts["recovered_from"] :]
    assert all(not r["lost_reply_mentions"] for r in recovered)
    mains = [r for r in recovered if r["kind"] == "main"]
    for item in mains:
        assert item["chain"] != lost["chain"] and not item["continuation"]
        assert item["task_material"] == lost["task_material"]
        assert item["late_input_mentions"] == int(scenario == "input")
    if scenario == "input":
        assert mains and facts["input_states"][-1] == "consumed"
    return {
        "recovery_requests": [r["kind"] for r in recovered],
        "work_meter_delta": final["model_requests"] - before["count"],
        "chain_reasons": [link["reason"] for link in final["chain_links"]],
        "late_input_mentions_per_main": [r["late_input_mentions"] for r in mains],
        "final_work": final["state"],
        "failure": final["failure_code"],
        "journal_head": final["journal_phase"],
    }


async def test_recovery_probe(tmp_path, _database_template, monkeypatch):
    data = {
        "scope": "Synthetic Responses HTTP mock and scheduler restart after dispatched Main",
        "change": "Append one sentence to manage_task description only at recovery",
        "social_receipts_changed": False,
        "cases": {},
    }
    for scenario, changed in product(("no_input", "input"), (False, True)):
        label = f"{scenario}_{'changed' if changed else 'same'}"
        folder = tmp_path / label
        folder.mkdir()
        path = folder / "test.db"
        shutil.copyfile(_database_template, path)
        db = Database(f"sqlite+aiosqlite:///{path}")
        try:
            with monkeypatch.context() as patch:
                data["cases"][label] = await observe(db, folder, patch, scenario, changed=changed)
        finally:
            await db.close()
    encoded = json.dumps(data, sort_keys=True, indent=2) + "\n"
    if os.environ.get("RECORD_RECOVERY_PROBE") == "1":
        ARTIFACT.write_text(encoded, encoding="utf-8")
    assert ARTIFACT.read_text(encoding="utf-8") == encoded
