"""Tavily REST search/extract provider."""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import urlsplit

from yuki.web.base import WebSearchError, normalize_public_url
from yuki.web.external import (
    ExternalWebProvider,
    _optional_string,
    _source_id,
    _validated_query,
    search_results,
)
from yuki.web.models import WebSearchRequest, WebSearchResponse, WebSearchSource


class TavilyWebSearchProvider(ExternalWebProvider):
    """Keep Tavily Search and explicit Extract as separate requests."""

    name = "tavily"
    base_url = "https://api.tavily.com"

    def __init__(self, *, search_depth: str = "advanced", **options: Any) -> None:
        super().__init__(**options)
        self._search_depth = search_depth

    async def search(self, request: WebSearchRequest) -> WebSearchResponse:
        query = _validated_query(request.query)
        started = time.perf_counter()
        payload: dict[str, Any] = {
            "query": query,
            "topic": request.topic,
            "search_depth": self._runtime().web_search_depth
            if self._runtime
            else self._search_depth,
            "max_results": request.max_results,
            "include_answer": False,
            "include_raw_content": False,
            "include_images": False,
        }
        if request.time_range is not None:
            payload["time_range"] = request.time_range
        if request.start_date is not None:
            payload["start_date"] = request.start_date.isoformat()
        if request.end_date is not None:
            payload["end_date"] = request.end_date.isoformat()

        data = await self._post_json("/search", payload)
        candidates, partial = search_results(
            data,
            self.name,
            query,
            summaries=("content",),
            body="raw_content",
            dates=("published_at", "published_date"),
            ranking="score",
        )
        return WebSearchResponse(
            query=query,
            sources=candidates,
            provider=self.name,
            partial_failure=partial,
            provider_request_id=_optional_string(data.get("request_id")),
            latency_seconds=time.perf_counter() - started,
        )

    async def extract(self, url: str, query: str) -> WebSearchSource:
        normalized = normalize_public_url(url)
        intent = _validated_query(query or "读取用户指定的网页")
        extracted, partial_failure = await self._extract_batch((normalized,))
        content = extracted.get(normalized, "")
        if partial_failure or not content:
            raise WebSearchError("extract_failed", "网页正文提取失败")
        return WebSearchSource(
            source_id=_source_id(normalized, intent),
            title="",
            provider=self.name,
            url=normalized,
            domain=urlsplit(normalized).hostname or "",
            snippet="",
            relevant_content=content,
        )

    async def _extract_batch(
        self,
        urls: tuple[str, ...],
    ) -> tuple[dict[str, str], bool]:
        data = await self._post_json(
            "/extract",
            {
                "urls": list(urls),
                "extract_depth": "basic",
                "format": "markdown",
                "include_images": False,
            },
        )
        raw_results = data.get("results")
        if not isinstance(raw_results, list):
            raise WebSearchError("invalid_response", "联网服务返回了无效的提取结果")
        extracted: dict[str, str] = {}
        for item in raw_results:
            if not isinstance(item, dict):
                continue
            raw_url = item.get("url")
            content = item.get("raw_content")
            if not isinstance(raw_url, str) or not isinstance(content, str) or not content.strip():
                continue
            try:
                normalized = normalize_public_url(raw_url)
            except WebSearchError:
                continue
            if normalized in urls:
                extracted[normalized] = content.strip()
        failed = data.get("failed_results")
        has_failed_results = isinstance(failed, list) and bool(failed)
        return extracted, has_failed_results or len(extracted) != len(urls)
