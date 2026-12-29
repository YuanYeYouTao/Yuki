"""Provider-neutral model task, profile, route, and usage models."""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from enum import StrEnum
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from yuki.domain.messages import ReasoningEffort
from yuki.llm.vendor_policy import (
    ChatWireOptions,
    supports_native_search,
)
from yuki.web.models import ExternalSearchBackend, ReadBackend


class ModelTask(StrEnum):
    """Stable business purpose attached to every main-model invocation."""

    CHAT_AGENT = "chat_agent"
    MEMORY_SELF_REFLECTION = "memory_self_reflection"
    MEMORY_DREAM = "memory_dream"
    PLUGIN_AGENT_SESSION = "plugin_agent_session"
    IMAGE_GENERATION = "image_generation"


# Purposes that need no route: without one, drawing uses a key that is already configured.
OPTIONAL_TASKS = frozenset({ModelTask.IMAGE_GENERATION})


ImageAspect = Literal["square", "portrait", "landscape"]
ImageFormat = Literal["png", "jpeg", "webp"]


class ModelRequestKind(StrEnum):
    """Which request of a Main chain a call is; observation only, never sent."""

    MAIN = "main"
    EXECUTION_COMPACT = "execution_compact"
    PUBLIC_COMPACT = "public_compact"


class ModelExecutionPriority(StrEnum):
    """Scheduling priority for provider calls inside the shared executor."""

    FOREGROUND = "foreground"
    BACKGROUND = "background"
    BEST_EFFORT_BACKGROUND = "best_effort_background"


class ModelCapability(StrEnum):
    """Features a profile must explicitly advertise."""

    TOOLS = "tools"
    STRUCTURED_OUTPUT = "structured_output"
    REASONING = "reasoning"
    LONG_CONTEXT = "long_context"
    NATIVE_WEB_SEARCH = "native_web_search"
    IMAGE_INPUT = "image_input"
    VIDEO_INPUT = "video_input"
    PROMPT_CACHE_BREAKPOINTS = "prompt_cache_breakpoints"


class ModelProtocol(StrEnum):
    """Wire protocol used by one model profile."""

    CHAT_COMPLETIONS = "chat_completions"
    RESPONSES = "responses"
    ANTHROPIC_MESSAGES = "anthropic_messages"
    GEMINI = "gemini"


class ModelSearchMode(StrEnum):
    """Per-connection choice of provider and externally executed search."""

    EXTERNAL = "external"
    NATIVE = "native"
    BOTH = "both"
    BRIDGE = "bridge"


class StructuredOutputMode(StrEnum):
    """Supported provider strategies for one validated object."""

    FUNCTION_TOOL = "function_tool"
    JSON_SCHEMA = "json_schema"
    TEXT_JSON = "text_json"


# Connect phase only (TCP, TLS, and TLS through a proxy tunnel): no request byte has
# reached the provider yet, so a failure here is retried under the transport rule without
# a possible duplicate charge. Healthy connects finish within a few RTTs; the official
# OpenAI/Anthropic SDKs use 5 s with a 600 s total. 10 s leaves room for a local proxy hop
# and a lost SYN/handshake packet, and caps a dead proxy at seconds instead of
# ``timeout_seconds`` per attempt. The reply wait stays ``timeout_seconds``.
DEFAULT_CONNECT_TIMEOUT_SECONDS = 10.0
# The only address a ChatGPT plan token may be sent to, and its OAuth resource.
CHATGPT_PLAN_BASE_URL = "https://api.openai.com/v1"
_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class _FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CreditRates(_FrozenModel):
    """ChatGPT plan credits per million tokens, copied from OpenAI's published rate card."""

    input: float = Field(ge=0, allow_inf_nan=False)
    cached_input: float = Field(ge=0, allow_inf_nan=False)
    output: float = Field(ge=0, allow_inf_nan=False)

    def estimate(self, prompt: int, cached: int, output: int) -> float:
        return (
            (prompt - cached) * self.input + cached * self.cached_input + output * self.output
        ) / 1_000_000


class OAuthAccount(_FrozenModel):
    """Usage policy of one ChatGPT plan account; its tokens live in the account file.

    OpenAI exposes neither the remaining plan usage nor its reset time, so the week is a
    fixed local one chosen by the operator. A rolling week would let usage fall back under
    the limit bit by bit and alternate models within one conversation.
    """

    weekly_credit_limit: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    week_starts_on: Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"] = "mon"
    week_starts_at: time = time(0)
    timezone: str = "Asia/Shanghai"

    @field_validator("week_starts_at")
    @classmethod
    def _local_time(cls, value: time) -> time:
        if value.tzinfo is not None:
            raise ValueError("use local wall time and set the timezone separately")
        return value

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"unknown time zone: {value}") from None
        return value

    def week(self, now: datetime) -> tuple[datetime, datetime]:
        """The current week's start and the next one's, both in UTC."""
        zone = ZoneInfo(self.timezone)
        local = now.astimezone(zone)
        days = (local.weekday() - _WEEKDAYS.index(self.week_starts_on)) % 7
        if days == 0 and local.time() < self.week_starts_at:
            days = 7
        first = local.date() - timedelta(days=days)
        start, end = (
            datetime.combine(day, self.week_starts_at, zone).astimezone(UTC)
            for day in (first, first + timedelta(days=7))
        )
        return start, end


def wire_choices(protocol: ModelProtocol) -> tuple[set[str], set[str]]:
    """Wire parameters and reasoning dialects supported by this adapter."""
    if protocol is ModelProtocol.RESPONSES:
        return {"tool_image_detail"}, set()
    if protocol is ModelProtocol.ANTHROPIC_MESSAGES:
        fields = {"reasoning", "thinking_budget_tokens"}
        modes = {"effort", "budget"}
    elif protocol is ModelProtocol.GEMINI:
        fields = {
            "reasoning",
            "thinking_budget_tokens",
            "send_temperature",
            "tool_image_media_resolution",
        }
        modes = {"gemini", "budget"}
    else:
        fields = set(ChatWireOptions.model_fields)
        modes = {"effort", "thinking", "enable_thinking", "openrouter", "builtin"}
    return fields, modes


class ModelProfile(_FrozenModel):
    """One named provider endpoint and its defaults."""

    id: str = Field(min_length=1, pattern=r"^[a-zA-Z0-9_.-]+$")
    provider: str = Field(min_length=1)
    protocol: ModelProtocol = ModelProtocol.CHAT_COMPLETIONS
    base_url: str = ""
    api_key_env: str = ""
    # A ChatGPT plan account from ``[oauth_accounts]``, instead of an API key.
    oauth_account: str = ""
    credit_rates: CreditRates | None = None
    model: str = Field(min_length=1)
    image_auto: bool = True
    image_edit_model: str | None = Field(default=None, min_length=1)
    image_aspect: ImageAspect | None = None
    image_format: ImageFormat | None = None
    timeout_seconds: float = Field(gt=0)
    # Never longer than ``timeout_seconds``; see DEFAULT_CONNECT_TIMEOUT_SECONDS.
    connect_timeout_seconds: float = Field(default=DEFAULT_CONNECT_TIMEOUT_SECONDS, gt=0)
    max_retries: int = Field(ge=0)
    default_temperature: float = Field(ge=0, le=2)
    default_max_output_tokens: int = Field(gt=0)
    max_output_tokens_limit: int | None = Field(default=None, gt=0)
    max_input_tokens: int | None = Field(default=None, gt=0)
    context_window_tokens: int | None = Field(default=None, gt=0)
    thinking_enabled: bool | None = True
    reasoning_effort: ReasoningEffort | None = ReasoningEffort.MEDIUM
    structured_output_mode: StructuredOutputMode = StructuredOutputMode.FUNCTION_TOOL
    search_mode: ModelSearchMode | None = None
    search_connection: str | None = None
    search_backend: ExternalSearchBackend | None = None
    read_backend: ReadBackend | None = None
    capabilities: frozenset[ModelCapability] = frozenset()
    wire_options: ChatWireOptions | None = None
    headers: dict[str, str] = Field(default_factory=dict, repr=False)

    @model_validator(mode="after")
    def _validate_endpoint(self) -> ModelProfile:  # noqa: C901
        vendor = self.provider.casefold()
        if self.wire_options is not None:
            options = self.wire_options
            fields, modes = wire_choices(self.protocol)
            if options.model_fields_set - fields:
                raise ValueError("wire option is not supported by the selected protocol")
            if "reasoning" in options.model_fields_set and options.reasoning not in modes:
                raise ValueError("reasoning wire dialect does not match the selected protocol")
        reserved = {
            "authorization",
            "api-key",
            "x-api-key",
            "x-goog-api-key",
            "host",
            "content-length",
        }
        if any(
            name.casefold() in reserved
            or "\n" in name
            or "\r" in name
            or "\n" in value
            or "\r" in value
            for name, value in self.headers.items()
        ):
            raise ValueError("headers cannot override authentication or contain line breaks")
        if self.oauth_account and (
            self.api_key_env
            or vendor != "openai"
            or self.protocol is not ModelProtocol.RESPONSES
            or self.base_url.rstrip("/") != CHATGPT_PLAN_BASE_URL
        ):
            raise ValueError(
                "oauth_account requires provider openai, protocol responses, "
                f"base_url {CHATGPT_PLAN_BASE_URL} and no api_key_env"
            )
        if self.provider.casefold() != "fake" and not self.base_url:
            raise ValueError("base_url is required for non-fake model profiles")
        if ModelCapability.NATIVE_WEB_SEARCH in self.capabilities and not supports_native_search(
            vendor,
            self.protocol.value,
            self.wire_options,
            has_functions=ModelCapability.TOOLS in self.capabilities,
        ):
            raise ValueError("native web search is unavailable for this provider and protocol")
        if self.search_backend and (
            self.search_connection
            or self.search_mode not in {ModelSearchMode.EXTERNAL, ModelSearchMode.BOTH}
        ):
            raise ValueError(
                "an external search backend requires external/both without a model override"
            )
        if self.search_mode in {ModelSearchMode.NATIVE, ModelSearchMode.BOTH}:
            if ModelCapability.NATIVE_WEB_SEARCH not in self.capabilities:
                raise ValueError("native search mode requires native_web_search capability")
        if self.search_mode is ModelSearchMode.BOTH and self.protocol not in {
            ModelProtocol.GEMINI,
            ModelProtocol.RESPONSES,
        }:
            raise ValueError("this protocol cannot combine native and external search")
        return self


class ModelRoute(_FrozenModel):
    """Bind one business task to its head profile, explicit fallbacks and requirements.

    A fallback is tried only after the previous hop was not accepted upstream and only
    for a request without provider continuation state; see ``TaskModelExecutor``.
    """

    task: ModelTask
    profile_id: str = Field(min_length=1)
    required_capabilities: frozenset[ModelCapability] = frozenset()
    fallback_profile_ids: tuple[str, ...] = ()

    @property
    def chain(self) -> tuple[str, ...]:
        return (self.profile_id, *self.fallback_profile_ids)


class ModelInvocationRecord(_FrozenModel):
    """Content-free usage and latency record returned by the repository."""

    id: int
    task: str
    profile_id: str
    provider: str
    model: str
    success: bool
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    cached_prompt_tokens: int | None = None
    cache_creation_input_tokens: int | None = None
    cache_creation_5m_input_tokens: int | None = None
    cache_creation_1h_input_tokens: int | None = None
    physical_request_count: int | None = None
    unknown_usage_request_count: int | None = None
    native_search_requested: bool | None = None
    latency_seconds: float
    error_category: str | None = None
    created_at: datetime
    request_kind: str | None = None
    request_chain_id: str | None = None


class ModelStats(_FrozenModel):
    """Aggregated model usage without prompts, users, or tool payloads."""

    invocations: int = 0
    successes: int = 0
    failures: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cached_prompt_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_creation_5m_input_tokens: int = 0
    cache_creation_1h_input_tokens: int = 0
    unknown_usage: int = 0
    average_latency_seconds: float = 0
