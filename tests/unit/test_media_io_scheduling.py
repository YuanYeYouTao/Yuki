"""Slow media files must yield the shared loop; no latency threshold is tested."""

import asyncio
import base64
import hashlib
import io
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from yuki.asr import audio
from yuki.media import io as media_io_module
from yuki.services import video_frames
from yuki.services.image_preprocessor import ImagePreprocessor
from yuki.vision.models import DownloadedMedia
from yuki.workspace.inspect import WorkspaceInspector
from yuki.workspace.store import WorkspaceStore


@pytest.fixture
def local_decoder(monkeypatch):
    commands = []
    write = Path.write_bytes
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "blue").save(buffer, "JPEG")
    jpeg = buffer.getvalue()
    decoded_audio = b"locally decoded original audio"

    async def run_audio(*args):
        commands.append(args)
        await asyncio.sleep(0)
        if args[0] == "ffprobe":
            return b'{"streams":[{"codec_type":"audio"}],"format":{"duration":"1"}}'
        write(Path(args[-1]), decoded_audio)
        return b""

    async def run_video(*args, **kwargs):
        commands.append(args)
        await asyncio.sleep(0)
        if args[0] == "ffprobe":
            return json.dumps(
                {
                    "streams": [
                        {"codec_type": "video", "width": 8, "height": 8, "avg_frame_rate": "1/1"}
                    ],
                    "format": {"duration": "1"},
                }
            ).encode()
        write(Path(args[-1]), jpeg)
        return b""

    monkeypatch.setattr(audio, "_run", run_audio)
    monkeypatch.setattr(video_frames, "_run", run_video)

    async def decode(kind):
        if kind == "asr":
            result = await audio.prepare_audio(b"original admitted audio", max_duration_seconds=30)
            assert result == decoded_audio
        else:
            original = b"original admitted local video"
            result = await video_frames.sample_video(
                DownloadedMedia(
                    content=original,
                    content_type="video/mp4",
                    content_hash=hashlib.sha256(original).hexdigest(),
                    byte_size=len(original),
                ),
                source="current",
                maximum=1,
            )
            assert len(result) == 1
            assert base64.b64decode(result[0].data_url.split(",", 1)[1]) == jpeg
            assert result[0].source == "current"

    return SimpleNamespace(decode=decode, commands=commands)


@pytest.mark.parametrize("kind", ["asr", "video"])
async def test_local_media_decoding_preserves_original_output_and_protocol(local_decoder, kind):
    await local_decoder.decode(kind)
    assert [args[0] for args in local_decoder.commands] == ["ffprobe", "ffmpeg"]
    for args in local_decoder.commands:
        assert args[args.index("-protocol_whitelist") + 1] == "file"
        assert Path(args[-1]).is_absolute()


async def test_workspace_video_uses_the_decoder_original_and_frame_owner(tmp_path, local_decoder):
    content = b"\x00\x00\x00\x18ftypmp42" + b"original workspace video"
    version = hashlib.sha256(content).hexdigest()
    inspector = WorkspaceInspector(WorkspaceStore(tmp_path / "artifacts"), ImagePreprocessor())
    result = await inspector(
        None,
        "View the selected video.",
        file_metadata={"path": "/workspace/original.mp4", "version": version},
        data=content,
    )
    original = Path(local_decoder.commands[0][-1])
    frame = Path(local_decoder.commands[1][-1])
    assert original.parent == frame.parent
    assert not original.parent.exists()
    assert result["mode"] == "video_frames" and result["sha256"] == version
    assert len(result.images) == result["sampled_frames"] == 2
    assert [image.video_timestamp_seconds for image in result.images] == [0, 0]
    for image in result.images:
        assert image.source == "workspace"
        assert image.workspace_path == "/workspace/original.mp4"
        assert image.version == version


@pytest.mark.parametrize(
    ("kind", "method", "filename"),
    [
        ("asr", "write_bytes", "input.audio"),
        ("asr", "read_bytes", "output.mp3"),
        ("video", "read_bytes", "frame-0.jpg"),
    ],
    ids=["asr-input-write", "asr-output-read", "video-frame-read"],
)
async def test_blocked_media_file_allows_loop_callback_before_io_finishes(
    monkeypatch, local_decoder, kind, method, filename
):
    loop = asyncio.get_running_loop()
    released = threading.Event()
    loop_progressed = threading.Event()
    observed_order = []
    original = getattr(Path, method)

    def loop_callback():
        loop_progressed.set()
        released.set()

    def blocked_file(path, *args):
        if path.name == filename:
            loop.call_soon_threadsafe(loop_callback)
            # This watchdog only prevents a faulty implementation from deadlocking the
            # test. Passing depends on callback/IO ordering, never elapsed milliseconds.
            watchdog = threading.Timer(5, released.set)
            watchdog.daemon = True
            watchdog.start()
            try:
                released.wait()
                observed_order.append(loop_progressed.is_set())
            finally:
                watchdog.cancel()
        return original(path, *args)

    monkeypatch.setattr(Path, method, blocked_file)
    await local_decoder.decode(kind)
    assert observed_order and all(observed_order)


@pytest.mark.parametrize("blocked_stage", ["directory", "input-write"])
async def test_cancelled_audio_releases_its_directory_after_the_file_owner_finishes(
    monkeypatch, local_decoder, blocked_stage
):
    loop = asyncio.get_running_loop()
    entered, released = asyncio.Event(), threading.Event()
    directories = []
    temporary = media_io_module.TemporaryDirectory
    write = Path.write_bytes

    def hold():
        loop.call_soon_threadsafe(entered.set)
        assert released.wait(5)

    def create(*args, **kwargs):
        directory = temporary(*args, **kwargs)
        directories.append(Path(directory.name))
        if blocked_stage == "directory":
            hold()
        return directory

    def write_input(path, content):
        if path.name == "input.audio":
            hold()
        return write(path, content)

    monkeypatch.setattr(media_io_module, "TemporaryDirectory", create)
    if blocked_stage == "input-write":
        monkeypatch.setattr(Path, "write_bytes", write_input)
    task = asyncio.create_task(local_decoder.decode("asr"))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        task.cancel()
        await asyncio.sleep(0)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert directories and all(path.is_dir() for path in directories)
    finally:
        released.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert all(not path.exists() for path in directories)
    assert not local_decoder.commands
