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
Verify one admission and two distinct lookups on both sides of a control barrier.
"""

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests import conftest
from tests.integration import test_execution_continuity_e2e as scene
from tests.support.runtime_execution import make_work_resumer

from yuki.domain.messages import ChatResponse
from yuki.llm.base import LLMUnavailableError
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_recovery_schema import recovery
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_scheduler import WorkScheduler
from yuki.runtime.work_schema_v1 import effects, journal, work
from yuki.services.main_agent_backend import MainAgentBackend
from yuki.tool_results.artifacts import ToolArtifactRepository
from yuki.web.models import WebMode, WebSearchResponse, WebSearchSource

OUTPUT = Path("test-results/work-rewrite/batch-admission.json")


def save(facts):
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(facts, indent=2, sort_keys=True) + "\n", encoding="utf-8")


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


def observe_searches(patch, invocations):
    execute = MainAgentBackend.execute_call

    async def observe(backend, invocation):
        if invocation.call.function.name == "web_search":
            invocations[invocation.call.id] = invocation.identity
        return await execute(backend, invocation)

    patch.setattr(MainAgentBackend, "execute_call", observe)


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
        "first_result_in_final_effect": marker("search") + "-1" in final_effect["receipt_json"],
        "second_result_in_final_effect": marker("search") + "-2" in final_effect["receipt_json"],
        "first_result_visible": marker("search") + "-1" in visible,
        "second_result_visible": marker("search") + "-2" in visible,
        "final_state": after["state"],
        "root_models": budget["models"],
        "root_tools": budget["tools"],
    }


@pytest.fixture(scope="module")
def results():
    facts = {}
    yield facts
    save(facts)


@pytest.mark.parametrize("spec", RETRIES)
@pytest.mark.parametrize("scope", ["group", "private"])
async def test_mixed_batch(database, tmp_path, monkeypatch, results, scope, spec):
    inbound = scene._group if scope == "group" else scene._private
    facts = await retry(database, tmp_path, inbound, spec, monkeypatch)
    results[f"{scope}/{spec}"] = facts
    assert facts["dispatch_order"] == [{"name": name, "owned": True} for name in ("search", "tail")]
    assert facts["root_models"] == facts["root_tools"] == 2
    assert facts["first_result_in_final_effect"] and facts["first_result_visible"]
