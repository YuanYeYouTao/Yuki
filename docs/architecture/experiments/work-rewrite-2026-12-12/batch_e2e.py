"""Observe the effect of the position of manage_task(start) in a Main tool batch.

Failures and alternative explanations to check before interpreting results:

* Private and direct group turns silently take different ownership routes, or
  a Host admission and the model's start create competing Works for one event.
* [search, start], [start, search] and [search, start, search] hide a change of
  owner inside one response. Separate requests and a standalone search show
  whether the order or just the presence of a start matters.
* The recorded invocation owner, active Work and committed effect disagree at
  dispatch. The same lookup runs twice, never runs or loses its actual result.
* The file exists without a Work receipt, or late admission retroactively
  claims the file, the first tool call or an earlier response.
* A pre-admission model request vanishes from the Work or root budget, or a
  call outside the Work is charged twice. A refused late start looks successful.
* A retry between the response checkpoint and tail dispatch loses or repeats
  the earlier lookup, changes its operation ID, buys the same model response
  twice, or strands the Work. A matching owned lookup acts as the control.

Synthetic QQ private and mentioned group turns. Real processor, message source,
Main, admission, tool coordinator, Work journal, effects, budgets and files.
Scripted model and in-memory search provider. The backend observer delegates to
the original method. Retry cases inject a transient error before the final
lookup and wait for real scheduler eligibility. No external services, user
data, gateway sends or power-loss simulation. Only fixture Work state changes.
Paid counts mean runtime reservations for scripted
requests, not a bill. The JSON records current behavior, not a required design.

From the repository root with the project environment active:
probe=docs/architecture/experiments/work-rewrite-2026-12-12/batch_e2e.py
PYTHONPATH=.:src python -B -m pytest -p tests.conftest -q "$probe"
Set WRITE_BATCH=1 to regenerate batch.json.
"""

import asyncio
import json
import os
import shutil
import time
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import select
from tests import conftest
from tests.integration import test_execution_continuity_e2e as scene
from tests.support.runtime_execution import make_work_resumer

from yuki.domain.messages import ChatResponse
from yuki.llm.base import LLMUnavailableError
from yuki.persistence.database import Database
from yuki.persistence.models import ToolArtifactModel
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_recovery_schema import recovery
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_scheduler import WorkScheduler
from yuki.runtime.work_schema_v1 import effects, journal, work
from yuki.services.main_agent_backend import MainAgentBackend
from yuki.tool_results.artifacts import ToolArtifactRepository
from yuki.web.models import WebMode, WebSearchResponse, WebSearchSource

OUTPUT = Path(__file__).with_name("batch.json")
# Space separates calls within one paid model response, slash separates responses.
CASES = (
    "search",
    "search start",
    "start search",
    "search start tail",
    "search/start",
    "start/search",
)
START = {"action": "start", "goal": "fixture lookup"}
RETRIES = ("search start tail", "start search update tail")


def batch(spec):
    calls = []
    for name in spec.split():
        if name == "start":
            action, args = "manage_task", START
        elif name == "update":
            action, args = "manage_task", {"action": "update", "goal": "fixture follow-up"}
        else:
            action, args = "web_search", {"query": name}
        calls.extend(scene._call(action, args, name).tool_calls)
    return ChatResponse("", 0, tool_calls=tuple(calls))


def marker(name):
    return f"FIXTURE-{name}-RESULT"


class LocalSearch:
    def __init__(self, db):
        self.db = db
        self.invocations = {}
        self.observations = {}

    async def search(self, request):
        name = request.query
        assert name not in self.observations
        identity = self.invocations[name]
        control = current_work_control.get()
        current = control.current
        current_id = current["id"] if current else None
        assert bool(current_id) == (identity.owner_execution_id == current_id)
        committed = await scene._rows(
            self.db, effects, effects.c.effect_key == identity.operation_id
        )
        assert bool(committed) == bool(current_id)
        if committed:
            metadata = json.loads(committed[0]["receipt_json"])["invocation"]
            assert metadata["owner_execution_id"] == current_id and metadata["dispatch_started"]
        rows = await scene._rows(self.db, journal)
        usage = await scene._rows(self.db, budgets)
        assert len(rows) == len(usage) == int(bool(current_id))
        pending = []
        if rows:
            manifest = json.loads(rows[0]["payload_json"])
            pending = (await control.session.journal.objects.hydrate(manifest))["pending"]
        self.observations[name] = {
            "request_sequence": identity.request_sequence,
            "active_work": bool(current_id),
            "invocation_owner_is_work": identity.owner_execution_id == current_id,
            "requests_started": control.requests_started,
            "work_effect": committed[0]["state"] if committed else None,
            "root_models": usage[0]["models"] if usage else None,
            "root_tools": usage[0]["tools"] if usage else None,
            "journal": rows[0]["phase"] if rows else None,
            "journal_pending": [item["id"] for item in pending],
        }
        source = WebSearchSource(
            name, "fixture", "https://example.com/" + name, "example.com", "", marker(name)
        )
        return WebSearchResponse(name, (source,), None, 0)


async def summarize(db, original_files, provider, web, spec):
    rows = await scene._rows(db, work)
    roots = await scene._rows(db, budgets)
    assert len(rows) == len(roots) <= 1
    owner = rows[0] if rows else None
    if owner:
        assert owner["state"] == "completed" and roots[0]["root_id"] == owner["id"]
        assert owner["model_requests"] == roots[0]["models"] == len(provider.requests)
        assert owner["tool_calls"] == roots[0]["tools"]
    results = {}
    for request in provider.entered:
        results.update(scene._tool_results(request))
    calls = spec.replace("/", " ").split()
    lookups = [call for call in calls if call != "start"]
    assert set(lookups) == set(web.invocations) == set(web.observations)
    assert set(results) == set(calls)
    async with db.read_session() as reader:
        files = list(
            await reader.scalars(
                select(ToolArtifactModel).where(ToolArtifactModel.tool_name == "web_search")
            )
        )
    assert len(files) == len(lookups)
    effects_by_call = {}
    for row in await scene._rows(db, effects):
        receipt = json.loads(row["receipt_json"])
        meta = receipt["invocation"]
        assert row["work_id"] == meta["owner_execution_id"] == owner["id"]
        effects_by_call[meta["provider_call_id"]] = row
    after = {}
    for name in lookups:
        identity = web.invocations[name]
        file = next(
            item
            for item in files
            if marker(name) in (original_files / item.relative_path).read_text(encoding="utf-8")
        )
        received = results[name]["sources"][0]["relevant_content"]
        assert received == marker(name)
        recorded = effects_by_call.get(name)
        is_owned = owner is not None and identity.owner_execution_id == owner["id"]
        assert is_owned == bool(recorded) == bool(file.work_id)
        if recorded:
            assert file.work_id == owner["id"]
            assert file.effect_key == identity.operation_id == recorded["effect_key"]
            assert marker(name) in recorded["receipt_json"]
        after[name] = {
            "result_seen_by_model": received,
            "file_with_original": True,
            "file_has_work": bool(file.work_id),
            "work_effect": recorded["state"] if recorded else None,
        }
    start = results.get("start", {})
    if "start" in calls and not start.get("error"):
        assert start["id"] == owner["id"]
    return {
        "dispatch": web.observations,
        "final": {
            "start_result": start.get("error", start.get("status")),
            "work_state": owner["state"] if owner else None,
            "host_admitted": bool(
                owner and json.loads(owner["checkpoint_json"]).get("admission") == "host_execution"
            ),
            "searches": after,
            "work_effects": {name: row["state"] for name, row in effects_by_call.items()},
            "model_requests": len(provider.requests),
            "work_model_requests": owner["model_requests"] if owner else None,
            "work_tool_calls": owner["tool_calls"] if owner else None,
            "root_models": roots[0]["models"] if roots else None,
            "root_tools": roots[0]["tools"] if roots else None,
        },
    }


def observe_searches(patch, invocations):
    execute = MainAgentBackend.execute_call

    async def observe(backend, invocation):
        if invocation.call.function.name == "web_search":
            invocations[invocation.call.id] = invocation.identity
        return await execute(backend, invocation)

    patch.setattr(MainAgentBackend, "execute_call", observe)


async def run(db, directory, inbound, spec, patch):
    web = LocalSearch(db)
    observe_searches(patch, web.invocations)
    script = iter(batch(part) for part in spec.split("/"))
    provider = scene.ScriptedProvider(lambda _: next(script, "finished"))
    env, harness, chat, _ = await scene._private_scene(
        db, directory, provider, web_mode=WebMode.TAVILY
    )
    root = directory / "originals"
    chat._tool_artifacts = ToolArtifactRepository(db, root, retention_seconds=600)
    chat._tools._web_provider = web
    result = await harness.processor.handle(
        inbound(env, "fixture request", "batch"), conftest.MemorySender()
    )
    assert result.reason == "chat" and len(provider.requests) == len(spec.split("/")) + 1, result
    return await summarize(db, root, provider, web, spec)


async def retry(db, directory, inbound, spec, patch):
    script = iter([batch(spec)])
    provider = scene.ScriptedProvider(lambda _: next(script, "finished"))
    env, harness, chat, settings = await scene._private_scene(
        db, directory, provider, web_mode=WebMode.TAVILY
    )
    chat._tool_artifacts = ToolArtifactRepository(
        db, directory / "originals", retention_seconds=600
    )
    calls = []
    identities = []
    invocations = {}
    observe_searches(patch, invocations)

    async def search(request):
        name = request.query
        control = current_work_control.get()
        identity = invocations[name]
        assert identity.operation_id == control.session.call_key(name)
        if control.current:
            assert identity.owner_execution_id == control.current["id"]
        calls.append({"name": name, "owned": control.current is not None})
        if name == "search":
            identities.append(identity)
        result = f"{marker(name)}-{len(calls)}"
        source = WebSearchSource(
            name, "fixture", "https://example.com/" + name, "example.com", "", result
        )
        return WebSearchResponse(name, (source,), None, 0)

    chat._tools._web_provider = SimpleNamespace(search=search)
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
        inbound(env, "fixture request", "retry"), conftest.MemorySender()
    )
    assert not armed and result.handled, result
    (before,) = await scene._rows(db, work)
    (saved,) = await scene._rows(db, journal)
    (pending,) = await scene._rows(db, recovery)
    assert before["state"] == "queued" and saved["phase"] == "response"
    prior = [
        json.loads(row["receipt_json"])["invocation"]["provider_call_id"]
        for row in await scene._rows(db, effects)
    ]
    assert len(calls) == 1 and len(provider.requests) == 1
    repo = WorkRepository(db)
    resumer = make_work_resumer(
        repo,
        ledger=harness.ledger,
        scopes=chat._conversation_scopes,
        turns=chat._turn_coordinator,
        router=env.router,
        config=chat._runtime_config,
        generate_self=chat.generate_self_initiative,
        generate_wakeup=chat.generate_main_agent_wakeup,
        bindings=chat.runtime.bindings,
        concurrency=chat._concurrency,
        settings=settings,
    )
    scheduler = WorkScheduler(repo, resumer.resume, chat_admission_enabled=True)
    await asyncio.sleep(max(0, pending["not_before"] - time.time()))
    await scheduler.drain_once()
    after = await repo.get(before["id"])
    assert after["state"] == "completed", (after["state"], after["reason"], calls)
    assert len(provider.requests) == after["model_requests"] == 2
    (budget,) = await scene._rows(db, budgets)
    (final_effect,) = await scene._rows(
        db, effects, effects.c.effect_key == identities[-1].operation_id
    )
    assert final_effect["work_id"] == after["id"]
    visible = scene._plain(provider.entered[-1])
    return {
        "before_retry": {
            "state": before["state"],
            "journal": saved["phase"],
            "effects": sorted(prior),
        },
        "processor_reason": result.reason,
        "dispatch_order": calls,
        "search_same_operation_key_if_repeated": (
            identities[0].operation_id == identities[-1].operation_id
            if len(identities) > 1
            else None
        ),
        "search_owner_changed": identities[0].owner_execution_id
        != identities[-1].owner_execution_id,
        "first_result_in_final_effect": marker("search") + "-1" in final_effect["receipt_json"],
        "second_result_in_final_effect": marker("search") + "-2" in final_effect["receipt_json"],
        "first_result_visible": marker("search") + "-1" in visible,
        "second_result_visible": marker("search") + "-2" in visible,
        "final_state": after["state"],
        "root_models": budget["models"],
        "root_tools": budget["tools"],
    }


async def test_order(tmp_path, _database_template, monkeypatch):
    facts = {}
    for label, inbound in (("private", scene._private), ("group", scene._group)):
        cases = {}
        for index, spec in enumerate((*CASES, *RETRIES)):
            directory = tmp_path / f"{label}-{index}"
            directory.mkdir()
            path = directory / "test.db"
            shutil.copyfile(_database_template, path)
            db = Database(f"sqlite+aiosqlite:///{path}")
            try:
                with monkeypatch.context() as patch:
                    if index < len(CASES):
                        cases[spec] = await run(db, directory, inbound, spec, patch)
                    else:
                        cases["retry: " + spec] = await retry(db, directory, inbound, spec, patch)
            finally:
                await db.close()
        facts[label] = cases
    rendered = (
        json.dumps(
            {
                "notation": (
                    "Spaces separate calls in one model response. Slash separates responses. "
                    "Search and tail are distinct web_search calls. Each case ends "
                    "with a final model response."
                ),
                "cases": facts,
            },
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
        )
        + "\n"
    )
    if os.environ.get("WRITE_BATCH") == "1":
        OUTPUT.write_text(rendered, encoding="utf-8")
    assert OUTPUT.read_text(encoding="utf-8") == rendered
