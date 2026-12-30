"""Visual-media application module."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from yuki.application.lifecycle import LifecycleRegistry
from yuki.config import Settings
from yuki.media.resolver import MediaResolver
from yuki.model_runtime.connections import VisionConnection
from yuki.model_runtime.executor import ModelExecutor
from yuki.persistence.repositories import MediaAnalysisRepository
from yuki.services.image_preprocessor import ImagePreprocessor
from yuki.services.vision_rate_limit import VisionRateLimiter
from yuki.services.vision_service import VISION_PROMPT_VERSION, VisionService
from yuki.settings_domains import VisionSettings
from yuki.vision.base import VisionProvider
from yuki.vision.fake import FakeVisionProvider
from yuki.vision.main_model import MainModelVisionProvider
from yuki.vision.qwen import QwenVisionProvider


@dataclass(frozen=True, slots=True)
class MediaBundle:
    resolver: MediaResolver
    image_preprocessor: ImagePreprocessor
    vision: VisionService
    activate_connection: Callable[[VisionConnection | None, str], None]

    @property
    def provider(self) -> VisionProvider:
        return self.vision.provider


def _prompt_version(settings: VisionSettings, connection: VisionConnection | None) -> str:
    # Same model name on two different servers need not mean the same model.
    origin = connection.base_url if connection is not None else settings.vision_base_url
    material = (
        f"{settings.vision_max_dimension}:{settings.vision_max_pixels}:"
        f"{settings.vision_max_prepared_bytes}:{settings.vision_max_output_tokens}:{origin}"
    )
    return f"{VISION_PROMPT_VERSION}-{hashlib.sha256(material.encode()).hexdigest()[:16]}"


class MediaModule:
    """Build visual ingestion once and register its external resources."""

    def __init__(
        self,
        *,
        settings: Settings,
        analyses: MediaAnalysisRepository,
        lifecycle: LifecycleRegistry,
        models: ModelExecutor,
        provider: VisionProvider | None = None,
        connection: VisionConnection | None = None,
        api_key: str = "",
    ) -> None:
        self._settings = settings
        self._analyses = analyses
        self._lifecycle = lifecycle
        self._provider = provider
        self._connection = connection
        self._api_key = api_key
        self._models = models

    def build(self) -> MediaBundle:
        settings = self._settings.vision
        # Only the transport is shared. Each provider binds its own absolute URL
        # and sends its own authorization header for the lifetime of the request.
        client = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=5),
        )

        def selected(current: VisionSettings) -> VisionProvider:
            return self._provider or MainModelVisionProvider(
                self._models,
                self._build_provider(
                    current, connection=self._connection, api_key=self._api_key, client=client
                ),
            )

        resolver = MediaResolver(
            max_download_bytes=settings.vision_max_download_bytes,
            timeout_seconds=settings.vision_media_download_timeout_seconds,
            allow_private_urls=settings.vision_allow_private_urls,
        )
        preprocessor = ImagePreprocessor(
            max_dimension=settings.vision_max_dimension,
            max_pixels=settings.vision_max_pixels,
            max_prepared_bytes=settings.vision_max_prepared_bytes,
            gif_max_frames=settings.vision_gif_max_frames,
        )
        vision = VisionService(
            provider=selected(settings),
            resolver=resolver,
            preprocessor=preprocessor,
            analyses=self._analyses,
            rate_limiter=VisionRateLimiter(),
            max_prepared_bytes=settings.vision_max_prepared_bytes,
            global_concurrency=settings.vision_global_concurrency,
            queue_max_pending=settings.vision_queue_max_pending,
            queue_timeout_seconds=settings.vision_queue_timeout_seconds,
            prompt_version=_prompt_version(settings, self._connection),
        )

        def refresh() -> None:
            current = self._settings.vision
            vision.activate(current, selected(current), _prompt_version(current, self._connection))

        def activate_connection(connection: VisionConnection | None, api_key: str) -> None:
            self._connection, self._api_key = connection, api_key
            refresh()

        unsubscribe = self._settings.on_change(tuple(VisionSettings.model_fields), refresh)

        async def close() -> None:
            unsubscribe()
            try:
                await vision.close()
            finally:
                await client.aclose()

        self._lifecycle.register("vision", close=close)
        return MediaBundle(resolver, preprocessor, vision, activate_connection)

    @staticmethod
    def _build_provider(
        settings: VisionSettings,
        *,
        connection: VisionConnection | None = None,
        api_key: str = "",
        client: httpx.AsyncClient | None = None,
    ) -> VisionProvider | None:
        if connection is not None:
            if connection.api_key_env and not api_key:
                return None
            settings = settings.model_copy(
                update={
                    "vision_enabled": connection.enabled,
                    "vision_provider": "qwen",
                    "vision_base_url": connection.base_url,
                    "vision_api_key": api_key,
                    "vision_model": connection.model,
                }
            )
        else:
            settings.validate_provider()
        if not settings.vision_enabled:
            return None
        if settings.vision_provider.casefold() == "fake":
            return FakeVisionProvider(model=settings.vision_model)
        return QwenVisionProvider(
            base_url=settings.vision_base_url,
            api_key=settings.vision_api_key,
            model=settings.vision_model,
            timeout_seconds=settings.vision_timeout_seconds,
            global_concurrency=settings.vision_global_concurrency,
            max_output_tokens=settings.vision_max_output_tokens,
            client=client,
        )
