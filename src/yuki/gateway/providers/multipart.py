"""Keep HTTPX's multipart encoding and headers while moving file reads off-loop."""

from collections.abc import AsyncIterator
from typing import cast

import httpx

from yuki.media.io import media_io


class MultipartUpload(httpx.AsyncByteStream):
    def __init__(self, request: httpx.Request) -> None:
        # HTTPX multipart supports both iterators but both read files synchronously.
        self.body = cast(httpx.SyncByteStream, request.stream)

    async def __aiter__(self) -> AsyncIterator[bytes]:
        chunks = iter(self.body)
        while (chunk := await media_io(next, chunks, None)) is not None:
            yield chunk

    async def aclose(self) -> None:
        self.body.close()
