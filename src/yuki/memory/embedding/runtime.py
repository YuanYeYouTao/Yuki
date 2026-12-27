"""Composition boundary for provider, derived indexes, reconciliation, and worker."""

from __future__ import annotations

from typing import Any

from yuki.config import Settings
from yuki.memory.embedding.health import MemoryEmbeddingHealthService
from yuki.memory.embedding.jobs import MemoryEmbeddingJobRepository
from yuki.memory.embedding.metrics import MemoryEmbeddingMetrics
from yuki.memory.embedding.models import EmbeddingProviderProfile, MemoryEmbeddingHealth
from yuki.memory.embedding.openai_compatible import OpenAICompatibleEmbeddingProvider
from yuki.memory.embedding.provider import EmbeddingProvider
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
        self.provider = provider or self._build_provider(settings, connection, api_key)
        projection = self.provider.profile if self.provider else connection
        self.documents = EmbeddingDocumentBuilder(
            template_version=projection.document_template_version
            if projection
            else settings.memory_embedding_document_template_version,
            max_characters=self.provider.profile.max_characters
            if self.provider
            else settings.memory_embedding_max_text_characters,
        )
        self.queries = EmbeddingQueryBuilder(
            template_version=self.documents.template_version,
            max_characters=self.documents.max_characters,
        )
        self.metrics = MemoryEmbeddingMetrics()
        self.query_cache = QueryEmbeddingCache(
            ttl_seconds=settings.memory_embedding_query_cache_ttl_seconds,
            max_entries=settings.memory_embedding_query_cache_max_entries,
        )
        self.jobs: MemoryEmbeddingJobRepository | None = None
        self.worker: MemoryEmbeddingWorker | None = None
        self._profile_id: int | None = None

    @classmethod
    async def check_connection(
        cls, settings: Settings, connection: EmbeddingConnection | None, api_key: str
    ) -> EmbeddingProviderProfile | None:
        """Resolve the startup adapter's exact index identity without sending a request."""
        provider = cls._build_provider(settings, connection, api_key)
        if provider is None:
            return None
        await provider.close()
        return provider.profile

    @staticmethod
    def _build_provider(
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
        return (
            self._connection.enabled
            if self._connection
            else self._settings.memory_embedding_enabled
        )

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
        if self.provider is None:
            return
        profile = await self.repository.ensure_profile(self.provider.profile)
        self._profile_id = profile.id
        self.jobs = MemoryEmbeddingJobRepository(
            self.repository.database,
            profile=profile,
            documents=self.documents,
        )
        semantic = MemorySemanticIndex(self.repository, documents=self.documents)
        self._retriever.configure_semantic(
            semantic_index=semantic,
            provider=self.provider,
            profile=profile,
            queries=self.queries,
            metrics=self.metrics,
            query_cache=self.query_cache,
        )
        if self._settings.memory_embedding_worker_enabled:
            self.worker = MemoryEmbeddingWorker(
                provider=self.provider,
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

    async def close(self) -> None:
        self._facts.set_embedding_scheduler(None)
        if self.worker is not None:
            await self.worker.close()
        if self.provider is not None:
            await self.provider.close()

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
