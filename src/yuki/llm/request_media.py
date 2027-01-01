"""Tool media observations carried by one outgoing request, in each protocol's own shape.

Every dialect replays its stored continuation payload in full (Responses uses
``store: false``), so an observation image once sent stays in every later
request. Replacement rewrites only the outgoing request; the next continuation
derives from what was actually sent, so a replaced image stays replaced.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from typing import Any

from yuki.domain.messages import (
    ChatImage,
    ChatMessage,
    ChatRequest,
    ProviderContinuation,
    prompt_json,
)
from yuki.llm.base import LLMInvalidRequestError

# Claude refuses a request of more than 20 images when any side exceeds 3,000 px,
# and prepared images may be larger than that.
_PROTOCOL_MAX_IMAGES = {"anthropic_messages": 20}

# Chain and original entry, stable when compact cuts a payload back to a delta.
type ObservationKey = tuple[str, int]


@dataclass(frozen=True, slots=True)
class MediaReplay:
    """Translate the current wire positions back to the existing Host journal."""

    positions: Mapping[int, int]
    delta_start: int
    entry: Callable[[int], ChatMessage]


TOOL_MEDIA_OBSERVATION = "[Host 工具媒体观察：call_id="
MEDIA_NOT_CARRIED = (
    "[Host：这条观察的图像未随本次请求发送（较新的图像已用满本次请求的图像帧数或字节上限）；"
    "需要时用上面的 media_artifact_handle 调 read_result 重读，"
    "或用 path／artifact_id／event_id 调 view_file 重看。]"
)


def media_source_withheld(reason: str) -> str:
    return (
        f"[Host：这条观察的来源已变化、删除或当前无法核验（{reason}），原图像不再随请求发送；"
        "它只说明当时看到的内容。需要现在的文件时重新 view_file。]"
    )


class MediaSourceUnavailable(Exception):
    """Selected images whose source no longer validates, each with its sanitized reason.

    Raised before dispatch. The caller may stop carrying a tool observation's
    pixels; it never substitutes current bytes or skips the check.
    """

    def __init__(self, failures: Mapping[ChatImage, str]) -> None:
        super().__init__(",".join(sorted(set(failures.values()))))
        self.failures = dict(failures)
        # Set when an already admitted request (an HTTP retry) failed the check.
        self.after_admission = False


def request_image_limit(protocol: str, configured: int) -> int:
    """The configured frame limit, or the protocol's own where that is lower."""
    return min(configured, _PROTOCOL_MAX_IMAGES.get(protocol, configured))


def tool_media_observation(
    call_id: str, images: tuple[ChatImage, ...], *, prior_format: bool = False
) -> ChatMessage:
    """Use the old rendering only for exact comparison with a restored receipt."""
    field = str if prior_format else prompt_json
    references = dict.fromkeys(
        f"media_artifact_handle={image.tool_handle}"
        if image.tool_handle
        else f"event_id={image.source_event_id}，attachment={image.attachment_index}"
        if image.source_event_id is not None
        else f"artifact_id={image.artifact_id}"
        if image.artifact_id
        else f"path={field(image.workspace_path)}"
        for image in images
        if image.tool_handle
        or image.artifact_id
        or image.workspace_path
        or image.source_event_id is not None
    )
    return ChatMessage(
        role="user",
        content=(
            f"{TOOL_MEDIA_OBSERVATION}{field(call_id)}；"
            + "".join(f"{reference}；" for reference in references)
            + "像素来自 Agent 已选且获准读取的资料，属于工具结果。]"
        ),
        images=images,
    )


def is_tool_media_observation(message: ChatMessage) -> bool:
    text = message.content or ""
    # finalize_initial wraps the private Host blocks of a resumed Work in
    # whitespace. A public message retains its own original leading text.
    if message.chat_span == (0, 0):
        text = text.lstrip()
    return message.role == "user" and text.startswith(TOOL_MEDIA_OBSERVATION)


@dataclass(frozen=True, slots=True)
class RequestImage:
    """One image this request sends; ``observation`` marks replaceable tool media."""

    data_url: str
    observation: bool


@dataclass(frozen=True, slots=True)
class _Group:
    area: str
    index: int
    images: tuple[str, ...]
    observation: bool
    # Appended after the model's last response: no request has carried it yet.
    new: bool

    def key(self, request: ChatRequest, replay: MediaReplay) -> ObservationKey:
        entry = self.index
        if self.area == "payload":
            entry = replay.positions[self.index]
        elif self.area == "items":
            entry += replay.delta_start
        return request.request_chain_id, entry


def _parts_key(protocol: str) -> str:
    return "parts" if protocol == "gemini" else "content"


def _wire_parts(protocol: str, item: dict[str, Any]) -> list[Any] | None:
    if item.get("role") != "user" or (protocol == "responses" and item.get("type") != "message"):
        return None
    parts = item.get(_parts_key(protocol))
    return parts if isinstance(parts, list) else None


_IMAGE_TYPES = {
    "chat_completions": "image_url",
    "responses": "input_image",
    "anthropic_messages": "image",
}


def _is_wire_image(protocol: str, part: Any) -> bool:
    if not isinstance(part, dict):
        return False
    if protocol == "gemini":
        return isinstance(part.get("inlineData"), dict)
    return part.get("type") == _IMAGE_TYPES.get(protocol)


def _wire_image(protocol: str, part: Any) -> str | None:
    """The data URL of an image part this Host's adapter encoded, else None."""
    if not _is_wire_image(protocol, part):
        return None
    if protocol == "chat_completions":
        return str(part["image_url"]["url"])
    if protocol == "responses":
        return str(part["image_url"])
    if protocol == "anthropic_messages":
        source = part["source"]
        return f"data:{source['media_type']};base64,{source['data']}"
    inline = part["inlineData"]
    return f"data:{inline['mimeType']};base64,{inline['data']}"


def _wire_text(protocol: str, part: Any) -> str | None:
    if not isinstance(part, dict):
        return None
    if protocol == "gemini":
        text = part.get("text")
    elif part.get("type") == ("input_text" if protocol == "responses" else "text"):
        text = part.get("text")
    else:
        return None
    return text if isinstance(text, str) else None


def _text_part(protocol: str, text: str) -> dict[str, Any]:
    if protocol == "gemini":
        return {"text": text}
    return {"type": "input_text" if protocol == "responses" else "text", "text": text}


def replay_slots(
    continuation: ProviderContinuation, start: int = 0
) -> Iterator[tuple[int, list[Any]]]:
    """User image slots in uncoalesced wire order. Indexing never copies base64."""
    payload = continuation.payload
    if not isinstance(payload, tuple):
        return
    protocol = continuation.protocol
    for index in range(start, len(payload)):
        item = payload[index]
        parts = _wire_parts(protocol, item) if isinstance(item, dict) else None
        if parts and any(_is_wire_image(protocol, part) for part in parts):
            yield index, parts


def replay_images(
    continuation: ProviderContinuation,
) -> Iterator[tuple[int, str | None, tuple[str, ...]]]:
    protocol = continuation.protocol
    for index, parts in replay_slots(continuation):
        images = tuple(url for part in parts if (url := _wire_image(protocol, part)) is not None)
        yield index, _wire_text(protocol, parts[0]), images


def _groups(request: ChatRequest) -> list[_Group]:
    answered = max(
        (index for index, message in enumerate(request.messages) if message.role == "assistant"),
        default=-1,
    )
    groups = [
        _Group(
            "messages",
            index,
            tuple(image.data_url for image in message.images),
            is_tool_media_observation(message),
            new=request.continuation is None and index > answered,
        )
        for index, message in enumerate(request.messages)
        if message.images
    ]
    continuation = request.continuation
    if continuation is not None:
        groups.extend(
            _Group("payload", index, images, (text or "").startswith(TOOL_MEDIA_OBSERVATION), False)
            for index, text, images in replay_images(continuation)
        )
    groups.extend(
        _Group(
            "items",
            index,
            tuple(image.data_url for image in item.images),
            is_tool_media_observation(item),
            new=True,
        )
        for index, item in enumerate(request.continuation_items)
        if isinstance(item, ChatMessage) and item.images
    )
    return groups


def source_groups(
    request: ChatRequest, replay: MediaReplay
) -> Iterator[tuple[ObservationKey | None, tuple[ChatImage, ...]]]:
    """Resolve the carried occurrences by position, never by a pixel match."""
    for group in _groups(request):
        if group.area == "payload":
            position = replay.positions.get(group.index)
            if position is None:
                raise LLMInvalidRequestError("missing original media source")
            message = replay.entry(position)
            if tuple(image.data_url for image in message.images) != group.images:
                raise LLMInvalidRequestError("missing original media source")
        elif group.area == "messages":
            message = request.messages[group.index]
        else:
            item = request.continuation_items[group.index]
            assert isinstance(item, ChatMessage)
            message = item
        yield group.key(request, replay) if group.observation else None, message.images


def without_wire_media(protocol: str, payload: tuple[object, ...]) -> tuple[list[object], int]:
    """A continuation payload with its image parts elided, and how many there were.

    Capacity counts prepared pixels as media, not as base64 text, wherever
    the dialect replays them.
    """
    count = 0
    elided: list[object] = []
    key = _parts_key(protocol)
    for item in payload:
        parts = item.get(key) if isinstance(item, dict) else None
        if not isinstance(item, dict) or not isinstance(parts, list):
            elided.append(item)
            continue
        media = [_is_wire_image(protocol, part) for part in parts]
        count += sum(media)
        elided.append(
            {
                **item,
                key: [
                    "[prepared media]" if is_media else part
                    for part, is_media in zip(parts, media, strict=True)
                ],
            }
        )
    return elided, count


def request_media(request: ChatRequest) -> tuple[RequestImage, ...]:
    """Every image the request sends, including those replayed from its continuation."""
    return tuple(
        RequestImage(url, group.observation) for group in _groups(request) for url in group.images
    )


def _excess(carried: list[_Group], room: int, byte_room: int) -> list[_Group]:
    """What to cut when the carried observations exceed the room: down to half of it.

    Each cut rewrites the request from that point on and the provider cache starts
    over there, so the requests after one only grow until the room is full again.
    Observations the model has not seen yet are kept as far as the whole room.
    """
    if (
        sum(len(group.images) for group in carried) <= room
        and sum(len(url) for group in carried for url in group.images) <= byte_room
    ):
        return []
    excess = []
    frames = size = 0
    for group in reversed(carried):
        frames += len(group.images)
        size += sum(len(url) for url in group.images)
        share = 1 if group.new else 2
        if frames * share > room or size * share > byte_room:
            excess.append(group)
    return excess


def carry_request_media(
    request: ChatRequest,
    *,
    max_frames: int,
    max_bytes: int,
    replaced: set[ObservationKey],
    withheld: Mapping[ObservationKey, str],
    replay: MediaReplay,
) -> ChatRequest:
    """Replace the oldest tool media observations once they exceed the frame/byte limits.

    Other images are always carried; if they alone exceed the limits the
    admission check still refuses the request.

    ``replaced`` holds the observations cut so far in this activation; this adds
    to it, and a dialect that rebuilds requests from original pixels repeats them.
    ``withheld`` maps occurrences whose source failed validation to
    the reason; those become text first and use none of the limits.
    """
    groups = _groups(request)
    fixed = [url for group in groups if not group.observation for url in group.images]
    room = max_frames - len(fixed)
    byte_room = max_bytes - sum(len(url) for url in fixed)
    notes: dict[tuple[str, int], str] = {}
    carried: list[_Group] = []
    for group in groups:
        if not group.observation:
            continue
        if group.area == "payload" and group.index not in replay.positions:
            notes[(group.area, group.index)] = media_source_withheld("original_source_unavailable")
            continue
        position = group.key(request, replay)
        if position in withheld:
            notes[(group.area, group.index)] = media_source_withheld(withheld[position])
        elif position in replaced:
            notes[(group.area, group.index)] = MEDIA_NOT_CARRIED
        else:
            carried.append(group)
    for group in _excess(carried, room, byte_room):
        notes[(group.area, group.index)] = MEDIA_NOT_CARRIED
        replaced.add(group.key(request, replay))
    if not notes:
        return request

    def text_only(message: ChatMessage, note: str) -> ChatMessage:
        return replace(message, content=f"{message.content}\n{note}", images=())

    continuation = request.continuation
    if continuation is not None and any(area == "payload" for area, _ in notes):
        protocol = continuation.protocol
        assert isinstance(continuation.payload, tuple)
        key = _parts_key(protocol)
        continuation = replace(
            continuation,
            payload=tuple(
                {
                    **item,
                    key: [
                        *(part for part in item[key] if not _is_wire_image(protocol, part)),
                        _text_part(protocol, notes[("payload", index)]),
                    ],
                }
                if ("payload", index) in notes
                else item
                for index, item in enumerate(continuation.payload)
            ),
        )
    return replace(
        request,
        messages=tuple(
            text_only(message, notes[("messages", index)])
            if ("messages", index) in notes
            else message
            for index, message in enumerate(request.messages)
        ),
        continuation=continuation,
        continuation_items=tuple(
            text_only(item, notes[("items", index)])
            if isinstance(item, ChatMessage) and ("items", index) in notes
            else item
            for index, item in enumerate(request.continuation_items)
        ),
    )
