"""Shared transport and evidence parsing for independent REST search services."""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from yuki.execution_trace.recorder import trace_span
from yuki.runtime.capacity import Capacity
from yuki.settings_domains import WebSettings
from yuki.web.base import WebSearchError, normalize_public_url
from yuki.web.models import WebSearchSource


class ExternalWebProvider:
    name: str
    base_url: str

    def __init__(
        self,
        *,
        api_key: str,
        timeout_seconds: float = 180,
        max_retries: int = 1,
        global_concurrency: int = 4,
        client: httpx.AsyncClient | None = None,
        runtime: Callable[[], WebSettings] | None = None,
        capacity: Capacity | None = None,
    ) -> None:
        self._max_retries = max_retries
        self._runtime = runtime
        self._semaphore = capacity or Capacity(global_concurrency)
        self._authorization_header = f"Bearer {api_key}" if api_key else None
        self._client = client or httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout_seconds,
        )
        self._closed = False

    async def _post_json(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:  # noqa: C901
        if self._authorization_header is None:
            raise WebSearchError("search_unavailable", f"{self.name} 缺少密钥，未发出请求")
        # Physical retries belong to the initial operation, even during a settings edit.
        current = self._runtime() if self._runtime else None
        retries = current.web_max_retries if current else self._max_retries
        timeout = current.web_timeout_seconds if current else self._client.timeout
        for attempt in range(retries + 1):
            try:
                started = time.perf_counter()
                async with trace_span(
                    "web_http", {"provider": self.name, "path": path, "attempt": attempt + 1}
                ) as span:
                    async with self._semaphore:
                        acquired = time.perf_counter()
                        response = await self._client.post(
                            path,
                            json=payload,
                            timeout=timeout,
                            headers={"Authorization": self._authorization_header},
                        )
                        span.result = {
                            "status": response.status_code,
                            "response_bytes": len(response.content),
                            "wait_seconds": acquired - started,
                            "http_seconds": time.perf_counter() - acquired,
                        }
            except httpx.RequestError as exc:
                # Only connection acquisition failed before dispatch. An interrupted
                # write, lost response or upstream server error may already be billable.
                if (
                    isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
                    and attempt < retries
                ):
                    await asyncio.sleep(0.25 * (2**attempt))
                    continue
                if isinstance(exc, httpx.TimeoutException):
                    raise WebSearchError("timeout", "联网服务请求超时") from exc
                raise WebSearchError("connection_failed", "无法连接联网服务") from exc

            if response.status_code in {401, 403}:
                raise WebSearchError("authentication_failed", "联网服务鉴权失败")
            if response.status_code == 429 or 500 <= response.status_code <= 599:
                if response.status_code == 429 and attempt < retries:
                    await asyncio.sleep(_retry_delay(response, attempt))
                    continue
                code = "rate_limited" if response.status_code == 429 else "provider_unavailable"
                detail = (
                    "联网服务请求过于频繁" if response.status_code == 429 else "联网服务暂不可用"
                )
                raise WebSearchError(code, detail)
            if not response.is_success:
                raise WebSearchError("provider_rejected", "联网服务拒绝了请求")
            try:
                decoded = response.json()
            except ValueError as exc:
                raise WebSearchError("invalid_json", "联网服务返回了无效 JSON") from exc
            if not isinstance(decoded, dict):
                raise WebSearchError("invalid_response", "联网服务返回结构无效")
            return decoded
        raise WebSearchError("provider_unavailable", "联网服务暂不可用")

    async def close(self) -> None:
        if not self._closed:
            self._closed = True
            await self._client.aclose()


def _validated_query(query: str) -> str:
    normalized = " ".join(query.split())
    if not normalized:
        raise WebSearchError("invalid_query", "搜索词不能为空")
    return normalized


def _source_id(url: str, query: str) -> str:
    return hashlib.sha256(f"{url}\x1f{query}".encode()).hexdigest()[:24]


def _optional_string(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _parse_datetime(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    candidate = value.strip()
    try:
        parsed = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(candidate)
        except (TypeError, ValueError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _retry_delay(response: httpx.Response, attempt: int) -> float:
    header = response.headers.get("Retry-After", "").strip()
    if header:
        try:
            return min(max(float(header), 0.0), 10.0)
        except ValueError:
            try:
                target = parsedate_to_datetime(header)
                if target.tzinfo is None:
                    target = target.replace(tzinfo=UTC)
                return min(max((target - datetime.now(UTC)).total_seconds(), 0.0), 10.0)
            except (TypeError, ValueError):
                pass
    return 0.25 * float(2**attempt)


def text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def search_results(
    data: dict[str, Any],
    provider: str,
    query: str,
    *,
    summaries: tuple[str, ...],
    body: str,
    dates: tuple[str, ...],
    ranking: str,
) -> tuple[tuple[WebSearchSource, ...], bool]:
    results = data.get("results")
    if not isinstance(results, list):
        raise WebSearchError("invalid_response", "联网服务返回结构无效")
    if not results:
        raise WebSearchError("empty_results", "没有找到可用的联网结果")
    sources: dict[str, WebSearchSource] = {}
    partial = bool(data.get("failed_results"))
    for item in results:
        if not isinstance(item, dict):
            partial = True
            continue
        try:
            url = normalize_public_url(text(item.get("url")))
        except WebSearchError:
            partial = True
            continue
        snippets = dict.fromkeys(text(item.get(key)) for key in summaries)
        snippet = "\n".join(filter(None, snippets))
        published = next((item[field] for field in dates if item.get(field)), None)
        score = item.get(ranking)
        source = WebSearchSource(
            source_id=_source_id(url, query),
            provider=provider,
            url=url,
            domain=urlsplit(url).hostname or "",
            title=text(item.get("title")),
            snippet=snippet,
            relevant_content=text(item.get(body)),
            published_at=_parse_datetime(published),
            provider_score=float(score)
            if isinstance(score, int | float) and not isinstance(score, bool)
            else None,
        )
        if first := sources.get(url):
            source = replace(
                first,
                title=first.title or source.title,
                snippet=first.snippet or source.snippet,
                relevant_content=first.relevant_content or source.relevant_content,
                published_at=first.published_at or source.published_at,
                provider_score=source.provider_score
                if first.provider_score is None
                else first.provider_score,
            )
        sources[url] = source
    if not sources:
        raise WebSearchError("no_sources", "搜索结果中没有可核验的公开链接")
    return tuple(sources.values()), partial
