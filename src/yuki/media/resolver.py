"""Resolve trusted platform media references with configurable SSRF and size controls."""

from __future__ import annotations

import asyncio
import base64
import binascii
import errno
import hashlib
import inspect
import ipaddress
import os
import socket
import stat
import threading
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import ExitStack, aclosing, nullcontext
from copy import copy
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO, Literal
from urllib.parse import SplitResult, urljoin, urlsplit, urlunsplit

import httpx

from yuki.gateway.media import (
    MediaKind,
    PlatformMediaFile,
    PlatformMediaGateway,
)
from yuki.gateway.media import MediaResolutionError as MediaResolutionError
from yuki.media.io import media_io
from yuki.vision.models import DownloadedMedia, MediaReference

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal", ".lan", ".home", ".docker")
HostResolver = Callable[[str, int], Awaitable[Sequence[str]] | Sequence[str]]


def file_token(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns)


@dataclass(slots=True)
class StagedMedia:
    """Facts from the bytes written, tied to the exact staged file."""

    head: bytes
    digest: str
    token: tuple[int, int, int, int, int]
    path: Path
    _published: Path | None = field(default=None, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def open(self, mode: Literal["rb"]) -> BinaryIO:
        # Pin the file before a concurrent rename. The descriptor stays valid
        # across publication, so readers do not hold the lock while streaming.
        with self._lock:
            return (self._published or self.path).open(mode)

    def _move(self, final: Path, created: float | None) -> None:
        if file_token(self.path.lstat()) != self.token:
            raise MediaResolutionError("attachment_changed", "附件内容已变化")
        if not self.head:
            raise MediaResolutionError("attachment_invalid", "附件内容为空")
        if created is not None:
            # Previews inherit the original lifetime, even on a retry.
            os.utime(self.path, (created, created))
            self.token = file_token(self.path.lstat())
        os.replace(self.path, final)
        self._published = final

    def publish(self, temporary: Path, final: Path, created: float | None = None) -> None:
        """Transfer the one original to the Manager's single-link cache."""
        with self._lock:
            if self._published is None:
                try:
                    self._move(final, created)
                    return
                except OSError as exc:
                    if exc.errno != errno.EXDEV:
                        raise
        # Across mounts or for another preview revision, leave the original in
        # place. Verify while streaming into the destination directory.
        with ExitStack() as stack:
            staged = _OriginalWriter(stack, temporary).copy((self, self.digest), None)
        staged._move(final, created)


class _OriginalWriter:
    """Collect the format header and digest during the one physical write."""

    def __init__(self, stack: ExitStack, path: Path) -> None:
        self.path = path
        self.output = stack.enter_context(path.open("wb"))
        self.hash = hashlib.sha256()
        self.head = b""
        self.size = 0

    def write(self, chunk: bytes) -> None:
        self.output.write(chunk)
        self.size += len(chunk)
        if len(self.head) < 12:
            self.head += chunk[: 12 - len(self.head)]
        self.hash.update(chunk)

    def write_media(self, media: DownloadedMedia) -> StagedMedia:
        self.output.write(media.content)
        self.head, self.size = media.content[:12], media.byte_size
        return self.finish(media.content_hash)

    def copy(self, source: tuple[Path | StagedMedia, str], maximum: int | None) -> StagedMedia:
        path, expected = source
        for chunk in _local_chunks(path, maximum):
            self.write(chunk)
        if self.hash.hexdigest() != expected:
            raise MediaResolutionError("attachment_changed", "附件内容已变化")
        return self.finish(expected)

    def finish(self, digest: str | None = None) -> StagedMedia:
        self.output.flush()
        info = os.fstat(self.output.fileno())
        token = file_token(info)
        if (
            not stat.S_ISREG(info.st_mode)
            or self.size != info.st_size
            or file_token(self.path.lstat()) != token
        ):
            raise MediaResolutionError("attachment_changed", "附件内容已变化")
        return StagedMedia(self.head, digest or self.hash.hexdigest(), token, self.path)


class PreparedAttachment:
    """One admitted attachment's bytes, shared only by that message's consumers.

    Consumers retain their own authorization and read budgets. Cache publication
    and optional sticker descriptions are separate from this download. Temporary bytes
    live with the admitted message, rather than a URL cache or a new TTL.
    """

    def __init__(
        self,
        resolver: MediaResolver,
        reference: MediaReference,
        gateway: PlatformMediaGateway | None,
        *,
        kind: MediaKind,
        max_download_bytes: int | None = None,
        local_source: tuple[Path, str] | None = None,
        source_segments: str = "",
        staging_root: Path | None = None,
    ) -> None:
        self._resolver = resolver
        self._reference = reference
        self._gateway = gateway
        self._kind = kind
        self._max_download_bytes = max_download_bytes
        self._local_source = local_source
        self.source_segments = source_segments
        self._staging_root = staging_root
        self._directory: TemporaryDirectory[str] | None = None
        self._task: asyncio.Task[StagedMedia] | None = None
        self._readers = 0

    async def _download(self) -> StagedMedia:
        directory: TemporaryDirectory[str] | None = None

        def temporary() -> Path:
            nonlocal directory
            if self._staging_root is not None:
                self._staging_root.mkdir(mode=0o700, parents=True, exist_ok=True)
                directory = TemporaryDirectory(dir=self._staging_root)
            else:
                directory = TemporaryDirectory(prefix="yuki-admitted-media-")
            return Path(directory.name) / "original"

        try:
            path = await media_io(temporary)
            facts = await self._resolver.download_attachment(
                self._reference,
                path,
                max_download_bytes=self._max_download_bytes,
                local_source=self._local_source,
                gateway=self._gateway,
                kind=self._kind,
            )
            self._directory = directory
            return facts
        except BaseException:
            if directory is not None:
                await media_io(directory.cleanup)
            raise

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        if self._directory is not None:
            directory, self._directory = self._directory, None
            await media_io(directory.cleanup)

    async def stage(self) -> StagedMedia:
        if self._task is None:
            self._task = asyncio.create_task(self._download(), name="admitted-media-download")
        task = self._task
        self._readers += 1
        try:
            return await asyncio.shield(task)
        finally:
            self._readers -= 1
            if not self._readers and not task.done():
                self._task = None
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def source(self) -> tuple[Path | StagedMedia, str]:
        # App uploads already have an owned immutable version. Readers verify
        # that version while consuming it, without making a second original.
        if self._local_source is not None and self._max_download_bytes is None:
            return self._local_source
        facts = await self.stage()
        return facts, facts.digest

    async def resolve(self, max_download_bytes: int) -> DownloadedMedia:
        source = await self.source()
        return await media_io(read_local_media, source, max_download_bytes)

    async def download(self, destination: Path, max_download_bytes: int | None = None) -> None:
        source = await self.source()
        await media_io(read_local_media, source, max_download_bytes, destination)


class MediaResolver:
    """Download or decode one trusted event-derived image reference."""

    def __init__(
        self,
        *,
        gateway: PlatformMediaGateway | None = None,
        max_download_bytes: int | None = 10 * 1024 * 1024,
        timeout_seconds: float = 10,
        max_redirects: int = 3,
        allow_private_urls: bool = False,
        client: httpx.AsyncClient | None = None,
        host_resolver: HostResolver | None = None,
    ) -> None:
        if max_download_bytes is not None and max_download_bytes <= 0:
            raise ValueError("max_download_bytes must be positive")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if not 0 <= max_redirects <= 3:
            raise ValueError("max_redirects must be between 0 and 3")
        self._gateway = gateway
        self._max_download_bytes = max_download_bytes
        self._timeout_seconds = timeout_seconds
        self._max_redirects = max_redirects
        self._allow_private_urls = allow_private_urls
        self._host_resolver = host_resolver or _resolve_host
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds),
            follow_redirects=False,
            trust_env=False,
            # Connections are pinned to a validated IP below. Do not pool one
            # IP-origin connection across virtual hosts with different SNI.
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=0),
        )

    def set_limits(self, max_download_bytes: int | None, timeout_seconds: float) -> None:
        self._max_download_bytes = max_download_bytes
        self._timeout_seconds = timeout_seconds

    def snapshot(self) -> MediaResolver:
        """A read uses the limits at admission and borrows the same HTTP transport."""
        reader = copy(self)
        reader._owns_client = False
        return reader

    def with_limits(self, max_download_bytes: int | None, timeout_seconds: float) -> MediaResolver:
        reader = self.snapshot()
        reader.set_limits(max_download_bytes, timeout_seconds)
        return reader

    async def resolve(
        self,
        reference: MediaReference,
        gateway: PlatformMediaGateway | None = None,
    ) -> DownloadedMedia:
        """Resolve public URL, inline data, then the original platform file."""
        if reference.url and _looks_like_http(reference.url):
            return await self._download(reference.url)
        file_value = (reference.file or "").strip()
        if _looks_like_http(file_value):
            return await self._download(file_value)
        if file_value.startswith(("base64://", "data:image/")):
            return self._decode_inline(file_value)
        active_gateway = gateway or self._gateway
        if not file_value or active_gateway is None:
            raise MediaResolutionError("resource_unavailable", "图片资源缺少可读取的引用")
        location = await self._platform_file(active_gateway, file_value, "image")
        return await self._read_platform_file(location)

    @property
    def max_download_bytes(self) -> int | None:
        return self._max_download_bytes

    async def _platform_file(
        self, gateway: PlatformMediaGateway, file: str, kind: MediaKind
    ) -> PlatformMediaFile:
        try:
            async with asyncio.timeout(self._timeout_seconds):
                return await gateway.resolve_media_file(
                    file, kind, max_download_bytes=self._max_download_bytes
                )
        except MediaResolutionError:
            raise
        except TimeoutError as exc:
            raise MediaResolutionError("resource_lookup_timeout", "平台媒体查询超时") from exc
        except Exception as exc:
            raise MediaResolutionError("resource_lookup_failed", "平台媒体查询失败") from exc

    def _platform_content(self, location: PlatformMediaFile) -> DownloadedMedia:
        if not location.content:
            raise MediaResolutionError("empty_media", "平台媒体为空")
        if (
            self._max_download_bytes is not None
            and len(location.content) > self._max_download_bytes
        ):
            raise MediaResolutionError("too_large", "平台媒体超过下载预算")
        return _downloaded(location.content, location.content_type)

    async def _read_platform_file(self, location: PlatformMediaFile) -> DownloadedMedia:
        if location.content is not None:
            return await media_io(self._platform_content, location)
        if location.chunks is not None:
            content = bytearray()
            async with aclosing(location.chunks()) as chunks:
                async for chunk in chunks:
                    content.extend(chunk)
                    if (
                        self._max_download_bytes is not None
                        and len(content) > self._max_download_bytes
                    ):
                        raise MediaResolutionError("too_large", "平台媒体超过下载预算")
            if not content:
                raise MediaResolutionError("empty_media", "平台媒体为空")
            return _downloaded(bytes(content), location.content_type)
        if location.url is not None:
            return await self._download(location.url)
        raise MediaResolutionError("resource_unavailable", "平台媒体当前不可读取")

    async def resolve_audio(
        self,
        reference: MediaReference,
        gateway: PlatformMediaGateway | None = None,
    ) -> DownloadedMedia:
        """Use platform audio conversion without exposing its protocol or private URLs."""
        source = await self._audio_source(reference, gateway)
        if isinstance(source, PlatformMediaFile):
            return await self._read_platform_file(source)
        if _looks_like_http(source):
            return await self._download(source)
        return self._decode_inline(source, media_prefix="audio/")

    async def _audio_source(
        self, reference: MediaReference, gateway: PlatformMediaGateway | None
    ) -> str | PlatformMediaFile:
        file_value = (reference.file or "").strip()
        if file_value.startswith(("base64://", "data:audio/")):
            return file_value
        active_gateway = gateway or self._gateway
        gateway_error: MediaResolutionError | None = None
        if file_value and active_gateway is not None:
            try:
                return await self._platform_file(active_gateway, file_value, "audio")
            except MediaResolutionError as exc:
                gateway_error = exc
        for value in (reference.url, reference.file):
            if value and (_looks_like_http(value) or value.startswith("data:audio/")):
                return value
        raise gateway_error or MediaResolutionError("resource_unavailable", "语音缺少可读取资源")

    async def download_attachment(
        self,
        reference: MediaReference,
        destination: Path,
        *,
        max_download_bytes: int | None = None,
        local_source: tuple[Path, str] | None = None,
        gateway: PlatformMediaGateway | None = None,
        kind: MediaKind = "file",
    ) -> StagedMedia:
        """Stream to the caller's temporary file and capture its publication facts."""
        stack = ExitStack()
        try:
            output = await media_io(_OriginalWriter, stack, destination)
            if local_source is not None:
                return await media_io(output.copy, local_source, max_download_bytes)
            bounded = self.with_limits(max_download_bytes, self._timeout_seconds)
            return await bounded._write_attachment(reference, output, gateway, kind)
        finally:
            await media_io(stack.close)

    async def _write_attachment(
        self,
        reference: MediaReference,
        output: _OriginalWriter,
        gateway: PlatformMediaGateway | None,
        kind: MediaKind,
    ) -> StagedMedia:
        source = (
            await self._audio_source(reference, gateway or self._gateway)
            if kind == "audio"
            else (
                reference.url
                if reference.url and _looks_like_http(reference.url)
                else reference.file or ""
            )
        )
        if isinstance(source, str):
            if _looks_like_http(source):
                async with (
                    asyncio.timeout(self._timeout_seconds)
                    if self._max_download_bytes is not None
                    else nullcontext()
                ):
                    await self._download_with_redirects(source, output=output)
                return await media_io(output.finish)
            prefix = "audio/" if kind == "audio" else "image/"
            if source.startswith(("base64://", f"data:{prefix}")):
                media = await media_io(partial(self._decode_inline, source, media_prefix=prefix))
                return await media_io(output.write_media, media)
            active = gateway or self._gateway
            lookup = source or reference.platform_file_id
            if not lookup or active is None:
                raise MediaResolutionError("resource_unavailable", "附件缺少可下载地址")
            source = await self._platform_file(active, lookup, kind)
        return await self._write_platform_file(source, output)

    async def _write_platform_file(
        self, source: PlatformMediaFile, output: _OriginalWriter
    ) -> StagedMedia:
        if source.content is not None:
            media = await self._read_platform_file(source)
            return await media_io(output.write_media, media)
        if source.chunks is not None:
            async with aclosing(source.chunks()) as chunks:
                async for chunk in chunks:
                    if (
                        self._max_download_bytes is not None
                        and output.size + len(chunk) > self._max_download_bytes
                    ):
                        raise MediaResolutionError("too_large", "媒体超过允许的下载大小")
                    await media_io(output.write, chunk)
            if not output.size:
                raise MediaResolutionError("empty_media", "平台媒体为空")
        elif source.url is not None:
            await self._download_with_redirects(source.url, output=output)
        else:
            raise MediaResolutionError("resource_unavailable", "附件缺少可下载资源")
        return await media_io(output.finish)

    async def _download(self, raw_url: str) -> DownloadedMedia:
        try:
            async with asyncio.timeout(self._timeout_seconds):
                result = await self._download_with_redirects(raw_url)
                assert result is not None
                return result
        except TimeoutError as exc:
            raise MediaResolutionError("timeout", "图片资源下载超时") from exc

    async def _download_with_redirects(  # noqa: C901, PLR0912
        self, raw_url: str, *, output: _OriginalWriter | None = None
    ) -> DownloadedMedia | None:
        current = raw_url
        for redirect_count in range(self._max_redirects + 1):
            normalized, request_url, original_host = await self._validate_public_url(current)
            request_headers = {
                "Host": _host_header(normalized),
                "Connection": "close",
            }
            request_extensions = {"original_url": normalized}
            if urlsplit(normalized).scheme.casefold() == "https":
                request_extensions["sni_hostname"] = original_host
            try:
                async with self._client.stream(
                    "GET",
                    request_url,
                    headers=request_headers,
                    follow_redirects=False,
                    timeout=self._timeout_seconds,
                    extensions=request_extensions,
                ) as response:
                    if response.status_code in _REDIRECT_STATUSES:
                        location = response.headers.get("Location")
                        if not location or redirect_count >= self._max_redirects:
                            raise MediaResolutionError(
                                "redirect_rejected", "图片下载重定向无效或次数过多"
                            )
                        current = urljoin(normalized, location)
                        continue
                    if response.status_code >= 400:
                        raise MediaResolutionError(
                            "download_failed",
                            "图片资源下载失败",
                            status_code=response.status_code,
                        )
                    declared = _content_length(response.headers.get("Content-Length"))
                    if (
                        self._max_download_bytes is not None
                        and declared is not None
                        and declared > self._max_download_bytes
                    ):
                        raise MediaResolutionError("too_large", "图片超过允许的下载大小")
                    content = bytearray()
                    byte_count = 0
                    async for chunk in response.aiter_bytes(chunk_size=65536):
                        byte_count += len(chunk)
                        if (
                            self._max_download_bytes is not None
                            and byte_count > self._max_download_bytes
                        ):
                            raise MediaResolutionError("too_large", "媒体超过允许的下载大小")
                        if output is not None:
                            await media_io(output.write, chunk)
                        else:
                            content.extend(chunk)
            except MediaResolutionError:
                raise
            except httpx.TimeoutException as exc:
                raise MediaResolutionError("timeout", "图片资源下载超时") from exc
            except httpx.RequestError as exc:
                raise MediaResolutionError("download_failed", "无法连接图片资源") from exc
            if not byte_count:
                raise MediaResolutionError("empty_media", "图片资源为空")
            if output is not None:
                return None
            return _downloaded(bytes(content), response.headers.get("Content-Type"))
        raise MediaResolutionError("redirect_rejected", "图片下载重定向次数过多")

    async def _validate_public_url(self, raw_url: str) -> tuple[str, str, str]:
        normalized, host, port = _normalize_http_url(
            raw_url,
            allow_private_urls=self._allow_private_urls,
        )
        resolved = self._host_resolver(host, port)
        try:
            addresses = await resolved if inspect.isawaitable(resolved) else resolved
        except (OSError, socket.gaierror) as exc:
            raise MediaResolutionError("dns_failed", "图片资源域名解析失败") from exc
        if not addresses:
            raise MediaResolutionError("dns_failed", "图片资源域名没有可用地址")
        validated_addresses: list[str] = []
        for value in addresses:
            try:
                address = ipaddress.ip_address(value)
            except ValueError as exc:
                raise MediaResolutionError("dns_failed", "图片资源域名解析结果无效") from exc
            if not self._allow_private_urls and not address.is_global:
                raise MediaResolutionError("private_url", "不允许访问本地、私有或保留地址")
            validated_addresses.append(address.compressed)
        # Connect to the exact address that was checked instead of allowing the
        # HTTP stack to resolve the hostname a second time (DNS-rebinding TOCTOU).
        return normalized, _replace_url_host(normalized, validated_addresses[0]), host

    def _decode_inline(self, value: str, *, media_prefix: str = "image/") -> DownloadedMedia:
        content_type: str | None = None
        if value.startswith("base64://"):
            encoded = value.removeprefix("base64://")
        else:
            header, separator, encoded = value.partition(",")
            if not separator or ";base64" not in header.casefold():
                raise MediaResolutionError("invalid_base64", "图片 data URL 必须使用 Base64")
            media_type = header[5:].split(";", 1)[0].casefold()
            if not media_type.startswith(media_prefix):
                raise MediaResolutionError("invalid_media_type", "data URL 不是图片")
            content_type = media_type
        max_encoded_length = (
            ((self._max_download_bytes + 2) // 3) * 4 + 4
            if self._max_download_bytes is not None
            else None
        )
        # Reject before split/join so a whitespace-heavy attacker cannot force a
        # second unbounded allocation before the configured byte limit applies.
        if not encoded or (
            max_encoded_length is not None and len(encoded) > max_encoded_length + 4096
        ):
            raise MediaResolutionError("too_large", "Base64 图片超过允许大小")
        encoded = "".join(encoded.split())
        if not encoded or (max_encoded_length is not None and len(encoded) > max_encoded_length):
            raise MediaResolutionError("too_large", "Base64 图片超过允许大小")
        try:
            content = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise MediaResolutionError("invalid_base64", "图片 Base64 无效") from exc
        if not content:
            raise MediaResolutionError("empty_media", "Base64 图片为空")
        if self._max_download_bytes is not None and len(content) > self._max_download_bytes:
            raise MediaResolutionError("too_large", "Base64 图片超过允许大小")
        return _downloaded(content, content_type)

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()


async def _resolve_host(host: str, port: int) -> Sequence[str]:
    loop = asyncio.get_running_loop()
    records = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return tuple(dict.fromkeys(record[4][0].split("%", 1)[0] for record in records))


def _normalize_http_url(
    raw_url: str,
    *,
    allow_private_urls: bool = False,
) -> tuple[str, str, int]:
    candidate = raw_url.strip()
    if not candidate or len(candidate) > 4096:
        raise MediaResolutionError("invalid_url", "图片 URL 无效")
    try:
        parsed = urlsplit(candidate)
        explicit_port = parsed.port
    except ValueError as exc:
        raise MediaResolutionError("invalid_url", "图片 URL 格式无效") from exc
    scheme = parsed.scheme.casefold()
    if scheme not in {"http", "https"} or not parsed.hostname:
        raise MediaResolutionError("invalid_url", "只允许 HTTP 或 HTTPS 图片 URL")
    if parsed.username is not None or parsed.password is not None:
        raise MediaResolutionError("invalid_url", "图片 URL 不得包含用户名或密码")
    host = parsed.hostname.rstrip(".").casefold()
    try:
        ascii_host = host.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise MediaResolutionError("invalid_url", "图片 URL 主机名无效") from exc
    if not allow_private_urls and (
        ascii_host.endswith(_BLOCKED_SUFFIXES) or ("." not in ascii_host and ":" not in ascii_host)
    ):
        raise MediaResolutionError("private_url", "不允许访问本地或内部主机")
    try:
        literal = ipaddress.ip_address(ascii_host)
    except ValueError:
        literal = None
    if not allow_private_urls and literal is not None and not literal.is_global:
        raise MediaResolutionError("private_url", "不允许访问本地、私有或保留地址")
    port = explicit_port or (443 if scheme == "https" else 80)
    is_default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    host_for_netloc = f"[{ascii_host}]" if ":" in ascii_host else ascii_host
    netloc = host_for_netloc if is_default_port else f"{host_for_netloc}:{port}"
    normalized = urlunsplit(SplitResult(scheme, netloc, parsed.path or "/", parsed.query, ""))
    return normalized, ascii_host, port


def _looks_like_http(value: str) -> bool:
    return value.strip().casefold().startswith(("http://", "https://"))


def _replace_url_host(url: str, address: str) -> str:
    parsed = urlsplit(url)
    port = parsed.port or (443 if parsed.scheme.casefold() == "https" else 80)
    default_port = (parsed.scheme.casefold() == "http" and port == 80) or (
        parsed.scheme.casefold() == "https" and port == 443
    )
    host = f"[{address}]" if ":" in address else address
    netloc = host if default_port else f"{host}:{port}"
    return urlunsplit(SplitResult(parsed.scheme, netloc, parsed.path, parsed.query, ""))


def _host_header(url: str) -> str:
    parsed = urlsplit(url)
    assert parsed.hostname is not None
    port = parsed.port or (443 if parsed.scheme.casefold() == "https" else 80)
    default_port = (parsed.scheme.casefold() == "http" and port == 80) or (
        parsed.scheme.casefold() == "https" and port == 443
    )
    host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
    return host if default_port else f"{host}:{port}"


def _content_length(value: str | None) -> int | None:
    if not value:
        return None
    try:
        parsed = int(value)
    except ValueError:
        return None
    return parsed if parsed >= 0 else None


def _downloaded(content: bytes, content_type: str | None) -> DownloadedMedia:
    normalized_type = None
    if content_type:
        candidate = content_type.partition(";")[0].strip().casefold()
        normalized_type = candidate or None
    return DownloadedMedia(
        content=content,
        content_type=normalized_type,
        content_hash=hashlib.sha256(content).hexdigest(),
        byte_size=len(content),
    )


def _local_chunks(path: Path | StagedMedia, maximum: int | None) -> Iterator[bytes]:
    with path.open("rb") as stream:
        size = 0
        while chunk := stream.read(65536):
            size += len(chunk)
            if maximum is not None and size > maximum:
                raise MediaResolutionError("too_large", "附件超过读取预算")
            yield chunk


def read_local_media(
    source: tuple[Path | StagedMedia, str], maximum: int | None, destination: Path | None = None
) -> DownloadedMedia:
    """Only a server-authorized transient attachment can carry this local source."""
    path, expected = source
    digest = hashlib.sha256()
    size = 0
    content = bytearray()
    with destination.open("wb") if destination else nullcontext() as output:
        for chunk in _local_chunks(path, maximum):
            size += len(chunk)
            digest.update(chunk)
            if output is None:
                content.extend(chunk)
            else:
                output.write(chunk)
    if digest.hexdigest() != expected:
        raise MediaResolutionError("attachment_changed", "附件内容已变化")
    return DownloadedMedia(
        content=bytes(content), content_type=None, content_hash=expected, byte_size=size
    )
