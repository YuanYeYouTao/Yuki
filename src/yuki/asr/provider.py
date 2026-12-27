"""Explicit ASR wire protocols; audio and provider errors never enter logs."""

from __future__ import annotations

import base64
import json
from typing import Any, Protocol

import httpx

from yuki.domain.audio import ASRProtocol

# Vendors that take the file as multipart, each at a path of its own.
_UPLOAD_PATHS: dict[ASRProtocol, str] = {
    "audio_transcriptions": "/audio/transcriptions",
    "deepseek": "/tools/asr",
    "minimax": "/speech_to_text",
    "xai": "/stt",
}
_INSTRUCTION = "按音频原语言逐字转写，只输出转写文本。"


def audio_container(protocol: ASRProtocol) -> str:
    """DeepSeek reads PCM WAV or Ogg Opus only; everyone else takes the smaller MP3."""
    return "wav" if protocol == "deepseek" else "mp3"


class ASRError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ASRProvider(Protocol):
    container: str

    async def transcribe(self, audio: bytes) -> str: ...

    async def close(self) -> None: ...


class HTTPASRProvider:
    """One ASR request through the configured chat, multipart or Gemini API."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str = "qwen3-asr-flash",
        protocol: ASRProtocol = "chat_completions",
        timeout_seconds: float = 60,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        endpoint = (
            f"/models/{model}:generateContent"
            if protocol == "gemini"
            else _UPLOAD_PATHS.get(protocol, "/chat/completions")
        )
        self.container = audio_container(protocol)
        self._url = base_url.rstrip("/").removesuffix(endpoint) + endpoint
        self._protocol = protocol
        self._api_key = api_key
        self._model = model
        self._timeout = timeout_seconds
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(trust_env=False, follow_redirects=False)

    async def transcribe(self, audio: bytes) -> str:  # noqa: C901, PLR0912
        if not audio or len(audio) > 7_000_000:
            raise ASRError("audio_limit")
        request: dict[str, Any]
        if self._protocol in _UPLOAD_PATHS:
            fields = {"model": self._model}
            if self._protocol == "audio_transcriptions":
                fields["prompt"] = _INSTRUCTION
            elif self._protocol == "deepseek":
                fields = {}  # One model, not selectable.
            mime_type = "audio/wav" if self.container == "wav" else "audio/mpeg"
            request = {
                "data": fields,
                "files": {"file": (f"audio.{self.container}", audio, mime_type)},
            }
        elif self._protocol == "gemini":
            data_part = {"mime_type": "audio/mpeg", "data": base64.b64encode(audio).decode("ascii")}
            request = {
                "json": {
                    "contents": [
                        {
                            "role": "user",
                            "parts": [{"inline_data": data_part}, {"text": _INSTRUCTION}],
                        }
                    ]
                }
            }
        else:
            request = {
                "json": {
                    "model": self._model,
                    "messages": [
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "input_audio",
                                    "input_audio": {
                                        "data": "data:audio/mpeg;base64,"
                                        + base64.b64encode(audio).decode("ascii")
                                    },
                                }
                            ],
                        }
                    ],
                    "stream": False,
                    "asr_options": {"enable_itn": False},
                }
            }
        # No automatic retry: a lost response may already have incurred a bill.
        try:
            async with self._client.stream(
                "POST",
                self._url,
                **request,
                headers=self._headers(),
                timeout=self._timeout,
            ) as response:
                if response.status_code in {401, 403}:
                    raise ASRError("not_configured")
                if response.status_code == 429:
                    raise ASRError("rate_limited")
                if response.status_code != 200:
                    raise ASRError("provider_failed")
                data = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=16384):
                    data.extend(chunk)
                    if len(data) > 131072:
                        raise ASRError("invalid_response")

            payload = json.loads(data)
            if self._protocol in _UPLOAD_PATHS:
                result = payload["text"]
            elif self._protocol == "gemini":
                candidate = payload["candidates"][0]
                if candidate.get("finishReason") != "STOP":
                    raise ASRError("incomplete_transcript")
                result = "".join(
                    part.get("text", "")
                    for part in candidate.get("content", {}).get("parts", [])
                    if not part.get("thought")
                )
            else:
                choice = payload["choices"][0]
                if choice.get("finish_reason") != "stop":
                    raise ASRError("incomplete_transcript")
                result = choice["message"]["content"]
            if not isinstance(result, str):
                raise ASRError("invalid_response")
            result = "".join(c for c in result if c.isprintable() or c in "\n\t").strip()
            if not result:
                raise ASRError("no_speech")
            return result
        except httpx.TimeoutException as exc:
            raise ASRError("timeout") from exc
        except httpx.HTTPError as exc:
            raise ASRError("provider_failed") from exc
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise ASRError("invalid_response") from exc

    def _headers(self) -> dict[str, str]:
        if not self._api_key:
            return {}
        if self._protocol == "gemini":
            return {"x-goog-api-key": self._api_key}
        return {"Authorization": f"Bearer {self._api_key}"}

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()
