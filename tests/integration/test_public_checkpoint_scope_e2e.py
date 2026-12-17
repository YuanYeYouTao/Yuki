"""E2E: a public compact checkpoint covers exactly the events through its coverage.

Audit 2026-12-06 (base ``10f2795f``), two defects of the public compact (P):

* #767 the checkpoint coverage was the largest event ID of the compacted
  fragments. The trigger is frozen by ``append_current`` after events that
  arrived before the context was assembled, and the P request never contains
  it. A newer event in the compacted prefix pushed the coverage past the
  trigger; the next history read (``id > coverage``) skipped it, so the trigger
  vanished from the public history.
* #768 the checkpoint was valid only while ``prompt_source_revision`` (one
  counter per Conversation) was unchanged. Any event update bumps it, including
  the transcript of a brand-new voice message the checkpoint never covered.
  The next turn lost the checkpoint, re-read the whole generation and bought
  another P.

Failure cases written before the change (expected behavior after it):

A1 busy group, P at the round's first request: the trigger T arrives, a
   neighbour N lands before the context is assembled; P's coverage stays below
   T, N is not in the P request, and the next turn shows T and N once each.
A2 the same with a mid-round P (T is already published; after P it is a hole
   of the checkpoint): the next turn shows T and N once each.
A3 a window frozen out of order by an earlier turn ([.., N, T]): no cut between
   N and T, so no retained event has an ID at or below the coverage
   (``tests/unit/test_compact_checkpoint_regressions.py``).
A4 an in-order window keeps the largest fitting complete prefix, so the P
   request bytes are unchanged for the common case (same unit file).
A5 no legal cut fits: no P is planned; the existing E / continue path applies.
B1 a compacted group gets a new voice message; its transcript is stored before
   the turn: the turn reads the paid checkpoint and only the newer raw window,
   and buys no P (physical P count unchanged); the projection keeps the summary.
B2 content, recall, metadata changes and deletion of an event newer than the
   coverage keep the checkpoint; the raw window is rebuilt as before.
B3 the same changes to an event the checkpoint covers retire it: the next turn
   has no checkpoint and reads from the generation start (and may buy P again).
B4 a Conversation owner change (kind, person, space) retires its checkpoint.
B5 an event moved between Conversations retires a checkpoint of either side
   that covers it.
B6 ``/ai new`` (generation, starts_after) keeps excluding the old checkpoint.
B7 migration 0172 installs the current triggers, and retires checkpoints the
   old rule had already invalidated (stale source revision), because the old
   triggers did not record whether a covered event changed.

Processor, Main, compaction, the canonical ingress, ASR persistence and SQLite
are real; model replies are scripted. Each case writes
``test-results/public-checkpoint-scope/<case>.json``.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, text
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_model_invocation_request_kind_e2e import chained, oracle, tool
from tests.support.compact_trigger import compact_trigger  # noqa: F401
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.social_identity_cases import social_env
from tests.unit.test_auto_reply_merge import VOICE_REQUIREMENT, _asr

from yuki.conversation.projection_models import PromptProjectionModel
from yuki.conversation.scope_repository import ConversationScopeRepository
from yuki.domain.messages import AttachmentKind, ChatResponse, MessageAttachment
from yuki.llm.fake import FakeLLMProvider
from yuki.persistence.models import ChatEventModel

# Set from the measured fixed prefix (tests/support/compact_trigger.py) before each test.
TRIGGER = 0
HISTORY = "HISTORY_FACT shared earlier discussion; " * 850
ROUND = "round detail; " * 300
SENDS = [f"PART_{index} " + ROUND for index in range(1, 7)]
CHECKPOINT = "PUBLIC_CHECKPOINT"
TRIGGER_TEXT = "OVERTAKEN_TRIGGER please answer this"
NEIGHBOUR = "NEIGHBOUR_LINE arrived before assembly"
LARGE_NEIGHBOUR = NEIGHBOUR + " " + "neighbour detail; " * 1200
ARTIFACTS = Path(__file__).resolve().parents[2] / "test-results" / "public-checkpoint-scope"


@pytest.fixture(autouse=True)
def _measured_trigger(compact_trigger: int) -> None:  # noqa: F811
    global TRIGGER
    TRIGGER = compact_trigger


def _artifact(case: str, value: dict[str, Any]) -> None:
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    (ARTIFACTS / f"{case}.json").write_text(
        json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )


async def _scene(database, tmp_path, respond):
    env = await social_env(database, tmp_path)
    provider = FakeLLMProvider(respond)
    harness = build_harness(
        database,
        make_settings(
            database.url, enabled_groups_csv="20001", context_compact_trigger_tokens=TRIGGER
        ),
        provider,
    )
    bind_main_contract(harness, tmp_path)
    chat = harness.processor._chat
    chat._tools.social_service = env.service
    env.service.runtime_config = chat._runtime_config
    return env, harness, provider


def _responder(state: dict[str, Any]):
    """Seed a long history; a round of sends crosses the trigger when asked."""

    def respond(request):
        kind = oracle(request)
        if kind == "public_compact":
            state.setdefault("public_compacts", []).append(request)
            return ChatResponse(CHECKPOINT, 0)
        if kind == "execution_compact":
            return ChatResponse("EXECUTION_CHECKPOINT", 0)
        if state["phase"] == "seed" and not state.get("seeded"):
            state["seeded"] = True
            return tool("send", {"text": HISTORY}, "seed-history")
        if state["phase"] == "round" and state.setdefault("parts", 0) < state.get("sends", 0):
            state["parts"] += 1
            return tool("send", {"text": SENDS[state["parts"] - 1]}, f"part-{state['parts']}")
        return ChatResponse("NO_REPLY", 0)

    return respond


async def _event(database, native_id: str) -> ChatEventModel:
    async with database.read_session() as reader:
        row = await reader.scalar(
            select(ChatEventModel).where(ChatEventModel.native_message_id == native_id)
        )
        assert row is not None, native_id
        return row


def _lines(request, event_id: int) -> list[str]:
    """Every request message that carries the event's public line."""
    return [
        message.content or ""
        for message in request.messages
        if re.search(rf"(^|\n)#{event_id}[>|]", message.content or "")
    ]


def _body(request) -> str:
    return "\n".join(message.content or "" for message in request.messages)


async def _checkpoint(database) -> tuple[str | None, int, str | None]:
    async with database.read_session() as reader:
        row = await reader.scalar(select(PromptProjectionModel))
        assert row is not None
        return row.selected_summary_text, row.selected_summary_coverage, row.invalidated_reason


@pytest.mark.parametrize("moment", ["initial", "mid_round"])
async def test_trigger_overtaken_before_assembly_stays_in_public_history(
    database, tmp_path, monkeypatch, moment
):
    """A1 (initial), A2 (mid_round)."""
    state: dict[str, Any] = {"phase": "seed", "sends": len(SENDS) if moment == "mid_round" else 0}
    env, harness, provider = await _scene(database, tmp_path, _responder(state))
    original = ConversationScopeRepository.prepare_prompt_snapshot

    async def prepare_prompt_snapshot(self, *args, **kwargs):
        # The neighbour reaches the ledger after the trigger, before this turn
        # reads its history: a busy group.
        if state["phase"] == "round" and not state.get("neighbour"):
            state["neighbour"] = True
            neighbour = LARGE_NEIGHBOUR if moment == "initial" else NEIGHBOUR
            await harness.processor.handle(
                replace(
                    chained(env, neighbour, "neighbour"),
                    mentions_bot=False,
                    segments=({"type": "text", "data": {"text": neighbour}},),
                ),
                MemorySender(),
            )
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(
        ConversationScopeRepository, "prepare_prompt_snapshot", prepare_prompt_snapshot
    )
    await harness.processor.handle(chained(env, "Please record this.", "seed"), MemorySender())
    state["phase"] = "round"
    before = len(provider.requests)
    first = await harness.processor.handle(chained(env, TRIGGER_TEXT, "trigger"), MemorySender())
    round_requests = provider.requests[before:]
    trigger = await _event(database, "trigger")
    neighbour = await _event(database, "neighbour")
    summary, coverage, _ = await _checkpoint(database)
    state["phase"] = "next"
    before = len(provider.requests)
    following = await harness.processor.handle(
        chained(env, "Anything else?", "next-turn"), MemorySender()
    )
    next_requests = provider.requests[before:]
    (public,) = state["public_compacts"]
    trigger_lines = _lines(next_requests[0], trigger.id) if next_requests else []
    neighbour_lines = _lines(next_requests[0], neighbour.id) if next_requests else []
    _artifact(
        f"overtaken-trigger-{moment}",
        {
            "trigger_event_id": trigger.id,
            "neighbour_event_id": neighbour.id,
            "round_requests": [oracle(request) for request in round_requests],
            "public_compact_has_neighbour": NEIGHBOUR in _body(public),
            "checkpoint": {"summary": summary, "coverage": coverage},
            "next_turn_requests": [oracle(request) for request in next_requests],
            "next_turn_trigger_lines": len(trigger_lines),
            "next_turn_neighbour_lines": len(neighbour_lines),
        },
    )

    assert first.reason == "chat", first
    # Precondition: the neighbour is newer than the trigger and was in the
    # history this turn assembled; the turn bought exactly one P.
    assert trigger.id < neighbour.id
    assert [oracle(request) for request in round_requests].count("public_compact") == 1
    if moment == "initial":
        assert oracle(round_requests[0]) == "public_compact"
    else:
        assert oracle(round_requests[0]) == "main"
    # The checkpoint stops below the trigger; the newer neighbour is not in P.
    assert summary == CHECKPOINT
    assert coverage < trigger.id
    assert NEIGHBOUR not in _body(public)
    assert "HISTORY_FACT" in _body(public)
    # The next turn keeps both events once each, after the checkpoint.
    assert following.reason == "chat", following
    assert [oracle(request) for request in next_requests] == ["main"]
    assert CHECKPOINT in _body(next_requests[0])
    assert "HISTORY_FACT" not in _body(next_requests[0])
    assert len(trigger_lines) == 1 and TRIGGER_TEXT in trigger_lines[0], trigger_lines
    assert len(neighbour_lines) == 1 and NEIGHBOUR in neighbour_lines[0], neighbour_lines


def _voice(message):
    return replace(
        message,
        text="",
        segments=(
            {"type": "at", "data": {"qq": "80001"}},
            {"type": "record", "data": {"file": "synthetic.amr"}},
        ),
        attachments=(
            MessageAttachment(AttachmentKind.AUDIO, "voice", segment_index=1, file="synthetic.amr"),
        ),
    )


async def _compacted_group(database, tmp_path):
    """A group whose public history was compacted once by a mid-round P."""
    state: dict[str, Any] = {"phase": "seed", "sends": len(SENDS)}
    env, harness, provider = await _scene(database, tmp_path, _responder(state))
    await harness.processor.handle(chained(env, "Please record this.", "seed"), MemorySender())
    state["phase"] = "round"
    await harness.processor.handle(chained(env, "Deliver the parts.", "round"), MemorySender())
    assert len(state["public_compacts"]) == 1
    summary, coverage, _ = await _checkpoint(database)
    assert summary == CHECKPOINT
    state["phase"] = "next"
    return env, harness, provider, state, coverage


async def test_newer_voice_transcript_keeps_the_paid_checkpoint(database, tmp_path):
    """B1, then B3 on a covered event as the control."""
    env, harness, provider, state, coverage = await _compacted_group(database, tmp_path)
    _asr(harness.processor)
    async with database.read_session() as reader:
        revision = await reader.scalar(
            text("SELECT prompt_source_revision FROM canonical_conversations")
        )

    before = len(provider.requests)
    voice = await harness.processor.handle(_voice(chained(env, "", "voice")), MemorySender())
    voice_requests = provider.requests[before:]
    voice_event = await _event(database, "voice")
    async with database.read_session() as reader:
        after_voice = await reader.scalar(
            text("SELECT prompt_source_revision FROM canonical_conversations")
        )
    voice_checkpoint = await _checkpoint(database)
    # Physical P requests the model received, through the voice turn.
    compacts_through_voice = len(state["public_compacts"])

    # Control: a correction of an event the checkpoint covers retires it.
    seed = await _event(database, "seed")
    async with database.immediate_session() as writer:
        await writer.execute(
            text("UPDATE chat_events SET content='Please record this, corrected.' WHERE id=:id"),
            {"id": seed.id},
        )
    retired = await _checkpoint(database)
    before = len(provider.requests)
    corrected = await harness.processor.handle(
        chained(env, "After the correction?", "after-correction"), MemorySender()
    )
    corrected_requests = provider.requests[before:]
    _artifact(
        "newer-voice-transcript",
        {
            "coverage": coverage,
            "voice_event_id": voice_event.id,
            "source_revision": {"before_voice": revision, "after_voice": after_voice},
            "voice_turn_requests": [oracle(request) for request in voice_requests],
            "voice_turn_main_has_checkpoint": CHECKPOINT in _body(voice_requests[0]),
            "voice_turn_main_has_covered_history": "HISTORY_FACT" in _body(voice_requests[0]),
            "checkpoint_after_voice": voice_checkpoint,
            "checkpoint_after_covered_correction": retired,
            "correction_turn_requests": [oracle(request) for request in corrected_requests],
            "public_compacts_through_voice": compacts_through_voice,
            "public_compacts_total": len(state["public_compacts"]),
        },
    )

    # Precondition: the voice message is newer than the checkpoint and its
    # stored transcript advanced the Conversation's source revision.
    assert voice.reason == "chat", voice
    assert voice_event.id > coverage
    assert VOICE_REQUIREMENT in (voice_event.audio_transcript or "")
    assert after_voice > revision
    # B1: the paid checkpoint stays; no P is bought; only newer events are raw.
    assert [oracle(request) for request in voice_requests] == ["main"]
    assert CHECKPOINT in _body(voice_requests[0])
    assert "HISTORY_FACT" not in _body(voice_requests[0])
    assert VOICE_REQUIREMENT in _body(voice_requests[0])
    assert voice_checkpoint[:2] == (CHECKPOINT, coverage)
    assert compacts_through_voice == 1
    # B3: the covered correction retires the checkpoint; the whole generation
    # is read again and the over-trigger request compacts it again.
    assert retired[:2] == (None, 0)
    assert corrected.reason == "chat", corrected
    assert oracle(corrected_requests[0]) == "public_compact"
    assert "Please record this, corrected." in _body(corrected_requests[0])
    assert len(state["public_compacts"]) == 2


_CHANGES = {
    "content": "UPDATE chat_events SET content='changed source' WHERE id=:event",
    "audio": "UPDATE chat_events SET audio_transcript='real ASR source' WHERE id=:event",
    "nickname": "UPDATE chat_events SET sender_nickname='changed nickname' WHERE id=:event",
    "delete": "DELETE FROM chat_events WHERE id=:event",
    "move": "UPDATE chat_events SET canonical_conversation_id=:other WHERE id=:event",
    "owner": "UPDATE canonical_conversations SET space_id=:space WHERE id=:owner",
    "reset": (
        "UPDATE canonical_conversations SET generation=generation+1, "
        "starts_after_event_id=last_event_id WHERE id=:owner"
    ),
}
_CASES = [
    *(
        (change, target)
        for change in ("content", "audio", "nickname", "delete", "move")
        for target in ("covered", "newer")
    ),
    ("owner", None),
    ("reset", None),
]


async def _publish(database, scope, summary: str) -> tuple[str, int]:
    from yuki.conversation.frozen_fragments import FrozenFragments
    from yuki.conversation.projections import PromptProjectionRepository
    from yuki.persistence.event_repository import EventLedgerRepository

    version, events = await EventLedgerRepository(database).read_scope_context(scope, limit=100)
    coverage = max(event.id for event in events)
    publication = await PromptProjectionRepository(database).prepare_commit(
        view_key=version.conversation_id,
        conversation_id=version.conversation_id,
        generation=version.generation,
        expected_source_revision=version.prompt_source_revision,
        starts_after_event_id=version.starts_after_event_id,
        context_key="checkpoint-scope",
        fragments=FrozenFragments.load([]),
        rebuild_reason="compact",
        selected_summary_text=summary,
        selected_summary_coverage=coverage,
        selected_summary_kind="compact",
        selected_summary_renderer=2,
    )
    async with database.immediate_session() as writer:
        await publication(writer)
    assert version.conversation_id is not None
    return version.conversation_id, coverage


async def _current(database, conversation_id: str) -> tuple[str | None, int] | None:
    from yuki.conversation.projections import current_checkpoint_query

    async with database.read_session() as reader:
        row = await reader.scalar(current_checkpoint_query(conversation_id))
        return (row.selected_summary_text, row.selected_summary_coverage) if row else None


@pytest.mark.parametrize(("change", "target"), _CASES, ids=[f"{c}-{t}" for c, t in _CASES])
async def test_only_a_covered_event_change_retires_the_checkpoint(
    database, tmp_path, change, target
):
    """B2 (newer), B3 (covered), B4 (owner), B5 (move), B6 (reset)."""
    from tests.support.canonical_identity import ensure_space
    from tests.support.event_seed import seed_scoped_event

    from yuki.domain.conversations import ConversationScope
    from yuki.persistence.scoped_event_uow import ScopedEventLedgerUnitOfWork

    env = await social_env(database, tmp_path)
    writer = ScopedEventLedgerUnitOfWork(database)
    scope = ConversationScope.group(env.bot.self_id, "20001")
    other_scope = ConversationScope.group(env.bot.self_id, "20002")
    async with database.immediate_session() as session:
        other_space = await ensure_space(session, "20002")

    async def seed(group_scope, key: str):
        result = await seed_scoped_event(
            writer,
            scope=group_scope,
            origin_key=key,
            sender_user_id="10001",
            direction="inbound",
            content=key,
        )
        return result.event.id

    await seed(scope, "covered-1")
    await seed(scope, "covered-2")
    owner, coverage = await _publish(database, scope, "COVERED_CHECKPOINT")
    newer = await seed(scope, "newer voice")
    await seed(other_scope, "other group")
    other, other_coverage = await _publish(database, other_scope, "OTHER_CHECKPOINT")
    event = coverage if target == "covered" else newer
    async with database.immediate_session() as session:
        await session.execute(
            text(_CHANGES[change]),
            {"event": event, "owner": owner, "other": other, "space": other_space},
        )
    actual = await _current(database, owner)
    actual_other = await _current(database, other)
    _artifact(
        f"change-{change}-{target}",
        {
            "coverage": coverage,
            "changed_event": event if target else None,
            "checkpoint": actual,
            "other_coverage": other_coverage,
            "other_checkpoint": actual_other,
        },
    )

    assert actual == (("COVERED_CHECKPOINT", coverage) if target == "newer" else None)
    # The other Conversation's checkpoint covers both moved candidates.
    other_kept = ("OTHER_CHECKPOINT", other_coverage)
    assert actual_other == (None if change == "move" else other_kept)
