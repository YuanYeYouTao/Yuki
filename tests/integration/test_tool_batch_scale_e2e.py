"""J/T. A paid response, including controls, is durable before its first dispatch.

Failure matrix before implementation:
* Pure reads accidentally start a Work. An existing Work loses its first control
  at T1/T2/T3, spends another model request or replays a dispatched query.
* A control barrier either republishes the same response for each sibling or
  drops the original pending calls, changes owner, order, declaration or bill.
* A later paid response with the same local id disappears. Failed explicit
  admission prevents the first real business operation from owning the response.
* T3 after a failed-target read, then a concurrent revision change: recovery
  cancels or resumes the wrong revision, loses the read at another interruption,
  or rejects an explicit reread or a new decision after the old batch settles.
* An invalid worker messages cursor overwrites or clears a previous successful
  observation before the page is readable, so only a cold retry rejects the write.
* A warm activation copies schemas for nobody, shares mutable declarations with
  the next activation or checks unrelated descriptors when looking up one tool.

See also mixed admission, contract cutover, plugin binding, Superuser abandonment,
work handoff, source races and the read cancellation suites. Synthetic private
messages and model, real processor, SQLite, activation, bindings and replay.
"""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import event, update
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_failed_work_abandon_storage_e2e import _failed_child, _resumed_elsewhere
from tests.unit.test_history_dispatch_ownership import retry_due_now
from tests.unit.test_work_owner_recovery import original_scheduler

from yuki.capabilities.catalog import UnifiedToolCatalog
from yuki.capabilities.provider import InProcessToolProvider
from yuki.domain.messages import ChatResponse
from yuki.llm.base import LLMInvalidRequestError, LLMUnavailableError
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_control import WorkControl
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import effects, journal, work
from yuki.services import main_agent_contract
from yuki.services.invocation_service import InvocationService


def save(name, **facts):
    directory = Path("test-results/scale/tools")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{name}.json").write_text(json.dumps(facts, indent=2) + "\n")


def batch(*names):
    calls = []
    for index, name in enumerate(names):
        tool, args = {
            "query": ("get_tasks", {}),
            "read": ("read_chat", {}),
            "start": ("manage_task", {"action": "start", "goal": "fixture"}),
            "invalid": ("manage_task", {"action": "resume", "id": "missing"}),
        }[name]
        calls.extend(scene._call(tool, args, f"id-{index}").tool_calls)
    return ChatResponse("", 0, tool_calls=tuple(calls))


@pytest.mark.parametrize(
    ("case", "prime", "names"),
    [
        ("unowned", False, ("query", "query")),
        ("active", True, ("query",) * 16),
        ("alternating", True, ("read", "query") * 8),
        ("admitted", False, ("query", "read", "query")),
        ("started", False, ("start", "query", "read", "query")),
        ("late", False, ("invalid", "read", "query")),
    ],
)
async def test_one_publication_for_a_paid_batch(database, tmp_path, case, prime, names):
    prefix = [batch("read")] if prime else []
    response = batch(*names)
    replies = iter([*prefix, response, "done"])
    provider = scene.ScriptedProvider(lambda _: next(replies))
    env, harness, _, _ = await scene._private_scene(database, tmp_path, provider)
    publications = []
    previous = None

    def observe(_conn, _cursor, _statement, _args, context, _many):
        nonlocal previous
        if not context.isinsert or context.compiled.statement.table.name != journal.name:
            return
        row = {k: context.compiled_parameters[0][k] for k in journal.c.keys() if k != "updated"}
        publications.append({"phase": row["phase"], "same": row == previous})
        previous = row

    engine = database.engine.sync_engine
    event.listen(engine, "after_cursor_execute", observe)
    try:
        result = await harness.processor.handle(scene._private(env, "query", case), MemorySender())
    finally:
        event.remove(engine, "after_cursor_execute", observe)
    assert result.reason == "chat" and len(provider.requests) == 2 + len(prefix)
    ordered = [m.tool_call_id for m in provider.requests[-1].messages if m.role == "tool"]
    assert ordered == [call.id for reply in [*prefix, response] for call in reply.tool_calls]
    owners = await scene._rows(database, work)
    receipts = await scene._rows(database, effects)
    save(case, publications=publications, paired=ordered, receipts=len(receipts))
    if case == "unowned":
        assert not owners and not publications and not receipts
        return
    (owner,) = owners
    (budget,) = await scene._rows(database, budgets)
    assert owner["state"] == "completed"
    assert budget["tools"] == names.count("read") + len(prefix)
    assert budget["models"] == len(provider.requests)
    assert len(receipts) == len(ordered) - names.count("invalid")
    assert all(r["work_id"] == owner["id"] for r in receipts)
    assert not any(row["same"] for row in publications if row["phase"] == "response")


@pytest.mark.parametrize("stage", ["T1", "T2", "T3"])
async def test_paid_control_prefix_recovers_before_pairing(database, tmp_path, monkeypatch, stage):
    replies = iter([batch("read"), batch("query", "query", "read")])
    provider = scene.ScriptedProvider(lambda _: next(replies, "done"))
    env, harness, chat, _ = await scene._private_scene(database, tmp_path, provider)
    calls = []
    original = WorkControl._get_tasks

    async def read(self, args):
        calls.append(self.session.sequence)
        return await original(self, args)

    monkeypatch.setattr(WorkControl, "_get_tasks", read)
    owner, name = {
        "T1": (WorkRepository, "prepare_effect"),
        "T2": (WorkRepository, "admit_dispatch"),
        "T3": (InvocationService, "invoke"),
    }[stage]
    method = getattr(owner, name)
    interrupted = []

    async def stop_after(self, *args, **kwargs):
        result = await method(self, *args, **kwargs)
        if len(provider.requests) == 2 and not interrupted:
            interrupted.append(stage)
            raise LLMUnavailableError("fixture interruption during the first control")
        return result

    monkeypatch.setattr(owner, name, stop_after)
    await harness.processor.handle(scene._private(env, "query", stage), MemorySender())
    assert interrupted == [stage]
    (checkpoint,) = await scene._rows(database, journal)
    save(stage, phase=checkpoint["phase"], before=list(calls))
    assert checkpoint["phase"] == "response"
    await retry_due_now(database)
    await original_scheduler(WorkRepository(database), env, harness, chat).drain_once()
    (root,) = await scene._rows(database, work)
    (budget,) = await scene._rows(database, budgets)
    receipts = await scene._rows(database, effects)
    identities = [json.loads(row["receipt_json"])["invocation"] for row in receipts]
    original_calls = [i for i in identities if i["request_sequence"] == 2]
    paired = sorted(i["provider_call_id"] for i in original_calls)
    save(
        stage,
        phase=checkpoint["phase"],
        read_sequences=calls,
        original=paired,
        models=budget["models"],
        tools=budget["tools"],
        state=root["state"],
    )
    assert root["state"] == "completed"
    assert budget["models"] == len(provider.requests) == 3
    assert budget["tools"] == 2 and len(identities) == 4
    assert all(i["owner_execution_id"] == root["id"] for i in identities)
    assert all(i["chain_id"] == checkpoint["chain_id"] for i in original_calls)
    assert paired == ["id-0", "id-1", "id-2"]
    assert calls == ([2] if stage == "T2" else [2, 2])


@pytest.mark.parametrize("case", ["cancel", "resume", "twice", "reread", "next", "consumed"])
async def test_failed_target_read_scopes_to_the_paid_response(
    database, tmp_path, monkeypatch, case
):
    script = [batch("start"), LLMInvalidRequestError("fixture failure")]

    def answer(_request):
        response = script.pop(0) if script else "done"
        if isinstance(response, Exception):
            raise response
        return response

    provider = scene.ScriptedProvider(answer)
    env, harness, chat, _ = await scene._private_scene(database, tmp_path, provider)
    await harness.processor.handle(scene._private(env, "create", "a"), MemorySender())
    (failed,) = await scene._rows(database, work)
    assert failed["state"] == "failed"
    target = failed["id"]
    action = "resume" if case == "resume" else "cancel"
    decision = scene._call("manage_task", {"id": target, "action": action}, "decide")
    calls = [
        scene._call("get_tasks", {"id": target}, "inspect"),
        scene._call("read_chat", {}, "other"),
    ]
    if case == "reread":
        calls.append(scene._call("get_tasks", {"id": target}, "refresh"))
    if case == "consumed":
        calls.append(scene._call("manage_task", {"id": target, "action": "resume"}, "apply"))
    if case != "next":
        calls.append(decision)
    script.extend(
        [batch("read"), ChatResponse("", 0, tool_calls=tuple(r.tool_calls[0] for r in calls))]
    )
    if case == "next":
        script.append(decision)
    stops = ["inspect", "other"] if case == "twice" else ["inspect"]
    if case == "consumed":
        stops = ["apply"]
    invoke = InvocationService.invoke

    async def interrupt(self, invocation, *args, **kwargs):
        result = await invoke(self, invocation, *args, **kwargs)
        if stops and invocation.call.id == stops[0]:
            stops.pop(0)
            raise LLMUnavailableError("fixture interruption after T3")
        return result

    monkeypatch.setattr(InvocationService, "invoke", interrupt)
    await harness.processor.handle(scene._private(env, "check target", "b"), MemorySender())
    assert stops == (["other"] if case == "twice" else [])
    # The other writer leaves a newer failure, including after our successful resume.
    async with database.immediate_session() as writer:
        await writer.execute(
            update(work)
            .where(work.c.id == target)
            .values(state="failed", revision=work.c.revision + 1)
        )
    repository = WorkRepository(database)
    for _ in range(2 if case == "twice" else 1):
        await retry_due_now(database)
        await original_scheduler(repository, env, harness, chat).drain_once()
    assert not stops
    row = await repository.get(target)
    results = scene._tool_results(provider.requests[-1])
    assert results["inspect"]["status"] == "failed"
    observed = results["decide"]
    save(f"revision-{case}", state=row["state"], error=observed.get("error"))
    if case == "consumed":
        assert results["apply"]["status"] == "queued"
    if case in {"next", "reread", "consumed"}:
        assert observed["status"] == row["state"] == "cancelled"
    else:
        assert row["state"] == "failed" and row["revision"] == failed["revision"] + 1
        assert observed["error"] == "version_conflict"


@pytest.mark.parametrize("cold", [False, True])
@pytest.mark.parametrize("state", ["failed", "waiting_external"])
async def test_refused_worker_page_preserves_last_successful_read(
    database, tmp_path, monkeypatch, state, cold
):
    replies = [batch("read")]
    provider = scene.ScriptedProvider(lambda _: replies.pop(0) if replies else "done")
    env, harness, chat, _ = await scene._private_scene(database, tmp_path, provider)
    invoke = InvocationService.invoke
    target = None

    async def interleave(self, invocation, *args, **kwargs):
        nonlocal target
        result = await invoke(self, invocation, *args, **kwargs)
        if invocation.call.id == "id-0":
            (root,) = await scene._rows(database, work)
            target = await _failed_child(database, root["id"])
            page = {"id": target, "view": "messages", "cursor": "0"}
            calls = [
                scene._call("get_tasks", {"id": target}, "inspect"),
                scene._call("get_tasks", page, "refused"),
                scene._call("manage_task", {"id": target, "action": "cancel"}, "decide"),
            ]
            replies.append(ChatResponse("", 0, tool_calls=tuple(r.tool_calls[0] for r in calls)))
        elif invocation.call.id == "inspect":
            await _resumed_elsewhere(database, target, state)
        elif invocation.call.id == "refused" and cold:
            raise LLMUnavailableError("fixture interruption after rejected page T3")
        return result

    monkeypatch.setattr(InvocationService, "invoke", interleave)
    await harness.processor.handle(scene._private(env, "check child", "page"), MemorySender())
    repository = WorkRepository(database)
    if cold:
        await retry_due_now(database)
        await original_scheduler(repository, env, harness, chat).drain_once()
    row = await repository.get(target)
    results = scene._tool_results(provider.requests[-1])
    assert results["inspect"]["status"] == "failed"
    assert results["refused"]["error"] == "invalid_work_progress_cursor"
    error = results["decide"].get("error")
    save(f"page-{state}-{cold}", error=error, state=row["state"], revision=row["revision"])
    assert error == "version_conflict"
    assert (row["state"], row["revision"]) == (state, 2)


@pytest.mark.parametrize("kind", ["plain", "query", "command", "send", "finish"])
async def test_only_requested_declarations_are_copied(database, tmp_path, monkeypatch, kind):
    response = {
        "plain": "done",
        "query": batch("query"),
        "command": scene._call("yuki", {"command": "help model"}, "help"),
        "send": scene._call("send", {"text": "once"}, "say"),
        "finish": scene._call("send", {"text": "once", "end_turn": True}, "say"),
    }[kind]
    replies = iter([response, "done"])
    provider = scene.ScriptedProvider(lambda _: next(replies))
    env, harness, chat, _ = await scene._private_scene(database, tmp_path, provider)
    contract = chat.runtime.runner.main_contract
    baseline = await contract.definitions()
    copies = []
    visited = []
    copied = main_agent_contract.deepcopy
    build = InProcessToolProvider.descriptors
    lookup = UnifiedToolCatalog.by_model_name
    selecting = False

    class Name(str):
        __hash__ = str.__hash__

        def __eq__(self, other):
            equal = super().__eq__(other)
            if selecting and not equal and hash(self) != hash(other):
                visited.append(str(self))
            return equal

    def descriptors(self, context):
        return tuple(replace(d, model_name=Name(d.model_name)) for d in build(self, context))

    def search(self, name):
        nonlocal selecting
        selecting = True
        try:
            return lookup(self, name)
        finally:
            selecting = False

    def copy(value):
        result = copied(value)
        if value is contract._tools:
            copies.append(result)
        return result

    with monkeypatch.context() as observe:
        observe.setattr(InProcessToolProvider, "descriptors", descriptors)
        observe.setattr(UnifiedToolCatalog, "by_model_name", search)
        observe.setattr(main_agent_contract, "deepcopy", copy)
        reply = await harness.processor.handle(scene._private(env, "fixture", kind), MemorySender())
    assert reply.reason == "chat"
    assert len(provider.requests) == (1 if kind in {"plain", "finish"} else 2)
    assert len(scene._private_sends(env)) == int(kind in {"send", "finish"})
    requested = {id(tool) for request in provider.requests for tool in request.tools}
    unused = sum(not any(id(t) in requested for t in tools) for tools in copies)
    save(f"catalog-{kind}", copies=len(copies), unused=unused, unrelated=len(visited))
    provider.requests[0].tools[0].parameters["untrusted"] = True
    assert await contract.definitions() == baseline
    assert not unused and not visited
