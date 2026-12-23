"""E2E: a main model that takes video watches the recording itself, sound included.

Yuki cut every video into at most sixteen stills, so nobody heard it and anything between
two stills was lost, also with models that watch videos natively.

The real application container, tool entry, model executor, adapters and ffmpeg over a
loopback vendor that knows one key.

Failure cases, written before the change:
  N1  a model that takes video still gets stills;
  N2  the recording goes out in a form the vendor's documentation does not accept;
  N3  a vendor that refuses the recording leaves the video unseen, instead of stills;
  N4  a recording another codec made, or larger than vendors take, is sent as it is or
      given up;
  N5  a model without the ability is sent the recording;
  N6  the extra request is missing from the usage records;
  N7  a recording uploaded for one question stays at the vendor, also when it failed;
  N8  setup declares the ability for a model that refuses video or silently ignores it, or
      tries it on a model that does not even read pictures;
  N9  a recording longer than the configured limit is paid for;
  N10 an empty answer is passed on as what the video shows;
  N11 pictures wait until a long recording has been watched;
  N12 a refused request leaves the whole recording in the execution traces;
  N13 a video attached to a chat message still becomes stills, or its answer is given
      although the message was taken away while the model watched;
  N14 watching inside a Work is missing from that Work's request count.

Facts go to ``test-results/native-video/<case>.json`` without ports, IDs or timings.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import shutil
import sqlite3
import subprocess
import threading
import tomllib
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from sqlalchemy import make_url
from tests.conftest import make_settings
from tests.support.event_seed import seed_scoped_event
from tests.support.one_api_vendor import OneApiVendor, chat_answer, refusal
from tests.support.social_identity_cases import social_env

from yuki.container import ApplicationContainer
from yuki.deployment_setup.desktop import DesktopConfiguration, configure
from yuki.deployment_setup.service import SetupPaths
from yuki.domain.conversations import ConversationScope, ScopeType
from yuki.domain.messages import InboundMessage, SenderIdentity
from yuki.model_runtime.dispatch_guard import model_dispatch_guard
from yuki.model_runtime.models import ModelTask
from yuki.runtime.work_activation import current_work_control

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="needs ffmpeg"
)
ROOT = Path(__file__).resolve().parents[2]
RESULTS = ROOT / "test-results" / "native-video"
KEY = "video-key-synthetic"
ANSWER = "0 到 2 秒是红色，之后是蓝色，全程有蜂鸣声"


def _save(case: str, facts: dict[str, Any]) -> None:
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / f"{case}.json").write_text(
        json.dumps(facts, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def _clip(path: Path, *encoding: str, seconds: int = 4, source: str = "testsrc") -> bytes:
    picture = f"{source}=s=320x240:r=10:d={seconds}"
    subprocess.run(
        [
            *("ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "lavfi", "-i", picture),
            *("-f", "lavfi", "-i", f"sine=frequency=880:duration={seconds}", "-shortest"),
            *(encoding or ("-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac")),
            str(path),
        ],
        check=True,
    )
    return path.read_bytes()


def _probe(data: bytes, path: Path) -> dict[str, Any]:
    path.write_bytes(data)
    output = subprocess.run(
        [
            *("ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name"),
            *("-show_entries", "format=duration", "-of", "json", str(path)),
        ],
        check=True,
        capture_output=True,
    ).stdout
    facts = json.loads(output)
    return {
        "codecs": {item["codec_type"]: item["codec_name"] for item in facts["streams"]},
        "seconds": round(float(facts["format"]["duration"])),
    }


def _sent_video(body: Any) -> str:
    """The first video data URL anywhere in a request, whatever the protocol names it."""
    if isinstance(body, dict):
        media_type = body.get("mimeType") or body.get("media_type") or ""
        if media_type.startswith("video/"):
            return f"data:{media_type};base64,{body['data']}"
        body = list(body.values())
    if isinstance(body, list):
        return next((found for item in body if (found := _sent_video(item))), "")
    return body if isinstance(body, str) and body.startswith("data:video/") else ""


PROTOCOLS = {
    "chat_completions": ("openai_compatible", "/v1"),
    "gemini": ("gemini", "/v1beta"),
    "anthropic_messages": ("minimax", "/v1"),
    "responses": ("openrouter", "/v1"),
}


def _answers(text: str) -> dict[str, Any]:
    return {
        "/chat/completions": lambda _body: chat_answer(text),
        ":generateContent": lambda _body: (
            200,
            {
                "responseId": "r",
                "candidates": [
                    {
                        "finishReason": "STOP",
                        "content": {"role": "model", "parts": [{"text": text}]},
                    }
                ],
                "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
            },
        ),
        "/messages": lambda _body: (
            200,
            {
                "id": "r",
                "type": "message",
                "role": "assistant",
                "stop_reason": "end_turn",
                "content": [{"type": "text", "text": text}],
                "usage": {"input_tokens": 10, "output_tokens": 5},
            },
        ),
        "/responses": lambda _body: (200, _response(text)),
    }


def _response(text: str, *before: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "r",
        "status": "completed",
        "output": [
            *before,
            {
                "type": "message",
                "id": "m",
                "role": "assistant",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            },
        ],
        "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
    }


def _app(
    database: Any,
    tmp_path: Path,
    monkeypatch: Any,
    *,
    base_url: str,
    provider: str = "openai_compatible",
    protocol: str = "chat_completions",
    video: bool = True,
    **settings: Any,
) -> ApplicationContainer:
    capabilities = ["tools", "structured_output", "image_input", *(["video_input"] * video)]
    profiles = tmp_path / "models.toml"
    profiles.write_text(
        f'schema_version = 3\n[profiles.main]\nprovider = "{provider}"\n'
        f'protocol = "{protocol}"\nmodel = "vendor-model"\nbase_url = "{base_url}"\n'
        'api_key_env = "YUKI_TEST_MAIN_KEY"\ntimeout_seconds = 20\nmax_retries = 0\n'
        "default_temperature = 0.7\ndefault_max_output_tokens = 2048\n"
        f"capabilities = {json.dumps(capabilities)}\n[routes]\n"
        + "".join(f'{task.value} = "main"\n' for task in ModelTask),
        encoding="utf-8",
    )
    monkeypatch.setenv("YUKI_TEST_MAIN_KEY", KEY)
    return ApplicationContainer(
        make_settings(
            database.url,
            model_profiles_file=profiles,
            plugin_system_enabled=False,
            plugin_directory=tmp_path / "plugins",
            workspace_directory=tmp_path / "artifacts",
            conversation_media_cache_directory=tmp_path / "conversation-media",
            social_transfer_directory=tmp_path / "transfer",
            semantic_participation_state_path=tmp_path / "participation.sqlite3",
            memory_embedding_enabled=False,
            memory_embedding_worker_enabled=False,
            memory_self_reflection_enabled=False,
            memory_dream_enabled=False,
            memory_maintenance_enabled=False,
            conversation_proactive_wakeup_enabled=False,
            conversation_autonomous_enabled=False,
            vision_enabled=False,
            **settings,
        ),
        database=database,
    )


async def _view(app: ApplicationContainer, data: bytes, name: str = "a.mp4") -> dict[str, Any]:
    """What ``view_file`` returns for a file in Yuki's environment, and the stills with it."""
    digest = hashlib.sha256(data).hexdigest()
    vision = (await app.runtime_config.snapshot()).vision
    viewed = await app.workspace_service.visual_inspector(
        None,
        "画面和声音是什么",
        runtime=vision,
        file_metadata={"path": f"/workspace/{name}", "version": digest, "sha256": digest},
        data=data,
    )
    return {
        "mode": viewed["mode"],
        "answer": viewed.get("answer"),
        "stills": len(viewed.images),
    }


def _left_on_disk(tmp_path: Path, clip: bytes) -> list[str]:
    """Files holding the recording as text: databases, traces and archives of the instance."""
    encoded = base64.b64encode(clip)[600:680]
    return sorted(
        path.name for path in tmp_path.rglob("*") if path.is_file() and encoded in path.read_bytes()
    )


async def _closed(app: ApplicationContainer, database: Any) -> list[list[Any]]:
    await app.model_invocations.writer.close()
    await asyncio.wait_for(app.close(), 5)
    with sqlite3.connect(str(make_url(database.url).database)) as saved:
        rows = saved.execute("SELECT task, profile_id, success FROM model_invocations").fetchall()
    return [[row[0], row[1], bool(row[2])] for row in rows]


@pytest.mark.parametrize("protocol", list(PROTOCOLS))
async def test_the_model_watches_the_recording(protocol, database, tmp_path, monkeypatch):
    clip = _clip(tmp_path / "clip.mp4")
    provider, path = PROTOCOLS[protocol]
    with OneApiVendor(_answers(ANSWER)) as vendor:
        app = _app(
            database,
            tmp_path,
            monkeypatch,
            base_url=vendor.origin + path,
            provider=provider,
            protocol=protocol,
        )
        await app.model_invocations.writer.start()
        facts = await _view(app, clip)
        facts["recorded"] = await _closed(app, database)
    (sent,) = vendor.requests
    body = sent["body"]
    facts["original_bytes"] = _sent_video(body) == (
        "data:video/mp4;base64," + base64.b64encode(clip).decode()
    )
    facts["path"], facts["tools"] = sent["path"], body.get("tools")
    turn = (body.get("contents") or body.get("messages") or body.get("input"))[-1]
    part = next(item for item in turn.get("parts") or turn["content"] if _sent_video(item))
    facts["part"] = {
        key: value if isinstance(value, str) and len(value) < 40 else "…"
        for key, value in part.items()
    }
    _save(f"watch-{protocol}", facts)
    assert (facts["mode"], facts["answer"], facts["stills"]) == ("video", ANSWER, 0), facts  # N1
    assert facts["original_bytes"] and not facts["tools"], facts  # N2: small H.264 stays as it is
    assert (
        facts["part"]
        == {  # N2: each vendor's documented part
            "chat_completions": {"type": "video_url", "video_url": "…"},
            "gemini": {"inlineData": "…"},
            "anthropic_messages": {"type": "video", "source": "…"},
            "responses": {"type": "input_video", "video_url": "…"},
        }[protocol]
    ), facts
    assert facts["recorded"] == [["chat_agent", "main", True]], facts  # N6


@pytest.mark.parametrize("case", ["answered", "refused"])
async def test_openai_reads_an_uploaded_recording_once(case, database, tmp_path, monkeypatch):
    """OpenAI has no inline video: GPT-6.3 Astra reads a file with its own ``video_read``."""
    clip = _clip(tmp_path / "clip.mp4")
    read = {
        "type": "video_read_call",
        "id": "vrc",
        "call_id": "c",
        "execution": "server",
        "status": "completed",
    }
    result = {"type": "video_read_call_output", "call_id": "c", "execution": "server"}
    with OneApiVendor(
        {
            "/files": lambda _body: (200, {"id": "file-one", "object": "file"}),
            "/responses": lambda _body: (
                (200, _response(ANSWER, read, result))
                if case == "answered"
                else refusal(400, "Unsupported tool type: video_read")
            ),
        }
    ) as vendor:
        app = _app(
            database,
            tmp_path,
            monkeypatch,
            base_url=vendor.base_url,
            provider="openai",
            protocol="responses",
        )
        await app.model_invocations.writer.start()
        facts = await _view(app, clip)
        await _closed(app, database)
    facts["requests"] = [[item["method"], item["path"]] for item in vendor.requests]
    upload, asked, _removed = vendor.requests
    form = upload["body"]["multipart"]
    facts["upload"] = {
        "whole_file": clip.decode("latin-1") in form,
        "purpose": "user_data" in form,
        "expires": "expires_after" in form,
    }
    facts["tools"] = asked["body"]["tools"]
    facts["parts"] = asked["body"]["input"][-1]["content"]
    _save(f"openai-{case}", facts)
    assert facts["requests"] == [  # N7
        ["POST", "/v1/files"],
        ["POST", "/v1/responses"],
        ["DELETE", "/v1/files/file-one"],
    ], facts
    assert all(facts["upload"].values()), facts
    assert facts["tools"] == [{"type": "video_read", "execution": "server"}], facts  # N2
    assert {
        "type": "input_video_reference",
        "execution": "server",
        "file_id": "file-one",
    } in facts["parts"], facts
    if case == "answered":
        assert (facts["mode"], facts["answer"], facts["stills"]) == ("video", ANSWER, 0), facts
    else:
        assert facts["mode"] == "video_frames" and facts["stills"] > 0, facts  # N3


async def test_a_stopped_task_leaves_no_recording_at_openai(database, tmp_path, monkeypatch):
    clip = _clip(tmp_path / "clip.mp4")
    asked, answer = threading.Event(), threading.Event()

    def slow(_body: dict[str, Any]) -> Any:
        asked.set()
        answer.wait(10)
        return 200, _response(ANSWER)

    async def allowed() -> None:
        if asked.is_set():
            raise RuntimeError("the task was stopped")

    with OneApiVendor(
        {"/files": lambda _body: (200, {"id": "file-one"}), "/responses": slow}
    ) as vendor:
        app = _app(
            database,
            tmp_path,
            monkeypatch,
            base_url=vendor.base_url,
            provider="openai",
            protocol="responses",
        )
        with model_dispatch_guard(allowed):
            watching = asyncio.create_task(_view(app, clip))
        try:
            assert await asyncio.to_thread(asked.wait, 10)
            watching.cancel()
            with pytest.raises(asyncio.CancelledError):
                await watching
        finally:
            answer.set()
        await _closed(app, database)
        requests = [[item["method"], item["path"]] for item in vendor.requests]
    _save("openai-stopped", {"requests": requests})
    assert ["DELETE", "/v1/files/file-one"] in requests, requests  # N7


@pytest.mark.parametrize("case", ["cannot", "refused", "empty", "too_long"])
async def test_stills_remain_when_the_model_does_not_watch(case, database, tmp_path, monkeypatch):
    clip = _clip(tmp_path / "clip.mp4")
    replies = {
        "refused": lambda _body: refusal(400, "video input is not supported"),
        "empty": lambda _body: chat_answer("  "),
    }
    with OneApiVendor(
        {"/chat/completions": replies.get(case, lambda _body: chat_answer(ANSWER))}
    ) as vendor:
        app = _app(
            database,
            tmp_path,
            monkeypatch,
            base_url=vendor.base_url,
            video=case != "cannot",
            vision_video_max_duration_seconds=2 if case == "too_long" else 600,
        )
        try:
            facts = await _view(app, clip)
        except Exception as exc:
            facts = {"error": str(exc).partition(":")[0]}
        await _closed(app, database)
    facts["asked"] = [bool(_sent_video(item["body"])) for item in vendor.requests]
    facts["left_on_disk"] = _left_on_disk(tmp_path, clip)
    _save(f"stills-{case}", facts)
    assert not facts.pop("left_on_disk"), facts  # N12
    if case == "too_long":
        assert facts == {"error": "video_limit", "asked": []}, facts  # N9
        return
    assert facts["mode"] == "video_frames" and facts["stills"] > 0, facts  # N3, N10
    assert facts["asked"] == ([] if case == "cannot" else [True]), facts  # N5, N3


@pytest.mark.parametrize("case", ["watched", "taken_away"])
async def test_a_video_attached_to_a_message(case, database, tmp_path, monkeypatch):
    clip = _clip(tmp_path / "clip.mp4")
    env = await social_env(database, tmp_path)
    segment = {
        "type": "video",
        "data": {
            "file": "base64://" + base64.b64encode(clip).decode(),
            "name": "clip.mp4",
        },
    }
    event = (
        await seed_scoped_event(
            env.service.writer,
            scope=ConversationScope.group("80001", "20001"),
            origin_key="video-original",
            sender_user_id="10001",
            direction="inbound",
            content="",
            segments=(segment,),
        )
    ).event
    message = InboundMessage(
        "video-original",
        "video-original",
        "message",
        ScopeType.GROUP,
        SenderIdentity("10001"),
        text="",
        group_id="20001",
        bot_user_id="80001",
        source_event_id=event.id,
        conversation_id=event.canonical_conversation_id,
        segments=(segment,),
    )

    def reply(_body: dict[str, Any]) -> Any:
        if case == "taken_away":
            with sqlite3.connect(str(make_url(database.url).database), timeout=10) as other:
                other.execute(
                    "UPDATE chat_events SET suppression_status = 'duplicate', "
                    "utterance_fingerprint = 'x' WHERE id = ?",
                    (event.id,),
                )
        return chat_answer(ANSWER)

    with OneApiVendor({"/chat/completions": reply}) as vendor:
        app = _app(database, tmp_path, monkeypatch, base_url=vendor.base_url)
        media = app.conversation_media
        prepared = media.prepare_message(message, None, source_segments=event.segments)
        await media._cache_event(event.id, None, prepared)
        control = _CountingWork()
        token = current_work_control.set(control)  # type: ignore[arg-type]
        try:
            result = await app.workspace_service.execute(
                "view_file",
                {"event_id": event.id, "attachment": 0, "question": "画面和声音是什么"},
                request_id="view",
            )
            facts = {"mode": result["mode"], "answer": result.get("answer")}
        except Exception as exc:
            facts = {"error": str(exc)}
        finally:
            current_work_control.reset(token)
        await _closed(app, database)
    facts["videos_sent"] = sum(bool(_sent_video(item["body"])) for item in vendor.requests)
    facts["counted_in_work"] = control.auxiliary
    _save(f"attached-{case}", facts)
    assert facts["videos_sent"] == facts["counted_in_work"] == 1, facts  # N13, N14
    if case == "watched":
        assert (facts["mode"], facts["answer"]) == ("video", ANSWER), facts  # N13
    else:
        assert facts.get("error") == "attachment_not_found", facts  # N13


class _CountingWork:
    """The two calls a paid request inside a Work makes on its owner."""

    def __init__(self) -> None:
        self.current = {"id": "w"}
        self.auxiliary = 0

    async def validate(self) -> None:
        return None

    async def reserve_request(self, *, auxiliary: bool = False) -> None:
        self.auxiliary += auxiliary


@pytest.mark.parametrize("case", ["webm", "mpeg4", "large"])
async def test_a_recording_vendors_do_not_take_is_converted(case, database, tmp_path, monkeypatch):
    encodings: dict[str, tuple[str, ...]] = {
        "webm": ("-c:v", "libvpx", "-c:a", "libvorbis"),
        "mpeg4": ("-c:v", "mpeg4", "-c:a", "aac"),
        "large": ("-c:v", "libx264", "-qp", "0", "-pix_fmt", "yuv420p", "-c:a", "aac"),
    }
    source = "nullsrc" if case == "large" else "testsrc"
    encoding = encodings[case]
    if case == "large":
        encoding = ("-vf", "geq=random(1)*255:128:128", *encoding)
    clip = _clip(
        tmp_path / f"clip.{'webm' if case == 'webm' else 'mp4'}",
        *encoding,
        seconds=8 if case == "large" else 4,
        source=source,
    )
    with OneApiVendor(_answers(ANSWER)) as vendor:
        app = _app(database, tmp_path, monkeypatch, base_url=vendor.base_url)
        facts = await _view(app, clip)
        await _closed(app, database)
    url = _sent_video(vendor.requests[0]["body"])
    facts["was_too_large"] = len(clip) * 4 / 3 > 10_000_000
    facts["fits"] = len(url) < 10_000_000
    facts["sent"] = _probe(base64.b64decode(url.split(",", 1)[1]), tmp_path / "sent.mp4")
    _save(f"converted-{case}", facts)
    assert facts["was_too_large"] == (case == "large"), facts
    assert url.startswith("data:video/mp4;base64,") and facts["fits"], facts  # N4
    assert facts["sent"]["codecs"] == {"video": "h264", "audio": "aac"}, facts
    assert facts["sent"]["seconds"] == (8 if case == "large" else 4), facts
    assert facts["mode"] == "video", facts


async def test_pictures_do_not_wait_for_a_recording(database, tmp_path, monkeypatch):
    clip = _clip(tmp_path / "clip.mp4")
    asked, answer = threading.Event(), threading.Event()

    def slow(_body: dict[str, Any]) -> Any:
        asked.set()
        answer.wait(10)
        return chat_answer(ANSWER)

    picture = io.BytesIO()
    Image.new("RGB", (24, 24), (240, 140, 20)).save(picture, format="PNG")
    with OneApiVendor({"/chat/completions": slow}) as vendor:
        app = _app(database, tmp_path, monkeypatch, base_url=vendor.base_url)
        watching = asyncio.create_task(_view(app, clip))
        try:
            assert await asyncio.to_thread(asked.wait, 10)
            seen = await asyncio.wait_for(_view(app, picture.getvalue(), "a.png"), 5)  # N11
        finally:
            answer.set()
        watched = await watching
        await _closed(app, database)
    _save("no-waiting", {"picture": seen, "video": watched})
    assert seen["mode"] == "image" and watched["mode"] == "video"


@pytest.mark.parametrize("case", ["watches", "refuses", "ignores", "text_only"])
def test_setup_declares_video_only_for_a_model_that_saw_it(case, tmp_path):
    def reply(body: dict[str, Any]) -> Any:
        if _sent_video(body):
            if case == "refuses":
                return refusal(400, "unknown content type")
            # A model that never got the recording may still name some colour.
            return chat_answer("Orange." if case == "watches" else "It looks blue.")
        if case == "text_only" and "data:image/" in json.dumps(body):
            return refusal()
        return chat_answer("OK")

    (tmp_path / "config").mkdir()
    (tmp_path / ".env.example").write_bytes((ROOT / ".env.example").read_bytes())
    (tmp_path / "config/SOUL.md").write_text("Test persona", encoding="utf-8")
    paths = SetupPaths(tmp_path)
    with OneApiVendor({"/chat/completions": reply}) as vendor:
        configure(
            paths,
            DesktopConfiguration(
                protocol="chat_completions",
                provider="openai_compatible",
                base_url=vendor.base_url,
                api_key=KEY,
                model="vendor-model",
            ),
        )
    document = tomllib.loads(paths.model_profiles.read_text(encoding="utf-8"))
    capabilities = document["profiles"]["primary_agent"]["capabilities"]
    facts = {
        "image_input": "image_input" in capabilities,
        "video_input": "video_input" in capabilities,
        "videos_sent": sum(bool(_sent_video(item["body"])) for item in vendor.requests),
        "largest_video": max(len(_sent_video(item["body"])) for item in vendor.requests),
    }
    _save(f"setup-{case}", facts)
    assert facts["video_input"] == (case == "watches"), facts  # N8
    assert facts["videos_sent"] == (0 if case == "text_only" else 1), facts  # N8
    assert facts["largest_video"] < 10_000, facts
