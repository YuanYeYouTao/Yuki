"""Private media locations returned by the actual platform connection."""

from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

MediaKind = Literal["image", "audio", "video", "file"]


@dataclass(frozen=True, slots=True)
class PlatformMediaFile:
    content: bytes | None = None
    content_type: str | None = None
    url: str | None = None
    chunks: Callable[[], AsyncGenerator[bytes, None]] | None = field(default=None, repr=False)


class MediaResolutionError(RuntimeError):
    """A sanitized media error that never includes credentials or signed URLs."""

    def __init__(self, code: str, detail: str, *, status_code: int | None = None) -> None:
        super().__init__(detail)
        self.code, self.detail = code, detail
        # The HTTP status of a refused download, when there was one.
        self.status_code = status_code


class PlatformMediaGateway(Protocol):
    async def resolve_media_file(
        self, file: str, kind: MediaKind, *, max_download_bytes: int | None
    ) -> PlatformMediaFile:
        """Resolve on this connection; credential-bearing URLs remain inside the adapter."""


@runtime_checkable
class PlatformFileLookup(Protocol):
    async def resolve_file_segment(
        self, data: dict[str, Any], *, group_id: str | None, private_peer_user_id: str | None
    ) -> PlatformMediaFile:
        """Look up the file using the selected event's native segment and original conversation."""
