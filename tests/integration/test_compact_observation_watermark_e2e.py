"""E2E: a compact checkpoint's coverage is the observation floor of an activation (#824).

``observation_boundary`` reads the Conversation's new chat events after
``observation_watermark`` before each later Main request of a round. The
watermark started at ``max(starts_after_event_id, max(visible_event_ids))``.
An activation without a current chat event (scheduled automation, SELF, Work
resume, plugin wakeup) on a Conversation whose public compact checkpoint covers
every event has no visible raw tail, so the watermark stayed at the generation
start: the second request re-read every compacted event, sent it again as a
``user`` delta and published it into the shared projection. ``adopt_compact``
also kept the old watermark when it adopted a later published checkpoint.

Failure cases written before the change (expected behaviour after it):

F1 a group Conversation whose public checkpoint (paid by an earlier scheduled
   automation) covers every event, with no raw tail; the next scheduled
   automation (no current chat event) makes two tool calls. Its second and third
   Main requests contain no event line with an ID at or below the coverage
   outside the checkpoint message, no public compact is bought again, and the
   projection gains none of those events.
F2 the same round, with a new group message arriving while the first Main
   request is answered (ID above the coverage): the second request observes it
   exactly once, the third repeats it exactly once (no duplicate delta) and the
   projection publishes it; the covered events still stay out.
F3 an activation composed at checkpoint C1 adopts a later published checkpoint
   C2 > C1 (``current_public_compact`` lifts a restored paid compact to it,
   as ``restore_compact_receipt`` and ``WorkSession.restore`` do): the next
   observation boundary contains no event at or below C2, and an event newer
   than C2 is still observed.
F4 exact protocol recovery (a root Work journal with a paid response whose
   call was never dispatched) whose saved source guard came from a prompt with
   the checkpoint and no raw tail: the recovered composition's observation
   boundary re-injects no covered event; the saved guard carries the coverage
   and its fingerprint is unchanged.
F4b a legacy saved guard without the coverage field restores with coverage 0
   (the old behaviour; nothing is inferred) and still passes its source check
   with the same fingerprint.

Processor, group ingress, Main, Work, the AutomationWorker, public compaction,
the projection and SQLite are real; model replies are scripted. F1/F2 run the
whole scheduled activation. F3/F4 reach coverage above the watermark only on
crash-recovery paths (a paid compact restored after another checkpoint was
published; a paid response restored before its call was dispatched), so they
drive the production composition, ``current_public_compact``,
``prepare_context`` and ``select_protocol_recovery`` on the real compacted
Conversation instead of simulating process death. Each case writes its model
request bodies and facts to ``test-results/compact-observation-watermark/<case>.json``.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from tests.conftest import MemorySender
from tests.integration.test_execution_continuity_e2e import _automation, _call, _private_scene
from tests.integration.test_model_invocation_request_kind_e2e import chained, oracle
from tests.support.work_sources import message_source

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.conversation.frozen_fragments import FrozenFragments
from yuki.conversation.projections import PromptProjectionRepository
from yuki.domain.conversations import ConversationScope
from yuki.domain.messages import ChatMessage, ChatResponse, ToolCall, ToolFunction
from yuki.llm.fake import FakeLLMProvider
from yuki.persistence.models import ChatEventModel
from yuki.runtime.context_preparation import prepare_context
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_session import WorkSession
from yuki.runtime.work_source_guard import WorkSourceGuard
from yuki.services.context_compaction import current_public_compact
from yuki.services.turn_transcript import TurnTranscript

TRIGGER = 30000
HISTORY = "HISTORY_FACT shared earlier discussion; " * 900
CONTRACT = "fixed-contract"
ARTIFACTS = Path(__file__).resolve().parents[2] / "test-results" / "compact-observation-watermark"


def _artifact(case: str, value: dict[str, Any]) -> None:
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    (ARTIFACTS / f"{case}.json").write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )


def _bodies(requests) -> list[dict[str, Any]]:
    """The sent request bodies; the fixed system prompt is reduced to its length."""
    return [
        {
            "kind": oracle(request),
            "messages": [
                {
                    "role": message.role,
                    "content": (
                        f"<system prompt: {len(message.content or '')} chars>"
                        if message.role == "system"
                        else message.content
                    ),
                    "tool_calls": [call.function.name for call in message.tool_calls or ()],
                }
                for message in request.messages
            ],
        }
        for request in requests
    ]


def _event_lines(request) -> list[int]:
    """Every event ID whose public line (``#id>`` / ``#id|``) a request carries."""
    return [
        int(match)
        for message in request.messages
        for match in re.findall(r"(?:^|\n)#(\d+)[>|]", message.content or "")
    ]


class Provider(FakeLLMProvider):
    """Scripted replies; a hook may run after a numbered request is answered."""

    def __init__(self, responder) -> None:
        super().__init__(responder)
        self.after: dict[int, Callable[[], Awaitable[None]]] = {}

    async def _complete(self, request):
        response = await super()._complete(request)
        hook = self.after.pop(len(self.requests), None)
        if hook is not None:
            await hook()
        return response


def _create(name: str, seconds: int, identity: str) -> ChatResponse:
    return _call(
        "manage_schedule",
        {
            "action": "create",
            "name": name,
            "goal": f"{name}：检查报告",
            "trigger": {"type": "after", "seconds": seconds},
        },
        identity,
    )


def _ambient(env, text: str, key: str):
    return replace(
        chained(env, text, key),
        mentions_bot=False,
        segments=({"type": "text", "data": {"text": text}},),
    )


async def _compacted(database, tmp_path):
    """A group whose public checkpoint, paid by scheduled automation A, covers every event.

    The group turn creates two one-shot schedules (A after 1s, B after 30s). Two
    long ambient messages push the history over the compact trigger; A has no
    current chat event, so its public compact covers through the last event and
    leaves no raw tail. A ends silently.
    """
    phase: dict[str, Any] = {"name": "group", "start": 0, "compacts": []}

    def respond(request):
        if oracle(request) == "public_compact":
            phase["compacts"].append(phase["name"])
            return ChatResponse(f"PUBLIC_CHECKPOINT_{len(phase['compacts'])}", 0)
        if oracle(request) == "execution_compact":
            return ChatResponse("EXECUTION_CHECKPOINT", 0)
        number = len(provider.requests) - phase["start"]
        if phase["name"] == "group":
            return {
                1: _create("提醒A", 1, "create-a"),
                2: _create("提醒B", 30, "create-b"),
                3: _call("send", {"text": "好的，两个提醒都设好了"}, "deliver"),
            }.get(number, "NO_REPLY")
        if phase["name"] == "automation_b":
            return {
                1: _call("set_short_note", {"slot": 1, "text": "checked once"}, "note-1"),
                2: _call("set_short_note", {"slot": 2, "text": "checked twice"}, "note-2"),
            }.get(number, "NO_REPLY")
        return "NO_REPLY"

    provider = Provider(respond)
    env, harness, chat, settings = await _private_scene(
        database, tmp_path, provider, context_compact_trigger_tokens=TRIGGER
    )
    _, clock, dispatch = await _automation(env, chat, settings, database)
    first = await harness.processor.handle(
        chained(env, "设两个提醒", "set-reminders"), MemorySender()
    )
    assert first.reason == "chat", first
    for index in range(2):
        await harness.processor.handle(_ambient(env, HISTORY, f"ambient-{index}"), MemorySender())
    phase.update(name="automation_a", start=len(provider.requests))
    clock.advance(2)
    await dispatch()
    assert phase["compacts"] == ["automation_a"], phase
    projections = PromptProjectionRepository(database)
    checkpoint = await projections.read_checkpoint(env.context.conversation_id)
    assert checkpoint is not None
    async with database.read_session() as reader:
        events = list(
            await reader.scalars(
                select(ChatEventModel.id).where(
                    ChatEventModel.canonical_conversation_id == env.context.conversation_id
                )
            )
        )
        conversation = await reader.get(CanonicalConversationModel, env.context.conversation_id)
    # No raw tail: the checkpoint covers the Conversation's last event.
    assert checkpoint.selected_summary_coverage == max(events)
    return {
        "env": env,
        "harness": harness,
        "chat": chat,
        "provider": provider,
        "phase": phase,
        "clock": clock,
        "dispatch": dispatch,
        "projections": projections,
        "coverage": checkpoint.selected_summary_coverage,
        "summary": checkpoint.selected_summary_text,
        "events": sorted(events),
        "generation": conversation.generation,
    }


@pytest.mark.parametrize("arrival", [False, True], ids=["F1_no_arrival", "F2_arrival"])
async def test_next_scheduled_activation_does_not_reobserve_compacted_history(
    database, tmp_path, arrival
):
    """F1 (no arrival), F2 (a new group message arrives during the round)."""
    scene = await _compacted(database, tmp_path)
    env, harness, provider, phase = (
        scene["env"],
        scene["harness"],
        scene["provider"],
        scene["phase"],
    )
    coverage = scene["coverage"]
    phase.update(name="automation_b", start=len(provider.requests))
    arrived: dict[str, int] = {}
    if arrival:

        async def arrive() -> None:
            # The ordinary group ingress stores the message; no turn starts.
            await harness.processor.handle(
                _ambient(env, "NEW_GROUP_LINE arrived during the round", "late-arrival"),
                MemorySender(),
            )
            async with database.read_session() as reader:
                arrived["id"] = int(
                    await reader.scalar(
                        select(ChatEventModel.id).where(
                            ChatEventModel.native_message_id == "late-arrival"
                        )
                    )
                )

        provider.after[phase["start"] + 1] = arrive
    scene["clock"].advance(40)
    await scene["dispatch"]()
    requests = provider.requests[phase["start"] :]
    projection = await scene["projections"].read(env.context.conversation_id)
    assert projection is not None
    covered = {
        index: sorted({event_id for event_id in _event_lines(request) if event_id <= coverage})
        for index, request in enumerate(requests)
    }
    late = arrived.get("id")
    late_counts = [_event_lines(request).count(late) for request in requests] if late else []
    facts = {
        "case": "F2_arrival" if arrival else "F1_no_arrival",
        "coverage": coverage,
        "conversation_events_before_round": scene["events"],
        "public_compacts": phase["compacts"],
        "main_requests": [oracle(request) for request in requests],
        "covered_event_lines_per_request": covered,
        "late_event_id": late,
        "late_event_lines_per_request": late_counts,
        "projection_event_ids": sorted(projection.fragments.event_ids),
        "projection_summary_coverage": projection.selected_summary_coverage,
        "requests": _bodies(requests),
    }
    _artifact(facts["case"], facts)
    assert not any(covered.values()), facts
    assert not {event_id for event_id in projection.fragments.event_ids if event_id <= coverage}
    # Re-sent history must not buy another compact of either kind.
    assert [oracle(request) for request in requests] == ["main", "main", "main"], facts
    assert phase["compacts"] == ["automation_a"], facts
    assert projection.selected_summary_coverage == coverage
    if arrival:
        assert late is not None and late > coverage
        assert late_counts == [0, 1, 1], facts
        assert late in projection.fragments.event_ids


async def test_adopted_later_checkpoint_raises_the_observation_floor(database, tmp_path):
    """F3."""
    scene = await _compacted(database, tmp_path)
    env, harness, chat, provider, phase = (
        scene["env"],
        scene["harness"],
        scene["chat"],
        scene["provider"],
        scene["phase"],
    )
    first_coverage = scene["coverage"]
    config = await chat._runtime_config.snapshot()
    scope = ConversationScope.group(
        "80001", "20001", conversation_id=env.context.conversation_id, presence_id=env.presence
    )
    context = await chat._context_assembler.assemble_plugin(
        identity=scope, content="继续原 Work。", metadata={}, read_history=True, runtime=config
    )
    composition = await chat.runtime.main_turns.compose(
        inbound=None, context=context, runtime=config
    )
    assert composition.public_compaction is not None
    assert composition.observation_boundary is not None
    # While this activation is in flight, two long messages arrive and automation
    # B (no current event) publishes a later checkpoint covering them.
    for index in range(2):
        await harness.processor.handle(_ambient(env, HISTORY, f"later-{index}"), MemorySender())
    phase.update(name="automation_b_compact", start=len(provider.requests))
    scene["clock"].advance(40)
    await scene["dispatch"]()
    assert phase["compacts"] == ["automation_a", "automation_b_compact"], phase
    later = await scene["projections"].read_checkpoint(env.context.conversation_id)
    assert later is not None and later.selected_summary_coverage > first_coverage
    await harness.processor.handle(
        _ambient(env, "NEWER_THAN_SECOND_CHECKPOINT", "newer"), MemorySender()
    )
    async with database.read_session() as reader:
        newer = int(
            await reader.scalar(
                select(ChatEventModel.id).where(ChatEventModel.native_message_id == "newer")
            )
        )
    # The paid compact this activation restores is the older one; the current
    # published checkpoint owns the prefix (restore_compact_receipt's path).
    restored, summary = await current_public_compact(
        composition.public_compaction,
        {"conversation_id": env.context.conversation_id, "coverage": first_coverage, "items": []},
        scene["summary"],
    )
    assert restored["coverage"] == later.selected_summary_coverage
    adopted = await composition.public_compaction.adopt(
        summary, restored["coverage"], FrozenFragments.load(restored["items"])
    )
    boundary = await composition.observation_boundary(frozenset())
    observed = sorted(boundary.event_ids) if boundary is not None else []
    facts = {
        "case": "F3_adopted_later_checkpoint",
        "first_coverage": first_coverage,
        "adopted_coverage": restored["coverage"],
        "newer_event_id": newer,
        "observed_event_ids": observed,
        "adopted_messages": [message.content for message in adopted[1:]],
        "boundary_messages": [message.content for _, message in boundary.fragments]
        if boundary is not None
        else [],
    }
    _artifact(facts["case"], facts)
    assert observed == [newer], facts


async def test_exact_recovery_keeps_the_saved_checkpoint_floor(database, tmp_path):
    """F4, F4b."""
    scene = await _compacted(database, tmp_path)
    env, chat = scene["env"], scene["chat"]
    coverage = scene["coverage"]
    conversation_id = env.context.conversation_id
    config = await chat._runtime_config.snapshot()
    scope = ConversationScope.group(
        "80001", "20001", conversation_id=conversation_id, presence_id=env.presence
    )

    async def assemble():
        return await chat._context_assembler.assemble_plugin(
            identity=scope, content="继续原 Work。", metadata={}, read_history=True, runtime=config
        )

    # The original activation: a prompt with the checkpoint and no raw tail.
    repository = WorkRepository(database)
    lease = await repository.acquire(conversation_id, scene["generation"])
    assert lease is not None
    control = WorkControl(
        repository,
        lease,
        "recovery-824",
        message_source(),
        AsyncMock(),
        deployment=WorkDeployment(),
    )
    control.current = await repository.accept(
        lease, source_key="recovery-824", source=control.source, goal="original task"
    )
    token = current_work_control.set(control)
    try:
        original = await chat.runtime.main_turns.compose(
            inbound=None, context=await assemble(), runtime=config
        )
        session = WorkSession(control, CONTRACT)
        control.session = session
        await session.restore(TurnTranscript(original.messages))
        session.source_guard = WorkSourceGuard(original.read_version)
        assert await session.source_guard.check(control)
        # The paid response's call was never dispatched: exact recovery.
        call = ToolCall("undispatched", ToolFunction("set_short_note", "{}"))
        session.transcript.append(ChatMessage("assistant", "", tool_calls=(call,)))
        await session.save("response", (call,))
        saved = session.source_guard.snapshot()
    finally:
        current_work_control.reset(token)
    await repository.release(lease)
    lease = await repository.acquire(conversation_id, scene["generation"])
    assert lease is not None
    resumed = WorkControl(
        repository, lease, "recovery-824", control.source, AsyncMock(), deployment=WorkDeployment()
    )
    resumed.current = await repository.get(control.current["id"])
    token = current_work_control.set(resumed)
    try:
        context = await prepare_context(assemble, resumed, recovery_contract=CONTRACT)
        recovery = resumed.protocol_recovery_preparation
        assert recovery is not None
        recovered = await chat.runtime.main_turns.compose(
            inbound=None, context=context, runtime=config
        )
        assert recovered.observation_boundary is not None
        boundary = await recovered.observation_boundary(frozenset())
        legacy = deepcopy(saved)
        legacy["version"].pop("selected_summary_coverage", None)
        restored_legacy = WorkSourceGuard.restore(legacy)
        legacy_check = await restored_legacy.check(resumed)
    finally:
        current_work_control.reset(token)
    observed = sorted(boundary.event_ids) if boundary is not None else []
    facts = {
        "case": "F4_exact_recovery",
        "coverage": coverage,
        "saved_guard": saved,
        "observed_event_ids": observed,
        "boundary_messages": [message.content for _, message in boundary.fragments]
        if boundary is not None
        else [],
        "recovered_messages": [message.content for message in recovered.messages[1:]],
        "legacy_restored_coverage": getattr(
            restored_legacy.version, "selected_summary_coverage", "<field missing>"
        ),
        "legacy_check": legacy_check,
        "legacy_fingerprint": restored_legacy.fingerprint,
    }
    _artifact(facts["case"], facts)
    # F4
    assert not [event_id for event_id in observed if event_id <= coverage], facts
    assert saved["version"]["selected_summary_coverage"] == coverage, facts
    assert recovery.guard.version.selected_summary_coverage == coverage
    assert recovery.guard.fingerprint == saved["fingerprint"]
    # F4b
    assert restored_legacy.version.selected_summary_coverage == 0
    assert legacy_check
    assert restored_legacy.fingerprint == saved["fingerprint"]
