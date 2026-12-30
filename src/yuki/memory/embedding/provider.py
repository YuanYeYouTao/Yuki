"""Embedding provider protocol and stable public error taxonomy."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Protocol

import httpx

from yuki.memory.embedding.models import (
    EmbeddingBatchResult,
    EmbeddingProviderCapabilities,
    EmbeddingProviderProfile,
)
from yuki.runtime.capacity import Capacity


class EmbeddingProviderError(RuntimeError):
    """A classified provider failure containing no remote response or credentials."""

    def __init__(self, code: str, public_message: str, *, retryable: bool) -> None:
        super().__init__(public_message)
        self.code = code
        self.public_message = public_message
        self.retryable = retryable


class EmbeddingProvider(Protocol):
    @property
    def profile(self) -> EmbeddingProviderProfile: ...

    @property
    def capabilities(self) -> EmbeddingProviderCapabilities: ...

    async def embed_documents(self, texts: tuple[str, ...]) -> EmbeddingBatchResult: ...

    async def embed_query(self, text: str) -> EmbeddingBatchResult: ...

    async def close(self) -> None: ...


class HTTPEmbeddingProvider:
    """Keep one transport across projection changes. Each claim uses its recorded profile."""

    def __init__(
        self,
        profile: EmbeddingProviderProfile,
        client: httpx.AsyncClient | None,
        timeout_seconds: float,
        http_concurrency: int,
    ) -> None:
        self._profile = profile
        self._semaphore = Capacity(http_concurrency)
        self._transport = client
        self._timeout_seconds = timeout_seconds
        self._requests = 0
        self._retired = False

    @property
    def _client(self) -> httpx.AsyncClient:
        # Profile validation also runs inside the settings writer. Open the HTTP
        # pool and load trust roots only at the first admitted request.
        if self._transport is None:
            self._transport = httpx.AsyncClient(timeout=self._timeout_seconds)
        return self._transport

    @property
    def profile(self) -> EmbeddingProviderProfile:
        return self._profile

    def set_projection(self, max_characters: int) -> None:
        fields = self._profile.model_dump(exclude={"fingerprint"})
        self._profile = EmbeddingProviderProfile.model_validate(
            {**fields, "max_characters": max_characters}
        )

    def configure_transport(self, *, timeout_seconds: float, http_concurrency: int) -> None:
        self._timeout_seconds = timeout_seconds
        if self._transport is not None:
            self._transport.timeout = httpx.Timeout(timeout_seconds)
        self._semaphore.resize(http_concurrency)

    @asynccontextmanager
    async def _request_slot(self) -> AsyncIterator[None]:
        # Include callers already queued for capacity when a credential rotates.
        if self._retired:
            raise RuntimeError("Embedding provider is closed")
        self._requests += 1
        try:
            async with self._semaphore:
                yield
        finally:
            self._requests -= 1
            if self._retired and not self._requests:
                await self.close()

    async def close(self) -> None:
        self._retired = True
        if not self._requests and self._transport is not None:
            await self._transport.aclose()
