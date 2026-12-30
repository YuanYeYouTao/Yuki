"""Public page extraction without a search provider or model request."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
from collections.abc import Callable, Sequence
from html.parser import HTMLParser
from urllib.parse import urlsplit

from yuki.media import resolver as media_resolver
from yuki.media.resolver import MediaResolutionError, MediaResolver
from yuki.vision.models import DownloadedMedia, MediaReference
from yuki.web.base import WebSearchError, normalize_public_url
from yuki.web.bridge_state import BridgeState
from yuki.web.doh import DohResolver
from yuki.web.http_transport import create_web_http_client
from yuki.web.models import WebSearchResponse, WebSearchSource

logger = logging.getLogger(__name__)

# The benchmarking range fake-IP proxies (Clash/mihomo, Surge) hand out by default.
# It is never treated as public; it only names why a local answer is unusable.
_PROXY_VIRTUAL = ipaddress.ip_network("198.18.0.0/15")


class PageText(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hidden = 0
        self.in_title = False
        self.parts: list[str] = []
        self.title: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript"}:
            self.hidden += 1
        self.in_title = tag == "title"

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript"}:
            self.hidden = max(0, self.hidden - 1)
        if tag == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)
            if self.in_title:
                self.title.append(data)


def _page_error(exc: MediaResolutionError) -> WebSearchError:
    """The stage that stopped the download; no URL, body or proxy setting."""
    if exc.code == "download_failed" and exc.status_code is not None:
        return WebSearchError("http_error", f"网站返回 HTTP {exc.status_code}，没有取得正文")
    detail = {
        "dns_failed": "域名解析失败，没有连接网站",
        "proxy_virtual_address": "本机代理把域名解析成虚拟地址（198.18.0.0/15），"
        "无法核验真实公网地址，没有连接网站；部署可配置网页读取专用的 WEB_DOH_URL",
        "private_url": "目标解析到本地、内网或保留地址，不允许读取",
        "timeout": "连接或下载超时，没有取得完整正文",
        "download_failed": "无法连接网站，没有取得正文",
        "redirect_rejected": "跳转地址无效或超过 3 次",
        "too_large": "网页超过 2 MiB 下载上限",
        "empty_media": "网站返回了空内容",
    }.get(exc.code)
    if detail is None:
        return WebSearchError("extract_failed", "网页下载失败")
    return WebSearchError("empty_page" if exc.code == "empty_media" else exc.code, detail)


class DirectPageExtractor:
    def __init__(
        self,
        *,
        state: BridgeState,
        timeout_seconds: float | Callable[[], float],
        media: MediaResolver | None = None,
        doh_url: str = "",
    ) -> None:
        self.state = state
        self._timeout = timeout_seconds
        initial = timeout_seconds() if callable(timeout_seconds) else timeout_seconds
        self.doh = DohResolver(doh_url, timeout_seconds=timeout_seconds) if doh_url else None
        self._client = create_web_http_client(timeout_seconds=initial) if media is None else None
        self.media = (
            media
            if media is not None
            else MediaResolver(
                max_download_bytes=2 * 1024 * 1024,
                timeout_seconds=initial,
                allow_private_urls=False,
                client=self._client,
                host_resolver=self._resolve_host,
            )
        )

    async def _resolve_host(self, host: str, port: int) -> Sequence[str]:
        """Local answers when all public; else the configured DoH, validated the same way."""
        addresses = await media_resolver._resolve_host(host, port)
        if all(ipaddress.ip_address(value).is_global for value in addresses):
            return addresses
        if self.doh is not None:
            return await self.doh.resolve(host)
        if any(ipaddress.ip_address(value) in _PROXY_VIRTUAL for value in addresses):
            raise MediaResolutionError("proxy_virtual_address", "域名被代理解析为虚拟地址")
        return addresses

    async def _extract(self, url: str, query: str) -> WebSearchSource:
        normalized = normalize_public_url(url)
        try:
            media = self.media
            if callable(self._timeout):
                media = media.with_limits(media.max_download_bytes, self._timeout())
            page = await media.resolve(MediaReference(url=normalized))
        except MediaResolutionError as exc:
            cause: BaseException = exc
            while cause.__cause__ is not None:
                cause = cause.__cause__
            logger.warning(
                "web_page_download_failed code=%s cause=%s",
                exc.code,
                type(cause).__name__,
            )
            raise _page_error(exc) from exc
        except OSError as exc:
            logger.warning("web_page_download_failed cause=%s", type(exc).__name__)
            raise WebSearchError("extract_failed", "网页下载失败") from exc
        # Parsing owns only the downloaded bytes. Cancellation can leave that work
        # behind without publishing a cache entry or touching the HTTP client.
        return await asyncio.to_thread(self._source, page, normalized, query)

    @staticmethod
    def _source(page: DownloadedMedia, normalized: str, query: str) -> WebSearchSource:
        content_type = (page.content_type or "").split(";")[0].casefold()
        if content_type not in {"text/html", "text/plain", "application/xhtml+xml"}:
            raise WebSearchError(
                "unsupported_page",
                f"内容类型是 {content_type or '未声明'}，read_webpage 只读 HTML 或纯文本",
            )
        text = page.content.decode("utf-8", errors="replace")
        title = ""
        if content_type == "text/plain":
            parts = [text]
        else:
            parser = PageText()
            parser.feed(text)
            parts = parser.parts
            title = " ".join("".join(parser.title).split())
        # Each data node starts a new line. Split within the original nodes instead
        # of first assembling and then splitting a second copy of the entire page.
        lines = [
            " ".join(words)
            for part in parts
            for line in part.splitlines()
            if (words := line.split())
        ]
        content = "\n".join(lines)
        if not content:
            raise WebSearchError("empty_page", "网页没有可读正文（可能需要脚本渲染）")
        return WebSearchSource(
            hashlib.sha256(f"{normalized}\x1f{query}".encode()).hexdigest()[:24],
            title,
            normalized,
            urlsplit(normalized).hostname or "",
            "",
            content,
            provider="direct_http",
        )

    async def extract(self, url: str, query: str) -> WebSearchSource:
        normalized = normalize_public_url(url)
        key = hashlib.sha256(f"direct-page-v3:{normalized}:{query}".encode()).hexdigest()
        cached = await asyncio.to_thread(self.state.access, key)
        if isinstance(cached, WebSearchResponse) and cached.provider == "direct_http":
            return cached.sources[0]
        source = await self._extract(normalized, query)
        await asyncio.to_thread(
            self.state.access,
            key,
            WebSearchResponse(query, (source,), None, 0, provider=source.provider),
        )
        return source

    async def close(self) -> None:
        try:
            await self.media.close()
        finally:
            try:
                if self._client is not None:
                    await self._client.aclose()
            finally:
                if self.doh is not None:
                    await self.doh.close()
