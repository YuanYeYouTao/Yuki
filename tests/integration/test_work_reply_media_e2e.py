"""Cross-entry media replies with a real Telegram gateway and processor.

Failure cases before implementation:
* The target is found before ASR, so a voice-only answer carries empty
  event.content to the original QQ execution despite successful transcription.
* Appending ASR to the immutable body breaks the original cross-entry guard,
  drops a caption, repeats transcription on redelivery, or reads the wrong
  chat. A rejected source must not consume the original question.
* Ordinary text and image-only replies must not invoke ASR. An image can
  lose both its attachment label and index. A failed segment must not hide
  the available ASR or omit its partial recognition warning.

Synthetic QQ task, personal move and question fixture. Only the local mock
Telegram transport, scripted ASR, real admission, Work wait and mailbox run.
"""

import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update
from tests.integration import test_telegram_runtime as tg
from tests.integration import test_work_reply_ownership_e2e as scene
from tests.integration.test_telegram_runtime import telegram_env as telegram_env
from tests.integration.test_work_foreground_e2e import _drain

from yuki.asr.service import AudioInput
from yuki.domain.audio import AudioTranscript, serialize_transcripts, transcript_context
from yuki.domain.conversations import ConversationScope
from yuki.persistence.models import ChatEventModel as Event
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs
from yuki.runtime.work_source_guard import WorkSourceGuard
from yuki.runtime.work_wait import WorkWaitRepository

SPOKEN = "先核对原清单，再汇总"
TITLE = "补充要求"


@pytest.fixture
def evidence(tmp_path, request):
    output = Path(os.environ.get("YUKI_REPLY_MEDIA_DIR", tmp_path))
    output.mkdir(parents=True, exist_ok=True)
    facts = {}
    yield facts
    (output / f"{request.node.name}.json").write_text(
        json.dumps(facts, sort_keys=True, indent=2) + "\n"
    )


async def _open(database, env, *, mixed=False):
    env.model._responder = lambda _: "done"
    await env.gateway.receive(tg.update(1, text="unrelated history"))
    await tg.drain(env)
    ledger = env.harness.processor._ledger
    async with database.read_session() as reader:
        marker_id = await reader.scalar(select(Event.id).where(Event.origin_key == "42:1"))
    marker = await ledger.get_event(marker_id)
    repo = WorkRepository(database)
    qq = await scene._scope(database, "qq", marker.author_person_id)
    original = await scene._event(database, qq, "summary")
    control = await scene._control(repo, original, "original")
    await scene._move(repo, control.current["id"], marker)
    destination = ConversationScope.private(scene.BOT, "42", platform="telegram")
    question = await scene._question(control, destination, "summary")
    # The synthetic receipt fixture does not know a Telegram native message number.
    async with database.immediate_session() as writer:
        await writer.execute(
            update(Event).where(Event.id == question).values(native_message_id="42:201")
        )
    if mixed:
        owner = control.current["id"]
        outcome = json.loads(
            await control.execute(
                "wait",
                {"all": True, "for": [{"question_event_id": question}, {"seconds": 600}]},
                "combine",
            )
        )
        assert outcome["status"] == "waiting"
        await control.settle(pending_inputs=False)
        await repo.release(control.lease)
    else:
        owner = await scene._park(control, question)
    return repo, owner, question, original


@pytest.mark.parametrize(
    "kind", ["voice", "caption", "partial", "image", "text", "failed", "mixed"]
)
async def test_moved_answer(database, telegram_env, evidence, kind):
    env = telegram_env
    repo, owner, question, source = await _open(database, env, mixed=kind == "mixed")
    voice = kind in {"voice", "caption", "partial", "failed", "mixed"}
    audio = serialize_transcripts((AudioTranscript("current", 0, SPOKEN),))
    asr = AsyncMock(
        return_value=AudioInput(error="no_speech")
        if kind == "failed"
        else AudioInput(transcript=audio, error="timeout" if kind == "partial" else "")
    )
    env.harness.processor._asr = SimpleNamespace(prepare=asr)
    calls = len(env.model.requests)
    incoming = tg.update(2, text=TITLE if kind == "text" else "")
    item = incoming["message"]
    if voice:
        item["voice"] = {"file_id": "fixture-voice", "mime_type": "audio/ogg"}
        if kind == "caption":
            item["caption"] = TITLE
            item.pop("text")
    elif kind == "image":
        item["photo"] = [{"file_id": "fixture-image", "width": 8, "height": 8, "file_size": 32}]
    quoted = tg.update(201, text="Approve summary?")["message"]
    quoted["from"] = {"id": 80001, "is_bot": True, "first_name": "Yuki"}
    item["reply_to_message"] = quoted
    for _ in range(2):
        await env.gateway.receive(incoming)
        await tg.drain(env)
    async with database.read_session() as reader:
        event = await reader.scalar(select(Event).where(Event.origin_key == "42:2"))
        rows = (
            (await reader.execute(select(inputs).where(inputs.c.event_id == event.id)))
            .mappings()
            .all()
        )
        allowed = await reader.scalar(
            WorkSourceGuard._accepted_cross_query(owner, source.author_person_id, {event.id})
        )
    admission = await env.harness.processor.ordinary_admissions.get(event.id)
    wait = await WorkWaitRepository(repo).describe(owner)
    evidence.update(
        quoted=event.reply_to_event_id == question,
        asr_calls=asr.await_count,
        saved=event.audio_transcript == audio,
        new_model_calls=len(env.model.requests) - calls,
        wait=wait["status"],
        inputs=len(rows),
        authorized=allowed == event.id,
        media=kind,
    )
    assert evidence["quoted"] and evidence["new_model_calls"] == 0
    assert asr.await_count == int(voice)
    if kind == "failed":
        assert not rows and not admission and wait["status"] == "active"
        return
    (row,) = rows
    assert admission.work_id == owner and admission.input_id == row["id"] and allowed == event.id
    payload = json.loads(row["payload_json"])
    assert payload["source_text"] == event.content
    assert payload["question_event_id"] == question
    if kind == "mixed":
        assert wait["status"] == "active"
        await _drain(database, env.harness, env.social.router)
        assert len(env.model.requests) == calls + 1
        assert any(SPOKEN in msg.content for msg in env.model.requests[-1].messages)
        assert (await repo.get(owner))["state"] == "waiting_external"
        assert await WorkWaitRepository(repo).deliver_due(time.time() + 900) == 1
        assert asr.await_count == 1
        evidence["independent_turns"] = len(env.model.requests) - calls
    else:
        assert wait["status"] == "delivered"
    control = await scene._control(repo, source, "resume", start=False)
    try:
        current = await repo.get(owner)
        assert current["state"] == "queued"
        control.adopt(await repo.transition(control.lease, owner, current["revision"], "running"))
        (message,) = await control.take_inputs("attempt")
        rendered = message.content
        if kind == "mixed":
            signal = json.loads(rendered.split("\n", 1)[1])
            assert "另行处理" in signal["observation"]
            assert list(signal["answers"]) == [str(event.id)]
            rendered = signal["answers"][str(event.id)]
    finally:
        await repo.release(control.lease)
    evidence.update(
        transcription_count=rendered.count(SPOKEN),
        title=TITLE in rendered,
        body_size=len(event.content),
        image_label="图片" in rendered,
        attachment_index="[本轮附件索引]" in rendered,
        partial_warning="部分语音未识别" in rendered,
        images=len(message.images),
        source_body_preserved=payload["source_text"] == event.content,
    )
    assert "unrelated history" not in rendered
    if voice:
        assert evidence["saved"]
        assert transcript_context(audio) in rendered and rendered.count(SPOKEN) == 1
        assert evidence["partial_warning"] == (kind == "partial")
    if kind in {"text", "caption"}:
        assert TITLE in rendered
    if kind == "image":
        assert evidence["image_label"] and evidence["attachment_index"]
        assert f'"event_id":{event.id}' in rendered and '"kind":"image"' in rendered
