"""Drawing as one durable run: recorded before it is paid for, never paid for twice.

The run is an ordinary ``sandbox_task_runs`` row, so ``wait``, ``read_command`` and the
wakeup of the Work that asked follow the same path as a long command.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import time
from dataclasses import replace
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import httpx
from PIL import Image

from yuki.capabilities.media import PreparedMediaData, result_images
from yuki.domain.messages import ChatImage
from yuki.drawing.providers import (
    UNKNOWN,
    DrawFailure,
    Drawing,
    Picture,
    request_drawing,
    request_model,
)
from yuki.execution_trace.recorder import trace_span
from yuki.gateway.media import MediaResolutionError
from yuki.media.io import media_directory
from yuki.media.resolver import MediaResolver
from yuki.model_runtime.executor import TaskModelExecutor
from yuki.model_runtime.image_routes import ImageRoute
from yuki.sandbox.db_models import SandboxTaskRunModel
from yuki.sandbox.task_repository import SandboxTaskRepository
from yuki.services.image_preprocessor import ImagePreprocessingError
from yuki.vision.models import MediaReference
from yuki.workspace.service import WorkspaceService
from yuki.workspace.store import WorkspaceError
from yuki.workspace.tools import WORKSPACE_ERROR_DETAILS

logger = logging.getLogger(__name__)

# How long the call itself waits before it hands back an id.
FOREGROUND_SECONDS = 30.0
DIRECTORY = "/workspace/drawings"


def _refused(code: str, message: str) -> dict[str, Any]:
    """Nothing was recorded and nothing was sent."""
    return {"kind": "draw", "error": code, "message": message}


def _pictured(data: bytes) -> tuple[str, int, int]:
    """The real format and size, read from the bytes and decoded once."""
    with Image.open(io.BytesIO(data)) as image:
        image.load()
        return (image.format or "").lower(), image.width, image.height


class DrawingService:
    def __init__(
        self,
        *,
        models: TaskModelExecutor,
        tasks: SandboxTaskRepository,
        workspace: WorkspaceService,
        resolver: MediaResolver,
    ) -> None:
        self.models = models
        self.tasks = tasks
        self.workspace = workspace
        self.resolver = resolver
        self._running: dict[str, asyncio.Task[None]] = {}

    async def start(self) -> None:
        """A request that outlived its process has no result to wait for."""
        for row in await self.tasks.unfinished("draw"):
            assert row.run_id is not None
            await self._finish(row.request_id, row.run_id, _failed(DrawFailure(UNKNOWN)))

    async def close(self) -> None:
        # Its row stays open; the next start reports the outcome as unknown.
        running = tuple(self._running.values())
        for task in running:
            task.cancel()
        await asyncio.gather(*running, return_exceptions=True)

    async def draw(
        self, arguments: dict[str, Any], *, request_id: str, source: dict[str, Any]
    ) -> dict[str, Any]:
        """Check everything that can fail for free, record the request, then pay once."""
        row = await self.tasks.get(request_id)
        if row is None:
            route = self.models.image_route()
            if not route.connections:
                return _refused("no_image_model", _nothing_draws(route))
            chosen = arguments.get("references") or []
            able = tuple(
                item for item in route.connections if item.defaults.max_references >= len(chosen)
            )
            if not able:
                return _refused(
                    "too_many_references",
                    f"现在能用的画图模型收不了 {len(chosen)} 张参考图；减少参考图，或只用文字画",
                )
            try:
                references = [
                    await self._reference(number, item, request_id)
                    for number, item in enumerate(chosen, 1)
                ]
                await self.workspace.check_reachable(DIRECTORY)
            except WorkspaceError as exc:
                return _refused(
                    str(exc), exc.detail or WORKSPACE_ERROR_DETAILS.get(str(exc), "没有画图")
                )
            row, created = await self.tasks.prepare_once(
                request_id,
                {"tool": "draw", "arguments": arguments},
                source,
                run_id=str(uuid5(NAMESPACE_URL, f"yuki:draw:{request_id}")),
            )
            if created:
                assert row.run_id is not None
                # The task keeps this call's trace, so its usage belongs to this turn.
                self._running[row.run_id] = asyncio.create_task(
                    self._run(row, replace(route, connections=able), arguments, references),
                    name=f"draw-{row.run_id}",
                )
        assert row.run_id is not None
        return await self.read(row.run_id, FOREGROUND_SECONDS)

    async def read(self, run_id: str, wait_seconds: float = 0) -> dict[str, Any]:
        """The recorded ending with its pictures, or that it is still being drawn."""
        running = self._running.get(run_id)
        if running is not None:
            await asyncio.wait({running}, timeout=wait_seconds)
        row = await self.tasks.by_run(run_id)
        assert row is not None
        if row.completion_json is None:
            return {
                "kind": "draw",
                "run_id": run_id,
                "status": "running",
                "pending": True,
                "message": "还在画",
            }
        result: dict[str, Any] = json.loads(row.completion_json)
        if result["status"] != "succeeded":
            return result
        images: list[ChatImage] = []
        for picture in result["images"]:
            try:
                seen = await self.workspace.execute(
                    "view_file", {"path": picture["path"]}, request_id=run_id
                )
                images.extend(result_images(seen))
            except (WorkspaceError, ValueError, OSError) as exc:
                logger.warning("drawing_view_failed run_id=%s category=%s", run_id, exc)
        return PreparedMediaData(result, tuple(images))

    async def _reference(self, number: int, item: dict[str, Any], request_id: str) -> str:
        try:
            chosen = {key: value for key, value in item.items() if key != "what"}
            data = await self.workspace.image_bytes(chosen, request_id=request_id)
            images = await asyncio.to_thread(
                self.workspace.visual_inspector.preparer.prepare_image,
                data,
                source="tool",
                max_frames=1,
            )
        except (WorkspaceError, ImagePreprocessingError) as exc:
            code = str(exc) if isinstance(exc, WorkspaceError) else exc.code
            reason = exc.detail or WORKSPACE_ERROR_DETAILS.get(code, code)
            raise WorkspaceError(
                code, detail=f"第{number}张参考图用不了，没有画图，也没有付费：{reason}"
            ) from exc
        return images[0].data_url

    async def _run(
        self,
        row: SandboxTaskRunModel,
        route: ImageRoute,
        arguments: dict[str, Any],
        references: list[str],
    ) -> None:
        run_id = str(row.run_id)
        try:
            try:
                drawing = await self._request(
                    route, arguments, references, row.source_conversation_id, run_id
                )
                result = await self._keep(run_id, drawing)
            except DrawFailure as exc:
                result = _failed(exc)
            except Exception:
                # The Work that asked still gets an ending: whether it was drawn is unknown.
                logger.exception("drawing_run_failed run_id=%s", run_id)
                result = _failed(DrawFailure(UNKNOWN))
            await self._finish(row.request_id, run_id, result)
        finally:
            del self._running[run_id]

    async def _request(
        self,
        route: ImageRoute,
        arguments: dict[str, Any],
        references: list[str],
        conversation_id: str,
        run_id: str,
    ) -> Drawing:
        prompt = str(arguments["prompt"])
        if references:
            names = "\n".join(
                f"第{number}张：{item['what']}"
                for number, item in enumerate(arguments["references"], 1)
            )
            prompt = f"参考图按顺序：\n{names}\n\n{prompt}"
        # One connection per drawing: a kept-alive one closed by the vendor would make a
        # request that never arrived look like one that may have been billed.
        async with httpx.AsyncClient() as client:
            for index, connection in enumerate(route.connections):
                started = time.perf_counter()
                outcome: Drawing | DrawFailure
                model = request_model(connection, editing=bool(references))
                async with trace_span(
                    "image_request",
                    {
                        "profile_id": connection.profile.id,
                        "model": model,
                        "prompt": prompt,
                        "references": len(references),
                    },
                    recorder=self.models.traces,
                    conversation_id=conversation_id,
                ) as span:
                    try:
                        outcome = await request_drawing(
                            client,
                            connection,
                            prompt,
                            references,
                            arguments.get("aspect"),
                            arguments.get("format"),
                        )
                        span.result = {"pictures": len(outcome.pictures)}
                    except DrawFailure as exc:
                        outcome = exc
                        span.result = {"error": exc.code, "category": exc.category}
                    failure = outcome if isinstance(outcome, DrawFailure) else None
                    await self.models.record_image_request(
                        connection,
                        model=model,
                        request_chain_id=run_id,
                        route_head_id=route.head_id,
                        tokens=outcome.tokens,
                        reported_cost=outcome.reported_cost,
                        latency_seconds=time.perf_counter() - started,
                        error_category=failure.category if failure else None,
                        sent=failure is None or failure.code != "provider_unreachable",
                        conversation_id=conversation_id,
                    )
                if isinstance(outcome, Drawing):
                    return outcome
                last = index == len(route.connections) - 1
                if last or route.head_id is None or not outcome.can_switch:
                    raise outcome
        raise AssertionError("a route has at least one connection")

    async def _keep(self, run_id: str, drawing: Drawing) -> dict[str, Any]:
        kept, lost = [], []
        for index, picture in enumerate(drawing.pictures, 1):
            try:
                kept.append(await self._store(run_id, index, picture))
            except DrawFailure as exc:
                lost.append(exc)
        if not kept:
            raise lost[0]
        result: dict[str, Any] = {"kind": "draw", "status": "succeeded", "images": kept}
        if lost or drawing.missing:
            result["message"] = f"另有 {len(lost) + drawing.missing} 张没有画出来或没有存下" + (
                f"：{lost[0].detail}" if lost else ""
            )
        return result

    async def _store(self, run_id: str, index: int, picture: Picture) -> dict[str, Any]:
        data = picture.data or await self._download(picture.url)
        try:
            kind, width, height = await asyncio.to_thread(_pictured, data)
        except (OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
            raise DrawFailure(
                "invalid_image", "画图供应商返回的内容不是能打开的图片，没有存下"
            ) from exc
        path = f"{DIRECTORY}/{run_id[:8]}-{index}.{'jpg' if kind == 'jpeg' else kind}"
        written = await self.workspace.write_bytes(
            path, data, source_key=f"draw:{run_id}:{index}", request_id=f"draw:{run_id}:{index}"
        )
        if written.get("error") or written.get("uncertain"):
            raise DrawFailure("image_not_stored", _drawn_but("没能存进工作区", picture.url))
        return {"path": path, "format": kind, "width": width, "height": height}

    async def _download(self, url: str) -> bytes:
        """The address expires within the hour at some vendors, so fetch it now."""
        if not url:
            raise DrawFailure("invalid_image", "画图供应商返回的内容不是能打开的图片，没有存下")
        try:
            async with media_directory("yuki-drawing-") as directory:
                target = directory / "picture"
                await self.resolver.download_attachment(MediaReference(url=url), target)
                return await asyncio.to_thread(target.read_bytes)
        except (MediaResolutionError, OSError) as exc:
            raise DrawFailure("image_download_failed", _drawn_but("没能下载下来", url)) from exc

    async def _finish(self, request_id: str, run_id: str, result: dict[str, Any]) -> None:
        await self.tasks.receive(
            {
                "request_id": request_id,
                "run_id": run_id,
                "result": {**result, "run_id": run_id, "pending": False},
            }
        )


def _failed(failure: DrawFailure) -> dict[str, Any]:
    return {
        "kind": "draw",
        "status": "failed",
        "error": failure.code,
        "message": failure.detail,
    }


def _drawn_but(problem: str, url: str) -> str:
    message = f"图已经画好并计费，但{problem}；不要直接重画，先告诉对方"
    return f"{message}。原图临时地址，可用 run_command 下载：{url}" if url else message


def _nothing_draws(route: ImageRoute) -> str:
    if route.head_id is not None:
        return "image_generation 指定的模型不能用来画图；需要部署者换成带 API key 的画图模型"
    return (
        "还没有能画图的 key，画不了图。请部署者加一个支持画图的供应商的 key，例如 OpenAI、"
        "Gemini、通义千问、智谱、火山方舟、MiniMax、OpenRouter、硅基流动或 xAI；"
        "ChatGPT 套餐登录不能画图"
    )
