"""Controlled web search with explicit, independent native search connections."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from yuki.application.lifecycle import LifecycleRegistry
from yuki.model_runtime.models import (
    ModelCapability,
    ModelProfile,
    ModelSearchMode,
    ModelTask,
)
from yuki.model_runtime.pool import ModelClientPool, create_model_provider
from yuki.model_runtime.profiles import ModelProfileCatalog
from yuki.model_runtime.repository import ModelInvocationRepository
from yuki.settings_domains import WebSettings
from yuki.web.base import WebPageExtractor, WebSearchError, WebSearchProvider
from yuki.web.bridge_state import BridgeState
from yuki.web.models import WebMode, WebSearchRequest, WebSearchResponse, WebSearchSource
from yuki.web.native_bridge import NativeSearchBridge
from yuki.web.page_extractor import DirectPageExtractor
from yuki.web.route_context import current_web_model_task
from yuki.web.search_config import effective_search_profile
from yuki.web.tavily import TavilyWebSearchProvider

logger = logging.getLogger(__name__)


class HotWebSearchProvider:
    """Keep references stable while new searches use an activated backend."""

    def __init__(self, provider: WebSearchProvider) -> None:
        self._active: WebSearchProvider | None = provider
        self._retired: dict[int, WebSearchProvider] = {}
        self._inflight: dict[int, int] = {}
        self._close_tasks: set[asyncio.Task[None]] = set()
        self._idle = asyncio.Event()
        self._idle.set()
        self._closing = False
        self._pinned: ContextVar[WebSearchProvider | None] = ContextVar(
            f"web_provider_pin_{id(self)}", default=None
        )

    @contextmanager
    def pin(self) -> Iterator[None]:
        """Keep the selected provider alive for the full model/tool Runner."""
        provider = self._borrow()
        token = self._pinned.set(provider)
        try:
            yield
        finally:
            self._pinned.reset(token)
            self._release(provider)

    def activate(self, provider: WebSearchProvider) -> None:
        if self._closing:
            raise RuntimeError("web search provider is closing")
        previous = self._active
        if previous is provider:
            return
        assert previous is not None
        self._active = provider
        self._retired[id(previous)] = previous
        if self._inflight.get(id(previous), 0) == 0:
            self._retire(previous)

    def _retire(self, provider: WebSearchProvider) -> None:
        self._retired.pop(id(provider), None)
        task = asyncio.create_task(provider.close())
        self._close_tasks.add(task)

        def completed(done: asyncio.Task[None]) -> None:
            self._close_tasks.discard(done)
            try:
                done.result()
            except Exception:
                logger.exception("retired web search provider close failed")

        task.add_done_callback(completed)

    def _borrow(self) -> WebSearchProvider:
        provider = self._active
        if provider is None or self._closing:
            raise WebSearchError("search_unavailable", "联网搜索已停止")
        key = id(provider)
        self._inflight[key] = self._inflight.get(key, 0) + 1
        self._idle.clear()
        return provider

    def _release(self, provider: WebSearchProvider) -> None:
        key = id(provider)
        remaining = self._inflight[key] - 1
        if remaining:
            self._inflight[key] = remaining
        else:
            del self._inflight[key]
            if key in self._retired:
                self._retire(provider)
        if not self._inflight:
            self._idle.set()

    async def search(self, request: WebSearchRequest) -> WebSearchResponse:
        pinned = self._pinned.get()
        if pinned is not None:
            return await pinned.search(request)
        provider = self._borrow()
        try:
            return await provider.search(request)
        finally:
            self._release(provider)

    async def extract(self, url: str, query: str) -> WebSearchSource:
        pinned = self._pinned.get()
        if pinned is not None:
            return await pinned.extract(url, query)
        provider = self._borrow()
        try:
            return await provider.extract(url, query)
        finally:
            self._release(provider)

    async def close(self) -> None:
        self._closing = True
        await self._idle.wait()
        providers = [*self._retired.values()]
        if self._active is not None:
            providers.append(self._active)
        self._retired.clear()
        self._active = None
        errors = await asyncio.gather(
            *(provider.close() for provider in providers), return_exceptions=True
        )
        if self._close_tasks:
            await asyncio.gather(*self._close_tasks)
        for error in errors:
            if isinstance(error, BaseException):
                raise error


class TaskRoutedWebSearchProvider:
    """Choose a declared bridge by the invoking model task, never by query text."""

    def __init__(
        self,
        default: WebSearchProvider | None,
        bridges: Mapping[ModelTask, WebSearchProvider],
        *,
        extractor: WebPageExtractor,
    ) -> None:
        self.default = default
        self.bridges = bridges
        self.extractor = extractor

    def _selected(self) -> WebSearchProvider | None:
        task = current_web_model_task.get()
        return self.bridges.get(task, self.default) if task is not None else self.default

    async def search(self, request: WebSearchRequest) -> WebSearchResponse:
        selected = self._selected()
        if selected is None:
            raise WebSearchError("search_unavailable", "当前模型未配置可用的联网搜索后端")
        return await selected.search(request)

    async def extract(self, url: str, query: str) -> WebSearchSource:
        return await (self._selected() or self.extractor).extract(url, query)

    async def close(self) -> None:
        unique = {
            id(item): item
            for item in (self.default, *self.bridges.values(), self.extractor)
            if item is not None
        }
        errors = await asyncio.gather(
            *(provider.close() for provider in unique.values()), return_exceptions=True
        )
        for error in errors:
            if isinstance(error, BaseException):
                raise error


@dataclass(frozen=True, slots=True)
class WebBundle:
    provider: HotWebSearchProvider | None


class WebModule:
    def __init__(
        self,
        settings: WebSettings,
        *,
        lifecycle: LifecycleRegistry,
        catalog: ModelProfileCatalog | None = None,
        clients: ModelClientPool | None = None,
        invocations: ModelInvocationRepository | None = None,
    ) -> None:
        if catalog is not None and catalog.search is not None:
            settings = settings.model_copy(
                update={
                    "web_mode": catalog.search.mode
                    if catalog.search.mode is not None
                    else settings.mode,
                    "tavily_api_key": clients.api_key_for_alias(catalog.search.tavily_api_key_env)
                    if clients
                    else "",
                }
            )
        self._settings = settings
        self._lifecycle = lifecycle
        self._catalog = catalog
        self._clients = clients
        self._invocations = invocations
        self._provider: HotWebSearchProvider | None = None

    async def check_restart(
        self, settings: WebSettings, catalog: ModelProfileCatalog, clients: ModelClientPool
    ) -> None:
        """Apply the pending mode and credentials without activating the candidate."""
        candidate = WebModule(settings, lifecycle=self._lifecycle, catalog=catalog, clients=clients)
        provider = candidate.prepare(catalog, clients)
        if provider is not None:
            await provider.close()

    def prepare(  # noqa: C901, PLR0912
        self,
        catalog: ModelProfileCatalog | None,
        clients: ModelClientPool | None,
    ) -> WebSearchProvider | None:
        settings = self._settings
        if settings.mode is WebMode.DISABLED:
            return None
        backend = (
            catalog.search_backend or settings.web_search_backend
            if catalog
            else settings.web_search_backend
        )
        bridge_profiles: dict[ModelTask, ModelProfile] = {}
        needs_default = catalog is None and settings.mode is not WebMode.NATIVE
        if catalog is not None:
            for task, route in catalog.routes.items():
                if ModelCapability.TOOLS not in route.required_capabilities:
                    continue
                profile = catalog.profiles[route.profile_id]
                if profile.search_mode is ModelSearchMode.BRIDGE or (
                    profile.search_connection is not None
                    and profile.search_mode is not ModelSearchMode.NATIVE
                ):
                    bridge_profiles[task] = effective_search_profile(catalog, backend, profile)
                elif profile.search_mode in {ModelSearchMode.EXTERNAL, ModelSearchMode.BOTH} or (
                    profile.search_mode is None
                    and (
                        backend == "tavily"
                        or catalog.search_connection is not None
                        or settings.mode in {WebMode.TAVILY, WebMode.BOTH}
                    )
                ):
                    needs_default = True
        selected_default = None
        if (
            needs_default
            and backend != "tavily"
            and catalog is not None
            and catalog.search_connection is not None
        ):
            selected_default = effective_search_profile(catalog, backend)
        selected_profiles = [*bridge_profiles.values()]
        if selected_default is not None:
            selected_profiles.append(selected_default)
        if selected_profiles:
            if clients is None:
                raise ValueError("Native search requires a configured model connection")
            for profile in selected_profiles:
                if not clients.configured(profile):
                    raise ValueError("Selected native search connection has no API key")
        if backend == "tavily" and needs_default and not settings.tavily_api_key:
            raise ValueError("Tavily search credentials are required")
        by_profile: dict[str, NativeSearchBridge] = {}

        def bridge(profile: ModelProfile) -> NativeSearchBridge:
            assert clients is not None
            existing = by_profile.get(profile.id)
            if existing is None:
                existing = self._native_bridge(profile, clients)
                by_profile[profile.id] = existing
            return existing

        default: WebSearchProvider | None = (
            bridge(selected_default)
            if selected_default is not None
            else self._tavily()
            if needs_default and backend == "tavily"
            else None
        )
        bridges = {task: bridge(profile) for task, profile in bridge_profiles.items()}
        if default is not None and not bridges and settings.mode is not WebMode.NATIVE:
            return default
        return TaskRoutedWebSearchProvider(
            default,
            bridges,
            extractor=DirectPageExtractor(
                state=BridgeState(settings.web_search_bridge_state_path),
                timeout_seconds=settings.web_timeout_seconds,
                doh_url=settings.web_doh_url,
            ),
        )

    def _native_bridge(self, profile: ModelProfile, clients: ModelClientPool) -> NativeSearchBridge:
        settings = self._settings
        key = clients.api_key_for(profile)
        return NativeSearchBridge(
            profile=profile,
            credential=key,
            provider=create_model_provider(
                profile.model_copy(update={"max_retries": 0}), key, accounts=clients.accounts
            ),
            state=BridgeState(settings.web_search_bridge_state_path),
            extractor=DirectPageExtractor(
                state=BridgeState(settings.web_search_bridge_state_path),
                timeout_seconds=settings.web_timeout_seconds,
                doh_url=settings.web_doh_url,
            ),
            invocations=self._invocations,
        )

    def _tavily(self) -> TavilyWebSearchProvider:
        settings = self._settings
        return TavilyWebSearchProvider(
            api_key=settings.tavily_api_key,
            search_depth=settings.web_search_depth,
            timeout_seconds=settings.web_timeout_seconds,
            max_retries=settings.web_max_retries,
            global_concurrency=settings.web_global_concurrency,
        )

    def activate(self, provider: WebSearchProvider | None) -> None:
        if self._provider is None:
            if provider is not None:
                raise ValueError("web search mode requires restart before enabling")
            return
        if provider is None:
            raise ValueError("web search mode requires restart before disabling")
        self._provider.activate(provider)

    def build(self) -> WebBundle:
        provider = self.prepare(self._catalog, self._clients)
        if provider is None:
            return WebBundle(None)
        self._provider = HotWebSearchProvider(provider)
        self._lifecycle.register("web", close=self._provider.close)
        return WebBundle(self._provider)
