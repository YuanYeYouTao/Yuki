"""Composition boundary for provider, derived indexes, reconciliation, and worker."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextvars import Context
from typing import Any

from yuki.config import Settings
from yuki.memory.embedding.health import MemoryEmbeddingHealthService
from yuki.memory.embedding.jobs import MemoryEmbeddingJobRepository
from yuki.memory.embedding.metrics import MemoryEmbeddingMetrics
from yuki.memory.embedding.models import EmbeddingProviderProfile, MemoryEmbeddingHealth
from yuki.memory.embedding.openai_compatible import OpenAICompatibleEmbeddingProvider
from yuki.memory.embedding.provider import EmbeddingProvider, HTTPEmbeddingProvider
from yuki.memory.embedding.query_cache import QueryEmbeddingCache
from yuki.memory.embedding.qwen import QwenDashScopeEmbeddingProvider
from yuki.memory.embedding.repository import MemoryEmbeddingRepository
from yuki.memory.embedding.semantic import MemorySemanticIndex
from yuki.memory.embedding.text import EmbeddingDocumentBuilder, EmbeddingQueryBuilder
from yuki.memory.embedding.worker import MemoryEmbeddingWorker
from yuki.memory.retrieval import MemoryRetriever
from yuki.memory.service import MemoryFactService
from yuki.model_runtime.connections import EmbeddingConnection
from yuki.persistence.database import Database

logger = logging.getLogger(__name__)


class MemoryEmbeddingRuntime:
    """Own the optional provider without leaking it into ContextAssembler or plugins."""

    def __init__(
        self,
        *,
        settings: Settings,
        database: Database,
        facts: MemoryFactService,
        retriever: MemoryRetriever,
        provider: EmbeddingProvider | None = None,
        connection: EmbeddingConnection | None = None,
        api_key: str = "",
    ) -> None:
        self._settings = settings
        self._connection = connection
        self._facts = facts
        self._retriever = retriever
        self.repository = MemoryEmbeddingRepository(database)
        # A paused bundle can be resumed using the same client and secret. An inactive
        # legacy configuration builds its client from Settings only when enabled.
        self._adapter = (
            provider or self.prepare_connection(settings, connection, api_key)
            if connection is not None or self.enabled
            else None
        )
        self._retiring: list[EmbeddingProvider] = []
        self._subscriptions: list[Callable[[], None]] = []
        self._refresh: asyncio.Task[None] | None = None
        self._pending = False
        self._builders(self._adapter.profile if self._adapter else None)
        self.metrics = MemoryEmbeddingMetrics()
        self.query_cache = self._new_query_cache()
        self.jobs: MemoryEmbeddingJobRepository | None = None
        self.worker: MemoryEmbeddingWorker | None = None
        self._profile_id: int | None = None

    def _new_query_cache(self) -> QueryEmbeddingCache:
        return QueryEmbeddingCache(
            ttl_seconds=self._settings.memory_embedding_query_cache_ttl_seconds,
            max_entries=self._settings.memory_embedding_query_cache_max_entries,
        )

    def activate_connection(
        self, connection: EmbeddingConnection | None, provider: EmbeddingProvider | None
    ) -> None:
        """Publish a checked connection immediately. Only a started Bot opens its index."""
        if self._adapter is not None:
            self._retiring.append(self._adapter)
        if self._connection != connection:
            # Query instructions can change without changing the document fingerprint.
            # An older in-flight result must only populate its original cache.
            self.query_cache = self._new_query_cache()
        self._connection = connection
        self._adapter = provider
        # Settings may have changed while the model bundle was being written.
        self._configure_transport()
        self._project()

    def _builders(self, profile: EmbeddingProviderProfile | None) -> None:
        projection = profile or self._connection
        version = (
            projection.document_template_version
            if projection
            else self._settings.memory_embedding_document_template_version
        )
        limit = (
            profile.max_characters
            if profile
            else self._settings.memory_embedding_max_text_characters
        )
        self.documents = EmbeddingDocumentBuilder(template_version=version, max_characters=limit)
        self.queries = EmbeddingQueryBuilder(template_version=version, max_characters=limit)

    @classmethod
    async def check_connection(
        cls, settings: Settings, connection: EmbeddingConnection | None, api_key: str
    ) -> EmbeddingProviderProfile | None:
        """Resolve the startup adapter's exact index identity without sending a request."""
        provider = cls.prepare_connection(settings, connection, api_key)
        if provider is None:
            return None
        await provider.close()
        return provider.profile

    def validate_activation(self, settings: Settings) -> None:
        """Check the actual legacy provider and profile before committing an enablement."""
        if self._connection is None:
            self.prepare_connection(settings)

    @staticmethod
    def prepare_connection(
        settings: Settings, connection: EmbeddingConnection | None = None, api_key: str = ""
    ) -> EmbeddingProvider | None:
        if connection is None:
            if not settings.memory_embedding_configured:
                return None
            template_version = settings.memory_embedding_document_template_version
            connection = EmbeddingConnection.model_validate(
                {
                    "provider": settings.memory_embedding_provider,
                    "base_url": settings.memory_embedding_base_url,
                    "model": settings.memory_embedding_model,
                    "dimensions": settings.memory_embedding_dimensions,
                    "output_type": settings.memory_embedding_output_type,
                    "document_template_version": template_version,
                    "query_instruct": settings.memory_embedding_query_instruct,
                }
            )
            api_key = settings.memory_embedding_api_key
        if not connection.enabled:
            return None
        if not api_key and (connection.api_key_env or connection.provider == "qwen_dashscope"):
            return None
        common: dict[str, Any] = dict(
            base_url=connection.base_url,
            api_key=api_key,
            model=connection.model,
            dimensions=connection.dimensions,
            document_template_version=connection.document_template_version,
            max_characters=settings.memory_embedding_max_text_characters,
            timeout_seconds=settings.memory_embedding_request_timeout_seconds,
            http_concurrency=settings.memory_embedding_http_concurrency,
        )
        if connection.provider == "openai_compatible":
            return OpenAICompatibleEmbeddingProvider(**common)
        return QwenDashScopeEmbeddingProvider(
            **common,
            output_type=connection.output_type,
            query_instruct=connection.query_instruct,
        )

    @property
    def enabled(self) -> bool:
        if self._connection is None:
            return self._settings.memory_embedding_enabled
        # The bundle supersedes the legacy environment, but an explicit runtime switch
        # can pause it. Never activate a disabled connection or fall back to another one.
        return self._connection.enabled and (
            not self._settings.has_runtime_override("memory_embedding_enabled")
            or self._settings.memory_embedding_enabled
        )

    @property
    def provider(self) -> EmbeddingProvider | None:
        return self._adapter if self.enabled else None

    @property
    def profile_id(self) -> int | None:
        return self._profile_id

    @property
    def dimensions(self) -> int:
        return (
            self._connection.dimensions
            if self._connection
            else self._settings.memory_embedding_dimensions
        )

    async def start(self) -> None:
        watch = self._settings.on_change
        self._subscriptions = [
            watch(
                ("memory_embedding_enabled", "memory_embedding_max_text_characters"), self._project
            ),
            watch(("memory_embedding_worker_enabled",), self._schedule),
            watch(
                (
                    "memory_embedding_worker_interval_seconds",
                    "memory_embedding_worker_claim_limit",
                    "memory_embedding_retry_initial_seconds",
                ),
                self._configure_worker,
            ),
            watch(
                ("memory_embedding_request_timeout_seconds", "memory_embedding_http_concurrency"),
                self._configure_transport,
            ),
            watch(
                (
                    "memory_embedding_query_cache_ttl_seconds",
                    "memory_embedding_query_cache_max_entries",
                ),
                self._configure_cache,
            ),
        ]
        self._schedule()
        assert self._refresh is not None
        await self._refresh

    def _configure_transport(self) -> None:
        if isinstance(self._adapter, HTTPEmbeddingProvider):
            self._adapter.configure_transport(
                timeout_seconds=self._settings.memory_embedding_request_timeout_seconds,
                http_concurrency=self._settings.memory_embedding_http_concurrency,
            )

    def _configure_cache(self) -> None:
        self.query_cache.resize(
            ttl_seconds=self._settings.memory_embedding_query_cache_ttl_seconds,
            max_entries=self._settings.memory_embedding_query_cache_max_entries,
        )

    def _configure_worker(self) -> None:
        if self.worker is not None:
            self.worker.configure(
                interval_seconds=self._settings.memory_embedding_worker_interval_seconds,
                claim_limit=self._settings.memory_embedding_worker_claim_limit,
                retry_initial_seconds=self._settings.memory_embedding_retry_initial_seconds,
            )

    def _project(self) -> None:
        # Stop new reads against the former profile as soon as the change commits.
        # Already submitted calls retain their original query, profile and claim.
        if self._subscriptions:
            self._retriever.disable_semantic()
        self._profile_id = None
        self.jobs = None
        self._builders(None)
        self._schedule()

    def _schedule(self) -> None:
        if self._subscriptions:
            self._facts.set_embedding_scheduler(None)
        if self.worker is not None:
            self.worker.stop_claiming()
        self._pending = True
        if self._refresh is None or self._refresh.done():
            # A configuration command may originate in a Work. The indexer has its
            # own lifetime; never carry that turn's context or authority into it.
            self._refresh = asyncio.create_task(
                self._activate(), name="embedding-activation", context=Context()
            )
            self._refresh.add_done_callback(self._report_activation)

    @staticmethod
    def _report_activation(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error(
                "memory_embedding_activation_failed error_category=%s", type(error).__name__
            )

    async def _activate(self) -> None:
        while self._pending:
            self._pending = False
            if self.worker is not None:
                await self.worker.close()
                self.worker = None
            while self._retiring:
                await self._retiring.pop().close()
            if self._pending or not self._subscriptions or not self.enabled:
                continue
            if self._adapter is None and self._connection is None:
                self._adapter = self.prepare_connection(self._settings)
            provider = self._adapter
            if provider is None:
                continue
            if self.jobs is None:
                await self._attach(provider)
            if self.jobs is None or self._pending:
                continue
            if self._settings.memory_embedding_worker_enabled:
                self.worker = MemoryEmbeddingWorker(
                    provider=provider,
                    jobs=self.jobs,
                    interval_seconds=self._settings.memory_embedding_worker_interval_seconds,
                    claim_limit=self._settings.memory_embedding_worker_claim_limit,
                    retry_initial_seconds=self._settings.memory_embedding_retry_initial_seconds,
                    metrics=self.metrics,
                )
                self._facts.set_embedding_scheduler(self.worker)
                await self.worker.start()
            else:
                await self.jobs.reconcile()

    async def _attach(self, provider: EmbeddingProvider) -> None:
        if isinstance(provider, HTTPEmbeddingProvider):
            provider.set_projection(self._settings.memory_embedding_max_text_characters)
        profile = await self.repository.ensure_profile(provider.profile)
        if self._pending:
            return
        self._profile_id = profile.id
        self._builders(profile.profile)
        self.jobs = MemoryEmbeddingJobRepository(
            self.repository.database,
            profile=profile,
            documents=self.documents,
        )
        self._retriever.configure_semantic(
            semantic_index=MemorySemanticIndex(self.repository, documents=self.documents),
            provider=provider,
            profile=profile,
            queries=self.queries,
            metrics=self.metrics,
            query_cache=self.query_cache,
        )

    async def close(self) -> None:
        for remove in self._subscriptions:
            remove()
        self._subscriptions.clear()
        if self._refresh is not None and not self._refresh.done():
            await asyncio.wait((self._refresh,))
        self._facts.set_embedding_scheduler(None)
        if self.worker is not None:
            await self.worker.close()
        if self._adapter is not None:
            await self._adapter.close()

    async def health(self) -> MemoryEmbeddingHealth:
        return await MemoryEmbeddingHealthService(
            enabled=self.enabled,
            provider=self.provider,
            repository=self.repository,
            profile_id=self._profile_id,
            documents=self.documents,
        ).health()

    async def doctor(self) -> int:
        return await MemoryEmbeddingHealthService(
            enabled=self.enabled,
            provider=self.provider,
            repository=self.repository,
            profile_id=self._profile_id,
            documents=self.documents,
        ).doctor()

    async def retry(self, *, actor_person_id: str | None = None) -> int:
        if self.jobs is None:
            raise RuntimeError("memory embedding is not enabled")
        return await self.jobs.retry_failed(actor_person_id=actor_person_id)

    async def rebuild(self, *, actor_person_id: str | None = None) -> int:
        if self.jobs is None:
            raise RuntimeError("memory embedding is not enabled")
        return await self.jobs.reconcile(force=True, actor_person_id=actor_person_id)

    async def purge_old(self, *, actor_person_id: str) -> int:
        if self.jobs is None or self._profile_id is None:
            raise RuntimeError("memory embedding is not enabled")
        return await self.repository.purge_old_profiles(
            current_profile_id=self._profile_id, actor_person_id=actor_person_id
        )
