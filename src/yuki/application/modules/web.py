"""Controlled web search with explicit, independent native search connections."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from yuki.application.lifecycle import LifecycleRegistry
from yuki.config import Settings
from yuki.llm.base import LLMProvider
from yuki.model_runtime.connections import CONNECTION_KEYS, SEARCH_TARGETS
from yuki.model_runtime.models import (
    ModelProfile,
    ModelTask,
)
from yuki.model_runtime.pool import ModelClientPool, create_model_provider
from yuki.model_runtime.profiles import ModelProfileCatalog
from yuki.model_runtime.repository import ModelInvocationRepository
from yuki.model_runtime.search_routes import SEARCH_TASKS, local_backend, read_backend, sdk_backend
from yuki.runtime.capacity import Capacity
from yuki.settings_domains import WebSettings
from yuki.web.base import WebPageExtractor, WebSearchError, WebSearchProvider
from yuki.web.bridge_state import BridgeState
from yuki.web.deepseek import DeepSeekWebSearchProvider
from yuki.web.models import WebMode, WebSearchRequest, WebSearchResponse, WebSearchSource
from yuki.web.native_bridge import NativeSearchBridge
from yuki.web.page_extractor import DirectPageExtractor
from yuki.web.route_context import current_web_model_task, current_web_profile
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


@dataclass(frozen=True, slots=True)
class _WebRoute:
    search: WebSearchProvider | None
    reader: WebPageExtractor


class TaskRoutedWebSearchProvider:
    """Resolve both tools from the invoking model's route, never from query text."""

    def __init__(
        self,
        default: _WebRoute,
        routes: Mapping[ModelTask, _WebRoute],
        *,
        extractor: WebPageExtractor,
        by_profile: Callable[[str], _WebRoute],
        providers: Mapping[tuple[str, str], WebSearchProvider],
    ) -> None:
        self.default = default
        self.routes = routes
        self._direct = _WebRoute(None, extractor)
        self._by_profile = by_profile
        self._providers = providers

    def _selected(self) -> _WebRoute:
        if profile_id := current_web_profile.get():
            return self._by_profile(profile_id)
        task = current_web_model_task.get()
        return self.routes.get(task, self._direct) if task is not None else self.default

    async def search(self, request: WebSearchRequest) -> WebSearchResponse:
        selected = self._selected().search
        if selected is None:
            raise WebSearchError("search_unavailable", "当前模型未配置可用的联网搜索后端")
        return await selected.search(request)

    async def extract(self, url: str, query: str) -> WebSearchSource:
        return await self._selected().reader.extract(url, query)

    async def close(self) -> None:
        unique = {
            id(item): item
            for item in (*self._providers.values(), self._direct.reader)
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
        settings: WebSettings | Settings,
        *,
        lifecycle: LifecycleRegistry,
        catalog: ModelProfileCatalog | None = None,
        clients: ModelClientPool | None = None,
        invocations: ModelInvocationRepository | None = None,
    ) -> None:
        self._runtime = settings if isinstance(settings, Settings) else None
        if isinstance(settings, Settings):
            settings = settings.web
        self._capacity = {
            backend: Capacity(settings.web_global_concurrency)
            for backend in SEARCH_TARGETS.values()
        }
        if catalog is not None and catalog.search is not None:
            settings = settings.model_copy(
                update={
                    "web_mode": catalog.search.mode
                    if catalog.search.mode is not None
                    else settings.mode,
                }
            )
        self._settings = settings
        self._lifecycle = lifecycle
        self._catalog = catalog
        self._clients = clients
        self._invocations = invocations
        self._provider: HotWebSearchProvider | None = None

    def _current(self) -> WebSettings:
        return self._runtime.web if self._runtime else self._settings

    def _timeout(self) -> float:
        return self._current().web_timeout_seconds

    def _resize(self) -> None:
        for capacity in self._capacity.values():
            capacity.resize(self._current().web_global_concurrency)

    async def check_restart(
        self, settings: WebSettings, catalog: ModelProfileCatalog, clients: ModelClientPool
    ) -> None:
        """Apply the pending mode and credentials without activating the candidate."""
        candidate = WebModule(settings, lifecycle=self._lifecycle, catalog=catalog, clients=clients)
        provider = candidate.prepare(catalog, clients)
        if provider is not None:
            await provider.close()

    def prepare(  # noqa: C901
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
        # Resolve active consumers now and inactive, restored work heads on demand.
        # A memory-only configuration is not a web consumer until it is selected.
        providers: dict[tuple[str, str], WebSearchProvider] = {}
        selected: dict[str, _WebRoute] = {}

        # Capture keys for this generation, including routes first visited by a pinned turn.
        credentials = {
            "tavily": settings.tavily_api_key,
            "deepseek": settings.deepseek_search_api_key,
        }
        if catalog is not None and catalog.search is not None:
            credentials = {
                provider: clients.api_key_for_alias(alias)
                if clients and (alias := getattr(catalog.search, CONNECTION_KEYS[name][1]))
                else ""
                for name, provider in SEARCH_TARGETS.items()
            }
        external: dict[str, Callable[[], WebSearchProvider]] = {
            "tavily": lambda: self._tavily(credentials["tavily"]),
            "deepseek": lambda: self._deepseek(credentials["deepseek"]),
        }

        def resolve(target: str, owner: ModelProfile | None = None) -> WebSearchProvider:
            if target == "model":
                if not catalog or not clients:
                    raise ValueError("Native search requires a configured model connection")
                profile = effective_search_profile(catalog, backend, owner)
                key = (target, profile.id)
                if key not in providers:
                    providers[key] = self._native_bridge(profile, clients)
                return providers[key]
            key = (target, "")
            if key not in providers:
                providers[key] = external[target]()
            return providers[key]

        direct = DirectPageExtractor(
            state=BridgeState(settings.web_search_bridge_state_path),
            timeout_seconds=self._timeout,
            doh_url=settings.web_doh_url,
        )

        def route(target: str | None, owner: ModelProfile | None = None) -> _WebRoute:
            search = resolve(target, owner) if target is not None else None
            reader = read_backend(owner, target)
            if reader == "direct":
                # A model Bridge already owns a direct reader with the same web settings.
                return _WebRoute(
                    search, search if isinstance(search, NativeSearchBridge) else direct
                )
            return _WebRoute(search, resolve(reader))

        def by_profile(name: str) -> _WebRoute:
            if name not in selected:
                if not catalog or name not in catalog.profiles:
                    raise WebSearchError("search_unavailable", "本轮模型已不在搜索目录中")
                owner = catalog.profiles[name]
                selected[name] = route(local_backend(catalog, backend, owner), owner)
            return selected[name]

        if catalog is not None:
            routes = {task: by_profile(catalog.routes[task].profile_id) for task in SEARCH_TASKS}
            default = route(sdk_backend(catalog, backend))
        else:
            default = route(backend if backend in external else None)
            routes = dict.fromkeys(SEARCH_TASKS, default)
        return TaskRoutedWebSearchProvider(
            default,
            routes,
            by_profile=by_profile,
            providers=providers,
            extractor=direct,
        )

    def _native_bridge(self, profile: ModelProfile, clients: ModelClientPool) -> NativeSearchBridge:
        settings = self._settings
        key = clients.api_key_for(profile)

        def provider() -> LLMProvider:
            if profile.api_key_env and not key:
                raise WebSearchError("search_unavailable", "当前搜索连接缺少密钥，未发出请求")
            return create_model_provider(
                profile.model_copy(update={"max_retries": 0}), key, accounts=clients.accounts
            )

        return NativeSearchBridge(
            profile=profile,
            credential=key,
            provider=provider,
            state=BridgeState(settings.web_search_bridge_state_path),
            extractor=DirectPageExtractor(
                state=BridgeState(settings.web_search_bridge_state_path),
                timeout_seconds=self._timeout,
                doh_url=settings.web_doh_url,
            ),
            invocations=self._invocations,
        )

    def _tavily(self, api_key: str) -> TavilyWebSearchProvider:
        settings = self._settings
        return TavilyWebSearchProvider(
            api_key=api_key,
            runtime=self._current,
            capacity=self._capacity["tavily"],
            search_depth=settings.web_search_depth,
            timeout_seconds=settings.web_timeout_seconds,
            max_retries=settings.web_max_retries,
            global_concurrency=settings.web_global_concurrency,
        )

    def _deepseek(self, api_key: str) -> DeepSeekWebSearchProvider:
        settings = self._settings
        return DeepSeekWebSearchProvider(
            api_key=api_key,
            runtime=self._current,
            capacity=self._capacity["deepseek"],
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
        if self._runtime is not None:
            self._runtime.on_change(("web_global_concurrency",), self._resize)
        self._lifecycle.register("web", close=self._provider.close)
        return WebBundle(self._provider)
