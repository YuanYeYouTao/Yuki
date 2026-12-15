"""S3 note access, temporary research test.

Failure list written first:
docs/architecture/experiments/agent-os-2026-12-15/note-access/README.md (N1-N4).
Real ingress, real manage_task(update, note), real person forget, real /ai new
generation transition; scripted model over the production executor, no paid calls.
"""

import json
import time
from pathlib import Path

import pytest
from sqlalchemy import func, select
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_execution_continuity_e2e import _group, _private
from tests.integration.test_model_invocation_request_kind_e2e import Wire, tool
from tests.support.canonical_identity import ensure_person
from tests.support.event_seed import seed_scoped_event
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.person_forget import delete_person
from tests.support.social_identity_cases import social_env
from tests.unit.test_work_owner_recovery import original_scheduler

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.conversation.hydrate import bump_canonical_generation
from yuki.domain.conversations import ConversationScope
from yuki.domain.messages import ChatResponse
from yuki.execution_trace.db_models import ExecutionTraceStateModel
from yuki.llm.fake import FakeLLMProvider
from yuki.persistence.models import ChatEventModel
from yuki.persistence.people_repository import PeopleRepository
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import effects, work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits

MARK = "NOTE_ACCESS_MARK"
NOTE = {"next_steps": [{"text": MARK, "refs": ["goal"]}]}
OTHER = "30001"
CASES = [
    ("control", "private"),
    ("control", "group"),
    ("privacy_other", "private"),
    ("privacy_other", "group"),
    ("privacy_same", "group"),
    ("generation", "private"),
    ("generation", "group"),
]


def batch(*responses):
    return ChatResponse("", 0, tool_calls=tuple(c for r in responses for c in r.tool_calls))


def blocks(item, kind):
    return [
        json.loads(m.content)
        for m in item["request"].messages
        if (m.content or "").lstrip().startswith('{"kind": "' + kind + '"')
    ]


def tool_result(item, call_id):
    (message,) = [m for m in item["request"].messages if m.tool_call_id == call_id]
    return message.content or ""


async def facts(database, conversation):
    async with database.read_session() as reader:
        rows = [dict(r) for r in (await reader.execute(select(work))).mappings()]
        ledger = [dict(r) for r in (await reader.execute(select(effects))).mappings()]
        subscriptions = (await reader.execute(select(func.count()).select_from(waits))).scalar()
        generation = (await reader.get(CanonicalConversationModel, conversation)).generation
        privacy = await reader.scalar(
            select(ExecutionTraceStateModel.privacy_generation).where(
                ExecutionTraceStateModel.id == 1
            )
        )
    return rows, ledger, subscriptions, generation, int(privacy or 0)


@pytest.mark.parametrize(("change", "scope"), CASES)
@pytest.mark.asyncio
async def test_note_access(database, tmp_path, change, scope):
    state = {}
    reads_on_wake = change in {"control", "privacy_other"}
    read = tool("get_tasks", {}, "read-A")  # arguments filled once the Work exists
    script = {
        "A": [
            tool("manage_task", {"action": "start", "goal": "A"}, "begin-A"),
            batch(
                tool("manage_task", {"action": "update", "note": NOTE}, "write-A"),
                tool("wait", {"for": [{"seconds": 300}]}, "a1"),
            ),
        ],
        "A1": [read, tool("wait", {"for": [{"seconds": 1800}]}, "a2")] if reads_on_wake else [],
        "next": [] if reads_on_wake else [read, ChatResponse("NO_REPLY", 0)],
    }
    phases = []
    phase = "A"

    def respond(_):
        phases.append(phase)
        if not script[phase]:
            return ChatResponse("NO_REPLY", 0)
        response = script[phase].pop(0)
        if response is read:
            return tool("get_tasks", {"id": state["work_id"]}, "read-A")
        return response

    env = await social_env(database, tmp_path)
    provider = FakeLLMProvider(respond)
    settings = make_settings(database.url, runtime_work_enabled=True, enabled_groups_csv="20001")
    harness = build_harness(database, settings, provider)
    bind_main_contract(harness, tmp_path)
    chat = harness.processor._chat
    chat._tools.social_service = env.service
    env.service.runtime_config = chat._runtime_config
    repo = WorkRepository(database)
    incoming = _private if scope == "private" else _group
    start = time.time()

    async with Wire(database, provider, "chat") as wire:
        chat.runtime.runner._models = wire.executor
        try:
            await harness.processor.handle(
                incoming(env, "Check project A.", "event-A"), MemorySender()
            )
            async with database.read_session() as reader:
                (row,) = [dict(r) for r in (await reader.execute(select(work))).mappings()]
            state["work_id"] = row["id"]
            conversation = row["conversation_id"]
            before = await facts(database, conversation)
            saved = json.loads(before[0][0]["checkpoint_json"])["context_note"]
            assert saved["revision"] == 1 and saved["payload"]["next_steps"][0]["text"] == MARK

            # The change, each through its real production path.
            if change in {"privacy_other", "privacy_same"}:
                async with database.immediate_session() as writer:
                    await ensure_person(writer, OTHER)
                await seed_scoped_event(
                    env.service.writer,
                    scope=ConversationScope.private("80001", OTHER)
                    if change == "privacy_other"
                    else ConversationScope.group("80001", "20001"),
                    origin_key="other-person",
                    sender_user_id=OTHER,
                    direction="inbound",
                    content="unrelated",
                )
                assert await delete_person(PeopleRepository(database), OTHER)
            elif change == "generation":
                async with database.immediate_session() as writer:
                    last = await writer.scalar(select(func.max(ChatEventModel.id)))
                    await bump_canonical_generation(writer, conversation, event_id=last, force=True)
            after_change = await facts(database, conversation)

            if reads_on_wake:
                phase = "A1"
                waiter = WorkWaitRepository(repo)
                delivered = [
                    await waiter.deliver_due(now=start + 600),
                    await waiter.deliver_due(now=start + 600),
                ]
                await original_scheduler(repo, env, harness, chat).drain_once()
            else:
                phase = "next"
                delivered = None
                await harness.processor.handle(
                    incoming(env, "How is project A going?", "event-next"), MemorySender()
                )
            after_read = await facts(database, conversation)
        finally:
            await wire.writer.close()

    assert not any(script.values()), {k: len(v) for k, v in script.items()}
    reading = [item for p, item in zip(phases, wire.sent, strict=True) if p == phase]
    first, second = reading[0], reading[1]
    material = blocks(first, "work_current_material")
    auto_note = material[0]["context_note"] if material else None
    unseen = [c for b in blocks(first, "work_unobserved_tool_round") for c in b["calls"]]
    explicit = tool_result(second, "read-A")
    receipts = [
        json.loads(r["receipt_json"])
        for r in after_read[1]
        if json.loads(r["receipt_json"]).get("invocation", {}).get("call_id") == "read-A"
        or "read-A" in r["effect_key"]
    ]
    result = {
        "change": change,
        "scope": scope,
        "reading_phase": phase,
        "wait_deliveries": delivered,
        "privacy_generation_advanced": after_change[4] > before[4],
        "conversation_generation_advanced": after_change[3] > before[3],
        "work_rows_after_change": len(after_change[0]),
        "effects_after_change": len(after_change[1]),
        "waits_after_change": after_change[2],
        "checkpoint_note_kept": bool(after_change[0])
        and MARK in json.dumps(json.loads(after_change[0][0]["checkpoint_json"])),
        "auto_material_present": bool(material),
        "auto_note_has_mark": MARK in json.dumps(auto_note),
        "auto_unobserved_tools": sorted(c["tool"] for c in unseen),
        "auto_unobserved_arguments_have_mark": MARK in json.dumps([c["arguments"] for c in unseen]),
        "explicit_has_mark": MARK in explicit,
        "explicit_progress_denied": '"progress_available": false' in explicit,
        "explicit_not_found": "work_not_found_or_not_authorized" in explicit,
        "read_receipt_rows": len(receipts),
        "read_receipt_has_mark": MARK in json.dumps(receipts),
        "model_requests": len(phases),
    }
    # Harness validity and the predeclared non-defect outcomes. N1's explicit read is
    # recorded, not asserted: freezing it either way would decide the contract here.
    if change == "control":  # N2
        assert result["auto_note_has_mark"] and result["explicit_has_mark"]
    if change == "privacy_other":  # N1: same Work, same view, unaffected conversation
        assert result["privacy_generation_advanced"] and result["checkpoint_note_kept"]
        assert not result["conversation_generation_advanced"]
        assert result["auto_material_present"] and not result["auto_note_has_mark"]
    if change == "privacy_same":  # N3
        assert result["conversation_generation_advanced"] and not result["work_rows_after_change"]
        assert result["explicit_not_found"] and not result["explicit_has_mark"]
    if change == "generation":  # N4
        assert result["explicit_progress_denied"] and not result["explicit_has_mark"]
    save(f"{change}-{scope}", result)


@pytest.mark.parametrize("scope", ["private", "group"])
@pytest.mark.asyncio
async def test_batched_read_returns_on_next_wake(database, tmp_path, scope):
    """N1b: get_tasks batched with wait; its receipt is the next wake's unobserved round."""
    state = {"phase": "A"}
    script = {
        "A": [
            tool("manage_task", {"action": "start", "goal": "A"}, "begin-A"),
            batch(
                tool("manage_task", {"action": "update", "note": NOTE}, "write-A"),
                tool("wait", {"for": [{"seconds": 300}]}, "a1"),
            ),
        ],
        "A1": ["read+wait"],
        "A2": [],
    }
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

    env = await social_env(database, tmp_path)
    provider = FakeLLMProvider(respond)
    settings = make_settings(database.url, runtime_work_enabled=True, enabled_groups_csv="20001")
    harness = build_harness(database, settings, provider)
    bind_main_contract(harness, tmp_path)
    chat = harness.processor._chat
    chat._tools.social_service = env.service
    env.service.runtime_config = chat._runtime_config
    repo = WorkRepository(database)
    waiter = WorkWaitRepository(repo)
    incoming = _private if scope == "private" else _group
    start = time.time()

    async with Wire(database, provider, "chat") as wire:
        chat.runtime.runner._models = wire.executor
        try:
            await harness.processor.handle(
                incoming(env, "Check project A.", "event-A"), MemorySender()
            )
            async with database.read_session() as reader:
                (row,) = [dict(r) for r in (await reader.execute(select(work))).mappings()]
            state["work_id"] = row["id"]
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
        finally:
            await wire.writer.close()

    assert not any(script.values())
    by_phase = {p: item for p, item in zip(phases, wire.sent, strict=True)}
    wakes = {}
    for phase in ("A1", "A2"):
        (material,) = blocks(by_phase[phase], "work_current_material")
        unseen = blocks(by_phase[phase], "work_unobserved_tool_round")
        calls = [c for block in unseen for c in block["calls"]]
        wakes[phase] = {
            "auto_note_has_mark": MARK in json.dumps(material["context_note"]),
            "unobserved_tools": sorted(c["tool"] for c in calls),
            "unobserved_arguments_have_mark": MARK in json.dumps([c["arguments"] for c in calls]),
            "unobserved_get_tasks_has_mark": any(
                c["tool"] == "get_tasks" and MARK in json.dumps(c.get("result")) for c in calls
            ),
        }
    result = {
        "change": "privacy_other_batched_read",
        "scope": scope,
        "wait_deliveries": delivered,
        "wakes": wakes,
        "model_requests": len(phases),
    }
    assert delivered == [[1, 0], [1, 0]]
    assert not wakes["A1"]["auto_note_has_mark"] and not wakes["A2"]["auto_note_has_mark"]
    save(f"privacy_other_batched-{scope}", result)


def save(name, result):
    out = Path("test-results/os-note-access/cases")
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{name}.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")
    print(json.dumps(result, sort_keys=True))
