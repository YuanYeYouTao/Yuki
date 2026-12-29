"""DeepSeek's standalone Search and Fetch JSON endpoints. No model or chat protocol."""

from __future__ import annotations

import calendar
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit

from yuki.web.base import WebSearchError, normalize_public_url
from yuki.web.external import (
    ExternalWebProvider,
    _source_id,
    _validated_query,
    search_results,
    text,
)
from yuki.web.models import WebSearchRequest, WebSearchResponse, WebSearchSource


def _dated_query(query: str, request: WebSearchRequest) -> str:
    if request.topic == "news":
        raise WebSearchError(
            "unsupported_filter", "DeepSeek 独立接口只支持网页检索，不能限定只搜新闻"
        )
    start, end = request.start_date, request.end_date
    if request.time_range:
        today = datetime.now(timezone(timedelta(hours=8))).date()
        if request.time_range == "day":
            recent = today
        elif request.time_range == "week":
            recent = today - timedelta(days=6)
        else:
            month = today.month - 1 if request.time_range == "month" else today.month
            year = today.year - (request.time_range == "year" or month == 0)
            month = month or 12
            recent = date(year, month, min(today.day, calendar.monthrange(year, month)[1]))
        start = max(start, recent) if start else recent
    # The local provider contract uses inclusive UTC+8 calendar days. The wire
    # operators say "after" and "before"; actual publication times remain unverified.
    if start and start > date.min:
        query += f" after:{start - timedelta(days=1)}"
    if end and end < date.max:
        query += f" before:{end + timedelta(days=1)}"
    return query


class DeepSeekWebSearchProvider(ExternalWebProvider):
    name = "deepseek"
    base_url = "https://api.deepseek.com"

    async def search(self, request: WebSearchRequest) -> WebSearchResponse:
        query = _validated_query(request.query)
        started = time.perf_counter()
        wire_query = _dated_query(query, request)
        data = await self._post_json(
            "/v1/tools/search",
            {
                "query": wire_query,
                "count": request.max_results,
                "need_content": False,
            },
        )
        sources, partial = search_results(
            data,
            self.name,
            query,
            summaries=("snippet", "summary"),
            body="content",
            dates=("date",),
            ranking="rerank_score",
        )
        return WebSearchResponse(
            query=query,
            sources=sources,
            provider=self.name,
            provider_request_id=None,
            latency_seconds=time.perf_counter() - started,
            partial_failure=partial,
            date_filter_unverified=wire_query != query,
        )

    async def extract(self, url: str, query: str) -> WebSearchSource:
        normalized = normalize_public_url(url)
        data = await self._post_json("/v1/tools/fetch", {"url": normalized})
        content = text(data.get("content"))
        if not content:
            raise WebSearchError("extract_failed", "DeepSeek Fetch 没有返回可读取的正文")
        return WebSearchSource(
            source_id=_source_id(normalized, query),
            provider=self.name,
            title=text(data.get("title")),
            url=normalized,
            domain=urlsplit(normalized).hostname or "",
            snippet="",
            relevant_content=content,
        )
