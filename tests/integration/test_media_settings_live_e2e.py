"""Owner's yuki call → live queue and outgoing media/search HTTP requests.

Failure cases before wiring live values:
- an accepted edit changes only the receipt or a fresh container, or rollback stays stale;
- an admitted request is cancelled or recharged, capacity grows only after another request,
  or an old connection closes while a response is pending;
- the selected protocol, model, URL or credentials are spliced with a pending endpoint;
- an old prepared image/cache entry survives a resize or a new download limit is ignored;
- a disabled connection still dispatches, or re-enabling loses its configured transport.
The local vendor and intercepted HTTP transports are the only external peers.
"""

import asyncio
import base64
import hashlib
import io
import json
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from PIL import Image
from sqlalchemy import select
from tests.support.manage_scene import ManageScene

from yuki.adapters.onebot.normalizer import normalize_event
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.domain.messages import AttachmentKind, ChatImage, MessageAttachment
from yuki.gateway.media import PlatformMediaFile
from yuki.media.resolver import MediaResolutionError
from yuki.model_runtime.connections import ASRConnection, VisionConnection
from yuki.services.vision_service import VisionProcessingError
from yuki.tool_results.access import ArtifactAccess
from yuki.vision.models import MediaReference
from yuki.web.models import WebSearchRequest


def record(name, result):
    path = Path(__file__).resolve().parents[2] / "test-results" / f"live-media-{name}.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


async def test_live_media_and_search_settings(database, tmp_path, monkeypatch):
    observed = []
    entered, release = asyncio.Event(), asyncio.Event()
    original = httpx.AsyncClient.send

    async def send(client, request, **kwargs):
        host = request.url.host
        if host not in {"api.tavily.com", "asr.invalid", "vision.invalid", "pending.invalid"}:
            return await original(client, request, **kwargs)
        assert host != "pending.invalid"
        timeout = request.extensions["timeout"]["read"]
        if host == "asr.invalid":
            assert request.headers["authorization"] == "Bearer fixture-audio"
            assert b"live-audio" in await request.aread()
            observed.append(("asr", request.url.path, timeout))
            return httpx.Response(200, json={"text": "heard"}, request=request)
        body = json.loads(request.content)
        if host == "vision.invalid":
            assert request.headers["authorization"] == "Bearer fixture-image"
            observed.append(("vision", body["model"], body["max_tokens"], timeout))
            result = {
                "items": [{"index": 1, "description": "square"}],
                "overall_description": "square",
            }
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": json.dumps(result)}}]},
                request=request,
            )
        observed.append(("web", body["query"], body["search_depth"], timeout))
        if body["query"] == "old":
            entered.set()
            await release.wait()
            assert not client.is_closed
        return httpx.Response(
            200,
            json={
                "results": [
                    {"title": "test", "content": "fixture", "url": "https://page.example/foo"}
                ]
            },
            request=request,
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    overrides = dict(
        web_mode="tavily",
        web_search_backend="tavily",
        web_global_concurrency=1,
        tavily_api_key="fixture-web",
        asr_base_url="https://asr.invalid",
        asr_api_key="fixture-audio",
        vision_enabled=False,
        vision_base_url="https://vision.invalid",
        vision_api_key="fixture-image",
    )
    async with ManageScene(database, tmp_path, overrides=overrides) as scene:
        app = scene.app
        search = app.web_provider
        old = asyncio.create_task(search.search(WebSearchRequest("old")))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            answers = await scene.say(
                "调整搜索深度和请求超时",
                [
                    "config set web.search_depth basic",
                    "config set web.timeout_seconds 17",
                    "config set web.global_concurrency 2",
                ],
            )
            assert len(answers) == 3, scene.transcript
            assert (await app.runtime_config.get_effective("web.search_depth")).value == "basic"
            await asyncio.wait_for(search.search(WebSearchRequest("new")), 5)
        finally:
            release.set()
            await old
        assert observed[-1] == ("web", "new", "basic", 17)
        await scene.admin("config unset web.search_depth")
        await search.search(WebSearchRequest("restored"))
        assert observed[-1][2] == observed[0][2] == "advanced"
        await scene.admin("config set asr.base_url https://pending.invalid")
        await scene.admin("config set asr.enabled false")
        assert not app.asr.health()["enabled"]
        for command in (
            "asr.protocol audio_transcriptions",
            "asr.model live-audio",
            "asr.timeout_seconds 21",
            "asr.enabled true",
        ):
            await scene.admin("config set " + command)
        assert await app.asr._provider.transcribe(b"clip") == "heard"
        assert observed[-1] == ("asr", "/audio/transcriptions", 21)
        for command in (
            "vision.enabled true",
            "vision.max_output_tokens 516",
            "vision.timeout_seconds 23",
            "vision.model live-vision",
            "vision.max_dimension 32",
        ):
            await scene.admin("config set " + command)
        data = io.BytesIO()
        Image.new("RGB", (64, 64)).save(data, format="PNG")
        image = MediaReference(file="base64://" + base64.b64encode(data.getvalue()).decode())
        media = app.media
        prepared = media.image_preprocessor.prepare(
            await media.resolver.resolve(image), source="current"
        )
        assert prepared.frames[0].width == 32
        await media.provider.analyze((prepared,), "describe")
        assert observed[-1] == ("vision", "live-vision", 516, 23)
        await scene.admin("config set vision.max_download_bytes 10")
        with pytest.raises(MediaResolutionError) as error:
            await media.resolver.resolve(image)
        assert error.value.code == "too_large"
        await scene.admin("config set vision.enabled false")
        assert media.provider.provider_name == "main_model"
        record("settings", observed)


async def test_replace_media_connections_without_restarting(database, tmp_path, monkeypatch):
    """Rebind complete pairs in a running app, including switches during active transfers.

    Check origin/key separation, same-model cache and singleflight collisions, missing
    keys, explicit disable vs removal, stale refresh callbacks, abandoned HTTP clients
    and cancellation of old requests. Only local synthetic credentials are used.
    """
    observed, clients = [], set()
    entered = {kind: asyncio.Event() for kind in ("asr", "vision")}
    release = asyncio.Event()
    original = httpx.AsyncClient.send

    async def send(client, request, **kwargs):
        host = request.url.host
        if host not in {"old.invalid", "new.invalid"}:
            return await original(client, request, **kwargs)
        clients.add(client)
        kind = "asr" if request.url.path == "/audio/transcriptions" else "vision"
        assert request.headers["authorization"] == f"Bearer fixture-{kind}-{host}"
        observed.append((kind, host, request.extensions["timeout"]["read"]))
        if host == "old.invalid":
            entered[kind].set()
            await release.wait()
            assert not client.is_closed
        if kind == "asr":
            assert b"fixture-asr" in await request.aread()
            return httpx.Response(200, json={"text": host}, request=request)
        assert request.url.path == "/chat/completions"
        assert json.loads(request.content)["model"] == "fixture-vision"
        result = {"items": [{"index": 1, "description": host}], "overall_description": host}
        return httpx.Response(
            200, json={"choices": [{"message": {"content": json.dumps(result)}}]}, request=request
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    async with ManageScene(
        database,
        tmp_path,
        overrides={
            "asr_enabled": False,
            "vision_enabled": False,
            "vision_api_key": "fixture-legacy",
            "vision_base_url": "https://legacy.invalid",
        },
    ) as scene:
        # ManageScene starts only this writer. Hand ownership to the full lifecycle.
        await scene.app.model_invocations.writer.close()
        await scene.app.start()
        audio, media = scene.app.asr, scene.app.media
        runtime = (await scene.app.runtime_config.snapshot()).vision
        data = io.BytesIO()
        Image.new("RGB", (24, 24)).save(data, format="PNG")
        image = "base64://" + base64.b64encode(data.getvalue()).decode()
        message = replace(
            normalize_event(scene.event("看图")),
            attachments=(MessageAttachment(AttachmentKind.IMAGE, "picture", file=image),),
        )

        def install(host):
            settings = {"base_url": "https://" + host, "api_key_env": "SYNTHETIC"}
            audio.activate_connection(
                ASRConnection(**settings, model="fixture-asr", protocol="audio_transcriptions"),
                f"fixture-asr-{host}",
            )
            media.activate_connection(
                VisionConnection(**settings, model="fixture-vision"), f"fixture-vision-{host}"
            )

        async def analyze():
            return (
                await media.vision.analyze(
                    message,
                    question="",
                    runtime=runtime,
                    gateway=None,
                    source_event_id=None,
                    conversation_key="media-connection",
                )
            ).overall_description

        install("old.invalid")
        old = asyncio.gather(audio._provider.transcribe(b"clip"), analyze())
        try:
            await asyncio.wait_for(asyncio.gather(*(event.wait() for event in entered.values())), 5)
            install("new.invalid")
            await scene.admin("config set asr.timeout_seconds 24")
            await scene.admin("config set vision.timeout_seconds 26")
            assert await audio._provider.transcribe(b"clip") == "new.invalid"
            assert await asyncio.wait_for(analyze(), 5) == "new.invalid"
        finally:
            release.set()
            assert await old == ["old.invalid", "old.invalid"]
        assert await analyze() == "new.invalid"
        assert len(observed) == 4
        assert observed[-2:] == [("asr", "new.invalid", 24), ("vision", "new.invalid", 26)]
        await scene.admin("config set vision.enabled true")
        await scene.admin("config set asr.enabled true")
        for values in (
            {"enabled": False},
            {"base_url": "https://new.invalid", "model": "x", "api_key_env": "UNSET"},
        ):
            audio.activate_connection(ASRConnection(**values), "")
            media.activate_connection(VisionConnection(**values), "")
            assert audio._provider is None and media.provider._separate is None
        audio.activate_connection(None, "")
        media.activate_connection(None, "")
        assert audio.health()["enabled"] and media.provider._separate is not None
    assert all(client.is_closed for client in clients)
    record("connections", observed)


async def test_hot_frame_limits_and_analysis_cache(database, tmp_path, monkeypatch):
    """Check per-GIF limits above/below the startup value and the per-turn cap.
    Thinking-only changes must not reuse a cached response with a different wire payload.
    """
    sent = []
    original = httpx.AsyncClient.send

    async def send(client, request, **kwargs):
        if request.url.host != "vision.invalid":
            return await original(client, request, **kwargs)
        body = json.loads(request.content)
        frames = [item for item in body["messages"][-1]["content"] if item["type"] == "image_url"]
        sent.append((len(frames), body["enable_thinking"]))
        answer = {"items": [{"index": 1, "description": "dots"}], "overall_description": "dots"}
        return httpx.Response(
            200, json={"choices": [{"message": {"content": json.dumps(answer)}}]}, request=request
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    async with ManageScene(
        database,
        tmp_path,
        overrides={
            "vision_enabled": True,
            "vision_base_url": "https://vision.invalid",
            "vision_api_key": "synthetic",
            "vision_gif_max_frames": 4,
        },
    ) as scene:
        frames = [Image.new("RGB", (24, 24), (i * 20, 10, 0)) for i in range(10)]
        encoded = io.BytesIO()
        frames[0].save(encoded, format="GIF", save_all=True, append_images=frames[1:])
        data = encoded.getvalue()
        message = replace(
            normalize_event(scene.event("看图")),
            attachments=(
                MessageAttachment(
                    AttachmentKind.IMAGE, "gif", file="base64://" + base64.b64encode(data).decode()
                ),
            ),
        )
        counts = []
        for edit in (
            "gif_max_frames 9",
            "thinking_enabled false",
            "max_frames_per_turn 3",
            "gif_max_frames 2",
        ):
            await scene.admin("config set vision." + edit)
            runtime = (await scene.app.runtime_config.snapshot()).vision
            workspace = await scene.app.workspace_service.visual_inspector(
                None,
                "看图",
                runtime=runtime,
                file_metadata={"version": hashlib.sha256(data).hexdigest()},
                data=data,
            )
            counts.append(len(workspace.images))
            await scene.app.media.vision.analyze(
                message,
                question="",
                runtime=runtime,
                gateway=None,
                source_event_id=None,
                conversation_key="media-frames",
            )
        assert sent == [(9, True), (9, False), (3, False), (2, False)]
        assert counts == [9, 9, 3, 2]
        record("frames", {"vision": sent, "workspace": counts})


async def test_archive_integrity_is_independent_of_dispatch_budget(database, tmp_path):
    """A raised limit must allow archiving, a later downgrade must not corrupt old receipts."""
    async with ManageScene(
        database, tmp_path, overrides={"vision_max_frames_per_turn": 1}
    ) as scene:
        await scene.say("这轮允许两帧", ["config set vision.max_frames_per_turn 2"])
        app = scene.app
        assert (await app.runtime_config.snapshot()).vision.max_frames_per_turn == 2
        async with database.read_session() as session:
            conv = await session.scalar(
                select(CanonicalConversationModel).where(
                    CanonicalConversationModel.person_id == scene.owner
                )
            )
            access = ArtifactAccess(conv.id, conv.generation, scene.owner)
        clip = io.BytesIO()
        Image.new("RGB", (10, 10)).save(clip, format="PNG")
        image = ChatImage(
            "data:image/png;base64," + base64.b64encode(clip.getvalue()).decode(), source="tool"
        )
        handle = await app.tool_artifacts.write_media_artifact(
            provider_id="core",
            tool_name="view_file",
            images=(image, image),
            access=access,
        )
        await scene.admin("config unset vision.max_frames_per_turn")
        assert (await app.runtime_config.snapshot()).vision.max_frames_per_turn == 1
        result = await app.tool_artifacts.read(handle, operation="image", access=access)
        assert [item.data_url for item in result.images] == [image.data_url, image.data_url]
        record("archive", {"dispatch_frames": 1, "archived_frames": len(result.images)})


@pytest.mark.parametrize("budget,lower_limit", [(6144, True), (40000, False)])
async def test_admitted_vision_uses_one_configuration(database, tmp_path, budget, lower_limit):
    """A provider cannot silently re-cap a valid thinking budget. Downloads already
    admitted must finish against the same size limit, provider, and encoder.
    """
    started, release = asyncio.Event(), asyncio.Event()
    data = io.BytesIO()
    Image.new("RGB", (64, 64)).save(data, format="PNG")

    class Gateway:
        async def resolve_media_file(self, file, kind, *, max_download_bytes):
            started.set()
            await release.wait()
            return PlatformMediaFile(content=data.getvalue(), content_type="image/png")

    async with ManageScene(
        database,
        tmp_path,
        overrides={
            "vision_enabled": True,
            "vision_provider": "fake",
            "vision_model": "first",
            "vision_api_key": "fixture",
            "vision_base_url": "https://vision.invalid",
        },
    ) as scene:
        await scene.admin(f"config set vision.thinking_budget {budget}")
        vision = scene.app.media.vision
        provider = scene.app.media.provider._separate
        message = replace(
            normalize_event(scene.event("看图")),
            attachments=(MessageAttachment(AttachmentKind.IMAGE, "file", file="fixture.png"),),
        )

        async def analyze():
            return await vision.analyze(
                message,
                question="",
                runtime=(await scene.app.runtime_config.snapshot()).vision,
                gateway=Gateway(),
                source_event_id=None,
                conversation_key="test-media",
            )

        task = asyncio.create_task(analyze())
        try:
            await asyncio.wait_for(started.wait(), 5)
            await scene.admin("config set vision.model second")
            await scene.admin("config set vision.max_dimension 32")
            if lower_limit:
                await scene.admin("config set vision.max_download_bytes 10")
        finally:
            release.set()
        result = await task
        assert result.model == "first"
        assert provider.request_options[0].thinking_budget == budget
        assert provider.requests[0][0][0].frames[0].width == 64
        if lower_limit:
            with pytest.raises(VisionProcessingError) as failure:
                await analyze()
            assert failure.value.code == "too_large"
        else:
            assert (await analyze()).model == "second"
        record(
            f"admission-{budget}",
            {"model": result.model, "budget": budget, "next_model": vision.model_name},
        )


async def test_invalid_legacy_vision_provider_cannot_poison_connection_removal(database, tmp_path):
    """A valid independent connection can mask an unsupported legacy provider.
    Enabling that fallback must fail before persistence or a later connection deletion.
    """
    extra = '[vision]\nmodel="explicit"\nbase_url="https://explicit.invalid"\n'
    async with ManageScene(
        database,
        tmp_path,
        extra=extra,
        overrides={
            "vision_enabled": False,
            "vision_provider": "unsupported",
            "vision_model": "legacy",
            "vision_base_url": "https://legacy.invalid",
            "vision_api_key": "synthetic",
        },
    ) as scene:
        app = scene.app
        assert app.media.provider.model_name == "explicit"
        await scene.say("启用默认识图服务", ["config set vision.enabled true"])
        assert not app.settings.vision_enabled
        assert not (await app.runtime_config.get_effective("vision.enabled")).value
        assert app.media.provider.model_name == "explicit"
        await scene.admin("model connection delete vision")
        assert app.media.provider._separate is None
        assert app.model_profiles.vision is None
        record(
            "invalid-vision-provider",
            {
                "enabled": app.settings.vision_enabled,
                "fallback_configured": app.media.provider._separate is not None,
            },
        )


async def test_legacy_unknown_provider_can_keep_an_explicit_vision_connection(database, tmp_path):
    """A valid independent connection must still start on old deployments.
    Removing it must not publish an unusable fallback or leave the document half switched.
    """
    extra = '[vision]\nmodel="explicit"\nbase_url="https://explicit.invalid"\n'
    async with ManageScene(
        database,
        tmp_path,
        extra=extra,
        overrides={
            "vision_enabled": True,
            "vision_provider": "unsupported",
            "vision_model": "legacy",
            "vision_base_url": "https://legacy.invalid",
            "vision_api_key": "synthetic",
        },
    ) as scene:
        app = scene.app
        assert app.media.provider.model_name == "explicit"
        before = scene.profiles.read_bytes()
        await scene.admin("model connection delete vision")
        assert scene.profiles.read_bytes() == before
        assert app.model_profiles.vision.model == "explicit"
        assert app.media.provider.model_name == "explicit"
        await scene.admin("config set vision.enabled false")
        await scene.admin("model connection delete vision")
        assert app.media.provider._separate is None
        assert app.model_profiles.vision is None
        record(
            "legacy-vision-provider",
            {
                "loaded": "explicit",
                "invalid_fallback_saved": False,
                "removed_after_disable": app.model_profiles.vision is None,
            },
        )
