"""Immutable provider-neutral web search models."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import Literal

ExternalSearchBackend = Literal["tavily", "deepseek"]
SearchBackend = Literal["model", ExternalSearchBackend]
ReadBackend = Literal["direct", ExternalSearchBackend]

WebSearchTopic = Literal["general", "news"]
WebSearchTimeRange = Literal["day", "week", "month", "year"]


class WebMode(StrEnum):
    """Configured backend strategy for model-approved web access."""

    DISABLED = "disabled"
    NATIVE = "native"
    TAVILY = "tavily"
    BOTH = "both"


@dataclass(frozen=True, slots=True)
class WebSearchRequest:
    """A bounded query sent to a configured web search provider."""

    query: str
    topic: WebSearchTopic = "general"
    time_range: WebSearchTimeRange | None = None
    start_date: date | None = None
    end_date: date | None = None
    max_results: int = 5


@dataclass(frozen=True, slots=True)
class WebSearchSource:
    """One real provider-returned source and its query-relevant content."""

    source_id: str
    title: str
    url: str
    domain: str
    snippet: str
    relevant_content: str
    published_at: datetime | None = None
    provider_score: float | None = None
    provider: str = ""


@dataclass(frozen=True, slots=True)
class WebSearchResponse:
    """A complete search/extract operation returned to the Agent layer."""

    query: str
    sources: tuple[WebSearchSource, ...]
    provider_request_id: str | None
    latency_seconds: float
    partial_failure: bool = False
    provider: str = ""
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cached_prompt_tokens: int | None = None
    # Provider-generated, untrusted synthesis; never an extracted page or source URL.
    provider_summary: str | None = None
    # The date range reached the provider only as an instruction; source dates
    # were not checked against it (``published_at`` is the evidence where present).
    date_filter_unverified: bool = False
