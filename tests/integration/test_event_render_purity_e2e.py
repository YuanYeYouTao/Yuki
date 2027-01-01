"""E2E: one chat event always renders to the same public text.

Production shape (2026-12-05, private conversation ``3a45e0``; task book
``docs/history/2026-12/Yuki-事件呈现纯函数化任务书-2026-12-05.md``): twelve turns in a
row failed before any model request with ``ProjectionConflict("selected
representation is immutable")``. Main froze the trigger in its prepared form
(quoted body, ``[本轮附件索引]`` with live cache state, attachment material). A
mid-round public compact left the trigger a hole of the new checkpoint; the next
turn re-rendered the hole from its chat event, which differed from the frozen
bytes, and every later commit of that generation was rejected. The renderer also
read facts that are not the event's own: the reply target's name ("内容不可用"
once the target left the capture), the cause's current Space name, the plugin
cause's source/type.

Failure cases written before the change (expected behavior after it):

F1 a trigger with a file crosses the trigger mid-round and its media item turns
   ``cached`` before the next turn: the next turn reaches the model; the frozen
   trigger is its pure event rendering; the attachment index rides only in the
   round's request tail after the trigger.
F2 a reply whose target the checkpoint covers: the envelope is ``回复:#T`` in the
   frozen form and in every later rendering (no name, no ``内容不可用``).
F3 a quote of a message that never reached the ledger (text and a file): the
   event keeps the platform's quote as its own snapshot; history writes
   ``回复:账本外消息``; the round tail expands the quote; ``read_chat`` returns
   the snapshot.
F4 a voice trigger: the turn's voice prompt and partial-failure note ride only in
   the tail; the frozen bytes equal the next turn's re-rendering.
F5 a relayed Yuki line and a plugin proactive line, then the Space is renamed:
   both envelopes name only the cause's event ID and the bytes do not change.
F6 a trigger and a same-sender neighbour within five minutes (and across the
   local day), both holes after a mid-round compact: the next turn shows each
   with the event IDs and bytes it was frozen with.
F7 the character display name or the timezone changes: the next turn rebuilds the
   public window once (``renderer_settings``); the turn after it appends again.
F8 Yuki sends a private file and the user quotes it: the outbound event has the
   platform message ID and the quote links to it.
F9 Yuki sends two group files with the same name and the user quotes the second:
   the quote links by the upload's ``file_id``, never by name; a duplicated
   ``file_id`` stays unresolved.
F10 the migration invalidated every projection (``event_render_purity``): the
   next turn rebuilds and reaches the model.

Processor, Main, compaction, Social, the canonical ingress and SQLite are real;
model replies are scripted and the QQ connection is a fake SnowLuma. Each case
writes ``test-results/event-render-purity/<case>.json``.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_model_invocation_request_kind_e2e import chained, oracle, tool
from tests.support.canonical_identity import ensure_space
from tests.support.compact_trigger import compact_trigger  # noqa: F401
from tests.support.event_seed import seed_scoped_event
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.social_identity_cases import Bot, social_env
from tests.support.workspace_snapshots import snapshot_bytes
from tests.unit.test_auto_reply_merge import VOICE_REQUIREMENT, _asr

from yuki.asr.service import AudioInput
from yuki.conversation.frozen_fragments import FrozenFragments
from yuki.conversation.projection_models import PromptProjectionModel
from yuki.conversation.scope_repository import ConversationScopeRepository
from yuki.domain.conversations import ConversationScope, ScopeType
from yuki.domain.messages import (
    AttachmentKind,
    ChatResponse,
    InboundMessage,
    MessageAttachment,
    SenderIdentity,
)
from yuki.event_prompt import ChatEventPromptRenderer
from yuki.identity.db_models import CanonicalSpaceModel
from yuki.identity.ingress import CanonicalIngressResolver
from yuki.llm.fake import FakeLLMProvider
from yuki.persistence.models import ChatEventModel, ConversationMediaItemModel
from yuki.persistence.repository_helpers import _event_record
from yuki.persistence.scoped_event_uow import ScopedEventLedgerUnitOfWork

# Set from the measured fixed prefix (tests/support/compact_trigger.py) before each test.
TRIGGER = 0
HISTORY = "HISTORY_FACT shared earlier discussion; " * 850
ROUND = "round detail; " * 300
SENDS = [f"PART_{index} " + ROUND for index in range(1, 7)]
TEXT = "PURE_TRIGGER look at this"
QUOTED = "QUOTED_OFF_LEDGER_LINE"
NEIGHBOUR = "NEIGHBOUR_LINE right after the trigger"
ARTIFACTS = Path(__file__).resolve().parents[2] / "test-results" / "event-render-purity"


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


class _Provider(FakeLLMProvider):
    """Scripted replies; an optional hook runs real ingress before a reply."""

    def __init__(self, responder, hook=None):
        super().__init__(responder)
        self.hook = hook

    async def _complete(self, request):
        if self.hook is not None:
            await self.hook(request)
        return await super()._complete(request)


def _frozen_spy(monkeypatch) -> list[tuple[int, str]]:
    frozen: list[tuple[int, str]] = []
    original = FrozenFragments.append_current

    def append_current(self, event_id, message):
        frozen.append((event_id, message.content or ""))
        return original(self, event_id, message)

    monkeypatch.setattr(FrozenFragments, "append_current", append_current)
    return frozen


async def _scene(database, tmp_path, respond, *, hook=None, **settings):
    env = await social_env(database, tmp_path)
    provider = _Provider(respond, hook)
    harness = build_harness(
        database,
        make_settings(
            database.url,
            enabled_groups_csv="20001",
            context_compact_trigger_tokens=TRIGGER,
            **settings,
        ),
        provider,
    )
    bind_main_contract(harness, tmp_path)
    chat = harness.processor._chat
    chat._tools.social_service = env.service
    env.service.runtime_config = chat._runtime_config
    return env, harness, provider


def _round_responder(state: dict[str, Any]):
    """Seed a long history, then a round of sends that crosses the trigger."""

    def respond(request):
        kind = oracle(request)
        if kind == "public_compact":
            return ChatResponse("PUBLIC_CHECKPOINT", 0)
        if kind == "execution_compact":
            return ChatResponse("EXECUTION_CHECKPOINT", 0)
        if state["phase"] == "seed" and not state.get("seeded"):
            state["seeded"] = True
            return tool("send", {"text": HISTORY}, "seed-history")
        if state["phase"] == "round" and state.setdefault("parts", 0) < len(SENDS):
            state["parts"] += 1
            return tool("send", {"text": SENDS[state["parts"] - 1]}, f"part-{state['parts']}")
        return ChatResponse("NO_REPLY", 0)

    return respond


async def _event(database, native_id: str):
    async with database.read_session() as reader:
        row = await reader.scalar(
            select(ChatEventModel).where(ChatEventModel.native_message_id == native_id)
        )
        return _event_record(row)


def _pure(harness, row) -> str:
    settings = harness.processor._settings
    return (
        ChatEventPromptRenderer(
            self_name=settings.character_identity.display_name,
            timezone=settings.default_timezone,
        )
        .reference_message(row)
        .content
        or ""
    )


def _history_line(request, event_id: int) -> list[str]:
    """Every request message that carries the event's public line."""
    return [
        message.content or ""
        for message in request.messages
        if re.search(rf"(^|\n)#{event_id}[>|]", message.content or "")
    ]


def _with_material(message, scenario):
    mention = {"type": "at", "data": {"qq": "80001"}}
    text = {"type": "text", "data": {"text": TEXT}}
    if scenario == "file":
        return replace(
            message,
            attachments=(
                MessageAttachment(AttachmentKind.FILE, "file", segment_index=2, file="native"),
            ),
            segments=(
                mention,
                text,
                {"type": "file", "data": {"file": "native", "name": "report.csv", "file_size": 3}},
            ),
        )
    if scenario == "reply":
        # A quote of the seed message, which the mid-round compact covers.
        return replace(
            message,
            segments=(mention, text),
            reply_to_message_id="seed",
            reply_text="Please record this.",
        )
    if scenario == "voice":
        return replace(
            message,
            text="",
            segments=(mention, {"type": "record", "data": {"file": "synthetic.amr"}}),
            attachments=(
                MessageAttachment(
                    AttachmentKind.AUDIO, "voice", segment_index=1, file="synthetic.amr"
                ),
            ),
        )
    # A quoted message with a file that never reached the ledger.
    return replace(
        message,
        segments=(mention, text),
        reply_to_message_id="never-ingested",
        reply_text=QUOTED,
        # OneBot derives the quote text from these segments.
        reply_segments=(
            {"type": "text", "data": {"text": QUOTED}},
            {"type": "file", "data": {"file": "quoted", "name": "quoted.csv", "file_size": 5}},
        ),
        reply_attachments=(
            MessageAttachment(AttachmentKind.FILE, "file", source="reply", file="quoted"),
        ),
    )


@pytest.mark.parametrize("scenario", ["file", "reply", "off_ledger", "voice"])
async def test_trigger_freezes_its_pure_form_and_survives_mid_round_compact(
    database, tmp_path, monkeypatch, scenario
):
    """F1 (file), F2 (reply), F3 (off_ledger), F4 (voice)."""
    state: dict[str, Any] = {"phase": "seed"}
    env, harness, provider = await _scene(database, tmp_path, _round_responder(state))
    if scenario == "voice":
        asr = _asr(harness.processor)
        asr.prepare.return_value = AudioInput(
            transcript=asr.prepare.return_value.transcript, error="no_speech"
        )
    frozen = _frozen_spy(monkeypatch)

    await harness.processor.handle(chained(env, "Please record this.", "seed"), MemorySender())
    seed = await _event(database, "seed")
    state["phase"] = "round"
    before = len(provider.requests)
    message = _with_material(chained(env, TEXT, "trigger"), scenario)
    first = await harness.processor.handle(message, MemorySender())
    round_requests = provider.requests[before:]
    assert first.reason == "chat", first
    # Precondition: the round crossed the trigger and took one public compact.
    assert [oracle(request) for request in round_requests].count("public_compact") == 1
    trigger = await _event(database, "trigger")
    pure = _pure(harness, trigger)
    trigger_frozen = [content for event_id, content in frozen if event_id == trigger.id]
    round_tail = round_requests[0].messages[-1].content or ""

    if scenario == "file":
        # F1: the media item turns cached between turns (view_file/copy_file).
        async with database.immediate_session() as writer:
            await writer.execute(
                update(ConversationMediaItemModel)
                .where(ConversationMediaItemModel.source_event_id == trigger.id)
                .values(cache_status="cached", cache_name="report.csv")
            )
    state["phase"] = "next"
    before = len(provider.requests)
    following = await harness.processor.handle(
        chained(env, "Anything else?", "next-turn"), MemorySender()
    )
    next_requests = provider.requests[before:]
    read_chat = (
        await env.service.execute("read_chat", {"around": trigger.id, "context": 0}, env.context)
        if scenario == "off_ledger"
        else None
    )
    later = _history_line(next_requests[0], trigger.id) if next_requests else []
    _artifact(
        f"trigger-{scenario}",
        {
            "round_requests": [oracle(request) for request in round_requests],
            "trigger_frozen": trigger_frozen,
            "pure_rendering": pure,
            "round_tail_after_trigger": round_tail.partition(pure)[2] if pure else round_tail,
            "next_turn_reason": following.reason,
            "next_turn_requests": [oracle(request) for request in next_requests],
            "next_turn_trigger_lines": later,
            "read_chat": read_chat,
        },
    )

    # The next turn reaches the model (no ProjectionConflict).
    assert following.reason == "chat", following
    assert [oracle(request) for request in next_requests] == ["main"]
    # The trigger is frozen in its pure event form, every time it is frozen.
    assert trigger_frozen and set(trigger_frozen) == {pure}, trigger_frozen
    # The round request sends the same pure line, then the turn-only tail.
    assert pure in round_tail, round_tail
    tail = round_tail[round_tail.index(pure) + len(pure) :]
    # The next turn shows the trigger once, byte for byte as frozen.
    assert later == [pure], later
    material = "\n".join(message.content or "" for message in next_requests[0].messages)
    for marker in ("[本轮附件索引]", "[回复的消息]", "[本轮附件资料", "[请回应本轮语音"):
        assert marker not in pure and marker not in material

    if scenario == "file":
        assert "[本轮附件索引]" in tail and f"#{trigger.id}>" in tail
        assert '"cache_status"' not in pure
    if scenario == "reply":
        # F2: a linked reply carries only the target's internal ID.
        assert f"回复:#{seed.id}>" in pure or f"回复:#{seed.id}|" in pure, pure
        assert "内容不可用" not in pure
        assert re.split(r"[|>]", pure.split("回复:")[1])[0] == f"#{seed.id}", pure
    if scenario == "off_ledger":
        # F3: the platform's quote is the event's own snapshot.
        context = next(
            segment["data"] for segment in trigger.segments if segment["type"] == "yuki_context"
        )
        snapshot = context["reply_text"]
        assert QUOTED in snapshot and "quoted.csv" in snapshot
        assert "回复:账本外消息" in pure and QUOTED not in pure
        assert f"[回复的消息]\n{json.dumps(snapshot, ensure_ascii=False)}" in tail
        assert "[本轮附件索引]" in tail
        (item,) = [entry for entry in read_chat["events"] if entry["event_id"] == trigger.id]
        assert item["quote"] == snapshot
    if scenario == "voice":
        # F4: the persisted transcript is an event fact; the turn's prompt and
        # the partial-failure note are turn-only.
        assert VOICE_REQUIREMENT in pure
        assert "[当前消息的语音转写" in tail and "部分语音未识别" in tail
        assert "部分语音未识别" not in pure


async def test_cause_envelopes_name_only_event_ids_across_space_rename(database, tmp_path):
    """F5: relay and plugin proactive envelopes keep their bytes after a rename."""
    env = await social_env(database, tmp_path)
    writer = ScopedEventLedgerUnitOfWork(database)
    group = ConversationScope.group("80001", "20001", presence_id=env.presence)
    async with database.immediate_session() as session:
        other_space = await ensure_space(session, "20002")
    request = await seed_scoped_event(
        writer,
        scope=ConversationScope.group("80001", "20002"),
        origin_key="private-request",
        sender_user_id="10001",
        direction="inbound",
        content="please tell the other group",
    )
    external = await seed_scoped_event(
        writer,
        scope=group,
        origin_key="external-cause",
        sender_user_id="80001",
        direction="external",
        content="weather alert",
        origin="plugin_background",
        event_kind="external_event",
        source_plugin_id="weather",
        external_source="weather-feed",
        external_event_key="alert-1",
        external_event_type="alert",
        external_payload={"level": "high"},
        external_target_id="20001",
    )
    relay = await seed_scoped_event(
        writer,
        scope=group,
        origin_key="relay-out",
        sender_user_id="80001",
        direction="outbound",
        content="RELAYED_LINE",
        caused_by_event_id=request.event.id,
    )
    proactive = await seed_scoped_event(
        writer,
        scope=group,
        origin_key="plugin-out",
        sender_user_id="80001",
        direction="outbound",
        content="PLUGIN_LINE",
        origin="plugin_background",
        caused_by_event_id=external.event.id,
    )

    async def rendered() -> dict[int, str]:
        snapshot = await ConversationScopeRepository(database).prepare_prompt_snapshot(
            replace(
                group,
                conversation_id=env.context.conversation_id,
                key=f"conversation:{env.context.conversation_id}",
            ),
            self_name="Yuki",
            timezone="Asia/Shanghai",
        )
        _, individual = snapshot.source.render(
            snapshot.raw_events,
            through_event_id=snapshot.raw_tail_end_event_id,
            current_event_id=None,
        )
        return {ids[0]: message.content or "" for ids, message in individual}

    before = await rendered()
    async with database.immediate_session() as session:
        await session.execute(
            update(CanonicalSpaceModel)
            .where(CanonicalSpaceModel.id.in_((env.space, other_space)))
            .values(name="RENAMED_SPACE")
        )
    after = await rendered()
    _artifact(
        "cause-envelopes",
        {"before": before, "after": after, "relay": relay.event.id, "plugin": proactive.event.id},
    )
    assert after == before
    relay_line, plugin_line = before[relay.event.id], before[proactive.event.id]
    assert f'|转达:#{request.event.id}>"RELAYED_LINE"' in relay_line, relay_line
    assert f"｜主动消息｜由外部事件 #{external.event.id} 触发]\n" in plugin_line, plugin_line
    for line in (relay_line, plugin_line):
        assert "RENAMED_SPACE" not in line and "weather" not in line and "来自群" not in line


@pytest.mark.parametrize("window", ["same_window", "cross_day"])
async def test_trigger_and_neighbour_keep_their_frozen_fragments_after_compact(
    database, tmp_path, monkeypatch, window
):
    """F6: holes re-render with the same event IDs and bytes they were frozen with."""
    state: dict[str, Any] = {"phase": "seed"}
    base = datetime.now(UTC).replace(microsecond=0)
    if window == "cross_day":
        # 23:59:30 and 00:00:30 in UTC+8.
        base = base.replace(hour=15, minute=59, second=30)
    neighbour_at = base + timedelta(minutes=1)
    published: dict[int, list[tuple[tuple[int, ...], str]]] = {}
    original = FrozenFragments.extend_history

    def extend_history(self, grouped, individual):
        result = original(self, grouped, individual)
        for fragment in result.iter_fragments():
            for event_id in fragment.event_ids:
                published.setdefault(event_id, []).append(
                    (fragment.event_ids, fragment.message.content or "")
                )
        return result

    monkeypatch.setattr(FrozenFragments, "extend_history", extend_history)
    holder: dict[str, Any] = {}

    async def hook(request):
        # Before Yuki's first line of the round, so trigger and neighbour are adjacent.
        if state["phase"] == "round" and "neighbour" not in holder and oracle(request) == "main":
            holder["neighbour"] = True
            await holder["harness"].processor.handle(
                replace(
                    chained(holder["env"], NEIGHBOUR, "neighbour"),
                    mentions_bot=False,
                    segments=({"type": "text", "data": {"text": NEIGHBOUR}},),
                    occurred_at=neighbour_at,
                ),
                MemorySender(),
            )

    env, harness, provider = await _scene(database, tmp_path, _round_responder(state), hook=hook)
    holder.update(env=env, harness=harness)
    frozen = _frozen_spy(monkeypatch)
    await harness.processor.handle(chained(env, "Please record this.", "seed"), MemorySender())
    state["phase"] = "round"
    before = len(provider.requests)
    first = await harness.processor.handle(
        replace(chained(env, TEXT, "trigger"), occurred_at=base), MemorySender()
    )
    round_requests = provider.requests[before:]
    assert first.reason == "chat", first
    assert [oracle(request) for request in round_requests].count("public_compact") == 1
    trigger = await _event(database, "trigger")
    neighbour = await _event(database, "neighbour")
    trigger_frozen = [content for event_id, content in frozen if event_id == trigger.id]
    neighbour_frozen = [
        item for item in published.get(neighbour.id, ()) if item[0] == (neighbour.id,)
    ]
    state["phase"] = "next"
    before = len(provider.requests)
    following = await harness.processor.handle(
        chained(env, "Anything else?", "next-turn"), MemorySender()
    )
    next_requests = provider.requests[before:]
    trigger_lines = _history_line(next_requests[0], trigger.id)
    neighbour_lines = _history_line(next_requests[0], neighbour.id)
    _artifact(
        f"grouping-{window}",
        {
            "trigger_frozen": trigger_frozen,
            "neighbour_frozen": neighbour_frozen,
            "next_turn_trigger_lines": trigger_lines,
            "next_turn_neighbour_lines": neighbour_lines,
        },
    )
    assert following.reason == "chat", following
    # Precondition: the neighbour was observed mid-round as its own fragment.
    assert neighbour_frozen, published.get(neighbour.id)
    assert trigger_frozen and trigger_lines == [trigger_frozen[0]], trigger_lines
    assert neighbour_lines == [neighbour_frozen[0][1]], neighbour_lines


@pytest.mark.parametrize("setting", ["display_name", "timezone"])
async def test_renderer_settings_rebuild_the_window_once(database, tmp_path, setting):
    """F7: a renderer setting change is one explicit rebuild, then appends resume."""
    turns = {"count": 0}

    def respond(request):
        if oracle(request) != "main":
            return ChatResponse("CHECKPOINT", 0)
        turns["count"] += 1
        return ChatResponse(f"YUKI_LINE_{turns['count']}", 0)

    env, harness, _provider = await _scene(database, tmp_path, respond)
    settings = harness.processor._settings

    async def projection():
        async with database.read_session() as reader:
            row = await reader.scalar(select(PromptProjectionModel))
            return (row.epoch_id, row.revision, row.rebuild_reason)

    sender = MemorySender()
    await harness.processor.handle(chained(env, "first", "turn-1"), sender)
    await harness.processor.handle(chained(env, "second", "turn-2"), sender)
    steady = await projection()
    if setting == "display_name":
        settings.apply_character_name("RENAMED_YUKI", 99)
    else:
        settings.default_timezone = "UTC"
    third = await harness.processor.handle(chained(env, "third", "turn-3"), sender)
    rebuilt = await projection()
    fourth = await harness.processor.handle(chained(env, "fourth", "turn-4"), sender)
    appended = await projection()
    _artifact(
        f"renderer-settings-{setting}",
        {"steady": steady, "rebuilt": rebuilt, "appended": appended},
    )
    assert third.reason == fourth.reason == "chat"
    assert rebuilt[0] != steady[0] and rebuilt[2] == "renderer_settings"
    assert appended[0] == rebuilt[0] and appended[1] > rebuilt[1]


async def test_migrated_projection_rebuilds_on_the_next_turn(database, tmp_path):
    """F10: every projection invalidated by the migration rebuilds once."""

    def respond(request):
        return ChatResponse("NO_REPLY", 0)

    env, harness, _provider = await _scene(database, tmp_path, respond)
    await harness.processor.handle(chained(env, "first", "turn-1"), MemorySender())
    async with database.immediate_session() as writer:
        await writer.execute(
            update(PromptProjectionModel).values(
                tail_ordinal=0,
                item_count=0,
                byte_size=2,
                revision=PromptProjectionModel.revision + 1,
                invalidated_reason="event_render_purity",
            )
        )
    result = await harness.processor.handle(chained(env, "second", "turn-2"), MemorySender())
    async with database.read_session() as reader:
        row = await reader.scalar(select(PromptProjectionModel))
    _artifact(
        "migration-rebuild",
        {"reason": result.reason, "rebuild_reason": row.rebuild_reason, "items": row.item_count},
    )
    assert result.reason == "chat"
    assert row.invalidated_reason is None and row.rebuild_reason == "event_render_purity"
    assert row.item_count >= 2


def _snowluma(bot: Bot) -> Bot:
    """SnowLuma 2.1.1 file actions: an upload returns only its ``file_id``."""
    original = bot.call_api

    async def call_api(action, **params):
        if action in {"upload_group_file", "upload_private_file"}:
            bot.calls.append((action, params))
            return {"file_id": f"/file-{len(bot.calls)}"}
        return await original(action, **params)

    bot.call_api = call_api  # type: ignore[method-assign]
    return bot


def _quote(**fields) -> InboundMessage:
    return InboundMessage(
        ingress_key=fields["message_id"],
        native_message_id=fields["message_id"],
        event_type="message:test",
        scope_type=ScopeType.GROUP if fields.get("group_id") else ScopeType.PRIVATE,
        sender=SenderIdentity(user_id="10001", nickname="test-10001"),
        text="this one",
        bot_user_id="80001",
        group_id=fields.get("group_id"),
        reply_to_message_id=fields["reply_to"],
        reply_sender_user_id="80001",
        reply_text="[文件: same.txt]",
        reply_segments=fields.get("reply_segments", ()),
    )


async def _send_file(env, target: dict[str, Any], call_id: str, payload: bytes) -> int:
    artifact = snapshot_bytes(env.store, "same.txt", payload)
    result = await env.service.execute(
        "send",
        {**target, "file": {"artifact_id": artifact["artifact_id"]}, "as_file": True},
        replace(env.context, call_id=call_id),
    )
    assert result["status"] == "succeeded", result
    async with env.db.read_session() as reader:
        return await reader.scalar(
            select(ChatEventModel.id)
            .where(ChatEventModel.direction == "outbound")
            .order_by(ChatEventModel.id.desc())
            .limit(1)
        )


@pytest.mark.parametrize("scope", ["private", "group"])
async def test_quoted_file_links_to_yukis_outbound_event(database, tmp_path, scope):
    """F8 (private: real message ID) and F9 (group: the upload's file_id)."""
    env = await social_env(database, tmp_path)
    fake = _snowluma(env.bot)
    resolver = CanonicalIngressResolver(database, env.registry, env.router)
    target: dict[str, Any] = {}
    if scope == "private":
        assert await env.router.cas_takeover_person(env.person) == "taken"
        target = {"target": {"person_id": env.person}}
    first = await _send_file(env, target, "file-1", b"first")
    second = await _send_file(env, target, "file-2", b"second")
    async with database.read_session() as reader:
        outbound = {
            row.id: row
            for row in await reader.scalars(
                select(ChatEventModel).where(ChatEventModel.id.in_((first, second)))
            )
        }
    actions = [action for action, _ in fake.calls]
    if scope == "private":
        quote = _quote(message_id="quote-private", reply_to=outbound[second].native_message_id)
        admitted = await resolver.pre_admit(fake, quote)
        evidence = {
            "actions": actions,
            "native_ids": {key: row.native_message_id for key, row in outbound.items()},
            "reply_to_event_id": admitted.message.reply_to_event_id,
        }
        _artifact("file-quote-private", evidence)
        # F8: the file goes out as a message, so its receipt has a message ID.
        assert "upload_private_file" not in actions
        assert all(row.native_message_id for row in outbound.values()), evidence
        assert admitted.message.reply_to_event_id == second
        return

    def file_ids(row):
        return [
            segment["data"].get("file_id")
            for segment in json.loads(row.segments_json)
            if segment["type"] == "file"
        ]

    quoted = {
        "type": "file",
        "data": {"file_id": file_ids(outbound[second])[0], "name": "same.txt"},
    }
    group_quote = _quote(
        message_id="quote-group",
        reply_to="real-qq-id-unknown-to-yuki",
        group_id="20001",
        reply_segments=(quoted,),
    )
    linked = await resolver.pre_admit(fake, group_quote)
    # A duplicated file_id is ambiguous and stays unresolved.
    async with database.immediate_session() as writer:
        await writer.execute(
            update(ChatEventModel)
            .where(ChatEventModel.id == first)
            .values(segments_json=outbound[second].segments_json)
        )
    ambiguous = await resolver.pre_admit(fake, replace(group_quote, ingress_key="quote-amb"))
    by_name = await resolver.pre_admit(
        fake,
        replace(
            group_quote,
            ingress_key="quote-name",
            reply_segments=({"type": "file", "data": {"name": "same.txt"}},),
        ),
    )
    evidence = {
        "actions": actions,
        "file_ids": {key: file_ids(row) for key, row in outbound.items()},
        "linked": linked.message.reply_to_event_id,
        "ambiguous": ambiguous.message.reply_to_event_id,
        "by_name": by_name.message.reply_to_event_id,
    }
    _artifact("file-quote-group", evidence)
    # F9: each outbound file event records its own upload file_id.
    assert file_ids(outbound[first]) != file_ids(outbound[second]), evidence
    assert all(file_ids(row) and file_ids(row)[0] for row in outbound.values()), evidence
    assert linked.message.reply_to_event_id == second
    assert linked.message.canonical_reply_to_yuki is True
    assert ambiguous.message.reply_to_event_id is None
    assert by_name.message.reply_to_event_id is None
