"""What the one entered API can do, asked with a few tiny requests while setting up.

A vendor's model list, the model's name or the protocol do not tell whether a model reads
pictures or which reply length it accepts, and a relay documents nothing. Setup therefore
sends the request a chat would send and writes down what was accepted.
"""

from __future__ import annotations

import asyncio
import io
import wave
from dataclasses import dataclass

from yuki.asr.provider import ASRError, HTTPASRProvider, audio_container
from yuki.domain.messages import ChatImage, ChatMessage, ChatRequest, ChatTool, ChatVideo
from yuki.llm.base import (
    LLMError,
    LLMInvalidRequestError,
    LLMProvider,
    LLMUnsupportedFeatureError,
    RetryableProviderError,
)
from yuki.memory.embedding.openai_compatible import OpenAICompatibleEmbeddingProvider
from yuki.memory.embedding.provider import EmbeddingProviderError
from yuki.memory.embedding.qwen import QwenDashScopeEmbeddingProvider
from yuki.model_runtime.connections import ASRConnection, EmbeddingConnection
from yuki.model_runtime.dispatch_guard import check_model_dispatch
from yuki.model_runtime.models import ModelCapability, ModelProfile
from yuki.model_runtime.pool import create_model_provider
from yuki.model_runtime.provider_presets import PROVIDER_PRESETS, ProviderPreset

FULL_OUTPUT_TOKENS = 32768
_SMALL_OUTPUT_TOKENS = 8192
PROBE_TIMEOUT_SECONDS = 60.0
# A plain 64 x 64 picture (Qwen refuses sides of 10 pixels or less) and a second of silence.
_PICTURE = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAAAT0lEQVR42u3PQQkAAA"
    "gEsItuBCMY1Qi+hcEKLNXzWgQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQELg"
    "tc/AGWii/chAAAAABJRU5ErkJggg=="
)
# Three seconds of one plain colour: Qwen takes no shorter video.
_VIDEO = (
    "data:video/mp4;base64,AAAAIGZ0eXBpc29tAAACAGlzb21pc28yYXZjMW1wNDEAAAOAbW9vdgAAAGxtdmhkAAAAAAAAAAAAAAAAAAAD6AAA"
    "C7gAAQAAAQAAAAAAAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAAAAAAgAAAs90cmFrAAAAXHRraGQAAAADAAAAAAAAAAAAAAABAAAAAAAAC7gAAAAAAAAAAAAA"
    "AAAAAAAAAAEAAAAAAAAAAAAAAAAAAAABAAAAAAAAAAAAAAAAAABAAAAAAEAAAABAAAAAAAAkZWR0cwAAABxlbHN0"
    "AAAAAAAAAAEAAAu4AAAgAAABAAAAAAJHbWRpYQAAACBtZGhkAAAAAAAAAAAAAAAAAABAAAAAwABVxAAAAAAALWhk"
    "bHIAAAAAAAAAAHZpZGUAAAAAAAAAAAAAAABWaWRlb0hhbmRsZXIAAAAB8m1pbmYAAAAUdm1oZAAAAAEAAAAAAAAA"
    "AAAAACRkaW5mAAAAHGRyZWYAAAAAAAAAAQAAAAx1cmwgAAAAAQAAAbJzdGJsAAAAwnN0c2QAAAAAAAAAAQAAALJh"
    "dmMxAAAAAAAAAAEAAAAAAAAAAAAAAAAAAAAAAEAAQABIAAAASAAAAAAAAAABAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
    "AAAAAAAAAAAAAAAAGP//AAAAOGF2Y0MBZAAK/+EAGmdkAAqscgREJsBEAAADAAQAAAMAIDxIlhGAAQAHaOhDhEsi"
    "wP34+AAAAAAQcGFzcAAAAAEAAAABAAAAFGJ0cnQAAAAAAAACCAAAAggAAAAYc3R0cwAAAAAAAAABAAAADAAAEAAA"
    "AAAUc3RzcwAAAAAAAAABAAAAAQAAAEhjdHRzAAAAAAAAAAcAAAABAAAgAAAAAAEAAKAAAAAAAQAAQAAAAAADAAAA"
    "AAAAAAQAABAAAAAAAQAAMAAAAAABAAAQAAAAABxzdHNjAAAAAAAAAAEAAAABAAAADAAAAAEAAABEc3RzegAAAAAA"
    "AAAAAAAADAAAACoAAAAPAAAADQAAAA0AAAANAAAADQAAAA0AAAANAAAADQAAAA0AAAAVAAAADQAAABRzdGNvAAAA"
    "AAAAAAEAAAOwAAAAPXVkdGEAAAA1bWV0YQAAAAAAAAAhaGRscgAAAAAAAAAAbWRpcmFwcGwAAAAAAAAAAAAAAAAI"
    "aWxzdAAAAAhmcmVlAAAAy21kYXQAAAAmZYiBAAK//uOr+BS56CdDEGBO/PXRjT88Uj02FDS051ASzqK9Ad8AAAAL"
    "QZoJLYgl//6M02AAAAAJQZ4QhxBP/wgJAAAACQGeGCaIIf8OSAAAAAkBnhhGiCH/DkkAAAAJAZ4YZogh/w5JAAAA"
    "CQGeGK1IIf8OSQAAAAkBnhjNSCH/DkkAAAAJAZ4Y7Ugh/w5IAAAACQGeGQ1IIf8OSAAAABFBmhlpNQIC0TKYEEP/"
    "/fGtgQAAAAkBniFFyCH/Dkg="
)
_SILENT_MP3 = (b"\xff\xf3\x18\xc4" + bytes(32)) * 28


@dataclass(frozen=True, slots=True)
class ConnectionFacts:
    """Until the address answered, a new installation assumes a current, capable model."""

    answered: bool = False
    image_input: bool = True
    # Not assumed: a model that turns out not to take video costs a failed request each time.
    video_input: bool = False
    max_output_tokens: int = FULL_OUTPUT_TOKENS
    embedding: EmbeddingConnection | None = None
    asr: ASRConnection | None = None
    # Why no request was accepted, for a setup that can still show it.
    problem: LLMError | None = None

    @property
    def media_capabilities(self) -> tuple[ModelCapability, ...]:
        return (
            *((ModelCapability.IMAGE_INPUT,) if self.image_input else ()),
            *((ModelCapability.VIDEO_INPUT,) if self.video_input else ()),
        )


async def accepts_picture(provider: LLMProvider, profile: ModelProfile, *, tools: bool) -> bool:
    """Whether the model takes a picture; raises when it takes no request at all.

    Only a refusal is asked again without the picture: a rejected key, a limit or silence
    says nothing about pictures.
    """
    for images in ((ChatImage(_PICTURE),), ()):
        try:
            await provider.complete(
                ChatRequest(
                    messages=(ChatMessage(role="user", content="Reply OK.", images=images),),
                    tools=(
                        ChatTool(
                            name="noop",
                            description="Unused.",
                            parameters={"type": "object", "properties": {}},
                        ),
                    )
                    if tools
                    else (),
                    model=profile.model,
                    max_output_tokens=profile.default_max_output_tokens,
                    thinking_enabled=profile.thinking_enabled,
                    reasoning_effort=profile.reasoning_effort,
                )
            )
            return bool(images)
        except LLMError as exc:
            if not images or not refused(exc):
                raise
    raise AssertionError("unreachable")


async def watches_video(provider: LLMProvider, profile: ModelProfile, *, pictures: bool) -> bool:
    """Whether the model sees a video; some services accept one and silently drop it."""
    if not pictures:
        return False
    try:
        response = await provider.complete(
            ChatRequest(
                messages=(
                    ChatMessage(
                        role="user",
                        content="Which color fills this video? Answer with one English word.",
                        images=(ChatVideo(_VIDEO),),
                    ),
                ),
                model=profile.model,
                max_output_tokens=profile.default_max_output_tokens,
                thinking_enabled=profile.thinking_enabled,
                reasoning_effort=profile.reasoning_effort,
            )
        )
    except LLMError:
        return False
    return "orange" in (response.content or "").casefold()


def refused(error: LLMError) -> bool:
    """Only an unbilled refusal of the payload merits changing the picture or output size."""
    if error.diagnostics.get("rejection_reported_usage") or error.diagnostics.get("usage"):
        return False
    # Some vendors reject an unexpected picture with a server error. The transport
    # wraps explicit 5xx refusals in LLMUnavailableError, leaving timeouts distinct.
    return (
        isinstance(
            error, (LLMInvalidRequestError, LLMUnsupportedFeatureError, RetryableProviderError)
        )
        or isinstance(error.__cause__, RetryableProviderError)
        or error.diagnostics.get("http_status") in (413, 415, 422)
    )


def connection_preset(profile: ModelProfile) -> tuple[ProviderPreset, bool] | None:
    """The vendor's preset and whether the address is the vendor's own."""
    presets = [
        item
        for item in PROVIDER_PRESETS
        if (item.provider, item.protocol) == (profile.provider.casefold(), profile.protocol.value)
    ]
    address = profile.base_url.rstrip("/")
    own = next((item for item in presets if item.default_base_url == address), None)
    return (own, True) if own is not None else (presets[0], False) if presets else None


def connection_candidates(
    profile: ModelProfile,
    *,
    embedding_model: str = "",
    asr_model: str = "",
) -> tuple[EmbeddingConnection | None, ASRConnection | None, bool]:
    """Connections worth asking for. Each stays at the address the user entered."""
    found = connection_preset(profile)
    if found is None:
        return None, None, False
    preset, own = found
    embedding = speech = None
    if (defaults := preset.embedding_defaults) is not None and (embedding_model or defaults.model):
        embedding = EmbeddingConnection(
            provider=defaults.provider if own else "openai_compatible",
            base_url=defaults.base_url if own else profile.base_url,
            api_key_env=profile.api_key_env,
            model=embedding_model or defaults.model,
        )
    if preset.speech_defaults is not None:
        speech = ASRConnection(
            protocol=preset.speech_defaults.protocol,
            base_url=profile.base_url,
            api_key_env=profile.api_key_env,
            model=asr_model or preset.speech_defaults.model or profile.model,
        )
    return embedding, speech, own


async def _embeds(connection: EmbeddingConnection | None, api_key: str) -> bool:
    if connection is None:
        return False
    build = (
        QwenDashScopeEmbeddingProvider
        if connection.provider == "qwen_dashscope"
        else OpenAICompatibleEmbeddingProvider
    )
    provider = build(
        base_url=connection.base_url,
        api_key=api_key,
        model=connection.model,
        dimensions=connection.dimensions,
        timeout_seconds=PROBE_TIMEOUT_SECONDS,
    )
    try:
        await check_model_dispatch()
        await provider.embed_documents(("OK",))
        return True
    except EmbeddingProviderError:
        return False
    finally:
        await provider.close()


async def _transcribes(connection: ASRConnection | None, api_key: str) -> bool:
    if connection is None:
        return False
    provider = HTTPASRProvider(
        base_url=connection.base_url,
        api_key=api_key,
        model=connection.model,
        protocol=connection.protocol,
        timeout_seconds=PROBE_TIMEOUT_SECONDS,
    )
    try:
        await check_model_dispatch()
        await provider.transcribe(_silence(audio_container(connection.protocol)))
        return True
    except ASRError as exc:
        # Silence was understood as silence.
        return exc.code == "no_speech"
    finally:
        await provider.close()


def _silence(container: str) -> bytes:
    if container == "mp3":
        return _SILENT_MP3
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(bytes(32000))
    return output.getvalue()


async def check_connection(profile: ModelProfile, api_key: str) -> ConnectionFacts:
    """On first install the vendor's own address keeps documented defaults even if offline."""
    embedding, speech, own_address = connection_candidates(profile)
    facts = await probe_connection(profile, api_key, embedding=embedding, speech=speech)
    if facts.answered or not own_address:
        return facts
    return ConnectionFacts(embedding=embedding, asr=speech, problem=facts.problem)


async def probe_connection(
    profile: ModelProfile,
    api_key: str,
    *,
    embedding: EmbeddingConnection | None,
    speech: ASRConnection | None,
) -> ConnectionFacts:
    """At most four chat requests, then a video, an embedding and a transcription, each once."""
    problem: LLMError | None = None
    for output in (FULL_OUTPUT_TOKENS, _SMALL_OUTPUT_TOKENS):
        asked = profile.model_copy(
            update={
                "default_max_output_tokens": output,
                "max_retries": 0,
                "timeout_seconds": PROBE_TIMEOUT_SECONDS,
            }
        )
        provider = create_model_provider(asked, api_key)
        try:
            pictures = await accepts_picture(provider, asked, tools=True)
            watches, embeds, transcribes = await asyncio.gather(
                watches_video(provider, asked, pictures=pictures),
                _embeds(embedding, api_key),
                _transcribes(speech, api_key),
            )
        except LLMError as exc:
            problem = exc
            if refused(exc):
                continue
            break
        finally:
            await provider.close()
        return ConnectionFacts(
            answered=True,
            image_input=pictures,
            video_input=watches,
            max_output_tokens=output,
            embedding=embedding if embeds else None,
            asr=speech if transcribes else None,
        )
    return ConnectionFacts(problem=problem)
