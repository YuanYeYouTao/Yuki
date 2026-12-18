"""get_tasks(id).note reuses the automatic Work material's read check.

Failure list, written before the tests:

F1  After forgetting an unrelated person (global privacy generation advances, this
    conversation untouched), the material hides the Work's note, yet a new
    get_tasks(id) on the wake still returns it: (a) in that call's result/receipt,
    (b) again in the next wake's unobserved tool round.
F2  Over-fix: the generation change treated as the whole Work failing - progress
    denied or not found, original steps or usage gone, the Work terminal after the
    read, its wait no longer registered or delivered.
F3  Rewriting what happened: the checkpoint note changed, the original
    manage_task(update) arguments missing from the unobserved round, or an original
    call executed again.
F4  With no change, the material or get_tasks(id) stops showing a valid note.
F5  Another account merged into the writer's Person reads from a new group message:
    (a) merge alone keeps the note visible; (b) merge plus an unrelated forget hides it.
    Progress stays readable in both.
F6  A wake dates the note at read time, changes its original save time on a later
    activation, or adds that field to the model's editable payload or get_tasks.
F7  An inaccessible note leaks its save time. A legacy note with no save time
    gains an invented one or is no longer readable.

Real ingress, real manage_task(update, note), real person forget and merge, the
production executor over a scripted model; no paid calls. Each case writes a
redacted artifact (booleans, counts, tool names, script call labels) to
test-results/os-note-fix/cases before asserting.
"""

import json
import time
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import func, select, update
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_execution_continuity_e2e import _group, _private
from tests.integration.test_model_invocation_request_kind_e2e import Wire, tool
from tests.support.canonical_identity import ensure_person
from tests.support.event_seed import seed_scoped_event
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.person_forget import delete_person
from tests.support.person_merge import merge_persons
from tests.support.social_identity_cases import social_env
from tests.unit.test_work_owner_recovery import original_scheduler

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.domain.conversations import ConversationScope
from yuki.domain.messages import ChatResponse, SenderIdentity
from yuki.execution_trace.db_models import ExecutionTraceStateModel
from yuki.llm.fake import FakeLLMProvider
from yuki.persistence.people_repository import PeopleRepository
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import effects, work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits
from yuki.time.formatting import view_moment

MARK = "NOTE_READ_CHECK_MARK"
NOTE = {"next_steps": [{"text": MARK, "refs": ["goal"]}]}
OTHER = "30001"
SECOND_ACCOUNT = "10002"
TERMINAL = {"completed", "failed", "cancelled"}
ARTIFACTS = Path(__file__).resolve().parents[2] / "test-results/os-note-fix/cases"


def batch(*responses):
    return ChatResponse("", 0, tool_calls=tuple(c for r in responses for c in r.tool_calls))


def blocks(item, kind):
    found = []
    for m in item["request"].messages:
        content = (m.content or "").strip()
        if content.startswith('{"kind"') and json.loads(content)["kind"] == kind:
            found.append(json.loads(content))
    return found


def save(name, result):
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    (ARTIFACTS / f"{name}.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")


async def harness_for(database, tmp_path, respond):
    env = await social_env(database, tmp_path)
    provider = FakeLLMProvider(respond)
    settings = make_settings(database.url, runtime_work_enabled=True, enabled_groups_csv="20001")
    harness = build_harness(database, settings, provider)
    bind_main_contract(harness, tmp_path)
    chat = harness.processor._chat
    chat._tools.social_service = env.service
    env.service.runtime_config = chat._runtime_config
    return env, provider, harness, chat


async def forget_unrelated(database, env):
    """Advance the global privacy generation without touching this conversation."""
    async with database.immediate_session() as writer:
        await ensure_person(writer, OTHER)
    await seed_scoped_event(
        env.service.writer,
        scope=ConversationScope.private("80001", OTHER),
        origin_key="other-person",
        sender_user_id=OTHER,
        direction="inbound",
        content="unrelated",
    )
    assert await delete_person(PeopleRepository(database), OTHER)


async def facts(database, conversation):
    async with database.read_session() as reader:
        rows = [dict(r) for r in (await reader.execute(select(work))).mappings()]
        ledger = [dict(r) for r in (await reader.execute(select(effects))).mappings()]
        active = await reader.scalar(
            select(func.count()).select_from(waits).where(waits.c.status == "active")
        )
        generation = (await reader.get(CanonicalConversationModel, conversation)).generation
        privacy = await reader.scalar(
            select(ExecutionTraceStateModel.privacy_generation).where(
                ExecutionTraceStateModel.id == 1
            )
        )
    return {
        "rows": rows,
        "effects": ledger,
        "active_waits": active,
        "generation": generation,
        "privacy": int(privacy or 0),
    }


def effect_call(row):
    """The provider call ID that keyed this effect.

    Receipts do not store it; the key is direct_operation_id's short form
    chain:sequence:call_id for these short scripted IDs. Compared whole, never as
    a substring.
    """
    return row["effect_key"].rsplit(":", 1)[-1]


def call_receipts(ledger, call_id):
    return [json.loads(row["receipt_json"]) for row in ledger if effect_call(row) == call_id]


def calls_per_label(ledger):
    """Effect rows per scripted call; a repeated original call shows up as 2."""
    counts = {}
    for row in ledger:
        counts[effect_call(row)] = counts.get(effect_call(row), 0) + 1
    return dict(sorted(counts.items()))


def requests_per_phase(phases):
    return {phase: phases.count(phase) for phase in dict.fromkeys(phases)}


def read_view(result):
    """The fields F1/F2/F5 judge on a get_tasks(id) result, without its text."""
    text = json.dumps(result)
    # The receipt keeps the same JSON text the live call returned to the model.
    view = json.loads(result) if isinstance(result, str) else result
    view = view if isinstance(view, dict) else {}
    return {
        "has_mark": MARK in text,
        "note_has_saved_at": "saved_at" in (view.get("note") or {}),
        "not_found": "work_not_found_or_not_authorized" in text,
        "progress_denied": view.get("progress_available") is False,
        "step_tools": sorted({s.get("tool") for s in view.get("steps", [])} - {None}),
        "usage_present": isinstance(view.get("usage"), dict),
    }


async def write_note(harness, incoming, env, database):
    await harness.processor.handle(incoming(env, "Check project A.", "event-A"), MemorySender())
    async with database.read_session() as reader:
        (row,) = [dict(r) for r in (await reader.execute(select(work))).mappings()]
    saved = json.loads(row["checkpoint_json"])["context_note"]
    assert saved["revision"] == 1 and saved["payload"]["next_steps"][0]["text"] == MARK
    return row


SCRIPT_A = [
    tool("manage_task", {"action": "start", "goal": "A"}, "begin-A"),
    batch(
        tool("manage_task", {"action": "update", "note": NOTE}, "write-A"),
        tool("wait", {"for": [{"seconds": 300}]}, "a1"),
    ),
]


@pytest.mark.parametrize("change", ["control", "forget_other", "legacy"])
@pytest.mark.parametrize("scope", ["private", "group"])
@pytest.mark.asyncio
async def test_wake_get_tasks_note_matches_material(database, tmp_path, scope, change):
    """F1-F4, F6-F7: the same Work and conversation generation, read on two wakes."""
    state = {"phase": "A"}
    script = {"A": list(SCRIPT_A), "A1": ["read+wait"], "A2": []}
    phases = []

    def respond(_):
        phase = state["phase"]
        phases.append(phase)
        if not script[phase]:
            return ChatResponse("NO_REPLY", 0)
        response = script[phase].pop(0)
        if response == "read+wait":
            return batch(
                tool("get_tasks", {"id": state["work_id"]}, "read-A"),
                tool("wait", {"for": [{"seconds": 1800}]}, "a2"),
            )
        return response

    env, provider, harness, chat = await harness_for(database, tmp_path, respond)
    repo = WorkRepository(database)
    waiter = WorkWaitRepository(repo)
    incoming = _private if scope == "private" else _group
    start = time.time()
    async with Wire(database, provider, "chat") as wire:
        chat.runtime.runner._models = wire.executor
        try:
            row = await write_note(harness, incoming, env, database)
            written_by = time.time()
            saved = json.loads(row["checkpoint_json"])["context_note"]
            saved_at = saved.get("saved_at")
            if change == "legacy":
                async with database.immediate_session() as writer:
                    await writer.execute(
                        update(work)
                        .where(work.c.id == row["id"])
                        .values(
                            checkpoint_json=func.json_remove(
                                work.c.checkpoint_json, "$.context_note.saved_at"
                            )
                        )
                    )
                row = await repo.get(row["id"])
            state["work_id"] = row["id"]
            conversation = row["conversation_id"]
            before = await facts(database, conversation)
            if change == "forget_other":
                await forget_unrelated(database, env)
            after_change = await facts(database, conversation)
            delivered = []
            for phase, offset in (("A1", 600), ("A2", 2500)):
                state["phase"] = phase
                delivered.append(
                    [
                        await waiter.deliver_due(now=start + offset),
                        await waiter.deliver_due(now=start + offset),
                    ]
                )
                await original_scheduler(repo, env, harness, chat).drain_once()
                if phase == "A1":
                    between = await facts(database, conversation)
            after = await facts(database, conversation)
        finally:
            await wire.writer.close()

    by_phase = {p: item for p, item in zip(phases, wire.sent, strict=True)}
    original_time = view_moment(saved_at) if saved_at is not None else None
    wakes = {}
    for phase in ("A1", "A2"):
        material = blocks(by_phase[phase], "work_current_material")
        rounds = blocks(by_phase[phase], "work_unobserved_tool_round")
        calls = [c for b in rounds for c in b["calls"]]
        judgment = blocks(by_phase[phase], "work_judgment")
        note = judgment[0]["context_note"] if judgment else None
        wakes[phase] = {
            "auto_material_present": bool(material),
            "auto_note_has_mark": MARK in json.dumps(note),
            "note_has_saved_at": "saved_at" in (note or {}),
            "note_time_matches_write": original_time is not None
            and (note or {}).get("saved_at") == original_time,
            "unobserved_tools": sorted(c["tool"] for c in calls),
            "unobserved_manage_task_arguments_have_mark": MARK
            in json.dumps([c["arguments"] for c in calls if c["tool"] == "manage_task"]),
            "unobserved_get_tasks_result_has_mark": MARK
            in json.dumps([c.get("result") for c in calls if c["tool"] == "get_tasks"]),
        }
    receipts = call_receipts(after["effects"], "read-A")
    (work_after,) = after["rows"]
    (work_between,) = between["rows"]
    result = {
        "case": f"wake-{change}-{scope}",
        "dated_during_write": saved_at is not None and start <= saved_at <= written_by,
        "saved_at_in_payload": "saved_at" in saved["payload"],
        "script_consumed": not any(script.values()),
        "privacy_generation_advanced": after_change["privacy"] > before["privacy"],
        "conversation_generation_advanced": after_change["generation"] > before["generation"],
        "checkpoint_note_kept": json.loads(work_after["checkpoint_json"])["context_note"]
        == json.loads(row["checkpoint_json"])["context_note"],
        "wait_deliveries": delivered,
        "wakes": wakes,
        "read_receipt_rows": len(receipts),
        "read": read_view(receipts[0].get("result") if receipts else None),
        "work_state_after_read": work_between["state"],
        "active_waits_after_read": between["active_waits"],
        # A2 answers NO_REPLY, which ends the Work in every case; recorded, not judged.
        "work_state_after_a2": work_after["state"],
        "model_requests": requests_per_phase(phases),
        "effect_rows_per_call": calls_per_label(after["effects"]),
    }
    save(result["case"], result)

    # Harness validity.
    assert result["script_consumed"] and result["read_receipt_rows"] == 1
    assert result["privacy_generation_advanced"] is (change == "forget_other")
    assert not result["conversation_generation_advanced"]
    # F2: after the read the Work keeps running and waiting, and is woken again,
    # one model request per wake; its progress keeps the original steps and usage.
    assert delivered == [[1, 0], [1, 0]]
    assert result["model_requests"]["A1"] == result["model_requests"]["A2"] == 1
    assert work_between["state"] not in TERMINAL and between["active_waits"] == 1
    assert not result["read"]["not_found"] and not result["read"]["progress_denied"]
    assert {"manage_task", "wait"} <= set(result["read"]["step_tools"])
    assert result["read"]["usage_present"]
    # F3: what already happened stays as it was, and no original call runs again.
    assert result["checkpoint_note_kept"]
    assert all(
        result["effect_rows_per_call"].get(call) == 1
        for call in ("begin-A", "write-A", "a1", "read-A", "a2")
    )
    assert wakes["A1"]["unobserved_manage_task_arguments_have_mark"]
    assert wakes["A2"]["unobserved_tools"] == ["get_tasks", "wait"]
    for phase in ("A1", "A2"):
        assert wakes[phase]["auto_material_present"]
    visible = change != "forget_other"
    # F4 (control) and the material's existing judgement (forget_other).
    assert wakes["A1"]["auto_note_has_mark"] is visible
    assert wakes["A2"]["auto_note_has_mark"] is visible
    # F1a: the new query answers with the same note the material shows.
    assert result["read"]["has_mark"] is visible
    # F1b: so the next wake does not carry the stale note back as an unobserved result.
    assert wakes["A2"]["unobserved_get_tasks_result_has_mark"] is visible
    assert result["dated_during_write"] and not result["saved_at_in_payload"]
    assert not result["read"]["note_has_saved_at"]
    for wake in wakes.values():
        assert wake["note_has_saved_at"] is (change == "control")
        assert wake["note_time_matches_write"] is (change == "control")


@pytest.mark.parametrize("change", ["merge", "merge_forget_other"])
@pytest.mark.asyncio
async def test_merged_person_get_tasks_note(database, tmp_path, change):
    """F5: a merged account of the same Person reads the Work from a new group message."""
    state = {"phase": "A"}
    script = {"A": list(SCRIPT_A), "next": ["read"]}
    phases = []

    def respond(_):
        phase = state["phase"]
        phases.append(phase)
        if not script[phase]:
            return ChatResponse("NO_REPLY", 0)
        response = script[phase].pop(0)
        if response == "read":
            return tool("get_tasks", {"id": state["work_id"]}, "read-A")
        return response

    env, provider, harness, chat = await harness_for(database, tmp_path, respond)
    async with Wire(database, provider, "chat") as wire:
        chat.runtime.runner._models = wire.executor
        try:
            row = await write_note(harness, _group, env, database)
            state["work_id"] = row["id"]
            conversation = row["conversation_id"]
            before = await facts(database, conversation)
            async with database.immediate_session() as writer:
                second = await ensure_person(writer, SECOND_ACCOUNT)
                await merge_persons(writer, second, env.person)
            if change == "merge_forget_other":
                await forget_unrelated(database, env)
            after_change = await facts(database, conversation)
            state["phase"] = "next"
            message = replace(
                _group(env, "How is project A going?", "event-next"),
                sender=SenderIdentity(SECOND_ACCOUNT, nickname="另一账号"),
                person_id=second,
            )
            await harness.processor.handle(message, MemorySender())
            after = await facts(database, conversation)
        finally:
            await wire.writer.close()

    reading = [item for p, item in zip(phases, wire.sent, strict=True) if p == "next"]
    tool_messages = [
        m.content or ""
        for item in reading[1:2]
        for m in item["request"].messages
        if m.tool_call_id == "read-A"
    ]
    receipts = call_receipts(after["effects"], "read-A")
    (work_after,) = after["rows"]
    explicit = json.loads(tool_messages[0]) if len(tool_messages) == 1 else None
    result = {
        "case": f"group-{change}",
        "script_consumed": not any(script.values()),
        "privacy_generation_advanced": after_change["privacy"] > before["privacy"],
        "conversation_generation_advanced": after_change["generation"] > before["generation"],
        "checkpoint_note_kept": json.loads(work_after["checkpoint_json"])["context_note"]
        == json.loads(row["checkpoint_json"])["context_note"],
        "read_tool_messages": len(tool_messages),
        "read": read_view(explicit),
        # A chat turn without a current Work keeps no effect receipt for the read.
        "read_receipt_rows": len(receipts),
        "work_state_after": work_after["state"],
        "model_requests": requests_per_phase(phases),
        "effect_rows_per_call": calls_per_label(after["effects"]),
    }
    save(result["case"], result)

    assert result["script_consumed"] and result["read_tool_messages"] == 1
    assert result["privacy_generation_advanced"] is (change == "merge_forget_other")
    assert not result["conversation_generation_advanced"]
    assert result["checkpoint_note_kept"] and work_after["state"] not in TERMINAL
    # F3: the original Work calls are not run again by the new reader's turn.
    assert all(
        result["effect_rows_per_call"].get(call) == 1 for call in ("begin-A", "write-A", "a1")
    )
    # Same-person progress stays readable (existing authority boundary).
    assert not result["read"]["not_found"] and not result["read"]["progress_denied"]
    assert {"manage_task", "wait"} <= set(result["read"]["step_tools"])
    visible = change == "merge"
    # F5a: merge keeps the note visible; F5b: merge does not exempt the privacy generation.
    assert result["read"]["has_mark"] is visible
