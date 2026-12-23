"""Local MP4/MOV and WebM recordings as one clip or as stills; no URL reaches the decoder."""

from __future__ import annotations

import asyncio
import base64
import json
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from yuki.domain.messages import ChatImage
from yuki.media.io import media_directory, media_io
from yuki.services.media_process import MediaProcessError, run_media_process
from yuki.services.vision_service import VisionProcessingError
from yuki.vision.models import DownloadedMedia


def is_video_header(header: bytes) -> bool:
    return header[4:8] == b"ftyp" or header.startswith(b"\x1aE\xdf\xa3")


async def _run(*args: str, env: dict[str, str] | None = None, timeout_seconds: float = 15) -> bytes:
    try:
        return await run_media_process(*args, env=env, timeout_seconds=timeout_seconds)
    except MediaProcessError as exc:
        raise VisionProcessingError("invalid_video", "视频无法解析") from exc


# Every read of a recording: a bounded decoder that opens nothing but this file.
_LOCAL_INPUT = (
    *("-max_alloc", "33554432", "-protocol_whitelist", "file"),
    *("-format_whitelist", "mov,matroska,webm"),
)


@dataclass(frozen=True, slots=True)
class _Recording:
    path: Path
    duration: float
    # Audio can extend past the last video frame. Seeking against the
    # container duration then succeeds with no image output at EOF.
    picture_duration: float
    frame_rate: float
    codecs: frozenset[str]
    brand: str


@asynccontextmanager
async def _recording(
    media: DownloadedMedia | Path, max_duration_seconds: int
) -> AsyncIterator[tuple[_Recording, Path]]:
    """The recording's facts within the configured limits, and a directory for its results."""
    async with media_directory("yuki-video-") as directory:
        if isinstance(media, Path):
            path = media  # Caller owns this temporary download, never a model-supplied path.
        else:
            path = directory / "input.mp4"
            await media_io(path.write_bytes, media.content)
        metadata = json.loads(
            await _run(
                *("ffprobe", "-v", "error", *_LOCAL_INPUT),
                "-show_entries",
                "stream=codec_type,codec_name,width,height,avg_frame_rate,duration"
                ":format=duration:format_tags=major_brand",
                *("-of", "json", str(path)),
            )
        )
        streams = metadata.get("streams", [])
        container = metadata.get("format", {})
        picture = next((item for item in streams if item.get("codec_type") == "video"), None)
        duration = float(container.get("duration", 0))
        if (
            picture is None
            or not math.isfinite(duration)
            or not 0 < duration <= max_duration_seconds
        ):
            raise VisionProcessingError("video_limit", "视频超过配置的时长上限或不包含画面")
        width, height = int(picture.get("width", 0)), int(picture.get("height", 0))
        if min(width, height) <= 0 or max(width, height) > 4096:
            raise VisionProcessingError("video_limit", "视频分辨率超过限制")
        try:
            picture_duration = float(picture.get("duration", duration))
        except (TypeError, ValueError):
            picture_duration = duration
        if not math.isfinite(picture_duration) or picture_duration <= 0:
            picture_duration = duration
        try:
            frame_rate = float(Fraction(picture.get("avg_frame_rate", "0/1")))
        except (ValueError, ZeroDivisionError):
            frame_rate = 0.0
        yield (
            _Recording(
                path=path,
                duration=duration,
                picture_duration=min(duration, picture_duration),
                frame_rate=frame_rate,
                codecs=frozenset(str(item.get("codec_name")) for item in streams),
                brand=str(container.get("tags", {}).get("major_brand", "")).strip(),
            ),
            directory,
        )


async def sample_video(
    media: DownloadedMedia | Path,
    *,
    source: str,
    maximum: int,
    max_duration_seconds: int = 600,
    sample_interval_seconds: int = 5,
) -> tuple[ChatImage, ...]:
    """Adapt sampling to duration and the shared frame budget; never cache files."""
    if maximum <= 0:
        return ()
    if max_duration_seconds <= 0 or sample_interval_seconds <= 0:
        raise ValueError("video sampling settings must be positive")
    async with _recording(media, max_duration_seconds) as (recording, directory):
        duration = recording.picture_duration
        count = min(maximum, max(1, math.ceil(duration / sample_interval_seconds) + 1))
        frame_period = 1 / recording.frame_rate if recording.frame_rate > 0 else 1.0
        last_position = max(0.0, duration - max(frame_period, 0.05))
        frames: list[ChatImage] = []
        for index in range(count):
            # Leave one frame period before EOF (also works for low-FPS clips).
            position = last_position * index / max(1, count - 1)
            output = directory / f"frame-{index}.jpg"
            await _run(
                *("ffmpeg", "-nostdin", "-v", "error", "-threads", "1", *_LOCAL_INPUT),
                *("-ss", str(position), "-i", str(recording.path)),
                *("-map", "0:v:0", "-an", "-sn", "-dn", "-frames:v", "1"),
                "-vf",
                "scale=768:768:force_original_aspect_ratio=decrease:out_range=full,format=yuvj420p",
                *("-threads", "1", "-q:v", "3", "-fs", "2097152", str(output)),
            )
            frames.append(
                ChatImage(
                    data_url=await media_io(_frame_data, output),
                    source=source,
                    video_timestamp_seconds=position,
                )
            )
        return tuple(frames)


# Qwen takes a video of up to 10 MB as Base64, the least of the vendors that take one inline.
MAX_CLIP_BYTES = 7_400_000
_UNDERSTOOD_CODECS = frozenset({"h264", "aac", "mp3"})
_LEAST_PICTURE_BITRATE = 48_000


async def video_clip(
    media: DownloadedMedia | Path, *, max_duration_seconds: int, encoder: asyncio.Semaphore
) -> bytes:
    """The whole recording as an MP4 every video model takes, sound included.

    A small H.264 file stays byte for byte what it was. Anything else is encoded once, at
    the picture size and rate that its length leaves room for; models look at a few frames
    a second at most.
    """
    async with _recording(media, max_duration_seconds) as (recording, directory):
        size = (await media_io(recording.path.stat)).st_size
        # QuickTime's own container is no MP4 to every vendor.
        if (
            size <= MAX_CLIP_BYTES
            and recording.codecs <= _UNDERSTOOD_CODECS
            and recording.brand not in {"", "qt"}
        ):
            return await media_io(recording.path.read_bytes)
        room = int(MAX_CLIP_BYTES * 8 * 0.9 / recording.duration)
        sound = 32_000 if room < 400_000 else 64_000
        bitrate = min(2_000_000, max(_LEAST_PICTURE_BITRATE, room - sound))
        side, rate = (640, 5)
        if bitrate >= 250_000:
            side, rate = (1280 if bitrate >= 800_000 else 854, 10)
        slower = "" if 0 < recording.frame_rate < rate else f"fps={rate},"
        output = directory / "clip.mp4"
        async with encoder:
            await _run(
                *("ffmpeg", "-nostdin", "-v", "error", "-threads", "2", *_LOCAL_INPUT),
                *("-i", str(recording.path), "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn"),
                "-vf",
                f"{slower}scale='min({side},iw)':'min({side},ih)'"
                ":force_original_aspect_ratio=decrease:force_divisible_by=2,format=yuv420p",
                *("-c:v", "libx264", "-preset", "veryfast", "-threads", "2"),
                *("-b:v", str(bitrate), "-maxrate", str(bitrate), "-bufsize", str(bitrate * 2)),
                *("-c:a", "aac", "-ac", "1", "-b:a", str(sound), "-movflags", "+faststart"),
                str(output),
                # A machine that encodes slower than the recording plays gives stills instead.
                timeout_seconds=30 + recording.duration,
            )
        if (await media_io(output.stat)).st_size > MAX_CLIP_BYTES:
            raise VisionProcessingError("prepared_too_large", "视频压缩后仍超过模型的接收上限")
        return await media_io(output.read_bytes)


def _frame_data(output: Path) -> str:
    if not output.is_file() or not 0 < output.stat().st_size <= 2097152:
        raise VisionProcessingError("invalid_video", "视频抽帧失败")
    return "data:image/jpeg;base64," + base64.b64encode(output.read_bytes()).decode()
