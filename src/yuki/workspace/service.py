"""Persistent files, selected media and internal delivery publication."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import logging
import os
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import replace
from typing import Any, BinaryIO
from uuid import uuid4

from yuki.capabilities.media import PreparedMediaData
from yuki.conversation.media_service import ConversationMediaError, ConversationMediaService
from yuki.domain.messages import ChatImage
from yuki.llm.request_media import MediaSourceUnavailable
from yuki.sandbox.client import SandboxClient
from yuki.services.native_media import MAX_IMAGE_BYTES
from yuki.workspace.inspect import WorkspaceInspector
from yuki.workspace.store import WorkspaceError, WorkspaceStore
from yuki.workspace.tools import file_source
from yuki.workspace.tools import workspace_tools as workspace_tools


def _unconfirmed(
    result: dict[str, Any], sha256: str | None, *, environment: bool = False
) -> dict[str, Any]:
    """Explain an unconfirmed write without turning it into a failure."""
    if not result.get("uncertain"):
        return result
    residue, terminal = (
        (".yuki-write-*", "自己环境的终端")
        if environment
        else (".yuki-transfer-*.part", "该电脑终端")
    )
    return {
        **result,
        **({"source_sha256": sha256} if sha256 is not None else {}),
        "message": f"目标写入未确认，不要按失败重传同一调用。目标目录可能残留 {residue}；"
        f"可在{terminal}核对目标文件的 sha256，确认未完成后再以新调用复制。",
    }


class WorkspaceService:
    def __init__(
        self,
        store: WorkspaceStore,
        *,
        sandbox: SandboxClient,
        visual_inspector: WorkspaceInspector,
        conversation_media: ConversationMediaService,
    ) -> None:
        self.store = store
        self.sandbox = sandbox
        self.visual_inspector = visual_inspector
        self.conversation_media = conversation_media
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        await asyncio.to_thread(self.store.cleanup)
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._cleanup(), name="workspace-cleanup")

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _cleanup(self) -> None:
        while True:
            await asyncio.sleep(60)
            try:
                await asyncio.to_thread(self.store.cleanup)
            except Exception as exc:  # noqa: BLE001
                logging.getLogger(__name__).warning(
                    "workspace_cleanup_failed category=%s", type(exc).__name__
                )

    async def execute(
        self,
        name: str,
        args: dict[str, Any],
        *,
        runtime: Any = None,
        request_id: str | None = None,
        source: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if request_id is None:
            from hashlib import sha256

            from yuki.capabilities.invocation import current_invocation

            invocation = current_invocation.get()
            request_id = (
                sha256(
                    (
                        f"workspace:{invocation.runtime.conversation_key}:"
                        f"{invocation.execution_key}:"
                        f"{invocation.invocation_key}"
                    ).encode()
                ).hexdigest()
                if invocation
                else str(uuid4())
            )
        if name == "copy_file":
            chosen = file_source(args)
            return await self.copy_file(
                destination=str(args["destination"]),
                request_id=request_id,
                source=source,
                path=chosen.get("path"),
                artifact_id=chosen.get("artifact_id"),
                event_id=chosen.get("event_id"),
                attachment_index=chosen.get("attachment"),
                device=chosen.get("device"),
                to_device=args.get("to_device"),
            )
        if name != "view_file":
            raise WorkspaceError("unknown_tool")
        chosen = file_source(args)
        question = str(args.get("question") or "查看画面")
        vision = (
            runtime.runtime_config.vision
            if runtime is not None and runtime.runtime_config
            else None
        )
        if "event_id" in chosen:
            media = self.conversation_media
            event_id, index = int(chosen["event_id"]), int(chosen["attachment"])
            try:
                sent = await media.sent_artifact(event_id, index)
                if sent is not None:
                    artifact, version = sent
                    viewed = await self.visual_inspector(
                        artifact, question, runtime=vision, sent_slot=(event_id, index)
                    )
                    if viewed["sha256"] != version:
                        raise WorkspaceError("workspace_media_version_changed")
                    return viewed
                item, cached = await media.authorized_path(
                    event_id=event_id, attachment_index=index
                )
                return await media.inspect(item, cached, question, runtime=vision)
            except ConversationMediaError as exc:
                raise WorkspaceError(str(exc)) from exc
        if "artifact_id" in chosen:
            return await self.visual_inspector(str(chosen["artifact_id"]), question, runtime=vision)
        path = str(chosen["path"])
        if "device" in chosen:
            device_id = str(chosen["device"])
            devices = self.sandbox.local_devices
            assert devices is not None
            async with devices.download(
                device_id,
                devices.actor(source),
                path,
                request_id=request_id,
                expected_version=None,
                max_bytes=MAX_IMAGE_BYTES,
            ) as (local, metadata):
                data = await asyncio.to_thread(local.read_bytes)
                prepared = await self.visual_inspector(
                    None,
                    question,
                    runtime=vision,
                    file_metadata={**metadata, "path": path, "version": metadata["sha256"]},
                    data=data,
                )
            # A device read has no environment version to re-validate; its pixels
            # are tool media, archived privately once by the result budgeter.
            return PreparedMediaData(
                {**prepared, "device_id": device_id},
                tuple(
                    replace(image, source="tool", workspace_path=None, version=None)
                    for image in prepared.images
                ),
            )
        metadata, data = await self._read_image(path, request_id or str(uuid4()))
        return await self.visual_inspector(
            None, question, runtime=vision, file_metadata=metadata, data=data
        )

    async def _read_image(self, path: str, request_id: str) -> tuple[dict[str, Any], bytes]:
        metadata = await self.sandbox.execute(
            "workspace_media_read",
            {"path": path, "expected_version": None},
            request_id=request_id,
        )
        if metadata.get("error"):
            raise WorkspaceError(str(metadata["error"]))
        encoded = metadata.pop("base64", "")
        if not isinstance(encoded, str) or len(encoded) > (20 * 1024 * 1024 + 2) // 3 * 4:
            raise WorkspaceError("workspace_media_too_large")
        try:
            return metadata, base64.b64decode(encoded, validate=True)
        except ValueError as exc:
            raise WorkspaceError("workspace_media_invalid") from exc

    async def image_bytes(self, args: dict[str, Any], *, request_id: str) -> bytes:
        """The original bytes ``view_file`` would look at, from the same three sources."""
        chosen = file_source(args)
        if "path" in chosen:
            return (await self._read_image(str(chosen["path"]), request_id))[1]
        artifact_id = chosen.get("artifact_id")
        if artifact_id is None:
            event_id, index = int(chosen["event_id"]), int(chosen["attachment"])
            media = self.conversation_media
            try:
                sent = await media.sent_artifact(event_id, index)
                if sent is None:
                    _, cached = await media.authorized_path(
                        event_id=event_id, attachment_index=index
                    )
                    return await asyncio.to_thread(cached.read_bytes)
            except ConversationMediaError as exc:
                raise WorkspaceError(str(exc)) from exc
            artifact_id = sent[0]
        _, data = await asyncio.to_thread(
            self.store.read_bytes, str(artifact_id), max_bytes=MAX_IMAGE_BYTES
        )
        return data

    async def check_reachable(self, destination: str) -> None:
        """Whether the environment answers now, before something is paid for its sake."""
        prior = await self._copy_result("", destination, str(uuid4()))
        if prior is not None:
            raise WorkspaceError(str(prior["error"]))

    async def write_bytes(
        self, destination: str, data: bytes, *, source_key: str, request_id: str
    ) -> dict[str, Any]:
        content = io.BytesIO(data)

        async def stream(wanted: int) -> bytes:
            return content.read(wanted)

        return await self.sandbox.write(
            {
                "destination": destination,
                "source_key": source_key,
                "size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            },
            stream,
            request_id=request_id,
        )

    async def copy_file(  # noqa: C901, PLR0912
        self,
        *,
        destination: str,
        request_id: str,
        source: dict[str, Any] | None,
        path: str | None = None,
        artifact_id: str | None = None,
        event_id: int | None = None,
        attachment_index: int | None = None,
        device: str | None = None,
        to_device: str | None = None,
    ) -> dict[str, Any]:
        """Copy one original file byte-for-byte; its receipt is read before any source."""
        attachment = (
            (int(event_id), int(attachment_index))
            if event_id is not None and attachment_index is not None
            else None
        )
        if [path, artifact_id, attachment].count(None) != 2 or (
            (attachment is None and (event_id is not None or attachment_index is not None))
            or (device is not None and path is None)
        ):
            raise WorkspaceError("choose_one_source")
        media = self.conversation_media
        try:
            if to_device is None and device is None and path is not None:
                return await self.copy_from_cache(
                    path=path,
                    destination=destination,
                    request_id=request_id,
                    source_key=f"path:{path}",
                )
            # A replay uses the original selection even if the event or bytes are gone.
            if device is not None or to_device is not None:
                local = self.sandbox.local_devices
                assert local is not None
                devices, actor = local, local.actor(source)
            if attachment is not None:
                source_key = f"attachment:{attachment[0]}:{attachment[1]}"
            elif artifact_id is not None:
                source_key = f"artifact:{artifact_id}"
            else:
                source_key = f"device:{device}:{path}"
            if to_device is not None:
                receipt = await devices.upload_result(
                    to_device, actor, destination, request_id=request_id
                )
                if receipt is not None:
                    return _unconfirmed(receipt, None)
            else:
                prior = await self._copy_result(source_key, destination, request_id)
                if prior is not None:
                    return _unconfirmed(prior, None, environment=True)
            expected_version = None
            if attachment is not None:
                sent = await media.sent_artifact(*attachment)
                if sent is not None:
                    artifact_id, expected_version = sent
                else:
                    item, cached = await media.authorized_path(
                        event_id=attachment[0], attachment_index=attachment[1]
                    )
                    if to_device is None:
                        relative = cached.relative_to(media.root).as_posix()
                        return await self.copy_from_cache(
                            path="/inputs/media-cache/v1/" + relative,
                            destination=destination,
                            expected_version=item.content_sha256,
                            request_id=request_id,
                            source_key=source_key,
                        )
            async with AsyncExitStack() as resources:
                stream: Callable[[int], Awaitable[bytes]]
                if device is not None:
                    assert path is not None
                    metadata, stream = await resources.enter_async_context(
                        devices.open_file(device, actor, path, request_id=request_id)
                    )
                    size, sha256 = int(metadata["size"]), str(metadata["sha256"])
                elif path is not None:
                    try:
                        header, reader, _ = await resources.enter_async_context(
                            self.sandbox.stream("files_read", {"path": path})
                        )
                    except OSError as exc:
                        raise WorkspaceError("sandbox_unavailable") from exc
                    except ValueError as exc:
                        raise WorkspaceError("source_file_unavailable") from exc
                    size, sha256 = int(header["size"]), str(header["sha256"])

                    async def stream(wanted: int) -> bytes:
                        try:
                            return await reader.readexactly(wanted)
                        except asyncio.IncompleteReadError as exc:
                            return exc.partial

                else:
                    opened: BinaryIO
                    if artifact_id is not None:
                        metadata, opened = await asyncio.to_thread(
                            self.store.open_blob, str(artifact_id)
                        )
                        resources.enter_context(opened)
                        if not metadata["immutable"]:
                            raise WorkspaceError("artifact_not_immutable")
                        size, sha256 = int(metadata["size"]), str(metadata["sha256"])
                        if expected_version is not None and expected_version != sha256:
                            raise WorkspaceError("workspace_media_version_changed")
                    else:
                        assert attachment is not None
                        opened = resources.enter_context(cached.open("rb"))
                        size = os.fstat(opened.fileno()).st_size
                        sha256 = str(item.content_sha256)

                    async def stream(wanted: int) -> bytes:
                        return await asyncio.to_thread(opened.read, wanted)

                if to_device is not None:
                    result = await devices.upload(
                        to_device,
                        actor,
                        stream,
                        size,
                        sha256,
                        destination,
                        request_id=request_id,
                    )
                    return _unconfirmed(result, sha256)
                result = await self.sandbox.write(
                    {
                        "destination": destination,
                        "source_key": source_key,
                        "size": size,
                        "sha256": sha256,
                    },
                    stream,
                    request_id=request_id,
                )
            return _unconfirmed(result, sha256, environment=True)
        except ConversationMediaError as exc:
            raise WorkspaceError(str(exc)) from exc

    async def _copy_result(
        self, source_key: str, destination: str, request_id: str
    ) -> dict[str, Any] | None:
        """The Manager receipt of this original copy, or None when it never started."""
        prior = await self.sandbox.execute(
            "workspace_copy_result",
            {"source_key": source_key, "destination": destination},
            request_id=request_id,
        )
        if prior.get("error"):
            return (
                {**prior, "uncertain": True} if prior["error"] == "sandbox_unavailable" else prior
            )
        if prior.get("found"):
            result: dict[str, Any] = prior["result"]
            return result
        return None

    async def validate_images(self, images: tuple[ChatImage, ...]) -> None:
        """Execution-time authority and current source versions, without fetching pixels.

        Every image that fails is reported with its own sanitized reason, so the
        caller can stop carrying exactly those observations.
        """
        failures: dict[ChatImage, str] = {}
        checked: dict[tuple[str | None, str | None, str | None], str | None] = {}
        for image in images:
            if image.source != "workspace":
                continue
            if image.content_hash != image.version:
                failures[image] = "workspace_media_version_changed"
                continue
            dependency = (image.artifact_id, image.workspace_path, image.version)
            if dependency not in checked:
                checked[dependency] = await self._workspace_image_failure(image)
            if (reason := checked[dependency]) is not None:
                failures[image] = reason
        failures.update(
            await self._history_failures(
                tuple(
                    image
                    for image in images
                    if image.source == "history" or image.source_event_id is not None
                )
            )
        )
        if failures:
            raise MediaSourceUnavailable(failures)

    async def _history_failures(self, images: tuple[ChatImage, ...]) -> dict[ChatImage, str]:
        if not images:
            return {}
        try:
            await self.conversation_media.validate_images(images)
            return {}
        except ConversationMediaError:
            pass
        # Rare: find which ones, each against its own original source.
        failures: dict[ChatImage, str] = {}
        for image in images:
            try:
                await self.conversation_media.validate_images((image,))
            except ConversationMediaError as exc:
                failures[image] = str(exc)
        return failures

    async def _workspace_image_failure(self, image: ChatImage) -> str | None:
        if image.artifact_id:
            try:
                await self.visual_inspector.validate_artifact(image)
            except WorkspaceError as exc:
                return str(exc)
            return None
        if not image.workspace_path or not image.version:
            return "workspace_source_missing"
        result = await self.sandbox.execute(
            "workspace_media_validate",
            {"path": image.workspace_path, "expected_version": image.version},
            request_id=str(uuid4()),
        )
        if result.get("error"):
            # e.g. FileNotFoundError, PermissionError, version_conflict, sandbox_unavailable
            return str(result["error"])
        if result.get("version") != image.version:
            return "workspace_media_version_changed"
        return None

    async def copy_from_cache(
        self,
        *,
        path: str,
        destination: str,
        request_id: str,
        source_key: str,
        expected_version: str | None = None,
    ) -> dict[str, Any]:
        result = await self.sandbox.execute(
            "workspace_copy",
            {
                "path": path,
                "destination": destination,
                "expected_version": expected_version,
                "source_key": source_key,
            },
            request_id=request_id,
        )
        return result

    async def publish_for_send(
        self,
        *,
        path: str,
        request_id: str,
        artifact_id: str,
        source_key: str,
        name: str | None = None,
        expected_version: str | None = None,
        device_id: str | None = None,
        actor_person_id: str | None = None,
    ) -> dict[str, Any]:
        """Freeze one original send through its selected original file owner."""
        if device_id is not None:
            devices = self.sandbox.local_devices
            assert devices is not None
            actor = devices.actor({"actor_person_id": actor_person_id})

            def frozen() -> dict[str, Any] | None:
                with self.store._transaction(write=False) as db:
                    row = db.execute(
                        "SELECT source_key FROM artifact_snapshots WHERE id=?",
                        (artifact_id,),
                    ).fetchone()
                    if row is None:
                        return None
                    if row[0] != source_key:
                        raise WorkspaceError("snapshot_identity_conflict")
                    return self.store._metadata(self.store._row(db, artifact_id))

            metadata = await asyncio.to_thread(frozen)
            if metadata is None:
                async with devices.download(
                    device_id,
                    actor,
                    path,
                    request_id=request_id,
                    expected_version=expected_version,
                ) as (selected, original):

                    def snapshot() -> dict[str, Any]:
                        with selected.open("rb") as stream:
                            return self.store.snapshot(
                                stream.fileno(),
                                name or original["name"],
                                artifact_id=artifact_id,
                                source_key=source_key,
                                expected_version=original["sha256"],
                            )

                    metadata = await asyncio.to_thread(snapshot)
            return {**metadata, "path": path, "version": metadata["sha256"], "device_id": device_id}
        result = await self.sandbox.execute(
            "workspace_publish",
            {
                "path": path,
                "artifact_id": artifact_id,
                "source_key": source_key,
                **({"name": name} if name is not None else {}),
                **({"expected_version": expected_version} if expected_version is not None else {}),
            },
            request_id=request_id,
        )
        return result
