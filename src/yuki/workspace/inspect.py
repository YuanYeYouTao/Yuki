"""Prepare selected immutable artifacts or authorized Manager file versions."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from yuki.admin.models import VisionRuntimeConfig
from yuki.capabilities.media import PreparedMediaData
from yuki.domain.messages import ChatImage
from yuki.services.image_preprocessor import ImagePreprocessingError, ImagePreprocessor
from yuki.services.native_media import MAX_IMAGE_BYTES, NativeMediaPreparer, native_sticker_facts
from yuki.services.video_frames import is_video_header
from yuki.services.vision_service import VisionProcessingError
from yuki.vision.models import DownloadedMedia
from yuki.vision.video import VideoWatcher, watched_video
from yuki.workspace.store import WorkspaceError, WorkspaceStore


class WorkspaceInspector:
    def __init__(
        self,
        store: WorkspaceStore,
        preprocessor: ImagePreprocessor,
        *,
        max_prepared_bytes: int | Callable[[], int] = 6_291_456,
        videos: VideoWatcher | None = None,
    ) -> None:
        self.store = store
        self.videos = videos
        self.preparer = NativeMediaPreparer(preprocessor, max_bytes=max_prepared_bytes)
        self.slot = asyncio.Semaphore(1)

    async def __call__(
        self,
        artifact_id: str | None,
        question: str,
        *,
        runtime: VisionRuntimeConfig | None = None,
        file_metadata: dict[str, Any] | None = None,
        data: bytes | None = None,
        sent_slot: tuple[int, int] | None = None,
    ) -> PreparedMediaData:
        if not 1 <= len(question) <= 2000:
            raise WorkspaceError("invalid_inspection_question")
        async with self.slot:
            metadata, data, digest = await self._original(artifact_id, file_metadata, data)
        facts = {k: metadata[k] for k in ("artifact_id", "path", "version") if k in metadata}
        if self.videos is not None and is_video_header(data):
            answer = await self.videos.watch(
                DownloadedMedia(
                    content=data, content_type=None, content_hash=digest, byte_size=len(data)
                ),
                question,
                max_duration_seconds=runtime.video_max_duration_seconds if runtime else 600,
            )
            if answer is not None:
                return PreparedMediaData(
                    {**facts, "sha256": digest, **watched_video(question, answer)}, ()
                )
        async with self.slot:
            if data.startswith(b"\x1f\x8b"):
                sticker = await asyncio.to_thread(native_sticker_facts, data)
                if sticker is not None:
                    return PreparedMediaData(
                        {
                            **facts,
                            "sha256": digest,
                            "question": question,
                            "mode": "sticker_metadata",
                            "format": "TGS",
                            "width": sticker.get("width"),
                            "height": sticker.get("height"),
                            "status": "preview_unavailable",
                        },
                        (),
                    )
            try:
                if is_video_header(data):
                    images = await self.preparer.prepare_video(
                        DownloadedMedia(
                            content=data,
                            content_type=None,
                            content_hash=digest,
                            byte_size=len(data),
                        ),
                        source="workspace",
                        runtime=runtime,
                    )
                    mode = "video_frames"
                else:
                    images = await asyncio.to_thread(
                        self.preparer.prepare_image,
                        data,
                        source="workspace",
                        runtime=runtime,
                    )
                    mode = "image"
            except (ImagePreprocessingError, VisionProcessingError) as exc:
                raise _unreadable(exc) from exc
            images = tuple(
                replace(
                    image,
                    artifact_id=artifact_id,
                    source_event_id=sent_slot[0] if sent_slot else None,
                    attachment_index=sent_slot[1] if sent_slot else None,
                    workspace_path=metadata.get("path"),
                    version=digest,
                    content_hash=digest,
                )
                for image in images
            )
            return PreparedMediaData(
                {
                    **facts,
                    "sha256": digest,
                    "question": question,
                    "mode": mode,
                    "sampled_frames": len(images),
                    "status": "prepared_for_main_agent",
                    "audio_analyzed": False if mode == "video_frames" else None,
                },
                images,
            )

    async def _original(
        self, artifact_id: str | None, metadata: dict[str, Any] | None, data: bytes | None
    ) -> tuple[dict[str, Any], bytes, str]:
        if artifact_id is not None:
            stored, data = await asyncio.to_thread(
                self.store.read_bytes, artifact_id, max_bytes=MAX_IMAGE_BYTES
            )
            if not stored["immutable"]:
                raise WorkspaceError("inspection_requires_published_artifact")
            metadata = stored
        if metadata is None or data is None:
            raise WorkspaceError("workspace_source_missing")
        digest = hashlib.sha256(data).hexdigest()
        if len(data) > MAX_IMAGE_BYTES or digest != metadata.get("sha256", metadata.get("version")):
            raise WorkspaceError("workspace_media_invalid")
        return metadata, data, digest

    async def validate_artifact(self, image: ChatImage) -> None:
        def metadata() -> dict[str, Any]:
            with self.store._transaction(write=False) as db:
                return self.store._metadata(self.store._row(db, image.artifact_id or ""))

        item = await asyncio.to_thread(metadata)
        if not item["immutable"] or item["sha256"] != image.version:
            raise WorkspaceError("workspace_media_version_changed")


def _unreadable(exc: ImagePreprocessingError | VisionProcessingError) -> WorkspaceError:
    detail = exc.detail
    if exc.code in {"unsupported_format", "corrupt_image"}:
        detail += "。类型按文件内容判断，扩展名不算；可用 run_command 转成 PNG 后再看"
    return WorkspaceError(exc.code, detail=detail)
