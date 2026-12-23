"""Standard Responses wire policy, separate from DeepSeek-specific omissions."""

from __future__ import annotations

import logging
import re
from base64 import b64decode
from dataclasses import replace
from typing import Any

from yuki.domain.messages import (
    ChatRequest,
    ChatResponse,
    ChatVideo,
    ResponseCitation,
    ToolCall,
)
from yuki.llm.base import LLMError, LLMInvalidResponseError
from yuki.llm.deepseek_responses import DeepSeekResponsesProvider
from yuki.llm.vendor_policy import responses_search_tool
from yuki.model_runtime.dispatch_guard import check_model_dispatch

logger = logging.getLogger(__name__)

# After a hosted search the model marks its sources in private-use characters, also inside
# the arguments of a call, where they may be JSON escapes. The sources arrive on their own.
_CITATION = re.compile(r"(?:\ue200|\\ue200).*?(?:\ue201|\\ue201)")


def _has_video(request: ChatRequest) -> bool:
    return any(message.videos for message in request.messages)


class OpenAIResponsesProvider(DeepSeekResponsesProvider):
    """Reuse ordered item parsing while preserving standard execution controls."""

    provider_name = "openai"
    supports_tool_choice = True
    # OpenAI's model reads an uploaded recording with a tool of its own; others take it inline.
    uploads_video = True

    def __init__(self, *, prompt_cache_breakpoints: bool = False, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.prompt_cache_breakpoints = prompt_cache_breakpoints

    async def complete(self, request: ChatRequest) -> ChatResponse:
        if not self.uploads_video or not _has_video(request):
            return await super().complete(request)
        uploaded: list[str] = []
        try:
            messages = []
            for message in request.messages:
                images = list(message.images)
                for index, image in enumerate(images):
                    if isinstance(image, ChatVideo):
                        uploaded.append(await self._upload(image))
                        images[index] = replace(image, file_id=uploaded[-1])
                messages.append(replace(message, images=tuple(images)))
            return await super().complete(replace(request, messages=tuple(messages)))
        finally:
            # Also after the task was stopped, when nothing else may be sent for it.
            for file_id in uploaded:
                try:
                    await self._exchange("DELETE", f"files/{file_id}", "file removal")
                except LLMError as exc:
                    # The answer stands, and the upload ends by itself.
                    logger.warning("uploaded_video_kept category=%s", type(exc).__name__)

    async def _upload(self, video: ChatVideo) -> str:
        await check_model_dispatch()
        response = await self._exchange(
            "POST",
            "files",
            "file upload",
            data={
                "purpose": "user_data",
                "expires_after[anchor]": "created_at",
                "expires_after[seconds]": "3600",
            },
            files={"file": ("video.mp4", b64decode(video.base64), "video/mp4")},
        )
        try:
            return str(response.json()["id"])
        except (ValueError, KeyError, TypeError) as exc:
            raise LLMInvalidResponseError("provider returned no uploaded file") from exc

    def _video_part(self, video: ChatVideo) -> dict[str, Any]:
        if not self.uploads_video:
            return super()._video_part(video)
        return {"type": "input_video_reference", "execution": "server", "file_id": video.file_id}

    def _build_payload(self, request: ChatRequest) -> dict[str, Any]:
        payload = super()._build_payload(request)
        if self.uploads_video and _has_video(request):
            payload["tools"] = [
                *payload.get("tools", []),
                {"type": "video_read", "execution": "server"},
            ]
        # Responses otherwise promotes optional parameters to required fields.
        for tool in payload.get("tools", []):
            if tool["type"] == "function":
                tool["strict"] = False
        if request.tool_choice is not None:
            payload["tool_choice"] = (
                request.tool_choice
                if request.tool_choice in {"auto", "none", "required"}
                else {"type": "function", "name": request.tool_choice}
            )
        # Yuki replays its own ordered transcript, rather than a remote stored thread.
        payload["store"] = False
        payload["include"] = ["reasoning.encrypted_content"]
        if request.native_tools:
            payload["include"].append("web_search_call.action.sources")
        return payload

    @classmethod
    def _parse_message(cls, item: dict[str, Any]) -> tuple[str, tuple[ResponseCitation, ...]]:
        text, citations = super()._parse_message(item)
        return _CITATION.sub("", text), citations

    @staticmethod
    def _parse_function_call(item: dict[str, Any]) -> ToolCall:
        call = DeepSeekResponsesProvider._parse_function_call(item)
        arguments = _CITATION.sub("", call.function.arguments)
        return replace(call, function=replace(call.function, arguments=arguments))


class OpenAICompatibleResponsesProvider(OpenAIResponsesProvider):
    """Keep compatible endpoints in their configured provider continuation domain."""

    provider_name = "openai_compatible"
    uploads_video = False

    def _build_payload(self, request: ChatRequest) -> dict[str, Any]:
        payload = super()._build_payload(request)
        if request.native_tools:
            payload["tools"] = [
                *(tool for tool in payload["tools"] if tool["type"] == "function"),
                responses_search_tool(self.provider_name),
            ]
            if not request.tools:
                # A search on its own is never continued, and Kimi accepts only search values.
                payload["include"] = ["web_search_call.action.sources"]
        return payload
