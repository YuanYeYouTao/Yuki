"""Shared original-event media bytes with one lifetime owner and on-demand inspection."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import stat
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, cast
from uuid import uuid4
from weakref import WeakKeyDictionary, WeakSet, WeakValueDictionary

from sqlalchemy import and_, func, or_, select, tuple_, update

from yuki.admin.models import VisionRuntimeConfig
from yuki.capabilities.media import PreparedMediaData
from yuki.conversation.canonical_db_models import ControlCommandReceiptModel
from yuki.conversation.media_index import (
    attachment_origin,
    attachment_source_version,
    indexed_media_segments,
    live_media_data,
    observed_reply_media_segments,
    segment_origin,
)
from yuki.domain.messages import AttachmentKind, ChatImage, InboundMessage, MessageAttachment
from yuki.gateway.media import (
    MediaKind,
    PlatformFileLookup,
    PlatformMediaFile,
    PlatformMediaGateway,
)
from yuki.gateway.registry import GatewayConnectionRegistry, RegistryClosed
from yuki.media.io import media_io
from yuki.media.resolver import MediaResolutionError, MediaResolver, PreparedAttachment
from yuki.persistence.database import Database
from yuki.persistence.models import ChatEventModel, ConversationMediaItemModel
from yuki.services.image_preprocessor import ImagePreprocessingError, ImagePreprocessor
from yuki.services.media_process import MediaProcessError
from yuki.services.media_process import run_media_process as run_parser
from yuki.services.native_media import (
    MAX_IMAGE_BYTES,
    NativeMediaPreparer,
    image_extension,
    native_sticker_facts,
)
from yuki.services.video_frames import is_video_header
from yuki.services.vision_service import VisionProcessingError
from yuki.time.formatting import stored_utc
from yuki.vision.models import MediaReference
from yuki.vision.video import VideoWatcher, watched_video

_LIFETIME = timedelta(hours=24)
_DEFAULT_VIDEO_READ_BYTES = 209_715_200
_CLEANUP_PAGE = 128
_GC_PATH_BYTES = 64 * 1024
_GC_SECONDS = 0.1


async def _gc_io[GCResult](call: Callable[..., GCResult], *args: Any) -> GCResult:
    # Cancellation cannot stop a running filesystem syscall. Finish this
    # bounded page before releasing the publication/iterator locks.
    task = asyncio.create_task(asyncio.to_thread(call, *args))
    cancelled = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancelled = exc
        except BaseException:  # noqa: BLE001
            break
    if cancelled is not None:
        raise cancelled
    return task.result()


@dataclass(frozen=True, slots=True)
class _CacheEntry:
    path: Path
    token: tuple[int, int, int, int, int]


def _file_token(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns)


def _cache_entries(root: Path, depth: int = 3) -> Iterator[Path]:
    """Stream the fixed cache layout; never follow directory symlinks."""
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                path = Path(entry.path)
                if depth > 1 and entry.is_dir(follow_symlinks=False):
                    yield from _cache_entries(path, depth - 1)
                yield path
    except OSError:
        return


def _gc_page(iterator: Iterator[Path]) -> tuple[tuple[_CacheEntry, ...], bool]:
    """Limit metadata/path memory and check elapsed time between filesystem calls."""
    deadline = time.monotonic() + _GC_SECONDS
    paths: list[_CacheEntry] = []
    path_bytes = 0
    for _ in range(_CLEANUP_PAGE):
        if time.monotonic() >= deadline or path_bytes >= _GC_PATH_BYTES:
            break
        try:
            path = next(iterator)
        except StopIteration:
            return tuple(paths), True
        path_bytes += len(os.fsencode(path))
        try:
            paths.append(_CacheEntry(path, _file_token(path.lstat())))
        except OSError:
            continue
    return tuple(paths), False


def _remove_cache_entries(entries: tuple[_CacheEntry, ...]) -> tuple[_CacheEntry, ...]:
    deadline = time.monotonic() + _GC_SECONDS
    for index, entry in enumerate(entries):
        if time.monotonic() >= deadline:
            return entries[index:]
        try:
            info = entry.path.lstat()
            if _file_token(info) != entry.token:
                continue
            if stat.S_ISDIR(info.st_mode):
                entry.path.rmdir()
            elif stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode):
                entry.path.unlink(missing_ok=True)
        except OSError:
            continue
    return ()


class ConversationMediaError(RuntimeError):
    """Public category without a raw gateway URL or host path."""


@dataclass(frozen=True)
class _EventMediaGateway:
    database: Database
    registry: GatewayConnectionRegistry | None
    event_id: int
    file_data: dict[str, Any] | None = None
    ingress_gateway: PlatformMediaGateway | None = None

    async def resolve_media_file(
        self, file: str, kind: MediaKind, *, max_download_bytes: int | None
    ) -> PlatformMediaFile:
        async with self.database.read_session() as session:
            event = (
                await session.execute(
                    select(
                        ChatEventModel.ingress_presence_id,
                        ChatEventModel.group_id,
                        ChatEventModel.private_peer_user_id,
                    ).where(ChatEventModel.id == self.event_id)
                )
            ).one_or_none()
        if event is None:
            raise MediaResolutionError("resource_unavailable", "附件原接收连接不可用")
        gateway = self.ingress_gateway
        if gateway is None:
            if self.registry is None or event.ingress_presence_id is None:
                raise MediaResolutionError("resource_unavailable", "附件原接收连接不可用")
            try:
                connection = self.registry.resolve_active(event.ingress_presence_id)
            except RegistryClosed as exc:
                raise MediaResolutionError("resource_unavailable", "附件原接收连接不可用") from exc
            gateway = self.registry.media(connection)
        if gateway is None:
            raise MediaResolutionError("resource_unavailable", "附件缺少原生下载接口")
        if self.file_data is not None and isinstance(gateway, PlatformFileLookup):
            return await gateway.resolve_file_segment(
                self.file_data,
                group_id=event.group_id,
                private_peer_user_id=event.private_peer_user_id,
            )
        return await gateway.resolve_media_file(file, kind, max_download_bytes=max_download_bytes)


def _original_still_current(event: Any, live: Any, item: Any, data: dict[str, Any]) -> bool:
    if (
        event is None
        or live is None
        or event.suppression_status != "keeper"
        or event.direction != "inbound"
        or event.canonical_conversation_id != live.conversation_id
        or live.kind != item.kind
        or live.source_snapshot_json != item.source_snapshot_json
    ):
        return False
    if item.source_snapshot_json is not None:
        return True
    current = live_media_data(event.segments_json, item.attachment_index)
    return current is not None and attachment_origin(current) == attachment_origin(data)


@dataclass(frozen=True, slots=True)
class _CacheFileFacts:
    head: bytes
    digest: str
    byte_size: int
    token: tuple[int, int, int, int, int]


def _cache_file_facts(path: Path) -> _CacheFileFacts:
    """Hash the streamed original before opening a writer."""
    initial = path.lstat()
    if not stat.S_ISREG(initial.st_mode) or not initial.st_size:
        raise ConversationMediaError("attachment_invalid")
    token = _file_token(initial)
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(descriptor, "rb") as stream:
        if _file_token(os.fstat(stream.fileno())) != token:
            raise ConversationMediaError("attachment_changed")
        digest = hashlib.sha256()
        head = b""
        byte_size = 0
        while chunk := stream.read(64 * 1024):
            byte_size += len(chunk)
            if len(head) < 12:
                head += chunk[: 12 - len(head)]
            digest.update(chunk)
        if (
            byte_size != initial.st_size
            or _file_token(os.fstat(stream.fileno())) != token
            or _file_token(path.lstat()) != token
        ):
            raise ConversationMediaError("attachment_changed")
    return _CacheFileFacts(head, digest.hexdigest(), byte_size, token)


def _publish_cache_file(temporary: Path, final: Path, facts: _CacheFileFacts) -> None:
    if _file_token(temporary.lstat()) != facts.token:
        raise ConversationMediaError("attachment_changed")
    os.replace(temporary, final)


class ConversationMediaService:
    def __init__(
        self,
        database: Database,
        root: Path,
        resolver: MediaResolver,
        preprocessor: ImagePreprocessor,
        *,
        gateway_registry: GatewayConnectionRegistry | None = None,
        max_prepared_bytes: int = 6_291_456,
        videos: VideoWatcher | None = None,
    ) -> None:
        self.videos = videos
        self.database = database
        self.root = root / "v1"
        self.resolver = resolver
        self.preprocessor = preprocessor
        self.gateway_registry = gateway_registry
        self.preparer = NativeMediaPreparer(preprocessor, max_bytes=max_prepared_bytes)
        self._lock = asyncio.Lock()
        self._cleanup_lock = asyncio.Lock()
        self._gc_iterator: Iterator[Path] | None = None
        self._gc_pending: tuple[_CacheEntry, ...] = ()
        self._prefetch_slots = asyncio.Semaphore(2)
        self._pending: set[asyncio.Task[None]] = set()
        self._cleaner: asyncio.Task[None] | None = None
        self._prepared: WeakSet[PreparedAttachment] = WeakSet()
        self._prepared_origin: WeakKeyDictionary[PreparedAttachment, str] = WeakKeyDictionary()
        self._originals: WeakValueDictionary[tuple[int, int, bool, bool], PreparedAttachment] = (
            WeakValueDictionary()
        )
        self._cache_tasks: dict[tuple[int, int, str, str | None, str], asyncio.Task[Path]] = {}
        self._staging_paths: set[Path] = set()

    async def start(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        await self.cleanup()
        self._cleaner = asyncio.create_task(self._cleanup_loop(), name="conversation-media-cleanup")

    async def close(self) -> None:
        if self._cleaner is not None:
            self._cleaner.cancel()
        cache_tasks = tuple(self._cache_tasks.values())
        for task in (*tuple(self._pending), *cache_tasks):
            task.cancel()
        await asyncio.gather(
            *(tuple(self._pending) + cache_tasks + ((self._cleaner,) if self._cleaner else ())),
            return_exceptions=True,
        )
        self._cleaner = None
        await asyncio.gather(*(original.close() for original in self._prepared))
        self._prepared.clear()
        async with self._cleanup_lock:
            if self._gc_iterator is not None:
                closer = getattr(self._gc_iterator, "close", None)
                if closer is not None:
                    await _gc_io(closer)
                self._gc_iterator = None
            self._gc_pending = ()

    def _attachment_slot(
        self, message: InboundMessage, attachment: MessageAttachment
    ) -> tuple[int | None, dict[str, Any]]:
        """Stable attachment slot and its native segment data."""
        if attachment.source == "reply" and message.reply_to_event_id is None:
            positions = observed_reply_media_segments(message.segments, message.reply_segments)
        elif attachment.source == "reply":
            positions = indexed_media_segments(message.reply_segments)
        else:
            positions = indexed_media_segments(message.segments)
        for index, position, _kind, data in positions:
            if position == attachment.segment_index:
                return index, data
        return None, {}

    def _download_gateway(
        self,
        event_id: int | None,
        gateway: PlatformMediaGateway | None,
        file_data: dict[str, Any],
        *,
        use_registry: bool,
    ) -> tuple[str | None, PlatformMediaGateway | None]:
        raw_id = file_data.get("file_id")
        file_id = raw_id if isinstance(raw_id, str) else None
        if event_id is not None and (use_registry or file_id):
            gateway = _EventMediaGateway(
                self.database,
                self.gateway_registry,
                event_id,
                file_data if file_id else None,
                gateway,
            )
        return file_id, gateway

    def prepare_message(
        self,
        message: InboundMessage,
        gateway: PlatformMediaGateway | None,
        *,
        source_segments: tuple[dict[str, Any], ...],
    ) -> InboundMessage:
        """Distribute one original per admitted attachment, without waiting for cache I/O."""
        kinds = {
            AttachmentKind.IMAGE,
            AttachmentKind.VIDEO,
            AttachmentKind.FILE,
            AttachmentKind.AUDIO,
        }

        def original_reply(
            kind: AttachmentKind, label: str, position: int, data: dict[str, Any]
        ) -> MessageAttachment:
            preview = data.get("preview")
            return MessageAttachment(
                kind,
                label,
                segment_index=position,
                source="reply",
                file=data.get("file"),
                url=data.get("url"),
                filename=data.get("name") or data.get("filename"),
                summary=data.get("summary"),
                file_size=data.get("file_size"),
                sub_type=data.get("sub_type"),
                emoji_id=data.get("emoji_id"),
                emoji_package_id=data.get("emoji_package_id"),
                is_sticker=bool(data.get("is_sticker")),
                sticker_format=data.get("sticker_format"),
                mime_type=data.get("mime_type"),
                width=data.get("width"),
                height=data.get("height"),
                key=data.get("key"),
                preview=original_reply(AttachmentKind.IMAGE, "sticker_preview", position, preview)
                if isinstance(preview, dict)
                else None,
            )

        replies = (
            tuple(
                original_reply(
                    AttachmentKind.AUDIO if kind == "record" else AttachmentKind(kind),
                    kind,
                    position,
                    data,
                )
                for _index, position, kind, data in indexed_media_segments(message.reply_segments)
            )
            if message.reply_to_event_id is not None
            else message.reply_attachments
        )
        if not any(attachment.kind in kinds for attachment in (*message.attachments, *replies)):
            return (
                message
                if replies == message.reply_attachments
                else replace(message, reply_attachments=replies)
            )
        original_segments = json.dumps(source_segments, ensure_ascii=False, separators=(",", ":"))

        def prepare(
            attachment: MessageAttachment,
            segments: str,
            *,
            original: bool = True,
        ) -> MessageAttachment:
            if attachment.kind not in kinds:
                return attachment
            reply = attachment.source == "reply"
            original_event = message.reply_to_event_id if reply else None
            event_id = original_event or message.source_event_id
            slot, data = self._attachment_slot(message, attachment)
            file_id, media_gateway = self._download_gateway(
                event_id,
                None if original_event is not None else gateway,
                data if attachment.kind is AttachmentKind.FILE else {},
                use_registry=original_event is not None,
            )
            shared = PreparedAttachment(
                self.resolver,
                MediaReference(
                    file=attachment.file,
                    platform_file_id=file_id,
                    url=attachment.url,
                    source="reply" if attachment.source == "reply" else "current",
                ),
                media_gateway,
                kind=cast(MediaKind, attachment.kind.value),
                local_source=attachment.local_source,
                source_segments=segments,
            )
            self._prepared.add(shared)
            self._prepared_origin[shared] = segment_origin(
                segments, attachment.segment_index, preview=not original
            )
            if event_id is not None and slot is not None:
                self._originals[
                    (
                        event_id,
                        slot,
                        attachment.source == "reply" and message.reply_to_event_id is None,
                        not original,
                    )
                ] = shared
            return replace(
                attachment,
                preview=prepare(
                    replace(attachment.preview, segment_index=attachment.segment_index),
                    segments,
                    original=False,
                )
                if attachment.preview is not None
                else None,
                prepared_media=shared,
            )

        attachments = tuple(
            prepare(attachment, original_segments) for attachment in message.attachments
        )
        if replies:
            reply_segments = json.dumps(
                message.reply_segments, ensure_ascii=False, separators=(",", ":")
            )
            replies = tuple(prepare(attachment, reply_segments) for attachment in replies)
            if message.reply_to_event_id is not None:
                self.submit(message.reply_to_event_id, None)
        return replace(message, attachments=attachments, reply_attachments=replies)

    def submit(
        self,
        event_id: int,
        gateway: PlatformMediaGateway | None,
        *,
        message: InboundMessage | None = None,
    ) -> None:
        task = asyncio.create_task(
            self._cache_event(event_id, gateway, message), name=f"conversation-media-{event_id}"
        )
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _cache_event(
        self,
        event_id: int,
        gateway: PlatformMediaGateway | None,
        message: InboundMessage | None = None,
    ) -> None:
        originals: dict[tuple[str, int], PreparedAttachment] = {}
        if message is not None:
            for attachment in (*message.attachments, *message.reply_attachments):
                slot, _data = self._attachment_slot(message, attachment)
                if slot is None or attachment.prepared_media is None:
                    continue
                source_name = "reply" if attachment.source == "reply" else "current"
                originals[(source_name, slot)] = attachment.prepared_media
        async with self.database.read_session() as session:
            items = (
                await session.scalars(
                    select(ConversationMediaItemModel).where(
                        ConversationMediaItemModel.source_event_id == event_id
                    )
                )
            ).all()
        for item in items:
            try:
                async with self._prefetch_slots:
                    await self._cache(
                        item.source_event_id,
                        item.attachment_index,
                        gateway,
                        prepared_media=originals.get(
                            (
                                "reply" if item.source_snapshot_json is not None else "current",
                                item.attachment_index,
                            )
                        ),
                    )
                    source = (
                        await self._sources(((item.source_event_id, item.attachment_index),))
                    )[(item.source_event_id, item.attachment_index)]
                    if isinstance(source[1].get("preview"), dict):
                        await self._cache_preview(source)
            except (ConversationMediaError, MediaResolutionError, OSError, ValueError):
                # Failed prefetch remains uncached and can be retried on inspection.
                continue

    async def _sources(
        self, keys: tuple[tuple[int, int], ...]
    ) -> dict[
        tuple[int, int],
        tuple[ConversationMediaItemModel, dict[str, Any], str],
    ]:
        """Prepare selected metadata together, parsing each source event once."""
        if not keys:
            return {}
        values = func.json_each(json.dumps(keys)).table_valued("value")
        selected = select(
            func.json_extract(values.c.value, "$[0]"),
            func.json_extract(values.c.value, "$[1]"),
        )
        model = ConversationMediaItemModel
        async with self.database.read_session() as session:
            rows = (
                await session.scalars(
                    select(model)
                    .join(ChatEventModel, ChatEventModel.id == model.source_event_id)
                    .where(
                        tuple_(model.source_event_id, model.attachment_index).in_(selected),
                        ChatEventModel.suppression_status == "keeper",
                        ChatEventModel.direction == "inbound",
                        ChatEventModel.canonical_conversation_id == model.conversation_id,
                    )
                )
            ).all()
            metadata = {(row.source_event_id, row.attachment_index): row for row in rows}
            event_ids = tuple(dict.fromkeys(key[0] for key in metadata))
            selected_events = func.json_each(json.dumps(event_ids)).table_valued("value")
            raw_segments = {
                event_identity: segments
                for event_identity, segments in (
                    await session.execute(
                        select(ChatEventModel.id, ChatEventModel.segments_json).where(
                            ChatEventModel.id.in_(select(selected_events.c.value))
                        )
                    )
                ).all()
            }
        parsed: dict[str, Any] = {}
        sources: dict[
            tuple[int, int],
            tuple[ConversationMediaItemModel, dict[str, Any], str],
        ] = {}
        for key in keys:
            row = metadata.get(key)
            if row is None:
                raise ConversationMediaError("attachment_not_found")
            item = row
            try:
                if item.source_snapshot_json is not None:
                    source_segments = item.source_snapshot_json
                    if source_segments not in parsed:
                        parsed[source_segments] = json.loads(source_segments)
                    segment = parsed[source_segments]
                else:
                    source_segments = raw_segments[key[0]]
                    data = live_media_data(source_segments, item.attachment_index)
                    segment = {"type": item.kind, "data": data} if data is not None else None
            except (ValueError, TypeError, IndexError) as exc:
                raise ConversationMediaError("attachment_source_invalid") from exc
            if (
                not isinstance(segment, dict)
                or segment.get("type") != item.kind
                or not isinstance(segment.get("data"), dict)
            ):
                raise ConversationMediaError("attachment_source_invalid")
            sources[key] = (item, segment["data"], raw_segments[key[0]])
        return sources

    def _path(self, item: ConversationMediaItemModel) -> Path:
        if not item.cache_name or "/" in item.cache_name or "\\" in item.cache_name:
            raise ConversationMediaError("cache_missing")
        if item.cache_name == f"upload-{item.content_sha256}.blob":
            return self.root / "uploads" / f"{item.content_sha256}.blob"
        return self.root / item.conversation_id / str(item.source_event_id) / item.cache_name

    async def _cache(
        self,
        event_id: int,
        index: int,
        gateway: PlatformMediaGateway | None,
        *,
        source: tuple[ConversationMediaItemModel, dict[str, Any], str] | None = None,
        prepared_media: PreparedAttachment | None = None,
    ) -> Path:
        if source is None:
            source = (await self._sources(((event_id, index),)))[(event_id, index)]
        item = source[0]
        key = event_id, index, attachment_origin(source[1]), item.source_snapshot_json, "original"
        task = self._cache_tasks.get(key)
        if task is None:
            explicit_original = prepared_media is not None
            prepared_media = prepared_media or self._originals.get(
                (event_id, item.attachment_index, item.source_snapshot_json is not None, False)
            )
            if prepared_media is not None and self._prepared_origin.get(
                prepared_media
            ) != attachment_origin(source[1]):
                # An admitted download still names its original file.
                if explicit_original:
                    raise ConversationMediaError("attachment_source_changed")
                prepared_media = None
            task = asyncio.create_task(
                self._cache_original(
                    event_id, index, gateway, source=source, prepared_media=prepared_media
                ),
                name=f"conversation-media-original:{event_id}:{index}",
            )
            self._cache_tasks[key] = task
            task.add_done_callback(lambda done: self._finish_cache(key, done))
        return await asyncio.shield(task)

    def _finish_cache(
        self, key: tuple[int, int, str, str | None, str], task: asyncio.Task[Path]
    ) -> None:
        if self._cache_tasks.get(key) is task:
            del self._cache_tasks[key]
        if not task.cancelled():
            task.exception()

    async def _cache_preview(
        self, source: tuple[ConversationMediaItemModel, dict[str, Any], str]
    ) -> Path:
        item, data, _segments = source
        fingerprint = hashlib.sha256(
            json.dumps(
                data.get("preview"), ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode()
        ).hexdigest()
        key = (
            item.source_event_id,
            item.attachment_index,
            fingerprint,
            item.source_snapshot_json,
            "preview",
        )
        task = self._cache_tasks.get(key)
        if task is None:
            task = asyncio.create_task(
                self._preview_original(source), name=f"media-preview:{key[:2]}"
            )
            self._cache_tasks[key] = task
            task.add_done_callback(lambda done: self._finish_cache(key, done))
        return await asyncio.shield(task)

    async def _preview_original(
        self, source: tuple[ConversationMediaItemModel, dict[str, Any], str]
    ) -> Path:
        item, data, _segments = source
        original = self._path(item)
        preview = data["preview"]
        fingerprint = hashlib.sha256(
            json.dumps(preview, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        final = original.with_name(f"preview-{fingerprint}-{original.name}")
        if final.is_file() and not final.is_symlink():
            return final
        if not original.is_file() or item.cache_status == "expired":
            raise ConversationMediaError("attachment_expired")
        shared = self._originals.get(
            (
                item.source_event_id,
                item.attachment_index,
                item.source_snapshot_json is not None,
                True,
            )
        )
        if shared is not None and self._prepared_origin.get(shared) != attachment_origin(
            preview if isinstance(preview, dict) else {}
        ):
            shared = None
        temporary = original.with_name(f"{uuid4().hex}.part")
        self._staging_paths.add(temporary)
        try:
            if shared is not None:
                await shared.download(temporary)
            else:
                await self.resolver.download_attachment(
                    MediaReference(file=preview.get("file"), url=preview.get("url")),
                    temporary,
                    max_download_bytes=None,
                    gateway=_EventMediaGateway(
                        self.database, self.gateway_registry, item.source_event_id
                    ),
                    kind="image",
                )
            facts = await media_io(_cache_file_facts, temporary)
            async with self._lock:
                current, current_data, _current_segments = (
                    await self._sources(((item.source_event_id, item.attachment_index),))
                )[(item.source_event_id, item.attachment_index)]
                if (
                    current.content_sha256 != item.content_sha256
                    or current_data.get("preview") != preview
                    or current.source_snapshot_json != item.source_snapshot_json
                ):
                    raise ConversationMediaError("attachment_source_changed")
                if current.cache_status == "expired" or not original.is_file():
                    raise ConversationMediaError("attachment_expired")
                assert current.cached_at is not None
                created = stored_utc(current.cached_at).timestamp()
                await media_io(os.utime, temporary, (created, created))
                # utime changed the staging token; capture the actual publication fact.
                facts = replace(facts, token=_file_token(await media_io(temporary.lstat)))
                await media_io(_publish_cache_file, temporary, final, facts)
            return final
        except MediaResolutionError as exc:
            raise ConversationMediaError(exc.code) from exc
        finally:
            try:
                await media_io(partial(temporary.unlink, missing_ok=True))
            finally:
                self._staging_paths.discard(temporary)

    async def _cache_original(  # noqa: C901, PLR0912
        self,
        event_id: int,
        index: int,
        gateway: PlatformMediaGateway | None,
        *,
        source: tuple[ConversationMediaItemModel, dict[str, Any], str],
        prepared_media: PreparedAttachment | None,
    ) -> Path:
        item, data, _source_segments = source
        if item.cache_name:
            path = self._path(item)
            if path.is_file() and not path.is_symlink():
                return path
        if item.cache_status == "expired" or (
            item.expires_at is not None and stored_utc(item.expires_at) <= datetime.now(UTC)
        ):
            raise ConversationMediaError("attachment_expired")
        directory = self.root / item.conversation_id / str(event_id)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = directory / f"{uuid4().hex}.part"
        self._staging_paths.add(temporary)
        try:
            if prepared_media is not None:
                await prepared_media.download(temporary)
            else:
                # A forwarded snapshot need not belong to the enclosing event's native chat.
                file_id, gateway = self._download_gateway(
                    event_id,
                    gateway,
                    data if item.kind == "file" and item.source_snapshot_json is None else {},
                    use_registry=gateway is None,
                )
                reference = MediaReference(
                    file=data.get("file"), url=data.get("url"), platform_file_id=file_id
                )
                await self.resolver.download_attachment(
                    reference,
                    temporary,
                    max_download_bytes=None,
                    gateway=gateway,
                    kind="audio" if item.kind == "record" else cast(MediaKind, item.kind),
                )
            facts = await media_io(_cache_file_facts, temporary)
            extension: str | None
            if facts.head.startswith(b"\x1f\x8b"):
                extension = ".gz"
            elif item.kind in {"image", "video"}:
                extension = image_extension(facts.head)
                if extension is None and is_video_header(facts.head):
                    extension = ".webm" if facts.head.startswith(b"\x1aE\xdf\xa3") else ".mp4"
                if extension is None:
                    extension = ".bin"
            else:
                extension = ".bin"
            digest = facts.digest
            final_name = f"{index}-{digest}{extension}"
            final = directory / final_name
            async with self._lock:
                async with self.database.read_session() as session:
                    live = await session.get(ConversationMediaItemModel, (event_id, index))
                    event = await session.get(ChatEventModel, event_id)
                    if not _original_still_current(event, live, item, data):
                        raise ConversationMediaError("attachment_source_changed")
                    assert live is not None
                    if live.cache_status == "expired":
                        raise ConversationMediaError("attachment_expired")
                    if live.cache_status == "cached" and live.cache_name:
                        existing = self._path(live)
                        if existing.is_file():
                            return existing
                        if live.expires_at and stored_utc(live.expires_at) <= datetime.now(UTC):
                            raise ConversationMediaError("attachment_expired")

                await media_io(_publish_cache_file, temporary, final, facts)
                now = datetime.now(UTC)
                async with self.database.immediate_session() as session:
                    live = await session.get(ConversationMediaItemModel, (event_id, index))
                    event = await session.get(ChatEventModel, event_id)
                    if not _original_still_current(event, live, item, data):
                        raise ConversationMediaError("attachment_source_changed")
                    assert live is not None
                    if live.cache_status == "expired":
                        raise ConversationMediaError("attachment_expired")
                    live.cache_status = "cached"
                    live.cache_name = final_name
                    live.content_sha256 = digest
                    if live.cached_at is None:
                        live.cached_at = now
                        live.expires_at = now + _LIFETIME
            return final
        except MediaResolutionError as exc:
            raise ConversationMediaError(exc.code) from exc
        finally:
            try:
                await media_io(partial(temporary.unlink, missing_ok=True))
            finally:
                self._staging_paths.discard(temporary)

    async def sent_artifact(self, event_id: int, attachment_index: int) -> tuple[str, str] | None:
        """Resolve a sent slot to its immutable snapshot. Inbound slots use the cache."""
        slot = event_id, attachment_index
        return (await self._sent_artifacts({slot})).get(slot)

    async def _sent_artifacts(
        self, slots: set[tuple[int, int]]
    ) -> dict[tuple[int, int], tuple[str, str]]:
        event_ids = tuple({event_id for event_id, _ in slots})
        selected = func.json_each(json.dumps(event_ids)).table_valued("value")
        async with self.database.read_session() as session:
            rows = await session.execute(
                select(ChatEventModel.id, ChatEventModel.segments_json).where(
                    ChatEventModel.id.in_(select(selected.c.value)),
                    ChatEventModel.direction == "outbound",
                    ChatEventModel.author_kind == "yuki",
                    ChatEventModel.suppression_status == "keeper",
                )
            )
            segments = {event_id: raw for event_id, raw in rows}
        result = {}
        for event_id, index in slots:
            if event_id not in segments:
                continue
            data = live_media_data(segments[event_id], index)
            if not data or not data.get("artifact_id") or not data.get("version"):
                raise ConversationMediaError("attachment_not_found")
            result[event_id, index] = data["artifact_id"], data["version"]
        return result

    async def authorized_path(
        self,
        *,
        event_id: int,
        attachment_index: int,
        expected_source_segments: str | None = None,
    ) -> tuple[ConversationMediaItemModel, Path]:
        key = (event_id, attachment_index)
        source = (await self._sources((key,)))[key]
        item, data, _source_segments = source
        expected = (
            live_media_data(expected_source_segments, item.attachment_index)
            if expected_source_segments is not None
            else None
        )
        if expected_source_segments is not None and (
            item.source_snapshot_json is not None
            or attachment_origin(data) != attachment_origin(expected or {})
        ):
            raise ConversationMediaError("attachment_source_changed")
        path = await self._cache(event_id, attachment_index, None, source=source)
        # Keep the exact observed source when publication waited for network I/O.
        async with self.database.read_session() as session:
            event = await session.get(ChatEventModel, event_id)
            live = await session.get(ConversationMediaItemModel, key)
            if not _original_still_current(event, live, item, data):
                raise ConversationMediaError("attachment_source_changed")
            assert live is not None
        return live, path

    async def inspect(
        self,
        item: ConversationMediaItemModel,
        path: Path,
        question: str,
        *,
        runtime: VisionRuntimeConfig | None = None,
    ) -> dict[str, Any]:
        try:
            return await self._inspect(item, path, question, runtime=runtime)
        except (VisionProcessingError, ImagePreprocessingError, MediaResolutionError) as exc:
            raise ConversationMediaError(exc.code) from exc

    async def _validated_cached_path(
        self, item: ConversationMediaItemModel, path: Path
    ) -> ConversationMediaItemModel:
        key = (item.source_event_id, item.attachment_index)
        live, _data, _segments = (await self._sources((key,)))[key]
        if not live.content_sha256 or not await media_io(path.is_file):
            raise ConversationMediaError("attachment_expired")
        if self._path(live) != path or (
            item.content_sha256 is not None and item.content_sha256 != live.content_sha256
        ):
            raise ConversationMediaError("attachment_source_changed")
        return live

    async def _inspect(  # noqa: C901
        self,
        item: ConversationMediaItemModel,
        path: Path,
        question: str,
        *,
        runtime: VisionRuntimeConfig | None = None,
    ) -> dict[str, Any]:
        if not 1 <= len(question) <= 2000:
            raise ConversationMediaError("invalid_question")
        # Cache metadata returned by authorized_path predates download. Fetch
        # the published version again, without resolving its URL a second time.
        item = await self._validated_cached_path(item, path)
        digest = item.content_sha256
        source_key = (item.source_event_id, item.attachment_index)
        _, source_data, source_segments = (await self._sources((source_key,)))[source_key]
        sticker = await media_io(native_sticker_facts, path)
        is_tgs = sticker is not None
        preview = source_data.get("preview") if is_tgs else None
        if is_tgs and not isinstance(preview, dict):
            return {
                "event_id": item.source_event_id,
                "attachment_index": item.attachment_index,
                "sha256": digest,
                "mode": "sticker_metadata",
                "format": "TGS",
                "width": sticker.get("width") if sticker else None,
                "height": sticker.get("height") if sticker else None,
                "summary": source_data.get("summary"),
                "status": "preview_unavailable",
            }

        def content_kind() -> str:
            with path.open("rb") as stream:
                header = stream.read(12)
            if is_video_header(header):
                return "video"
            if image_extension(header) is not None:
                return "image"
            return "file"

        media_kind = "sticker_preview" if is_tgs else await asyncio.to_thread(content_kind)
        if media_kind == "file":
            original_name = source_data.get("name") or source_data.get("filename")
            suffix = Path(str(original_name or item.display_name)).suffix.lower()
            try:
                raw = await run_parser(
                    sys.executable,
                    "-m",
                    "yuki.services.document_reader",
                    str(path),
                    suffix,
                    "20000",
                    "20",
                    env={
                        "PATH": os.environ.get("PATH", ""),
                        "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
                        "PYTHONPATH": os.pathsep.join(sys.path),
                        "PYTHONIOENCODING": "utf-8",
                    },
                )
            except MediaProcessError as exc:
                raise ConversationMediaError("document_reader_failed") from exc
            result = json.loads(raw)
            if result.get("error"):
                raise ConversationMediaError(str(result["error"]))
            await self._validated_cached_path(item, path)
            return {
                "event_id": item.source_event_id,
                "attachment_index": item.attachment_index,
                "sha256": digest,
                "mode": "document",
                "reader_version": "document-reader-v1",
                "result": result,
            }
        if media_kind == "video":
            limit = runtime.video_max_download_bytes if runtime else _DEFAULT_VIDEO_READ_BYTES
            if (await asyncio.to_thread(path.stat)).st_size > limit:
                raise ConversationMediaError("attachment_too_large")
            if self.videos is not None:
                answer = await self.videos.watch(
                    path,
                    question,
                    max_duration_seconds=runtime.video_max_duration_seconds if runtime else 600,
                )
                if answer is not None:
                    # The message may have been taken away while the model watched.
                    await self._validated_cached_path(item, path)
                    return {
                        "event_id": item.source_event_id,
                        "attachment_index": item.attachment_index,
                        "sha256": digest,
                        **watched_video(question, answer),
                    }
            images = await self.preparer.prepare_video(path, source="history", runtime=runtime)
        else:
            image_path = (
                await self._cache_preview((item, source_data, source_segments)) if is_tgs else path
            )

            def read_image() -> bytes:
                with image_path.open("rb") as stream:
                    data = stream.read(MAX_IMAGE_BYTES + 1)
                if len(data) > MAX_IMAGE_BYTES or (
                    not is_tgs and hashlib.sha256(data).hexdigest() != digest
                ):
                    raise ConversationMediaError("attachment_invalid")
                return data

            data = await asyncio.to_thread(read_image)
            images = await asyncio.to_thread(
                self.preparer.prepare_image,
                data,
                source="history",
                max_frames=runtime.max_frames_per_turn if runtime else None,
            )
        images = tuple(
            replace(
                image,
                conversation_id=item.conversation_id,
                generation=item.generation,
                source_event_id=item.source_event_id,
                attachment_index=item.attachment_index,
                content_hash=digest,
                expires_at=stored_utc(item.expires_at).isoformat() if item.expires_at else None,
                version=attachment_source_version(source_data, item.source_snapshot_json)
                if is_tgs
                else None,
            )
            for image in images
        )
        await self.validate_images(images)
        return PreparedMediaData(
            {
                "event_id": item.source_event_id,
                "attachment_index": item.attachment_index,
                "sha256": digest,
                "mode": "video_frames" if media_kind == "video" else media_kind,
                "preparation_version": "native-media-v1",
                "question": question,
                "sampled_frames": len(images),
                "audio_analyzed": False if media_kind == "video" else None,
                "status": "prepared_for_main_agent",
                **(
                    {
                        "format": "TGS",
                        "preview": "platform_static_thumbnail",
                        "summary": source_data.get("summary"),
                    }
                    if is_tgs
                    else {}
                ),
            },
            images,
        )

    async def _validate_sent_images(self, images: tuple[ChatImage, ...]) -> None:
        """Check each sent slot even when another selection uses the same blob."""
        selected = {
            ((image.source_event_id, image.attachment_index), (image.artifact_id, image.version))
            for image in images
            if image.source == "workspace"
            and image.source_event_id is not None
            and image.attachment_index is not None
        }
        if selected:
            snapshots = await self._sent_artifacts({slot for slot, _ in selected})
            if any(snapshots.get(slot) != version for slot, version in selected):
                raise ConversationMediaError("attachment_source_changed")

    async def validate_images(self, images: tuple[ChatImage, ...]) -> None:
        """Recheck selected sources; never reread pixels or re-fetch a URL."""
        await self._validate_sent_images(images)
        seen: dict[tuple[int, int], tuple[str | None, str | None, str | None]] = {}
        for image in images:
            if image.source != "history":
                continue
            if image.source_event_id is None or image.attachment_index is None:
                raise ConversationMediaError("attachment_source_invalid")
            key = (image.source_event_id, image.attachment_index)
            dependency = (
                image.conversation_id,
                image.content_hash,
                image.version,
            )
            if key in seen:
                if seen[key] != dependency:
                    raise ConversationMediaError("attachment_source_invalid")
                continue
            seen[key] = dependency
        sources = await self._sources(tuple(seen))
        for key, dependency in seen.items():
            conversation_id, content_hash, source_version = dependency
            item, data, _segments = sources[key]
            if item.conversation_id != conversation_id:
                raise ConversationMediaError("attachment_source_changed")
            if source_version is not None and source_version != attachment_source_version(
                data, item.source_snapshot_json
            ):
                raise ConversationMediaError("attachment_source_changed")
            # The selected pixels already belong to the tool result or private
            # protocol. Expiring its temporary original does not erase them.
            if content_hash is None or item.content_sha256 != content_hash:
                raise ConversationMediaError("attachment_source_changed")

    async def _expire_page(self, now: datetime) -> None:
        model = ConversationMediaItemModel
        async with self.database.read_session() as reader:
            rows = tuple(
                await reader.execute(
                    select(
                        model.source_event_id,
                        model.attachment_index,
                        model.conversation_id,
                        model.generation,
                        model.cache_name,
                    )
                    .where(model.cache_status == "cached", model.expires_at <= now)
                    .order_by(model.expires_at, model.source_event_id, model.attachment_index)
                    .limit(_CLEANUP_PAGE)
                )
            )
        if not rows:
            return
        # Publication uses this same lock. Recheck state/expiry and the exact
        # published name after discovery, without loading payloads or history.
        async with self._lock, self.database.immediate_session() as writer:
            await writer.execute(
                update(model)
                .where(
                    model.cache_status == "cached",
                    model.expires_at <= now,
                    or_(
                        *(
                            and_(
                                model.source_event_id == row.source_event_id,
                                model.attachment_index == row.attachment_index,
                                model.conversation_id == row.conversation_id,
                                model.generation == row.generation,
                                model.cache_name == row.cache_name,
                            )
                            for row in rows
                        )
                    ),
                )
                .values(cache_status="expired")
            )

    async def _gc_cache_page(self, now: datetime) -> None:
        if self._gc_pending:
            entries, self._gc_pending = self._gc_pending, ()
        else:
            if self._gc_iterator is None:
                self._gc_iterator = _cache_entries(self.root)
            entries, finished = await _gc_io(_gc_page, self._gc_iterator)
            if finished:
                self._gc_iterator = None
        if not entries:
            return
        file_entries = tuple(
            entry
            for entry in entries
            if stat.S_ISREG(entry.token[2]) or stat.S_ISLNK(entry.token[2])
        )
        previews = {}
        for entry in file_entries:
            preview_parts = entry.path.name.split("-", 2)
            if (
                len(preview_parts) == 3
                and preview_parts[0] == "preview"
                and len(preview_parts[1]) == 64
                and all(character in "0123456789abcdef" for character in preview_parts[1])
            ):
                previews[entry.path] = entry.path.with_name(preview_parts[2])
        event_ids = set()
        for entry in file_entries:
            try:
                parts = entry.path.relative_to(self.root).parts
                if len(parts) == 3:
                    event_ids.add(int(parts[1]))
            except ValueError:
                continue
        # GC does not keep a full-cache live_paths projection. Look up only
        # exact event/name candidates; the source PK bounds this read.
        async with self._lock:
            async with self.database.read_session() as reader:
                live = (
                    tuple(
                        await reader.execute(
                            select(
                                ConversationMediaItemModel.conversation_id,
                                ConversationMediaItemModel.source_event_id,
                                ConversationMediaItemModel.cache_name,
                                ConversationMediaItemModel.cache_status,
                            )
                            .where(
                                ConversationMediaItemModel.source_event_id.in_(event_ids),
                                ConversationMediaItemModel.cache_name.in_(
                                    tuple(entry.path.name for entry in file_entries)
                                    + tuple(original.name for original in previews.values())
                                ),
                            )
                            .distinct()
                        )
                    )
                    if event_ids
                    else ()
                )
                events = (
                    tuple(
                        await reader.execute(
                            select(
                                ChatEventModel.id, ChatEventModel.canonical_conversation_id
                            ).where(ChatEventModel.id.in_(event_ids))
                        )
                    )
                    if event_ids
                    else ()
                )
            live_paths = {
                self.root / row.conversation_id / str(row.source_event_id) / row.cache_name
                for row in live
                if row.cache_status == "cached"
            }
            indexed_paths = {
                self.root / row.conversation_id / str(row.source_event_id) / row.cache_name
                for row in live
            }
            live_paths.update(
                entry.path
                for entry in file_entries
                if previews.get(entry.path) in live_paths
                and entry.token[4] / 1_000_000_000 > now.timestamp() - _LIFETIME.total_seconds()
            )
            indexed_paths.update(
                preview for preview, original in previews.items() if original in indexed_paths
            )
            source_directories = {
                self.root / conversation_id / str(event_id) for event_id, conversation_id in events
            }
            # Edits replace the current index, not bytes already used by a
            # frozen request. Keep those source-owned versions for the same
            # file lifetime; deleted/forgotten sources retain no such ownership.
            live_paths.update(
                entry.path
                for entry in file_entries
                if entry.path.parent in source_directories
                and entry.path not in indexed_paths
                and entry.path.suffix != ".part"
                and entry.token[4] / 1_000_000_000 > now.timestamp() - _LIFETIME.total_seconds()
            )

            async with self.database.read_session() as reader:
                hashes = await reader.scalars(
                    select(
                        func.json_extract(
                            ControlCommandReceiptModel.effective_state_json, "$.sha256"
                        )
                    ).where(
                        ControlCommandReceiptModel.operation_kind == "client.upload",
                        ControlCommandReceiptModel.status == "succeeded",
                        func.json_extract(
                            ControlCommandReceiptModel.effective_state_json, "$.expires_at"
                        )
                        > now.timestamp(),
                        func.json_extract(
                            ControlCommandReceiptModel.effective_state_json, "$.sha256"
                        ).in_(
                            tuple(
                                entry.path.stem
                                for entry in file_entries
                                if entry.path.parent == self.root / "uploads"
                            )
                        ),
                    )
                )
                live_paths.update(self.root / "uploads" / f"{digest}.blob" for digest in hashes)
            live_paths.update(self._staging_paths)
            deletable = tuple(
                entry
                for entry in entries
                if (stat.S_ISDIR(entry.token[2]) or entry.path not in live_paths)
            )
            # Only immutable paths/stat tokens cross the thread boundary.
            # Re-stat before unlink, so an observed old file cannot delete a
            # replacement. No AsyncSession or ORM object leaves this loop.
            self._gc_pending = await _gc_io(_remove_cache_entries, deletable)

    async def cleanup(self) -> None:
        async with self._cleanup_lock:
            now = datetime.now(UTC)
            await self._expire_page(now)
            await self._gc_cache_page(now)

    async def _cleanup_loop(self) -> None:
        while True:
            await asyncio.sleep(60)
            try:
                await self.cleanup()
            except Exception as exc:  # noqa: BLE001
                logging.getLogger(__name__).warning(
                    "conversation_media_cleanup_failed category=%s", type(exc).__name__
                )
