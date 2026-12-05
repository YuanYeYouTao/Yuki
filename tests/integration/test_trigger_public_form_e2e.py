"""E2E: a trigger's prepared input material is never frozen into public history.

Production shape (2026-12-04, one private conversation): every later turn failed
before any model request with ``ProjectionConflict("selected representation is
immutable")``. The trigger carried prepared current-turn material (the attachment
index, a quoted message). Main froze the trigger in that prepared form. The round
then crossed the compact trigger and took a public compact mid-round; after a
mid-round P the activation's own earlier events stay unpublished holes of the
history source (conversation-compact.md). The next turn renders the hole from the
chat event as public history, which differs from the frozen prepared form, so the
immutable selection rejects every later commit in that generation.

Failure cases written before the change:

F1 the round's current request loses the prepared material (attachment index,
   quoted text) that only this activation needs;
F2 the selected representation of the trigger contains prepared material
   (``[本轮附件索引]``, ``[回复的消息]``) instead of the public event form;
F3 after a mid-round public compact, the next turn fails with ProjectionConflict
   or sends no model request;
F4 the media item turning ``cached`` between turns (view_file/copy_file) changes
   the trigger's frozen representation;
F5 the next turn shows the trigger more than once, or not as its public event form.

Each scenario writes the trigger's frozen selection and the next turn's facts to
``test-results/trigger-public-form-e2e/<scenario>.json``.
"""

import json
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select, update
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_model_invocation_request_kind_e2e import chained, oracle, tool
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.social_identity_cases import social_env

from yuki.conversation.observation_models import ContextSelectionModel
from yuki.domain.messages import AttachmentKind, ChatResponse, MessageAttachment
from yuki.llm.fake import FakeLLMProvider
from yuki.persistence.models import ChatEventModel, ConversationMediaItemModel

TRIGGER = 30000
HISTORY = "HISTORY_FACT shared earlier discussion; " * 850
ROUND = "round detail; " * 300
SENDS = [f"PART_{index} " + ROUND for index in range(1, 7)]
TEXT = "PREPARED_TRIGGER look at this file"
QUOTED = "QUOTED_EARLIER_LINE"
ARTIFACTS = Path(__file__).resolve().parents[2] / "test-results" / "trigger-public-form-e2e"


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
    # A quoted earlier message carrying a file, not present in the ledger.
    return replace(
        message,
        segments=(mention, text),
        reply_text=QUOTED,
        reply_segments=(
            {"type": "file", "data": {"file": "quoted", "name": "quoted.csv", "file_size": 5}},
        ),
        reply_attachments=(
            MessageAttachment(AttachmentKind.FILE, "file", source="reply", file="quoted"),
        ),
    )


@pytest.mark.parametrize("scenario", ["file", "reply_observed", "reply"])
async def test_prepared_trigger_survives_mid_round_public_compact(database, tmp_path, scenario):
    phase = "seed"
    seeded = False
    parts = 0

    def respond(request):
        nonlocal parts, seeded
        kind = oracle(request)
        if kind == "public_compact":
            return ChatResponse("PUBLIC_CHECKPOINT", 0)
        if kind == "execution_compact":
            return ChatResponse("EXECUTION_CHECKPOINT", 0)
        if phase == "seed":
            if not seeded:
                seeded = True
                return tool("send", {"text": HISTORY}, "seed-history")
            return ChatResponse("NO_REPLY", 0)
        if phase == "round" and parts < len(SENDS):
            parts += 1
            return tool("send", {"text": SENDS[parts - 1]}, f"part-{parts}")
        return ChatResponse("NO_REPLY", 0)

    env = await social_env(database, tmp_path)
    provider = FakeLLMProvider(respond)
    settings = make_settings(
        database.url, enabled_groups_csv="20001", context_compact_trigger_tokens=TRIGGER
    )
    harness = build_harness(database, settings, provider)
    bind_main_contract(harness, tmp_path)
    chat = harness.processor._chat
    chat._tools.social_service = env.service
    env.service.runtime_config = chat._runtime_config

    await harness.processor.handle(chained(env, "Please record this.", "seed"), MemorySender())
    phase = "round"
    before = len(provider.requests)
    message = _with_material(chained(env, TEXT, "prepared-trigger"), scenario)
    first = await harness.processor.handle(message, MemorySender())
    round_requests = provider.requests[before:]
    assert first.reason == "chat"
    # Precondition: the round crossed the trigger and took one public compact.
    assert [oracle(request) for request in round_requests].count("public_compact") == 1

    async with database.read_session() as reader:
        trigger = await reader.scalar(
            select(ChatEventModel).where(ChatEventModel.native_message_id == "prepared-trigger")
        )
        key = json.dumps([trigger.id])

        async def frozen():
            return await reader.scalar(
                select(ContextSelectionModel.payload_json).where(
                    ContextSelectionModel.event_ids_json == key
                )
            )

        frozen_after_round = await frozen()

    # F1: the round's own request still carries the prepared material.
    current = round_requests[0].messages[-1].content or ""
    if scenario != "reply":
        assert "[本轮附件索引]" in current
    if scenario != "file":
        assert "[回复的消息]" in current

    # F4: view_file/copy_file caches the original between turns.
    async with database.immediate_session() as writer:
        await writer.execute(
            update(ConversationMediaItemModel)
            .where(ConversationMediaItemModel.source_event_id == trigger.id)
            .values(cache_status="cached", cache_name="report.csv")
        )

    phase = "next"
    before = len(provider.requests)
    following = await harness.processor.handle(
        chained(env, "Anything else?", "next-turn"), MemorySender()
    )
    next_requests = provider.requests[before:]
    async with database.read_session() as reader:
        frozen_after_next = await reader.scalar(
            select(ContextSelectionModel.payload_json).where(
                ContextSelectionModel.event_ids_json == key
            )
        )
    material = "\n".join(
        message.content or "" for message in (next_requests[0].messages if next_requests else ())
    )
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    (ARTIFACTS / f"{scenario}.json").write_text(
        json.dumps(
            {
                "round_requests": [oracle(request) for request in round_requests],
                "frozen_after_round": json.loads(frozen_after_round),
                "next_turn_reason": following.reason,
                "next_turn_requests": [oracle(request) for request in next_requests],
                "frozen_after_next": json.loads(frozen_after_next),
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    # F3: the next turn reaches the model.
    assert following.reason == "chat", following
    assert [oracle(request) for request in next_requests] == ["main"]
    # F4/F5: the frozen form is unchanged and shown once as public history.
    assert frozen_after_next == frozen_after_round
    assert material.count(f"#{trigger.id}") == 1
    assert "[本轮附件索引]" not in material
    # F2: the selected representation is the public event form.
    assert frozen_after_round is not None
    item = json.loads(frozen_after_round)
    assert item["event_ids"] == [trigger.id]
    assert f"#{trigger.id}" in item["message"]["content"]
    assert TEXT in item["message"]["content"]
    assert "[本轮附件索引]" not in frozen_after_round
    assert "[回复的消息]" not in frozen_after_round
    assert item["message"]["content"] in material
