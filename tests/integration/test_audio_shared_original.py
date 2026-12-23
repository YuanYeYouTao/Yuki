"""Voice transcription and the shared raw cache consume one admitted audio source."""

import asyncio
import base64
import io
import json
import shutil
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select
from tests.conftest import make_settings
from tests.integration import test_telegram_runtime as native
from tests.integration.test_telegram_event_edits import media_reader  # noqa: F401
from tests.integration.test_telegram_runtime import telegram_env  # noqa: F401
from tests.support.event_seed import seed_scoped_event
from tests.support.social_identity_cases import social_env

from yuki.asr.provider import ASRError
from yuki.asr.service import ASRService
from yuki.conversation.media_service import ConversationMediaService
from yuki.domain.audio import parse_transcripts
from yuki.domain.conversations import ConversationScope, ScopeType
from yuki.domain.messages import AttachmentKind, InboundMessage, MessageAttachment, SenderIdentity
from yuki.media.resolver import MediaResolver
from yuki.persistence.models import ChatEventModel
from yuki.services.image_preprocessor import ImagePreprocessor

ARTIFACT_787 = (
    Path(__file__).resolve().parents[2] / "test-results" / "asr-quoted-voice-reuse-e2e.json"
)


def wave_bytes(sample_count: int) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as source:
        source.setnchannels(1)
        source.setsampwidth(2)
        source.setframerate(16_000)
        source.writeframes(b"\x00\x00" * sample_count)
    return output.getvalue()


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="actual audio normalization"
)
@pytest.mark.parametrize("kind", ["record", "audio"])
@pytest.mark.parametrize("inline", [False, True])
async def test_audio_original_cache_and_real_asr_transcode_share_one_download(
    database, tmp_path, kind, inline
):
    env = await social_env(database, tmp_path)
    content = wave_bytes(4_000)
    downloads = []

    async def respond(request):
        downloads.append(request)
        return httpx.Response(200, content=content, headers={"content-type": "audio/wav"})

    locator = (
        "data:audio/wav;base64," + base64.b64encode(content).decode()
        if inline
        else "https://source.test/voice.wav"
    )
    segment = {"type": kind, "data": {"file": locator, "name": "voice.wav"}}
    event = (
        await seed_scoped_event(
            env.service.writer,
            scope=ConversationScope.group("80001", "20001"),
            origin_key="audio-shared",
            sender_user_id="10001",
            direction="inbound",
            content="",
            segments=(segment,),
        )
    ).event
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        resolver = MediaResolver(client=client, host_resolver=lambda *_args: ("8.8.8.8",))
        media = ConversationMediaService(
            database, tmp_path / "cache", resolver, ImagePreprocessor()
        )
        transcript = AsyncMock(return_value="识别后的真实语音")
        provider = SimpleNamespace(container="mp3", transcribe=transcript, close=AsyncMock())
        asr = ASRService(
            settings=make_settings(database.url, asr_enabled=True).asr,
            provider=provider,
            resolver=resolver,
        )
        incoming = InboundMessage(
            "audio-shared",
            "audio-shared",
            "message",
            ScopeType.GROUP,
            SenderIdentity("10001"),
            text="",
            group_id="20001",
            bot_user_id="80001",
            source_event_id=event.id,
            conversation_id=event.canonical_conversation_id,
            segments=(segment,),
            attachments=(
                MessageAttachment(
                    AttachmentKind.AUDIO,
                    "voice",
                    segment_index=0,
                    file=locator,
                    filename="voice.wav",
                ),
            ),
        )
        incoming = media.prepare_message(incoming, None, source_segments=event.segments)
        try:
            _, result = await asyncio.gather(
                media._cache_event(event.id, None, incoming), asr.prepare(incoming, None)
            )
            item, path = await media.authorized_path(event_id=event.id, attachment_index=0)
            assert item.kind == kind and path.read_bytes() == content
            assert len(downloads) == (0 if inline else 1) and transcript.await_count == 1
            normalized = transcript.await_args.args[0]
            assert normalized and normalized != content
            assert [
                (part.source, part.segment_index, part.text)
                for part in parse_transcripts(result.transcript)
            ] == [("current", 0, "识别后的真实语音")]
            assert not result.error
        finally:
            await media.close()
            await asr.close()


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="actual audio normalization"
)
@pytest.mark.parametrize("reply_has_media", [False, True])
async def test_known_reply_audio_uses_edited_original_position_instead_of_old_platform_snapshot(
    telegram_env,  # noqa: F811
    media_reader,  # noqa: F811
    database,
    monkeypatch,
    reply_has_media,
):
    from yuki.asr.audio import prepare_audio

    env, reader = telegram_env, media_reader
    env.model._responder = lambda _: "NO_REPLY"
    reader.contents.update({"old-photo": wave_bytes(4_000), "new-photo": wave_bytes(8_000)})
    transcribe = AsyncMock(return_value="真实原件的语音转写")
    asr = ASRService(
        settings=make_settings(database.url, asr_enabled=True).asr,
        provider=SimpleNamespace(container="mp3", transcribe=transcribe, close=AsyncMock()),
        resolver=reader.service.resolver,
    )
    env.harness.processor._asr = asr
    env.harness.processor._conversation_media = reader.service
    monkeypatch.setattr(env.gateway.client, "resolve_media_file", reader.gateway.resolve_media_file)
    original = native.update(text="")
    original["message"]["voice"] = {
        "file_id": "old-photo",
        "file_name": "voice.wav",
        "mime_type": "audio/wav",
    }
    try:
        await env.gateway.receive(original)
        await native.drain(env)
        await asyncio.gather(*tuple(reader.service._pending))
        edit = native.update(3, text="原音频现在带有说明", edit=True)
        edit["edited_message"]["voice"] = {
            "file_id": "new-photo",
            "file_name": "voice.wav",
            "mime_type": "audio/wav",
        }
        await env.gateway.receive(edit)
        # Telegram's received reply snapshot still points to the old positional
        # shape. Canonical ingress has the real original event, now audio slot 1.
        reply = native.update(4, text="听一下引用的语音")
        reply["message"]["reply_to_message"] = dict(original["message"])
        if not reply_has_media:
            reply["message"]["reply_to_message"].pop("voice")
        await env.gateway.receive(reply)
        await native.drain(env)
        await asyncio.gather(*tuple(reader.service._pending))
        expected = await prepare_audio(reader.contents["new-photo"], max_duration_seconds=120)
        assert transcribe.await_count == 2
        assert transcribe.await_args.args[0] == expected
        assert reader.downloads == ["old-photo", "new-photo"]
        latest = "\n".join(message.content or "" for message in env.model.requests[-1].messages)
        assert "真实原件的语音转写" in latest
        assert "无法读取" not in latest
        assert '"kind":"audio"' in latest and '"source":"reply"' in latest
    finally:
        await asr.close()


async def test_quoted_voice_reuses_the_original_events_stored_transcript(
    telegram_env,  # noqa: F811
    media_reader,  # noqa: F811
    database,
    monkeypatch,
):
    """#787: one paid transcription per voice, however often it is quoted.

    Failure cases written before the change:

    R1 a quoted voice whose original event already stored its own transcript is sent to
       the ASR provider again (one more paid call per quote);
    R2 the reused text does not reach the model, or is not stored on the replying event
       as its ``reply`` part;
    R3 the original's own ``reply`` parts (speech it quoted from a third event) are taken
       as the original's voice;
    R4 an original without a stored transcript (its transcription failed) is not
       transcribed when quoted;
    R5 the replying message's own voice is skipped or replaced by the original's.
    """
    env, reader = telegram_env, media_reader
    env.model._responder = lambda _: "NO_REPLY"
    reader.contents.update({"voice-x": b"x", "voice-a": b"a", "voice-f": b"f"})
    calls: list[bytes] = []

    async def transcribe(audio: bytes) -> str:
        calls.append(audio)
        if audio == b"f" and calls.count(b"f") == 1:
            raise ASRError("timeout")
        return {b"x": "原语音X", b"a": "A自己的语音", b"f": "第二次才识别的语音"}[audio]

    async def unchanged(content: bytes, **_limits: object) -> bytes:
        return content  # local normalization is not what this test counts

    monkeypatch.setattr("yuki.asr.service.prepare_audio", unchanged)
    asr = ASRService(
        settings=make_settings(database.url, asr_enabled=True).asr,
        provider=SimpleNamespace(container="mp3", transcribe=transcribe, close=AsyncMock()),
        resolver=reader.service.resolver,
    )
    env.harness.processor._asr = asr
    env.harness.processor._conversation_media = reader.service
    monkeypatch.setattr(env.gateway.client, "resolve_media_file", reader.gateway.resolve_media_file)

    def voice(identifier: int, file: str, *, quote: dict | None = None) -> dict:
        update = native.update(identifier, text="")
        update["message"]["voice"] = {"file_id": file, "mime_type": "audio/ogg"}
        if quote is not None:
            update["message"]["reply_to_message"] = dict(quote["message"])
        return update

    def quote(identifier: int, original: dict, text: str) -> dict:
        update = native.update(identifier, text=text)
        update["message"]["reply_to_message"] = dict(original["message"])
        return update

    async def receive(update: dict) -> None:
        await env.gateway.receive(update)
        await native.drain(env)
        await asyncio.gather(*tuple(reader.service._pending))

    async def stored(identifier: int) -> list[tuple[str, int, str]]:
        async with database.read_session() as session:
            value = await session.scalar(
                select(ChatEventModel.audio_transcript).where(
                    ChatEventModel.origin_key == f"42:{identifier}",
                    ChatEventModel.direction == "inbound",
                )
            )
        return [(item.source, item.segment_index, item.text) for item in parse_transcripts(value)]

    x = voice(1, "voice-x")
    a = voice(2, "voice-a", quote=x)  # A speaks and quotes X
    f = voice(4, "voice-f")
    try:
        await receive(x)
        await receive(a)
        await receive(quote(3, a, "听一下A"))
        await receive(f)  # its transcription times out: nothing is stored
        await receive(quote(5, f, "这条呢"))
        transcripts = {identifier: await stored(identifier) for identifier in (1, 2, 3, 4, 5)}
        latest = "\n".join(message.content or "" for message in env.model.requests[-1].messages)
    finally:
        await asr.close()
    ARTIFACT_787.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT_787.write_text(
        json.dumps(
            {
                "suite": "tests/integration/test_audio_shared_original.py",
                "asr_provider_calls": [call.decode() for call in calls],
                "stored_transcripts": {str(key): value for key, value in transcripts.items()},
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    assert transcripts[1] == [("current", 0, "原语音X")]
    assert transcripts[2] == [("current", 0, "A自己的语音"), ("reply", 0, "原语音X")]
    assert transcripts[3] == [("reply", 0, "A自己的语音")]
    assert transcripts[4] == []
    assert transcripts[5] == [("reply", 0, "第二次才识别的语音")]
    assert "第二次才识别的语音" in latest
    assert calls == [b"x", b"a", b"f", b"f"], calls
