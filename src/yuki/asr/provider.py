"""Explicit ASR wire protocols; audio and provider errors never enter logs."""

from __future__ import annotations

import base64
import json
from typing import Any, Protocol

import httpx

from yuki.domain.audio import ASRProtocol


class ASRError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ASRProvider(Protocol):
    async def transcribe(self, audio: bytes) -> str: ...

    async def close(self) -> None: ...


class HTTPASRProvider:
    """One ASR request through the configured chat or multipart transcription API."""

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
            "/audio/transcriptions" if protocol == "audio_transcriptions" else "/chat/completions"
        )
        self._url = base_url.rstrip("/") + endpoint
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
        if self._protocol == "audio_transcriptions":
            request = {
                "data": {"model": self._model, "prompt": "按音频原语言逐字转写，只输出转写文本。"},
                "files": {"file": ("audio.mp3", audio, "audio/mpeg")},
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
                headers={"Authorization": f"Bearer {self._api_key}"} if self._api_key else {},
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
            if self._protocol == "audio_transcriptions":
                result = payload["text"]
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

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()
