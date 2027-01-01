"""#804. Source field boundaries on the real conversation, observation and journal paths.

Before changing the renderer, check that
* names, multi-line code, quote snapshots and file names each round-trip as one JSON
  value even with quotes, separators and backslashes, without extra event lines,
* a re-opened projection built with the previous settings key is rebuilt once from
  the same event IDs, not appended to as if it used today's format,
* only the permanent body reappears in history and in exactly its original role,
* a scheduled multi-line goal cannot add extra lines to its prompt or alter Host time,
* workspace paths reach both provider dialects without changing the file reference
  that the workspace validates.
Synthetic inputs only. Evidence in test-results/event-source-fields.
"""

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration import test_tool_media_long_loop_e2e as media
from tests.integration.test_empty_input_processor import message

from yuki.conversation.projection_models import PromptProjectionModel
from yuki.domain.messages import (
    AttachmentKind,
    ChatMessage,
    MessageAttachment,
    SenderIdentity,
)
from yuki.llm.fake import FakeLLMProvider
from yuki.persistence.models import ChatEventModel

ROOT = Path(__file__).resolve().parents[2] / "test-results" / "event-source-fields"


def _save(name, data):
    ROOT.mkdir(parents=True, exist_ok=True)
    (ROOT / f"{name}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _user(request):
    return "\n".join(part.content or "" for part in request.messages if part.role == "user")


async def test_native_text_quote_and_attachment_keep_their_fields(database):
    model = FakeLLMProvider(lambda _: "NO_REPLY")
    harness = build_harness(database, make_settings(database.url), model)
    name = '设计 | "周报" [运营]'
    body = '前言\n\n<示例>\n  print("甲\\乙")\n</示例>'
    quote = '讨论稿\n议程 <1> "今天"'
    file = '数据 <初稿> "2027".csv'
    first = message(
        text=body,
        sender=SenderIdentity("1001", nickname=name),
        reply_to_message_id="unrecorded",
        reply_text=quote,
        reply_segments=({"type": "text", "data": {"text": quote}},),
        attachments=(MessageAttachment(AttachmentKind.FILE, "file", segment_index=1, file="demo"),),
        segments=(
            {"type": "text", "data": {"text": body}},
            {"type": "file", "data": {"file": "demo", "name": file, "file_size": 3}},
        ),
    )
    sender = MemorySender()
    assert (await harness.processor.handle(first, sender)).reason == "chat"
    async with database.read_session() as reader:
        event = (await reader.scalars(select(ChatEventModel))).one()
        trigger_id, author = event.id, event.author_person_id
        assert event.content.startswith(body) and file in event.content
        canonical = event.content
    again = message(text="继续", ingress_key="second", native_message_id="second")
    assert (await harness.processor.handle(again, sender)).reason == "chat"
    initial, later = map(_user, model.requests)
    _save("quote", {"id": trigger_id, "body": body, "initial": initial, "later": later})
    lines = initial.splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith(f"#{trigger_id}|"))
    head, event_line, *tail = lines[index - 1 :]
    field, end = json.JSONDecoder().raw_decode(head.split("｜", 1)[1])
    assert field == name and head.endswith(f"|person:{author}]")
    assert head.split("｜", 1)[1][end:] == f"|person:{author}]"
    prefix, text = event_line.split(">", 1)
    assert prefix == f"#{trigger_id}|回复:账本外消息"
    assert json.loads(text) == canonical
    quote_index = tail.index(f"#{trigger_id}>[回复的消息]")
    assert json.loads(tail[quote_index + 1]) == quote
    (attachment,) = json.loads(tail[tail.index("[本轮附件索引]") + 1])
    assert attachment["filename"] == file
    assert sum(line.startswith("#") for line in tail) == 1
    assert initial.count("<") == 2 and initial.count("</runtime_context>") == 1
    assert f"{head}\n{event_line}" in later
    assert "讨论稿" not in later and "[本轮附件索引]" not in later


async def test_reopen_previously_frozen_renderer_keeps_original_ids(database):
    model = FakeLLMProvider(lambda _: "NO_REPLY")
    settings = make_settings(database.url)
    harness = build_harness(database, settings, model)
    sender = MemorySender()
    first = message(text="第一行\n第二行")
    assert (await harness.processor.handle(first, sender)).reason == "chat"
    async with database.immediate_session() as writer:
        row = (await writer.scalars(select(PromptProjectionModel))).one()
        old_epoch = row.epoch_id
        # Real pre-#804 key. Leave the existing projection and events in place.
        row.context_key = hashlib.sha256(
            json.dumps(
                [
                    row.conversation_id,
                    row.generation,
                    settings.character_identity.display_name,
                    settings.default_timezone,
                ],
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
    harness = build_harness(database, settings, model)
    epochs = []
    for text in ("又一行", "确认"):
        incoming = replace(first, ingress_key=text, native_message_id=text, text=text)
        assert (await harness.processor.handle(incoming, sender)).reason == "chat"
        async with database.read_session() as reader:
            row = (await reader.scalars(select(PromptProjectionModel))).one()
            epochs.append((row.epoch_id, row.revision, row.rebuild_reason))
            ids = list(await reader.scalars(select(ChatEventModel.id).order_by(ChatEventModel.id)))
    last = _user(model.requests[-1])
    _save("projection", {"old": old_epoch, "next": epochs, "ids": ids, "view": last})
    assert epochs[0][0] != old_epoch and epochs[0][2] == "renderer_settings"
    assert epochs[1][0] == epochs[0][0] and epochs[1][1] > epochs[0][1]
    lines = [line for line in last.splitlines() if line.startswith("#")]
    assert [line.split(">", 1)[0] for line in lines] == [f"#{key}" for key in ids]
    assert [json.loads(line.split(">", 1)[1]) for line in lines] == [first.text, "又一行", "确认"]


@pytest.mark.parametrize("protocol", ["chat_completions", "responses"])
async def test_observation_and_selected_workspace_path_agree(database, tmp_path, protocol):
    env = await media.loop_env(database, tmp_path)
    backend = media.ScreenshotBackend(env)
    path = '资料/图表 <甲>\n"预览"；第二张.png'

    def script(index):
        if index == 1:
            return media.tool_call(protocol, "view-1", "view_file", {"path": path}, index)
        return media.final_text(protocol)

    result, bodies = await media._run(
        env, backend, protocol, script, (ChatMessage("user", "看第二张图表"),)
    )
    (observation,) = media._observation_texts(media.wire_texts(bodies[-1]))
    _save(protocol, {"observation": observation, "validated_paths": backend.validated_paths})
    assert result.text == "done" and [path] in backend.validated_paths
    assert len(observation.splitlines()) == 1 and "<" not in observation
    selected, end = json.JSONDecoder().raw_decode(observation.split("path=", 1)[1])
    assert selected == path and observation.split("path=", 1)[1][end:].startswith("；")


async def test_scheduled_goal_and_live_runtime_have_distinct_sources(database, tmp_path):
    from tests.integration.test_automation_activation_context import runtime_blocks, setup_run

    goal = '周报 <二月>\n核对第 "2" 条'
    case = await setup_run(database, tmp_path, principal="person", mode="silent", goal=goal)
    case.provider._responder = lambda _: "NO_REPLY"
    case.clock.advance(2)
    result = await case.dispatch()
    request = case.provider.requests[0]
    (state,) = runtime_blocks(request)
    text = _user(request)
    _save("schedule", {"goal": goal, "state": state, "prompt": text})
    assert state["origin"] == "scheduled_automation" and state["run_id"] == result.id
    assert text.count("<") == 2 and text.count("</runtime_context>") == 1
    assert json.loads(text.splitlines()[-1]) == goal
