"""Cross a mixed response retry with a fixed tool description change.

Failure cases identified before writing the probe:
* A different entry route, response order or interruption point makes the
  earlier mixed-batch baseline inapplicable. Inspect actual same-contract runs.
* The early search was never dispatched, or lost its file, or a late start
  retroactively claims its result. The owned search is a matched control.
* The queued Work lacks its original response, the tail ran before the fault,
  or an ostensibly different contract in fact has the same digest.
* Recovery repeats a search with another owner, or calls neither the original
  search nor the undispatched tail but reports both as never dispatched.
* The model receives an incorrect audit, loses the original search result, or
  completes the Work despite an outstanding tail. Compare dispatch, receipts,
  final state, tool budget and model-visible evidence separately.

Synthetic private and directly mentioned group turns. Use the prior batch
probe's specifications and tools. A real processor and WorkScheduler operate
on temporary SQLite and local files. A scripted model returns an ordinary final
at its second request irrespective of the evidence it receives. Search is
in-memory. This is a pre-tail transient error, not a process or billing test.
No live service, genuine search query, user data or external delivery.

From the repository root with the development environment active:
probe=docs/architecture/experiments/work-review-2026-12-12/cross_contract_probe.py
python -B -m pytest -q -p tests.conftest -p no:cacheprovider "$probe"
Set RECORD_CROSS_CONTRACT=1 to replace cross_contract.json. Otherwise compare it.
"""

import json
import os
import runpy
import shutil
from dataclasses import replace
from itertools import product
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import select
from tests.conftest import MemorySender
from tests.unit.test_history_dispatch_ownership import retry_due_now
from tests.unit.test_work_owner_recovery import original_scheduler

from yuki.capabilities.invocation import direct_operation_id
from yuki.llm.base import LLMUnavailableError
from yuki.persistence.database import Database
from yuki.persistence.models import ToolArtifactModel
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_journal import WorkJournal
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import effects, journal, work
from yuki.tool_results.artifacts import ToolArtifactRepository
from yuki.web.models import WebMode

OUTPUT = Path(__file__).with_name("cross_contract.json")
BASE = OUTPUT.parent.parent / "work-rewrite-2026-12-12"
legacy = SimpleNamespace(**runpy.run_path(str(BASE / "batch_e2e.py")))
scene = legacy.scene


class RecordedSearch(legacy.LocalSearch):
    """Capture each real dispatch, including repeat reads of the same query."""

    def __init__(self, db):
        super().__init__(db)
        self.calls = []

    async def search(self, request):
        self.observations = {}
        result = await super().search(request)
        name = request.query
        self.calls.append((self.invocations[name], self.observations[name]["active_work"]))
        marker = f"{legacy.marker(name)}-{len(self.calls)}"
        return replace(result, sources=(replace(result.sources[0], relevant_content=marker),))


async def observe(db, folder, inbound, spec, patch, *, changed):
    script = iter([legacy.batch(spec)])
    provider = scene.ScriptedProvider(lambda _: next(script, "finished"))
    env, harness, chat, _ = await scene._private_scene(
        db, folder, provider, web_mode=WebMode.TAVILY
    )
    root = folder / "originals"
    chat._tool_artifacts = ToolArtifactRepository(db, root, retention_seconds=600)
    web = RecordedSearch(db)
    legacy.observe_searches(patch, web.invocations)
    chat._tools._web_provider = web
    coordinator = chat.runtime.runner._tool_coordinator
    execute = coordinator.execute_batch
    armed = True

    async def interrupt(steps, *args, **kwargs):
        nonlocal armed
        if armed and any(step.id == "tail" for step in steps):
            armed = False
            raise LLMUnavailableError("synthetic transient interruption before tail")
        return await execute(steps, *args, **kwargs)

    patch.setattr(coordinator, "execute_batch", interrupt)
    result = await harness.processor.handle(
        inbound(env, "fixture request", "retry"), MemorySender()
    )
    assert result.handled and not armed and len(provider.requests) == 1
    ((first, owned),) = web.calls
    (before,) = await scene._rows(db, journal)
    (owner,) = await scene._rows(db, work)
    assert before["phase"] == "response" and owner["state"] == "queued"
    repo = WorkRepository(db)
    saved = await WorkJournal(repo).objects.hydrate(json.loads(before["payload_json"]))
    assert [item["id"] for item in saved["pending"]] == spec.split()
    labels = {
        direct_operation_id(before["chain_id"], saved["metadata"]["sequence"], name): name
        for name in spec.split()
    }
    assert labels[first.operation_id] == "search"
    prior = sorted(labels[row["effect_key"]] for row in await scene._rows(db, effects))
    assert ("search" in prior) == owned and "tail" not in prior
    async with db.read_session() as reader:
        file = (
            await reader.scalars(
                select(ToolArtifactModel).where(ToolArtifactModel.tool_name == "web_search")
            )
        ).one()
        assert bool(file.work_id) == owned
        original = legacy.marker("search") + "-1"
        assert original in (root / file.relative_path).read_text(encoding="utf-8")

    if changed:
        contract = chat.runtime.runner.main_contract
        definitions = contract.definitions

        async def revised_declaration():
            return tuple(
                replace(t, description=t.description + " Synthetic description change.")
                if t.name == "manage_task"
                else t
                for t in await definitions()
            )

        patch.setattr(contract, "definitions", revised_declaration)
    await retry_due_now(db)
    await original_scheduler(repo, env, harness, chat).drain_once()
    (after,) = await scene._rows(db, journal)
    (budget,) = await scene._rows(db, budgets)
    final = await repo.get(owner["id"])
    assert (before["contract"] != after["contract"]) == changed
    assert final["model_requests"] == budget["models"] == len(provider.requests) == 2
    assert final["tool_calls"] == budget["tools"]
    visible = scene._plain(provider.entered[-1])
    audit = {}
    if changed:
        block = next(
            m.content
            for m in provider.entered[-1].messages
            if m.content and "旧模型链未配对调用" in m.content
        )
        items = json.loads(block.strip().split("\n", 1)[1])
        assert all(i["replay_forbidden"] for i in items)
        audit = {labels[i["effect_key"]]: i["status"] for i in items}
        assert set(audit) == set(spec.split())
    return {
        "effects_before_retry": prior,
        "dispatch_order": [
            {"name": labels[ident.operation_id], "owned": active} for ident, active in web.calls
        ],
        "audit_by_original_operation": audit,
        "original_file_has_work": owned,
        "first_result_visible": original in visible,
        "second_result_visible": legacy.marker("search") + "-2" in visible,
        "final_state": final["state"],
        "root_models": budget["models"],
        "root_tools": budget["tools"],
    }


async def test_cross_contract(tmp_path, _database_template, monkeypatch):
    baseline = json.loads((BASE / "batch.json").read_text(encoding="utf-8"))["cases"]
    results = {}
    channels = {"private": scene._private, "group": scene._group}
    for channel, spec, changed in product(channels, legacy.RETRIES, (False, True)):
        folder = tmp_path / f"{channel}-{spec}-{changed}"
        folder.mkdir()
        path = folder / "test.db"
        shutil.copyfile(_database_template, path)
        db = Database(f"sqlite+aiosqlite:///{path}")
        try:
            with monkeypatch.context() as patch:
                facts = await observe(db, folder, channels[channel], spec, patch, changed=changed)
        finally:
            await db.close()
        prior = baseline[channel][f"retry: {spec}"]
        assert facts["effects_before_retry"] == prior["before_retry"]["effects"]
        if not changed:
            assert all(value == prior[key] for key, value in facts.items() if key in prior)
        cases = results.setdefault(channel, {}).setdefault(spec, {})
        cases["changed" if changed else "same"] = facts
    document = {
        "scope": "Synthetic pre-tail retry, scripted final, in-memory search",
        "change": "Append one sentence to manage_task description only at recovery",
        "cases": results,
    }
    encoded = json.dumps(document, indent=2, sort_keys=True) + "\n"
    if os.environ.get("RECORD_CROSS_CONTRACT") == "1":
        OUTPUT.write_text(encoded, encoding="utf-8")
    assert OUTPUT.read_text(encoding="utf-8") == encoded
