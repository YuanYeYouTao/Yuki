"""Platform operations below canonical ownership and durable effect receipts."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from io import BufferedReader
from typing import Any, BinaryIO, Protocol, cast, runtime_checkable

from yuki.domain.conversations import ConversationScope
from yuki.media.io import media_io


@dataclass(frozen=True, slots=True)
class TransportTarget:
    kind: str
    external_id: str
    thread_id: str | None = None
    # Internal inbound event this delivery answers, for platforms that attach a
    # reply to the original platform message (QQ official passive replies).
    source_event_id: int | None = None


@dataclass(frozen=True, slots=True)
class TransportMention:
    external_id: str
    display_name: str
    text_start: int
    text_end: int
    account_id: str | None = None
    assignment_id: str | None = None
    person_id: str | None = None
    presence_id: str | None = None
    kind: str = "member"


@dataclass(frozen=True, slots=True)
class TransportMedia:
    """A sender borrows the verified, rewound snapshot only for this delivery."""

    kind: str
    content: bytes | BinaryIO
    filename: str
    mime_type: str
    emoji: bool = False
    # Record the verified file, never a path that could be replaced between parts.
    verified: tuple[os.stat_result, str] | None = field(default=None, compare=False, repr=False)

    async def check_snapshot(self) -> None:
        if self.verified is None or isinstance(self.content, bytes):
            return
        original, digest = self.verified
        stream = cast(BufferedReader, self.content)
        current = os.fstat(stream.fileno())
        if current.st_size != original.st_size:
            raise TransportEffectError("delivery_attachment_changed", uncertain=False)
        if current.st_mtime_ns == original.st_mtime_ns:
            return

        def recheck() -> str:
            # Discard bytes buffered while classifying the attachment before the delay.
            stream.seek(0, os.SEEK_END)
            stream.seek(0)
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
            stream.seek(0)
            return actual

        if await media_io(recheck) != digest:
            raise TransportEffectError("delivery_attachment_changed", uncertain=False)


@dataclass(frozen=True, slots=True)
class TransportMessage:
    text: str = ""
    mentions: tuple[TransportMention, ...] = ()
    reply_reference: str | None = None
    media: TransportMedia | None = None


def transport_payload(message: TransportMessage) -> dict[str, Any]:
    """Persist actual layout and targets; immutable media bytes stay in their artifact."""
    return {
        "text": message.text,
        "mentions": [asdict(item) for item in message.mentions],
        "reply_reference": message.reply_reference,
        "media": message.media is not None,
    }


def prepared_transport(
    payload: dict[str, Any], media: TransportMedia | None = None
) -> TransportMessage:
    return TransportMessage(
        payload["text"],
        tuple(TransportMention(**item) for item in payload["mentions"]),
        payload["reply_reference"],
        media if payload["media"] else None,
    )


def separate_image(message: TransportMessage) -> tuple[TransportMessage, ...]:
    """A picture is its own message on every platform; text keeps the quote and mentions."""
    if message.media is None or message.media.kind != "image" or not message.text:
        return (message,)
    return (
        replace(message, media=None),
        replace(message, text="", mentions=(), reply_reference=None),
    )


def split_transport_message(
    message: TransportMessage, limit: int, *, following_limit: int | None = None
) -> tuple[TransportMessage, ...]:
    """Slice actual text once, keeping each native mention in its physical part."""
    if len(message.text) <= limit:
        return (message,)
    parts: list[TransportMessage] = []
    start = mention_index = 0
    while start < len(message.text):
        end = min(start + (following_limit or limit) if parts else start + limit, len(message.text))
        next_index = mention_index
        while next_index < len(message.mentions):
            mention = message.mentions[next_index]
            if mention.text_start >= end:
                break
            if mention.text_end > end:
                end = mention.text_start
                if end == start:
                    raise ValueError("mention_exceeds_platform_limit")
                break
            next_index += 1
        parts.append(
            replace(
                message,
                text=message.text[start:end],
                mentions=tuple(
                    replace(
                        item, text_start=item.text_start - start, text_end=item.text_end - start
                    )
                    for item in message.mentions[mention_index:next_index]
                ),
                reply_reference=message.reply_reference if not parts else None,
                media=message.media if not parts else None,
            )
        )
        start, mention_index = end, next_index
    return tuple(parts)


@dataclass(frozen=True, slots=True)
class TransportReceipt:
    reference: str | None
    # A sent file's native ID when the platform returns no message ID for it.
    file_id: str | None = None
    # Optional local diagnostics, never delivery evidence.
    image_encode_seconds: float | None = field(default=None, compare=False, repr=False)
    call_api_seconds: float | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class ForwardNode:
    """One first-layer node of a merged forward, as the native connection returned it.

    ``segments`` keeps the serialized native segments so media can be fetched
    later on the same receiving connection; nothing here is downloaded.
    """

    author_name: str
    occurred_at: datetime | None
    text: str
    segments: tuple[dict[str, Any], ...]


class TransportEffectError(Exception):
    """A send adapter's own boundary between preparation and a message call."""

    # Width of the durable error_category shared by initial and late replies.
    MAX_CATEGORY_LENGTH = 64

    def __init__(self, category: str, *, uncertain: bool) -> None:
        super().__init__(category)
        self.category = category
        self.uncertain = uncertain


class MembershipAddressUnavailable(Exception):
    """The platform cannot address this membership query. Membership is unknown."""


@dataclass(frozen=True, slots=True)
class NativeInteraction:
    """One supported operation, addressed to a resolved account or native message."""

    description: str
    perform: Callable[[object, TransportTarget, str, str], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class NativeGroup:
    """One platform account's listing. A local Space is optional."""

    external_space_id: str
    name: str | None

    @classmethod
    def from_listing(cls, address: object, name: object) -> NativeGroup:
        """OneBot numbers and opaque chat IDs are both native. A label is optional."""
        if type(address) is int:
            address = str(address)
        if not isinstance(address, str) or not address:
            raise ValueError("missing_group_address")
        return cls(address, name if isinstance(name, str) else None)


@runtime_checkable
class PlatformGroupDirectory(Protocol):
    """An optional native read, independent of probing membership or sending."""

    async def list_groups(self, handle: object) -> list[NativeGroup]: ...


class PlatformSocialOperations(Protocol):
    def interactions(self, kind: str) -> dict[str, NativeInteraction]: ...

    def native_reference_namespace(
        self, *, account_id: str, scope: ConversationScope
    ) -> tuple[str | None, ...] | None:
        """Pure native reference namespace; account_id is the receiving account."""
        ...

    def native_mention(self, text: str, offset: int) -> TransportMention | None:
        """Recognize protocol addresses after local names have been resolved."""
        ...

    def plan_send(self, message: TransportMessage) -> tuple[TransportMessage, ...]:
        """Pure protocol layout. Each returned item needs its own Social receipt."""
        ...

    async def send(
        self, handle: object, target: TransportTarget, message: TransportMessage
    ) -> TransportReceipt: ...

    async def recall(self, handle: object, target: TransportTarget, reference: str) -> None: ...

    async def is_member(self, handle: object, space: str, account: str) -> bool: ...

    async def read_forward(self, handle: object, locator: str) -> tuple[ForwardNode, ...]:
        """First layer of one merged forward; only connections with ``forward_read``."""
        ...
