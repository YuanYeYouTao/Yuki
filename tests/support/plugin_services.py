"""Build the complete Host plugin service bundle from real local dependencies.

Production assembles every ``PluginFacadeServices`` field once per plugin.
Tests start from the same complete bundle and override only the collaborators
they control. Web search and vision default to ``None``: production passes
``None`` when those features are not configured.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from tests.support.model_executor import require_model_executor
from tests.support.service_dependencies import social_service

from yuki.admin.audit import AdminAuditService
from yuki.admin.config_service import RuntimeConfigService
from yuki.automation.repository import AutomationRepository
from yuki.automation.service import AutomationService
from yuki.config import Settings
from yuki.gateway.providers import builtin_provider_catalog
from yuki.gateway.registry import GatewayConnectionRegistry
from yuki.identity.routing import PresenceRouter
from yuki.llm.fake import FakeLLMProvider
from yuki.memory.claim_processor import MemoryClaimProcessor
from yuki.memory.context import MemoryContextService
from yuki.memory.fts import SQLiteMemoryFTSIndex
from yuki.memory.mutation.service import MemoryMutationService
from yuki.memory.query import MemoryQueryBuilder
from yuki.memory.repository import MemoryFactRepository
from yuki.memory.retrieval import MemoryRetriever
from yuki.memory.service import MemoryFactService
from yuki.memory.targets import MemoryTargetResolver
from yuki.persistence.database import Database
from yuki.persistence.repositories import (
    EventLedgerRepository,
    GroupSettingsRepository,
    PeopleRepository,
)
from yuki.persistence.scoped_event_uow import ScopedEventLedgerUnitOfWork
from yuki.plugin_host.audit import PluginAuditService
from yuki.plugin_host.config import BoundConfigFacade
from yuki.plugin_host.event_bus import PluginEventBus
from yuki.plugin_host.facades import HostPluginContext, PluginFacadeServices, PluginInvocation
from yuki.plugin_host.http_client import BoundHttpFacade, SafeHttpClient
from yuki.plugin_host.media_artifacts import PluginMediaArtifactStore
from yuki.plugin_host.notification_repository import PluginNotificationRepository
from yuki.plugin_host.repository import (
    PluginAuditRepository,
    PluginConfigRepository,
    PluginStateRepository,
)
from yuki.plugin_host.secrets import BoundSecretsFacade
from yuki.plugin_host.session_facade import BoundAgentSessionFacade
from yuki.plugin_host.session_repository import PluginAgentSessionRepository
from yuki.plugin_host.storage import BoundStorageFacade
from yuki.services.admin.memory_admin import MemoryAdminService
from yuki.services.agent_runner import AgentRunner
from yuki.services.concurrency import ConcurrencyManager
from yuki.services.image_preprocessor import ImagePreprocessor
from yuki.services.native_media import NativeMediaPreparer
from yuki.services.plugin_sessions import PluginAgentSessionService
from yuki.time.service import TimeContextService
from yuki_plugin_sdk.permissions import PluginPermission


def plugin_services(
    database: Database,
    *,
    plugin_id: str,
    approved_permissions: Iterable[PluginPermission] = (),
    **overrides: Any,
) -> PluginFacadeServices:
    """Return every service production passes; ``overrides`` replace single fields."""

    from tests.conftest import make_settings

    settings = make_settings(database.url)
    approved = frozenset(approved_permissions)

    def pick(name: str, build: Callable[[], Any]) -> Any:
        return overrides.pop(name) if name in overrides else build()

    runtime_config = pick(
        "runtime_config", lambda: RuntimeConfigService(settings=settings, database=database)
    )
    ledger = pick("ledger", lambda: EventLedgerRepository(database))
    people = pick("people", lambda: PeopleRepository(database))
    memories = pick("memories", lambda: MemoryFactService(MemoryFactRepository(database)))
    secrets = pick("secrets", lambda: BoundSecretsFacade(plugin_id=plugin_id, declared_names=()))
    models = require_model_executor(None, provider=FakeLLMProvider())
    concurrency = ConcurrencyManager()

    def agent_sessions() -> Callable[[PluginInvocation], BoundAgentSessionFacade]:
        service = PluginAgentSessionService(
            model_executor=models,
            concurrency=concurrency,
            runtime_config=runtime_config,
            repository=PluginAgentSessionRepository(database),
        )
        return lambda invocation: BoundAgentSessionFacade(
            service=service,
            plugin_id=plugin_id,
            actor_user_id=invocation.actor_person_id,
            current_group_id=invocation.space_id,
            approved_permissions=approved,
            conversation_id=invocation.conversation_id,
        )

    def config_factory() -> Callable[[str | None, str | None], BoundConfigFacade]:
        repository = PluginConfigRepository(database)
        return lambda person, space: BoundConfigFacade(
            repository=repository,
            plugin_id=plugin_id,
            approved_permissions=approved,
            current_user_id=person,
            current_group_id=space,
        )

    defaults: dict[str, Callable[[], Any]] = {
        "social": lambda: social_service(
            database,
            PresenceRouter(
                database, GatewayConnectionRegistry(providers=builtin_provider_catalog())
            ),
            ScopedEventLedgerUnitOfWork(database),
            settings=settings,
            runtime_config=runtime_config,
        ),
        "groups": lambda: GroupSettingsRepository(database),
        "memory_context": lambda: _memory_context(database, people),
        "memory_admin": lambda: _memory_admin(settings, memories, ledger, runtime_config, database),
        "agent_runner": lambda: AgentRunner(models, concurrency),
        "web_provider": lambda: None,
        "vision": lambda: None,
        "automation": lambda: AutomationService(
            settings=settings,
            repository=AutomationRepository(database),
            time_service=TimeContextService(default_timezone=settings.default_timezone),
            audit=AdminAuditService(database),
        ),
        "storage": lambda: BoundStorageFacade(
            repository=PluginStateRepository(database),
            plugin_id=plugin_id,
            approved_permissions=approved,
        ),
        "config_factory": config_factory,
        "http": lambda: BoundHttpFacade(
            client=SafeHttpClient(
                timeout_seconds=settings.plugin_http_timeout_seconds,
                max_response_bytes=settings.plugin_http_max_response_bytes,
            ),
            approved_permissions=approved,
            allowed_hosts=(),
            secrets=secrets,
        ),
        "agent_sessions_factory": agent_sessions,
        "events": PluginEventBus,
        "audit": lambda: PluginAuditService(PluginAuditRepository(database)),
        "notifications": lambda: PluginNotificationRepository(
            database, ScopedEventLedgerUnitOfWork(database)
        ),
        "notification_wake": lambda: _no_wake,
        "media_artifacts": lambda: PluginMediaArtifactStore(
            database, Path(database.engine.url.database).parent / "plugin_artifacts"
        ),
        "native_media": lambda: NativeMediaPreparer(ImagePreprocessor()),
    }
    built = {name: build() for name, build in defaults.items() if name not in overrides}
    return PluginFacadeServices(
        database=database,
        runtime_config=runtime_config,
        ledger=ledger,
        people=people,
        memories=memories,
        secrets=secrets,
        **built,
        **overrides,
    )


def plugin_context(
    database: Database,
    *,
    plugin_id: str,
    approved_permissions: Iterable[PluginPermission] = (),
    **services: Any,
) -> HostPluginContext:
    """A Host context over :func:`plugin_services`, as production's context factory builds."""

    approved = tuple(approved_permissions)
    return HostPluginContext(
        plugin_id=plugin_id,
        approved_permissions=approved,
        services=plugin_services(
            database,
            plugin_id=plugin_id,
            approved_permissions=approved,
            **services,
        ),
    )


def _memory_context(database: Database, people: PeopleRepository) -> MemoryContextService:
    return MemoryContextService(
        query_builder=MemoryQueryBuilder(MemoryTargetResolver(people)),
        retriever=MemoryRetriever(
            repository=MemoryFactRepository(database),
            lexical_index=SQLiteMemoryFTSIndex(database),
        ),
    )


def _memory_admin(
    settings: Settings,
    memories: MemoryFactService,
    ledger: EventLedgerRepository,
    runtime_config: RuntimeConfigService,
    database: Database,
) -> MemoryAdminService:
    return MemoryAdminService(
        settings=settings,
        memories=memories,
        audit=AdminAuditService(database),
        mutations=MemoryMutationService(
            settings=settings,
            facts=memories,
            processor=MemoryClaimProcessor(settings=settings, facts=memories),
            ledger=ledger,
        ),
        ledger=ledger,
        runtime_config=runtime_config,
    )


def _no_wake() -> None:
    return None
