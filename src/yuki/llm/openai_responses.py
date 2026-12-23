"""Standard Responses wire policy, separate from DeepSeek-specific omissions."""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Any

from yuki.domain.messages import ChatRequest, ResponseCitation, ToolCall
from yuki.llm.deepseek_responses import DeepSeekResponsesProvider
from yuki.llm.vendor_policy import responses_search_tool

# After a hosted search the model marks its sources in private-use characters, also inside
# the arguments of a call, where they may be JSON escapes. The sources arrive on their own.
_CITATION = re.compile(r"(?:\ue200|\\ue200).*?(?:\ue201|\\ue201)")


class OpenAIResponsesProvider(DeepSeekResponsesProvider):
    """Reuse ordered item parsing while preserving standard execution controls."""

    provider_name = "openai"
    supports_tool_choice = True

    def __init__(self, *, prompt_cache_breakpoints: bool = False, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.prompt_cache_breakpoints = prompt_cache_breakpoints

    def _build_payload(self, request: ChatRequest) -> dict[str, Any]:
        payload = super()._build_payload(request)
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
