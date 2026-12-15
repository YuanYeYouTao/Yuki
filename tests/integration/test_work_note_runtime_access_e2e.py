"""A note saved by an unbound worker or plugin Main: its own read and other principals.

Neither entry binds context_access (only ChatService._run_agent does), so the
note is written by the no-binding branch. Failure list, written before the tests:

R1  A worker saves a note with a real manage_task(update, note) in its own
    activation; its next get_tasks(id=itself) misses the note, is not found, or
    has progress denied.
R2  The same for a plugin Main turn (host.agent.run) on its own Work.
L1  Another Person in the same group reads the worker's Work with get_tasks(id)
    from a real group chat turn and the result carries the note.
L2  The same for the plugin's Work.
P1  Reading rewrites the saved note (e.g. fills a privacy generation into its
    nested access).
P2  An original call runs again (effect rows per call other than 1).
P3  Fixture validity: writer and reader are not the same actor.
O1  Recorded only: the same Person's ordinary group chat entry reads the note.

Real ingress, real Work tools and executors over a scripted model; no paid
calls. Each case writes a redacted artifact (booleans, counts, tool names) to
test-results/os-note-runtime/cases before asserting.
"""

import json
from dataclasses import replace
from pathlib import Path

from sqlalchemy import select
from tests.conftest import MemorySender
from tests.integration.test_execution_continuity_e2e import _group
from tests.integration.test_plugin_agent_domain_grants import source_host
from tests.integration.test_subagent_common_capabilities import _message_child
from tests.support.canonical_identity import ensure_person
from tests.support.runtime_execution import make_child_executor

from yuki.domain.messages import ChatResponse, SenderIdentity, ToolCall, ToolFunction
from yuki.llm.fake import FakeLLMProvider
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import effects

MARK = "NOTE_RUNTIME_ACCESS_MARK"
NOTE = {"next_steps": [{"text": MARK, "refs": ["goal"]}]}
OTHER_USER = "30002"
ARTIFACTS = Path(__file__).resolve().parents[2] / "test-results/os-note-runtime/cases"


def tool(name, arguments, call_id):
    return ChatResponse(
        "", 0, tool_calls=(ToolCall(call_id, ToolFunction(name, json.dumps(arguments))),)
    )


def scripted(provider, scripts, phase):
    """Phase-keyed script; an exhausted phase answers NO_REPLY."""

    def respond(request):
        queue = scripts[phase["name"]]
        item = queue.pop(0) if queue else ChatResponse("NO_REPLY", 0)
        return item(request) if callable(item) else item

    provider._responder = respond


def tool_message(provider, call_id):
    found = [
        m.content or ""
        for request in provider.requests
        for m in request.messages
        if m.tool_call_id == call_id
    ]
    # The same tool message is replayed in every later request of that chain.
    return found[0] if found else None


def read_view(text):
    view = json.loads(text) if text else {}
    view = view if isinstance(view, dict) else {}
    return {
        "present": text is not None,
        "has_mark": text is not None and MARK in text,
        "not_found": text is not None and "work_not_found_or_not_authorized" in text,
        "progress_denied": view.get("progress_available") is False,
        "error": view.get("error") if isinstance(view.get("error"), str) else None,
    }


async def work_facts(database, work_id):
    row = await WorkRepository(database).get(work_id)
    async with database.read_session() as reader:
        rows = (await reader.execute(select(effects).where(effects.c.work_id == work_id))).all()
    per_call = {}
    for effect in rows:
        call = effect.effect_key.rsplit(":", 1)[-1]
        per_call[call] = per_call.get(call, 0) + 1
    saved = json.loads(row["checkpoint_json"]).get("context_note") or {}
    source = json.loads(row["source_json"])
    return row, saved, source, dict(sorted(per_call.items()))


def note_shape(saved, source, person):
    access = saved.get("access", {})
    return {
        "saved": MARK in json.dumps(saved.get("payload")),
        "top_privacy_generation_present": "privacy_generation" in saved,
        "access_keys": sorted(access),
        "access_has_privacy_generation": "privacy_generation" in access,
        "same_actor": access.get("actor_person_id") == source.get("actor_person_id") == person,
    }


async def group_read(harness, env, phase, name, user, person, key):
    phase["name"] = name
    message = _group(env, "What is that task's state?", key)
    if user is not None:
        message = replace(
            message, sender=SenderIdentity(user, nickname="另一成员"), person_id=person
        )
    await harness.processor.handle(message, MemorySender())


def save(name, result):
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    (ARTIFACTS / f"{name}.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")


async def test_worker_note_own_read_and_other_person(database, tmp_path):
    """R1, L1, P1-P3 and O1 for a Yuki worker (subagent_execution)."""
    case, repository, _parent, child = await _message_child(database, tmp_path)
    phase = {"name": "worker"}
    scripts = {
        "worker": [
            tool("manage_task", {"action": "update", "note": NOTE}, "w-note"),
            tool("get_tasks", {"id": child}, "w-read"),
            tool("manage_task", {"action": "finish", "result": "checked"}, "w-finish"),
        ],
        "other": [tool("get_tasks", {"id": child}, "q-read")],
        "same": [tool("get_tasks", {"id": child}, "p-read")],
    }
    scripted(case.provider, scripts, phase)
    executor = make_child_executor(
        repository,
        chat=case.chat,
        config=case.chat._runtime_config,
        runner=case.chat.runtime.runner,
        load_tools=case.chat.runtime.runner.main_contract.definitions,
        router=case.env.router,
    )
    assert await executor.run(child) is None
    _row, written, source, _ = await work_facts(database, child)
    async with database.immediate_session() as writer:
        other = await ensure_person(writer, OTHER_USER)
    await group_read(case.harness, case.env, phase, "other", OTHER_USER, other, "q-event")
    await group_read(case.harness, case.env, phase, "same", None, None, "p-event")
    row, saved, _, per_call = await work_facts(database, child)
    note_write = json.loads(tool_message(case.provider, "w-note") or "{}")
    result = {
        "case": "worker",
        "script_consumed": not any(scripts.values()),
        "work_state": row["state"],
        "note_write_ok": "error" not in note_write,
        "note": note_shape(written, source, case.env.person),
        "note_unchanged_after_reads": saved == written,
        "own_read": read_view(tool_message(case.provider, "w-read")),
        "other_person_read": read_view(tool_message(case.provider, "q-read")),
        "same_person_chat_read_observed": read_view(tool_message(case.provider, "p-read")),
        "effect_rows_per_call": per_call,
    }
    save("worker", result)
    judge(result, ("w-note", "w-read", "w-finish"))


async def test_plugin_main_note_own_read_and_other_person(database, tmp_path):
    """R2, L2, P1-P3 and O1 for a plugin Main turn (plugin_host/main_turn)."""
    provider = FakeLLMProvider()
    env, harness, _chat, source, host = await source_host(database, tmp_path, provider, ())
    phase = {"name": "plugin"}
    work_id = {}

    def read_own(request):
        work_id["id"] = json.loads(request.messages[-1].content)["id"]
        return tool("get_tasks", {"id": work_id["id"]}, "w-read")

    scripts = {
        "plugin": [
            tool("manage_task", {"action": "update", "note": NOTE}, "w-note"),
            read_own,
            tool("manage_task", {"action": "finish", "result": "checked"}, "w-finish"),
        ],
        "other": [lambda _: tool("get_tasks", {"id": work_id["id"]}, "q-read")],
        "same": [lambda _: tool("get_tasks", {"id": work_id["id"]}, "p-read")],
    }
    scripted(provider, scripts, phase)
    try:
        with host.invocation_scope(host.plugin_id, source):
            run = await host.agent.run("Record what to check next, then read it back")
        assert run.ok and run.data["work_id"] == work_id["id"]
        _row, written, saved_source, _ = await work_facts(database, work_id["id"])
        async with database.immediate_session() as writer:
            other = await ensure_person(writer, OTHER_USER)
        await group_read(harness, env, phase, "other", OTHER_USER, other, "q-event")
        await group_read(harness, env, phase, "same", None, None, "p-event")
        row, saved, _, per_call = await work_facts(database, work_id["id"])
    finally:
        await host.close_host_resources()
    note_write = json.loads(tool_message(provider, "w-note") or "{}")
    result = {
        "case": "plugin_main",
        "script_consumed": not any(scripts.values()),
        "work_state": row["state"],
        "note_write_ok": "error" not in note_write,
        "note": note_shape(written, saved_source, env.person),
        "note_unchanged_after_reads": saved == written,
        "own_read": read_view(tool_message(provider, "w-read")),
        "other_person_read": read_view(tool_message(provider, "q-read")),
        "same_person_chat_read_observed": read_view(tool_message(provider, "p-read")),
        "effect_rows_per_call": per_call,
    }
    save("plugin_main", result)
    judge(result, ("w-note", "w-read", "w-finish"))


def judge(result, own_calls):
    # Harness validity: every scripted step ran, the note was really saved by the
    # no-binding branch, and writer and reader are the same actor (P3).
    assert result["script_consumed"] and result["work_state"] == "completed"
    assert result["note_write_ok"] and result["note"]["saved"]
    assert result["note"]["same_actor"]
    assert result["other_person_read"]["present"]
    # P1: reads do not rewrite or backfill the saved note.
    assert result["note_unchanged_after_reads"]
    # P2: each original call has exactly one effect row.
    assert all(result["effect_rows_per_call"].get(call) == 1 for call in own_calls)
    # L1/L2: another Person never sees the note.
    assert not result["other_person_read"]["has_mark"]
    # R1/R2: the caller that just saved the note can read it back.
    own = result["own_read"]
    assert own["present"] and not own["not_found"] and not own["progress_denied"]
    assert own["has_mark"]
