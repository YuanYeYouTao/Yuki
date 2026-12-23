"""Explicit vendor wire settings, independent of business tasks and message content."""

from __future__ import annotations

from typing import Literal
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field


class ChatWireOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    reasoning: Literal[
        "effort", "thinking", "enable_thinking", "openrouter", "builtin", "gemini", "budget"
    ] = "effort"
    token_field: Literal["max_tokens", "max_completion_tokens"] = "max_tokens"
    send_temperature: bool = False
    send_tool_choice: bool = True
    replay_reasoning: bool = True
    reasoning_split: bool = False
    send_reasoning_effort: bool = False
    native_web_search: bool = False
    thinking_budget_tokens: int = Field(default=4096, ge=1024)
    include_reasoning: bool | None = None
    reasoning_format: Literal["parsed", "hidden"] | None = None
    # Hints for ``source="tool"`` images (computer screenshots), deployment settings only:
    # Chat Completions ``image_url.detail`` and Gemini part-level ``mediaResolution``.
    tool_image_detail: Literal["low", "high", "auto", "original"] | None = None
    tool_image_media_resolution: Literal["low", "medium", "high", "ultra_high"] | None = None


RESPONSES_VENDORS = frozenset({"openai", "azure_openai", "openai_compatible", "deepseek"})
# These vendors document no web search that returns its sources in a supported protocol.
_WITHOUT_SEARCH = frozenset({"groq", "mistral", "siliconflow", "together", "fake"})


def search_endpoint(vendor: str, protocol: str, base_url: str) -> tuple[str, str] | None:
    """The protocol and address where this connection's own key searches the web.

    ``None`` means the vendor offers no search, or that a gateway path does not tell where
    it is; that stays the operator's explicit configuration.
    """
    if protocol in {"gemini", "anthropic_messages"} or (
        protocol == "responses" and vendor != "deepseek"
    ):
        return protocol, base_url
    address = urlsplit(base_url)
    if (
        vendor in _WITHOUT_SEARCH
        or not address.scheme
        or not address.netloc
        # Nothing of an address that carries credentials is copied into a second profile.
        or "@" in address.netloc
        or address.query
    ):
        return None
    moved = {
        "deepseek": (("", "/v1"), "anthropic_messages", "/anthropic/v1"),
        "zhipu": (("/api/paas/v4",), "responses", "/api/v1"),
    }.get(vendor)
    if moved is None:
        return "responses", base_url
    known_paths, search_protocol, path = moved
    if address.path.rstrip("/") not in known_paths:
        return None
    return search_protocol, urlunsplit((address.scheme, address.netloc, path, "", ""))


def responses_search_tool(vendor: str) -> dict[str, object]:
    if vendor == "openrouter":
        return {"type": "openrouter:web_search"}
    if vendor == "doubao":
        return {"type": "web_search", "sources": ["doubao"]}
    return {"type": "web_search"}


def wire_options(vendor: str, overrides: ChatWireOptions | None = None) -> ChatWireOptions:  # noqa: C901
    defaults: dict[str, object] = {}
    if vendor in {"openai", "azure_openai"}:
        defaults = {
            "token_field": "max_completion_tokens",
            "replay_reasoning": False,
            # The model sees the screenshot the source produced, never a server rescale.
            "tool_image_detail": "original",
        }
    elif vendor == "deepseek":
        defaults = {
            "reasoning": "thinking",
            "send_tool_choice": False,
            "send_reasoning_effort": True,
        }
    elif vendor == "qwen":
        defaults = {"reasoning": "enable_thinking"}
    elif vendor in {"moonshot", "zhipu", "doubao"}:
        defaults = {"reasoning": "thinking"}
        if vendor == "doubao":
            defaults["send_reasoning_effort"] = True
    elif vendor == "minimax":
        defaults = {"reasoning": "builtin", "reasoning_split": True}
    elif vendor == "openrouter":
        defaults = {"reasoning": "openrouter"}
    elif vendor == "groq":
        defaults = {
            "token_field": "max_completion_tokens",
            "include_reasoning": True,
        }
    elif vendor == "mistral":
        defaults = {}
    elif vendor == "anthropic":
        defaults = {"reasoning": "effort"}
    elif vendor == "gemini":
        defaults = {"reasoning": "gemini"}
    if overrides is not None:
        defaults.update(overrides.model_dump(exclude_unset=True))
    return ChatWireOptions.model_validate(defaults)


def supports_native_search(
    vendor: str, protocol: str, options: ChatWireOptions | None, *, has_functions: bool
) -> bool:
    if protocol == "responses":
        return vendor != "deepseek"
    if protocol == "gemini":
        # Gemini GenerateContent can combine Google Search with function declarations.
        return True
    if protocol == "anthropic_messages":
        return True
    if protocol == "chat_completions":
        return wire_options(vendor, options).native_web_search and not has_functions
    return False
