"""Qwen OpenAI-compatible visual analysis provider."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from yuki.vision.base import VisionConfigurationError, VisionError
from yuki.vision.models import PreparedVisualInput, VisionAnalysisOptions, VisualObservation
from yuki.vision.observation import (
    VISION_SYSTEM_PROMPT,
    observation_task,
    parse_observation,
    picture_label,
)


class QwenVisionProvider:
    """Analyze bounded data-URL frames through Alibaba Cloud's compatible API."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str = "qwen3.7-plus",
        timeout_seconds: float = 120,
        global_concurrency: int = 2,
        max_output_tokens: int = 8192,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not base_url or not model:
            raise VisionConfigurationError("not_configured", "视觉服务配置不完整")
        if timeout_seconds <= 0 or global_concurrency <= 0 or max_output_tokens <= 0:
            raise ValueError("vision provider numeric settings must be positive")
        self._base_url = base_url.rstrip("/").removesuffix("/chat/completions") + "/"
        self._api_key = api_key
        self._model = model
        self._timeout_seconds = timeout_seconds
        self._max_output_tokens = max_output_tokens
        self._semaphore = asyncio.Semaphore(global_concurrency)
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=self._base_url,
            timeout=httpx.Timeout(timeout_seconds),
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
        )

    @property
    def provider_name(self) -> str:
        return "qwen"

    @property
    def model_name(self) -> str:
        return self._model

    def __repr__(self) -> str:
        return f"QwenVisionProvider(model={self._model!r})"

    async def analyze(
        self,
        inputs: tuple[PreparedVisualInput, ...],
        question: str,
        *,
        options: VisionAnalysisOptions | None = None,
    ) -> VisualObservation:
        if not inputs or not any(item.frames for item in inputs):
            raise VisionError("no_images", "没有可分析的图片帧")
        request_options = options or VisionAnalysisOptions()
        started = time.perf_counter()
        # Qwen exposes a token budget, not a provider-neutral effort enum.
        return await self._request_observation(
            inputs,
            question,
            options=request_options,
            started=started,
        )

    async def _request_observation(
        self,
        inputs: tuple[PreparedVisualInput, ...],
        question: str,
        *,
        options: VisionAnalysisOptions,
        started: float,
    ) -> VisualObservation:
        payload = self._request_payload(
            inputs,
            question,
            options=options,
        )
        response = await self._post(payload)
        raw_text = _response_text(response)
        return parse_observation(
            raw_text,
            inputs,
            provider=self.provider_name,
            model=self._model,
            latency=time.perf_counter() - started,
        )

    def _request_payload(
        self,
        inputs: tuple[PreparedVisualInput, ...],
        question: str,
        *,
        options: VisionAnalysisOptions,
    ) -> dict[str, Any]:
        content: list[dict[str, Any]] = []
        for index, visual_input in enumerate(inputs, start=1):
            content.append({"type": "text", "text": picture_label(index, visual_input)})
            for frame in visual_input.frames:
                content.append(
                    {
                        "type": "image_url",
                        "image_url": {"url": _validated_data_url(frame.data_url)},
                    }
                )
        content.append({"type": "text", "text": observation_task(question)})
        payload: dict[str, Any] = {
            "model": self._model,
            "temperature": 0.1,
            "max_tokens": self._max_output_tokens,
            "enable_thinking": options.thinking_enabled,
            "thinking_budget": options.thinking_budget,
            "stream": False,
            "messages": [
                {"role": "system", "content": VISION_SYSTEM_PROMPT},
                {"role": "user", "content": content},
            ],
        }
        return payload

    async def _post(self, payload: dict[str, Any]) -> httpx.Response:
        try:
            async with self._semaphore:
                response = await self._client.post(
                    f"{self._base_url}chat/completions",
                    headers={"Authorization": f"Bearer {self._api_key}"} if self._api_key else {},
                    json=payload,
                    timeout=self._timeout_seconds,
                )
        except httpx.TimeoutException as exc:
            raise VisionError("timeout", "视觉服务请求超时") from exc
        except httpx.RequestError as exc:
            raise VisionError("connection_failed", "无法连接视觉服务") from exc
        status = response.status_code
        if status == 429 or 500 <= status <= 599:
            code = "rate_limited" if status == 429 else "provider_unavailable"
            raise VisionError(code, "视觉服务暂不可用")
        if status in {401, 403}:
            raise VisionError("authentication_failed", "视觉服务鉴权失败")
        if status >= 400:
            raise VisionError("provider_rejected", "视觉服务拒绝了请求")
        return response

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def _response_text(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError as exc:
        raise VisionError("invalid_response", "视觉服务返回了无效响应") from exc
    try:
        first = payload["choices"][0]
        message = first["message"]
        content = message.get("content")
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise VisionError("invalid_response", "视觉服务返回结构无效") from exc
    finish_reason = first.get("finish_reason") if isinstance(first, dict) else None
    if finish_reason in {"content_filter", "content-filter"} or (
        isinstance(message, dict) and message.get("refusal")
    ):
        raise VisionError("content_refused", "视觉服务拒绝分析该内容")
    if not isinstance(content, str) or not content.strip():
        raise VisionError("empty_response", "视觉服务返回了空内容")
    return content.strip()


def _validated_data_url(value: str) -> str:
    header, separator, encoded = value.partition(",")
    if (
        not separator
        or header.casefold() not in {"data:image/jpeg;base64", "data:image/png;base64"}
        or not encoded
    ):
        raise VisionError("invalid_frame", "视觉输入帧不是安全的图片 data URL")
    return value
