"""Application resource container and lifecycle management."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel

from yuki import __version__
from yuki.adapters.onebot.catchup import OneBotReconnectCatchup
from yuki.adapters.onebot.lifecycle import (
    OneBotConnectionMonitor,
    configure_process_onebot_monitor,
)
from yuki.admin.config_files import ConfigFileService
from yuki.admin.config_service import RuntimeConfigService
from yuki.admin.models import VisionRuntimeConfig
from yuki.admin.platform_files import PlatformConfig
from yuki.application.lifecycle import LifecycleRegistry
from yuki.application.modules import (
    AdminModule,
    AutomationModule,
    ConversationModule,
    MediaModule,
    ModelRuntimeModule,
    PersistenceModule,
    PluginModule,
    WebModule,
)
from yuki.application.modules.admin_api import build_admin_api
from yuki.application.modules.asr import build_asr
from yuki.application.watchdog import Watchdog
from yuki.character.avatar import AvatarStore, CharacterAvatars
from yuki.character.repository import CharacterRepository
from yuki.character.soul import CharacterSoul
from yuki.client_api.automations import ClientAutomations
from yuki.client_api.capabilities import ClientCapabilities
from yuki.client_api.computer import ClientComputer
from yuki.client_api.files import ClientFiles
from yuki.client_api.http import ClientApi
from yuki.client_api.identity import ClientIdentityService
from yuki.client_api.memory import ClientMemory
from yuki.client_api.messages import ClientMessages
from yuki.client_api.prompts import ClientPrompts
from yuki.client_api.views import ClientViews
from yuki.client_api.works import ClientWorks
from yuki.concurrency import ConcurrencyManager
from yuki.config import Settings
from yuki.conversation.media_service import ConversationMediaService
from yuki.conversation.uploads import ConversationUploads
from yuki.drawing.service import DrawingService
from yuki.emoji.library import EmojiLibrary
from yuki.external_agents.service import ExternalAgentService
from yuki.gateway.health import GatewayHealthSource, platform_health
from yuki.gateway.platforms import PlatformGateways
from yuki.gateway.providers import builtin_provider_catalog
from yuki.gateway.providers.app.ingress import AppGateway
from yuki.gateway.registry import GatewayConnectionRegistry, configure_process_registry
from yuki.identity.bootstrap import bootstrap_settings_identity
from yuki.identity.canonical_uow import CanonicalIngressUnitOfWork
from yuki.identity.ingress import CanonicalIngressResolver
from yuki.identity.routing import PresenceRouter, RouteMonitor
from yuki.identity.write_settings import configure_identity_write_settings
from yuki.media.io import media_io
from yuki.memory.embedding.runtime import MemoryEmbeddingRuntime
from yuki.memory.episode_index import EpisodeIndex
from yuki.memory.resident import ResidentMemory
from yuki.model_runtime.health import model_fallback_facts
from yuki.model_runtime.models import ModelTask
from yuki.model_runtime.profiles import load_model_profile_catalog, model_profile_environment
from yuki.persistence.database import Database
from yuki.plugin_host.background_turns import PluginBackgroundTurnWorker
from yuki.plugin_host.config import BoundConfigFacade
from yuki.plugin_host.extension_registry import ExtensionKind
from yuki.plugin_host.facades import (
    HostPluginContext,
    PluginFacadeServices,
    PluginInvocation,
    ToolRuntimeProjection,
)
from yuki.plugin_host.http_client import BoundHttpFacade
from yuki.plugin_host.main_turn import resume_plugin_work
from yuki.plugin_host.manifest import PluginManifest
from yuki.plugin_host.media_artifacts import PluginMediaArtifactStore
from yuki.plugin_host.notification_delivery import (
    PlatformNotificationTransport,
    PluginNotificationOutboxWorker,
)
from yuki.plugin_host.notification_repository import PluginNotificationRepository
from yuki.plugin_host.secrets import BoundSecretsFacade
from yuki.plugin_host.session_facade import BoundAgentSessionFacade
from yuki.plugin_host.storage import BoundStorageFacade
from yuki.runtime.subagent_repository import SubagentRepository
from yuki.runtime.subagent_scheduler import SubagentScheduler
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_scheduler import WorkScheduler
from yuki.runtime.work_source import PluginBackgroundWorkSource, PluginInvocationWorkSource
from yuki.sandbox.client import SandboxClient
from yuki.sandbox.completion_receiver import CompletionReceiver
from yuki.sandbox.continuation_worker import SandboxContinuationWorker
from yuki.sandbox.task_repository import SandboxTaskRepository
from yuki.services.autonomous_groups import AutonomousGroupService
from yuki.services.client_link import ClientLinkCommands
from yuki.services.command_service import CommandService
from yuki.services.commands.ops import attach_ops
from yuki.services.commands.ops_facts import ManagementFacts
from yuki.services.commands.ops_trace import TraceReader
from yuki.services.commands.personal import attach_personal
from yuki.services.commands.skill_catalog import SKILL
from yuki.services.commands.skills import SkillCommands
from yuki.services.effect_gate import ConversationEffectGate
from yuki.services.group_recovery import NativeGroupRecovery
from yuki.services.main_agent_backend import MainAgentBackend
from yuki.services.native_media import NativeMediaPreparer
from yuki.services.plugin_events import publish_notification
from yuki.services.proactive_turns import ProactivePrivateTurns
from yuki.services.processing_status import ProcessingStatusService
from yuki.services.processor import MessageProcessor, ProcessResult
from yuki.services.semantic_participation import SemanticParticipationService
from yuki.services.subagent_execution import SubagentExecution, SubagentExecutionDependencies
from yuki.services.turn_coordinator import ConversationTurnCoordinator
from yuki.services.work_resume import WorkResumeDependencies, WorkResumer
from yuki.skills.directory import SkillDirectory
from yuki.skills.store import SkillStore
from yuki.social.service import SocialService
from yuki.time.service import TimeContextService
from yuki.tool_results.artifacts import ToolArtifactRepository
from yuki.tool_results.recorder import ToolReceiptRepository
from yuki.vision.base import VisionProvider
from yuki.vision.video import VideoWatcher
from yuki.workspace.inspect import WorkspaceInspector
from yuki.workspace.service import WorkspaceService
from yuki.workspace.short_state import ShortState
from yuki.workspace.store import WorkspaceStore
from yuki_plugin_sdk.events import EventName
from yuki_plugin_sdk.permissions import PluginPermission

if TYPE_CHECKING:
    from yuki_participation.self_report import SelfDelta

    from yuki.conversation.ordinary_admission import OrdinaryParticipationBinding
    from yuki.domain.messages import ChatResponse
    from yuki.model_runtime.pool import ModelClientPool
    from yuki.model_runtime.profiles import ModelProfileCatalog
    from yuki.services.agent_tools import ToolRuntime


logger = logging.getLogger(__name__)


class ApplicationContainer:
    """Own all external resources for the NoneBot application lifespan."""

    def __init__(
        self,
        settings: Settings,
        *,
        database: Database | None = None,
        owns_database: bool = False,
        runtime_config: RuntimeConfigService | None = None,
        vision_provider: VisionProvider | None = None,
        workspace_store: WorkspaceStore | None = None,
    ) -> None:
        default_web_mode = settings.web.mode
        profiles = load_model_profile_catalog(
            settings.model_profiles_file,
            environment=model_profile_environment(settings),
            web_mode=settings.web.mode,
            search_backend=settings.web.web_search_backend,
        )
        if profiles.search is not None and profiles.search.mode is not None:
            # The profile file chooses the web mode before any service sees Settings.
            settings = Settings(
                _env_file=None,
                **{**settings.model_dump(), "web_mode": profiles.search.mode},
            )
            if runtime_config is not None:
                runtime_config.activate_settings(settings)
        self.settings = settings
        store = workspace_store or WorkspaceStore(settings.workspace_directory)
        self.started_at = time.monotonic()
        self.lifecycle = LifecycleRegistry()
        persistence = PersistenceModule(
            settings,
            lifecycle=self.lifecycle,
            database=database,
            owns_database=owns_database,
            runtime_config=runtime_config,
        ).build()
        self.persistence = persistence
        self.database = persistence.database
        self.runtime_config = persistence.runtime_config
        self.lifecycle.register("application_identity", start=self._initialize_identity)
        self.gateway_providers = builtin_provider_catalog(
            qq_transfer_root=settings.social_transfer_directory,
            qq_gateway_root=settings.social_gateway_transfer_directory,
        )
        self.gateway_registry = GatewayConnectionRegistry(providers=self.gateway_providers)
        configure_process_registry(self.gateway_registry)
        self.onebot_monitor = OneBotConnectionMonitor(
            self.gateway_registry,
            onebot_access_token=settings.onebot_access_token,
        )
        configure_process_onebot_monitor(self.onebot_monitor)
        self.presence_router = PresenceRouter(self.database, self.gateway_registry)
        self.route_monitor = RouteMonitor(self.presence_router)
        self.tool_receipts = ToolReceiptRepository(
            self.database,
            reflection_settings=settings,
        )
        self.tool_artifacts = ToolArtifactRepository(
            self.database,
            settings.data_directory / "tool_artifacts",
            retention_seconds=settings.tooling_result_artifact_retention_seconds,
            max_media_bytes=lambda: settings.vision_max_prepared_bytes,
        )
        self.conversation_scopes = persistence.conversation_scopes
        self.scoped_events = persistence.scoped_events
        self.groups = persistence.groups
        self.people = persistence.people
        self.ledger = persistence.ledger
        self.memory_audit = persistence.memory_audit
        self.memory_metrics = persistence.memory_metrics
        self.time_context = TimeContextService(
            default_timezone=lambda: settings.default_timezone,
        )
        model_runtime = ModelRuntimeModule(
            settings.model_runtime,
            profiles,
            self.database,
            lifecycle=self.lifecycle,
        ).build()
        self.model_runtime = model_runtime
        self.model_profiles = profiles
        embedding_connection = self.model_profiles.embedding
        self.memory_embeddings = MemoryEmbeddingRuntime(
            settings=settings,
            database=self.database,
            facts=persistence.memories,
            retriever=persistence.memory_context.retriever,
            connection=embedding_connection,
            api_key=model_runtime.clients.api_key_for_alias(embedding_connection.api_key_env)
            if embedding_connection
            else "",
        )
        self.runtime_config.activation_checks["memory.embedding_enabled"] = (
            self.memory_embeddings.validate_activation
        )
        self.runtime_config.activation_checks["vision.enabled"] = lambda candidate: (
            candidate.vision.validate_provider()
        )
        self.model_invocations = model_runtime.invocations
        self.models = model_runtime.executor
        settings.on_change(
            ("global_llm_concurrency",),
            lambda: self.models.set_concurrency(settings.global_llm_concurrency),
        )
        settings.on_change(
            ("memory_self_reflection_timeout_seconds", "memory_self_reflection_quiet_seconds"),
            lambda: self.models.update_reflection_settings(
                timeout_seconds=settings.memory_self_reflection_timeout_seconds,
                quiet_seconds=settings.memory_self_reflection_quiet_seconds,
            ),
        )
        traces = self.models.traces
        assert traces is not None
        settings.on_change(
            ("execution_trace_retention_days", "execution_trace_max_payload_bytes"),
            lambda: traces.set_limits(
                settings.execution_trace_retention_days, settings.execution_trace_max_payload_bytes
            ),
        )
        web_module = WebModule(
            settings,
            lifecycle=self.lifecycle,
            catalog=self.model_profiles,
            clients=model_runtime.clients,
            invocations=self.model_invocations,
        )
        self.web_provider = web_module.build().provider
        media = MediaModule(
            settings=settings,
            analyses=persistence.media_analyses,
            lifecycle=self.lifecycle,
            provider=vision_provider,
            connection=self.model_profiles.vision,
            api_key=model_runtime.clients.api_key_for_alias(self.model_profiles.vision.api_key_env)
            if self.model_profiles.vision
            else "",
            models=self.models,
        ).build()

        self.asr = build_asr(
            settings,
            self.lifecycle,
            connection=self.model_profiles.asr,
            api_key=model_runtime.clients.api_key_for_alias(self.model_profiles.asr.api_key_env)
            if self.model_profiles.asr
            else "",
        )
        self.media = media
        self.concurrency = ConcurrencyManager()
        self.turn_coordinator = ConversationTurnCoordinator(
            interrupt_autonomous_on_new_message=(
                settings.conversation_interrupt_autonomous_on_new_message
            ),
        )
        self.conversation_effect_gate = ConversationEffectGate()
        self.processing_status = ProcessingStatusService(
            self.presence_router, self.gateway_registry
        )

        self.sandbox_tasks = SandboxTaskRepository(self.database)
        self.sandbox_client = SandboxClient(settings.sandbox_socket, tasks=self.sandbox_tasks)
        self.external_agents = ExternalAgentService(
            self.database, self.sandbox_tasks, sandbox_client=self.sandbox_client
        )
        self.sandbox_client.local_devices = self.external_agents.local_devices
        self.client_identity = ClientIdentityService(self.database, self.presence_router)
        self.sandbox_completions = CompletionReceiver(
            self.sandbox_client, self.sandbox_tasks, external_agents=self.external_agents
        )
        videos = VideoWatcher(self.models)
        self.conversation_media = ConversationMediaService(
            self.database,
            settings.conversation_media_cache_directory,
            media.resolver,
            media.image_preprocessor,
            gateway_registry=self.gateway_registry,
            max_prepared_bytes=lambda: settings.vision_max_prepared_bytes,
            videos=videos,
        )
        self.workspace_service = WorkspaceService(
            store,
            sandbox=self.sandbox_client,
            conversation_media=self.conversation_media,
            visual_inspector=WorkspaceInspector(
                store,
                media.image_preprocessor,
                max_prepared_bytes=lambda: settings.vision_max_prepared_bytes,
                videos=videos,
            ),
        )

        self.drawings = DrawingService(
            models=self.models,
            tasks=self.sandbox_tasks,
            workspace=self.workspace_service,
            resolver=media.resolver,
        )
        self.sandbox_client.drawings = self.drawings

        async def sticker_vision_runtime() -> VisionRuntimeConfig:
            return (await self.runtime_config.snapshot()).vision

        self.emoji_library = EmojiLibrary(
            workspace=self.workspace_service,
            preprocessor=media.image_preprocessor,
            vision=media.vision,
            vision_runtime=sticker_vision_runtime,
        )
        self.social_service = SocialService(
            self.database,
            self.presence_router,
            persistence.scoped_events,
            runtime_config=self.runtime_config,
            workspace_service=self.workspace_service,
            emoji_library=self.emoji_library,
        )
        self.emoji_delivery = self.social_service.emoji_delivery
        self.gateway_registry.on_ready = self.social_service.wake_deliveries
        self.resident_memory = ResidentMemory(self.database)
        self.episode_index = EpisodeIndex(
            self.database, timezone=lambda: settings.memory_dream_timezone
        )
        self.skill_directory = SkillDirectory(self.database)
        self.conversation_module = ConversationModule(
            settings=settings,
            persistence=persistence,
            model_runtime=model_runtime,
            runtime_config=self.runtime_config,
            concurrency=self.concurrency,
            turns=self.turn_coordinator,
            effect_gate=self.conversation_effect_gate,
            web_provider=self.web_provider,
            memory_embeddings=self.memory_embeddings,
            tool_artifacts=self.tool_artifacts,
            tool_receipts=self.tool_receipts,
            processing_status=self.processing_status,
            social=self.social_service,
            workspace=self.workspace_service,
            sandbox=self.sandbox_client,
            external_agents=self.external_agents,
            short_state=ShortState(store),
            observe_main_response=self._observe_main_response,
            participation_runtime_context=self._participation_runtime_context,
            resident=self.resident_memory,
            episodes=self.episode_index,
            skills=self.skill_directory,
        )
        conversation = self.conversation_module.build()
        self.conversation = conversation
        self.agent_tools = conversation.agent_tools
        self.chat = conversation.chat
        self.runtime = self.chat.runtime
        self.main_agent_contract = self.chat.main_contract

        works = WorkRepository(self.database)
        self.sandbox_continuations = SandboxContinuationWorker(works)

        async def resume_plugin(
            work: dict[str, Any], source: PluginInvocationWorkSource | PluginBackgroundWorkSource
        ) -> None:
            if isinstance(source, PluginBackgroundWorkSource):
                await self.plugin_background_turns.resume_work(work, source)
            else:
                await resume_plugin_work(self._plugin_contexts.get, work, source)

        self.work_resumer = WorkResumer(
            works,
            WorkResumeDependencies(
                settings=self.settings,
                ledger=self.ledger,
                conversation_scopes=self.conversation_scopes,
                turn_coordinator=self.turn_coordinator,
                concurrency=self.concurrency,
                runtime_config=self.runtime_config,
                sandbox_tasks=self.sandbox_tasks,
                active_bindings=self.runtime.bindings,
                generate_wakeup=self.chat.generate_main_agent_wakeup,
                generate_self=self.chat.generate_self_initiative,
                resume_plugin=resume_plugin,
                generate_origin=self.chat.generate_origin_turn,
                deployment=self.chat.work_deployment,
            ),
        )
        self.work_scheduler = WorkScheduler(
            works,
            self.work_resumer.resume,
            chat_admission_enabled=lambda: settings.runtime_work_enabled,
        )
        self.runtime.bindings.on_yield = self.work_scheduler.wake_after_yield
        children = SubagentRepository(works)
        self._plugin_contexts: dict[str, HostPluginContext] = {}
        self.subagent_execution = SubagentExecution(
            works,
            children,
            SubagentExecutionDependencies(
                active_bindings=self.runtime.bindings,
                ledger=self.ledger,
                runtime_config=self.runtime_config,
                sandbox_tasks=self.sandbox_tasks,
                sandbox_client=self.sandbox_client,
                runner=self.runtime.runner,
                load_tools=self.main_agent_contract.definitions,
                open_memory=self.chat.open_memory_session,
                open_self_memory=self.chat.open_self_memory_session,
                static_messages=self.chat._prompt_composer.static_messages,
                lookup_plugin_host=self._plugin_contexts.get,
                backend_factory=lambda runtime, host: MainAgentBackend(
                    self.chat, runtime, plugin_host=host
                ),
                web_capabilities=self.chat.web_capabilities,
                deployment=self.chat.work_deployment,
            ),
        )
        self.subagent_scheduler = SubagentScheduler(
            works,
            children,
            self.subagent_execution,
            admission_enabled=self.settings.subagents_enabled,
            external_agents=self.external_agents,
            max_concurrency=self.settings.subagent_concurrency,
        )

        def update_workers() -> None:
            self.subagent_scheduler.admission_enabled = settings.subagents_enabled
            self.subagent_scheduler.max_concurrency = settings.subagent_concurrency
            self.chat.work_deployment.subagents_enabled = settings.subagents_enabled

        settings.on_change(("subagents_enabled", "subagent_concurrency"), update_workers)
        self.runtime.register_worker("runtime_work", self.work_scheduler)
        self.runtime.register_worker("subagents", self.subagent_scheduler)
        self.memory_mutations = conversation.memory_mutations
        self.memory_maintenance_worker = conversation.memory_maintenance_worker
        self.memory_self_reflection_worker = conversation.memory_self_reflection_worker
        self.memory_dream_worker = conversation.memory_dream_worker
        admin = AdminModule(
            settings=settings,
            database=self.database,
            runtime_config=self.runtime_config,
            memories=persistence.memories,
            memory_context=persistence.memory_context,
            memory_index=persistence.memory_index,
            memory_embeddings=self.memory_embeddings,
            memory_audit=self.memory_audit,
            memory_maintenance=self.memory_maintenance_worker,
            memory_mutations=self.memory_mutations,
            ledger=self.ledger,
            memory_self_reflection=self.memory_self_reflection_worker,
            memory_dream=self.memory_dream_worker,
        ).build()
        self.admin = admin
        self.memory_admin = admin.memories
        self.automation_module = AutomationModule(
            settings=settings,
            database=self.database,
            chat=self.chat,
            runtime_config=self.runtime_config,
            time_service=self.time_context,
            admin_audit=admin.audit,
            conversation_scopes=self.conversation_scopes,
            turns=self.turn_coordinator,
            concurrency=self.concurrency,
            work_repository=works,
        )
        automation = self.automation_module.build()
        self.automation_bundle = automation
        self.automation_repository = automation.repository
        self.automation = automation.service
        self.chat.set_automation_tools(automation.tools)
        self.automation_worker = automation.worker
        self.plugin_notification_repository = PluginNotificationRepository(
            self.database,
            self.scoped_events,
        )
        self.plugin_media_artifacts = PluginMediaArtifactStore(
            self.database, settings.data_directory / "plugin_artifacts"
        )
        self.plugin_notification_outbox = PluginNotificationOutboxWorker(
            repository=self.plugin_notification_repository,
            artifacts=self.plugin_media_artifacts,
            workspace_store=store,
            ledger=self.ledger,
            transport=PlatformNotificationTransport(
                database=self.database,
                router=self.presence_router,
            ),
            effect_gate=self.conversation_effect_gate,
            effect_gate_timeout_seconds=lambda: settings.conversation_effect_gate_timeout_seconds,
        )
        self.plugin_background_turns = PluginBackgroundTurnWorker(
            repository=self.plugin_notification_repository,
            ledger=self.ledger,
            runtime_config=self.runtime_config,
            chat=self.chat,
            turns=self.turn_coordinator,
            conversation_scopes=self.conversation_scopes,
        )
        self.plugin_module = PluginModule(
            settings=settings.plugins,
            yuki_version=__version__,
            database=self.database,
            models=self.models,
            concurrency=self.concurrency,
            runtime_config=self.runtime_config,
            prompt_registry=conversation.prompt_registry,
            context_factory=self._create_plugin_context,
            plugin_invocation_scope=self._plugin_invocation_scope,
            on_activated=self._activate_plugin_extensions,
            on_deactivated=self._deactivate_plugin_extensions,
        )
        plugins = self.plugin_module.build()
        self.plugins = plugins
        settings.on_change(
            tuple(type(settings.plugins).model_fields),
            lambda: plugins.configure(settings.plugins),
        )
        self.plugin_events = plugins.events
        self.plugin_manager = plugins.manager

        self.semantic_participation = SemanticParticipationService(
            database=self.database,
            settings=settings,
            ledger=self.ledger,
            runtime_config=self.runtime_config,
            validate_turn_snapshot=self.chat.validate_turn_snapshot,
            promote=self._promote_semantic_event,
            traces=self.models.traces,
        )
        self.config_files = ConfigFileService(
            settings,
            self.model_profiles,
            model_executor=self.models,
            oauth_accounts=model_runtime.accounts,
            web_module=web_module,
            default_web_mode=default_web_mode,
            activate_connections=self._activate_connections,
            embeddings=self.memory_embeddings,
            semantic=self.semantic_participation,
        )

        self.character = CharacterRepository(self.client_identity, settings)
        self.soul = CharacterSoul(self.client_identity, settings)

        character_avatars = CharacterAvatars(
            self.character,
            AvatarStore(settings.data_directory / "character-assets" / "avatars"),
        )
        self.gateway_health_sources: dict[str, GatewayHealthSource] = {}
        if settings.onebot_access_token.strip() or self.onebot_monitor.snowluma_configured():
            self.gateway_health_sources["qq"] = self.onebot_monitor.health
        self.platform_gateways = PlatformGateways(
            settings.platforms_file, self.gateway_health_sources
        )
        self._register_platform_gateways()
        self.admin_api = build_admin_api(self)

        client_links = ClientLinkCommands(
            self.client_identity, self.gateway_registry, self.settings.client_public_url
        )
        self.chat.set_plugin_tools(plugins.tools)

        self.autonomous_groups = AutonomousGroupService(
            runtime_config=self.runtime_config,
            participation=self.semantic_participation,
        )
        self.command_service = CommandService(
            admin_operations=self.admin_api.commands,
            admin_queries=self.admin_api.queries,
            conversation_scopes=self.conversation_scopes,
            settings=settings,
            people=self.people,
            memories=persistence.memories,
            concurrency=self.concurrency,
            platform_connected=lambda scope: (
                self.gateway_registry.snapshot_presence(
                    presence_id=scope.presence_id or "",
                    platform=scope.platform,
                    external_account_id=scope.bot_user_id,
                ).health.value
                == "connected"
            ),
            model_executor=self.models,
            runtime_config=self.runtime_config,
            memory_admin=self.memory_admin,
            preference_admin=admin.preferences,
            vision_service=media.vision,
            automation_service=self.automation,
            automation_repository=self.automation_repository,
            automation_worker=self.automation_worker,
            turn_coordinator=self.turn_coordinator,
            plugin_commands=plugins.commands,
            model_invocations=self.model_invocations,
            external_agents=self.external_agents,
            chat_tools=self.chat.main_contract.definitions,
        )
        self.sandbox_client.command_secrets = self.command_service.secrets.store
        self.people.command_secrets = self.command_service.secrets.store
        self.chat.set_management_tools(self.command_service.management)
        commands = self.command_service.management.commands
        self.management_facts = ManagementFacts(self)
        self.trace_reader = TraceReader(self)
        attach_ops(self, commands)
        attach_personal(self, commands)
        skills = SkillCommands(
            commands.operations.executor,
            SkillStore(self.database),
            self.skill_directory,
            settings,
            self.config_files,
            self.command_service.secrets.store,
            store,
        )
        commands.attach(SKILL, skills.run, impact=skills.impact, entries=skills.entries)
        self.canonical_ingress = CanonicalIngressResolver(
            self.database,
            self.gateway_registry,
            self.presence_router,
        )
        self.canonical_uow = CanonicalIngressUnitOfWork(
            self.database,
            self.presence_router,
        )
        self.processor = MessageProcessor(
            conversation_media=self.conversation_media,
            asr_service=self.asr,
            settings=settings,
            ledger=self.ledger,
            conversation_scopes=self.conversation_scopes,
            effect_gate=self.conversation_effect_gate,
            groups=self.groups,
            private_users=persistence.private_users,
            chat=self.chat,
            rate_limiter=conversation.rate_limiter,
            concurrency=self.concurrency,
            canonical_ingress=self.canonical_ingress,
            client_links=client_links,
            group_recovery=NativeGroupRecovery(
                settings, self.database, self.gateway_registry, self.presence_router
            ),
            canonical_uow=self.canonical_uow,
            people=self.people,
            autonomous_groups=self.autonomous_groups,
            runtime_config=self.runtime_config,
            command_service=self.command_service,
            direct_plugin_commands=plugins.direct_commands,
            turn_coordinator=self.turn_coordinator,
            event_publisher=self.plugin_events,
            emoji_library=self.emoji_library,
        )
        self.processor.set_participation(self.semantic_participation)
        self.onebot_catchup = OneBotReconnectCatchup(
            database=self.database,
            settings=settings,
            registry=self.gateway_registry,
            monitor=self.onebot_monitor,
            processor_provider=lambda: self.processor,
        )
        self.onebot_monitor.on_recovered = self.onebot_catchup.schedule
        self.lifecycle.register(
            "onebot_lifecycle",
            start=self.onebot_monitor.start,
            close=self._close_onebot_lifecycle,
        )

        self.app_gateway = AppGateway(
            self.database, self.gateway_registry, self.processor, self.social_service
        )
        self.acp_gateway = AppGateway(
            self.database,
            self.gateway_registry,
            self.processor,
            self.social_service,
            platform="acp",
        )
        client_gateways = {"app": self.app_gateway, "acp": self.acp_gateway}
        client_prompts = ClientPrompts(
            self.client_identity,
            client_gateways,
            self.runtime.bindings,
            concurrency=self.concurrency,
        )
        self.client_computer = ClientComputer(self.client_identity, self.sandbox_client)
        client_works = ClientWorks(
            self.client_identity,
            client_gateways,
            external_agents=self.external_agents,
            computer=self.client_computer,
        )
        client_views = ClientViews(
            self.client_identity,
            client_works,
            self.models.traces,
            character=self.character,
            soul=self.soul,
            computer=self.client_computer,
        )
        client_files = ClientFiles(
            ConversationUploads(self.client_identity, self.conversation_media),
            client_views,
            self.workspace_service.store,
        )
        self.client_api = ClientApi(
            self.client_identity,
            ClientMessages(
                self.client_identity, client_gateways, client_files, prompts=client_prompts
            ),
            client_works,
            client_views,
            client_files,
            client_prompts,
            self.character,
            self.soul,
            character_avatars,
            memory=ClientMemory(
                self.client_identity, persistence.memories, self.memory_mutations, self.app_gateway
            ),
            automations=ClientAutomations(
                self.client_identity, self.automation_repository, self.automation
            ),
            capabilities=ClientCapabilities(
                self.client_identity, self.plugin_manager, self.sandbox_client
            ),
            computer=self.client_computer,
        )
        self._cleanup_stop = asyncio.Event()
        self._cleanup_wake = asyncio.Event()
        settings.on_change(("processed_event_cleanup_seconds",), self._cleanup_wake.set)
        self._cleanup_task: asyncio.Task[None] | None = None
        self._cleanup_last_error: str | None = None
        self.watchdog = self._build_watchdog()
        settings.on_change(("watchdog_check_interval_seconds",), self.watchdog.check_requested.set)
        self.models.fallback_event = self.watchdog.check_requested
        self._register_lifecycle()

    async def _promote_semantic_event(
        self, event_id: int, binding: OrdinaryParticipationBinding
    ) -> ProcessResult:
        return await self.processor.promote_committed_event(
            event_id, binding, reason="semantic_invitation"
        )

    async def _observe_main_response(
        self, runtime: ToolRuntime, sequence: int, response: ChatResponse, delta: SelfDelta | None
    ) -> None:
        await self.semantic_participation.observe_main_response(runtime, sequence, response, delta)

    async def _participation_runtime_context(self, runtime: ToolRuntime) -> dict[str, Any] | None:
        return await self.semantic_participation.runtime_context(runtime)

    def _activate_connections(
        self, catalog: ModelProfileCatalog, clients: ModelClientPool, changed: set[str]
    ) -> None:
        """Swap only changed services in the same loop step as their model routes."""
        if "vision" in changed:
            vision = catalog.vision
            self.media.activate_connection(
                vision, clients.api_key_for_alias(vision.api_key_env) if vision else ""
            )
        if "asr" in changed:
            asr = catalog.asr
            self.asr.activate_connection(
                asr, clients.api_key_for_alias(asr.api_key_env) if asr else ""
            )
        self.model_profiles = catalog

    def _create_plugin_context(
        self,
        manifest: PluginManifest,
        permissions: frozenset[PluginPermission],
    ) -> HostPluginContext:
        schema_items = self.plugins.extensions.list(
            plugin_id=manifest.id,
            kind=ExtensionKind.CONFIG_SCHEMA,
        )
        config_schema = (
            cast(type[BaseModel], schema_items[0].registration) if schema_items else None
        )

        def config_factory(
            current_user_id: str | None,
            current_group_id: str | None,
        ) -> BoundConfigFacade:
            return BoundConfigFacade(
                repository=self.plugins.config_values,
                plugin_id=manifest.id,
                approved_permissions=permissions,
                schema=config_schema,
                current_user_id=current_user_id,
                current_group_id=current_group_id,
            )

        def session_factory(invocation: PluginInvocation) -> BoundAgentSessionFacade:
            return BoundAgentSessionFacade(
                service=self.plugins.sessions,
                plugin_id=manifest.id,
                actor_user_id=invocation.actor_person_id,
                current_group_id=invocation.space_id,
                approved_permissions=permissions,
                conversation_id=invocation.conversation_id,
            )

        secrets = BoundSecretsFacade(
            plugin_id=manifest.id,
            declared_names=manifest.secrets,
        )
        context = HostPluginContext(
            plugin_id=manifest.id,
            approved_permissions=permissions,
            scheduler_task_limit=lambda: min(
                manifest.limits.background_tasks,
                self.settings.plugin_background_task_limit,
            ),
            services=PluginFacadeServices(
                social=self.social_service,
                approval_revision=manifest.manifest_hash,
                database=self.database,
                ledger=self.ledger,
                people=self.people,
                groups=self.groups,
                memories=self.persistence.memories,
                memory_context=self.persistence.memory_context,
                memory_admin=self.memory_admin,
                runtime_config=self.runtime_config,
                agent_runner=self.runtime.runner,
                web_provider=self.web_provider,
                vision=self.media.vision,
                automation=self.automation,
                storage=BoundStorageFacade(
                    repository=self.plugins.state,
                    plugin_id=manifest.id,
                    approved_permissions=permissions,
                    storage_mb=manifest.limits.storage_mb,
                ),
                config_factory=config_factory,
                secrets=secrets,
                http=BoundHttpFacade(
                    client=self.plugins.http,
                    approved_permissions=permissions,
                    allowed_hosts=manifest.network.allowed_hosts,
                    secrets=secrets,
                    http_concurrency=manifest.limits.http_concurrency,
                ),
                agent_sessions_factory=session_factory,
                events=self.plugin_events,
                audit=self.plugins.audit,
                notifications=self.plugin_notification_repository,
                notification_wake=self._wake_plugin_notifications,
                media_artifacts=self.plugin_media_artifacts,
                native_media=NativeMediaPreparer(
                    self.media.image_preprocessor,
                    max_bytes=lambda: self.settings.vision_max_prepared_bytes,
                ),
                media_storage_mb=manifest.limits.storage_mb,
            ),
        )
        self._plugin_contexts[manifest.id] = context
        return context

    def _wake_plugin_notifications(self) -> None:
        self.plugin_notification_outbox.wake()
        self.plugin_background_turns.wake()

    def _plugin_invocation_scope(self, plugin_id: str, runtime: ToolRuntimeProjection) -> object:
        context = self._plugin_contexts.get(plugin_id)
        if context is None:
            raise RuntimeError("plugin is not running")
        return context.invocation_scope(
            plugin_id,
            runtime,
        )

    def _activate_plugin_extensions(self, manifest: PluginManifest) -> None:
        self.plugins.prompts.activate(manifest.id)

    def _deactivate_plugin_extensions(self, plugin_id: str) -> None:
        self.plugins.prompts.deactivate(plugin_id)
        self._plugin_contexts.pop(plugin_id, None)

    @classmethod
    async def create(cls, settings: Settings) -> ApplicationContainer:
        """Load restart overrides before constructing long-lived clients and limits."""

        database = Database(settings.database_url)
        configure_identity_write_settings(settings)
        runtime_config = RuntimeConfigService(
            settings=settings,
            database=database,
        )
        try:
            await runtime_config.initialize()
            # Validate the combined configuration before creating clients.
            active_settings = runtime_config.startup_settings()

            workspace_store = await media_io(WorkspaceStore, active_settings.workspace_directory)
            return cls(
                active_settings,
                database=database,
                owns_database=True,
                runtime_config=runtime_config,
                workspace_store=workspace_store,
            )
        except BaseException:
            await database.close()
            raise

    def _register_lifecycle(self) -> None:
        self.lifecycle.register(
            "control_recovery",
            start=self.admin_api.commands.executor.receipts.recover_interrupted_controls,
        )
        self.lifecycle.register(
            "social_recovery", start=self.social_service.receipts.recover_interrupted
        )
        self.lifecycle.register("external_agents", close=self.external_agents.close)
        self.lifecycle.register(
            "client_computer", start=self.client_computer.start, close=self.client_computer.close
        )
        self.lifecycle.register(
            "workspace", start=self.workspace_service.start, close=self.workspace_service.close
        )
        self.lifecycle.register("drawings", start=self.drawings.start, close=self.drawings.close)
        self.lifecycle.register(
            "conversation_media",
            start=self.conversation_media.start,
            close=self.conversation_media.close,
        )
        self.lifecycle.register("sticker_library", close=self.emoji_library.close)
        self.lifecycle.register(
            "memory_embeddings",
            start=self.memory_embeddings.start,
            close=self.memory_embeddings.close,
            health=self.memory_embeddings.health,
        )
        self.lifecycle.register("autonomous_groups", close=self.autonomous_groups.close)
        self.lifecycle.register(
            "plugin_notification_outbox",
            start=self.plugin_notification_outbox.start,
            close=self.plugin_notification_outbox.close,
        )
        self.plugin_module.register_lifecycle(self.plugins, self.lifecycle)
        self.lifecycle.register("main_agent_manifest", start=self._freeze_main_manifest)
        self.lifecycle.register(
            "social_delivery",
            start=self.social_service.start_deliveries,
            close=self.social_service.close_deliveries,
        )
        self.lifecycle.register(
            "emoji_delivery", start=self.emoji_delivery.start, close=self.emoji_delivery.close
        )
        self.lifecycle.register(
            "semantic_participation",
            start=self.semantic_participation.start,
            close=self.semantic_participation.close,
            health=self.semantic_participation.health,
        )
        self.lifecycle.register(
            "sandbox_completions",
            start=self.sandbox_completions.start,
            close=self.sandbox_completions.close,
            health=self.sandbox_completions.health,
        )
        self.lifecycle.register(
            "sandbox_continuations",
            start=self.sandbox_continuations.start,
            close=self.sandbox_continuations.close,
            health=self.sandbox_continuations.health,
        )
        self.lifecycle.register(
            "app_gateway", start=self.app_gateway.start, close=self.app_gateway.close
        )
        self.lifecycle.register(
            "acp_gateway", start=self.acp_gateway.start, close=self.acp_gateway.close
        )
        self.lifecycle.register("processing_status", close=self.processing_status.close)
        self.lifecycle.register(
            "yuki_runtime",
            start=self.runtime.start,
            close=self.runtime.close,
            health=self.runtime.health,
        )
        self.lifecycle.register(
            "plugin_background_turns",
            start=self.plugin_background_turns.start,
            close=self.plugin_background_turns.close,
            health=self.plugin_background_turns.health,
        )
        self.lifecycle.register(
            "platform_gateways",
            start=self.platform_gateways.start,
            close=self.platform_gateways.close,
        )
        self.lifecycle.register("application_event", start=self._publish_started)
        self.lifecycle.register(
            "maintenance",
            start=self._start_cleanup,
            close=self._close_cleanup,
            health=self._cleanup_health,
        )
        self.conversation_module.register_workers(self.conversation, self.lifecycle)
        self.automation_module.register_lifecycle(self.automation_bundle, self.lifecycle)
        # Last: it reads the facts every loop above keeps, and closes first.
        self.lifecycle.register(
            "watchdog",
            start=self.watchdog.start,
            close=self.watchdog.close,
            health=self.watchdog.health,
        )

    def _build_watchdog(self) -> Watchdog:
        self.proactive_turns = ProactivePrivateTurns(
            self.database,
            router=self.presence_router,
            scopes=self.conversation_scopes,
            turn_coordinator=self.turn_coordinator,
            concurrency=self.concurrency,
            runtime_config=self.runtime_config,
            generate=self.chat.generate_origin_turn,
            social=self.social_service,
            chat_head=lambda: self.models.router.catalog.routes[ModelTask.CHAT_AGENT].profile_id,
        )

        async def loops() -> dict[str, dict[str, object]]:
            work = self.work_scheduler.runtime_status()
            facts: dict[str, dict[str, object]] = {
                "runtime_work": {
                    "running": work["running"],
                    "errors": {"maintenance": work["maintenance_error_category"]},
                },
                "runtime_work_waits": {
                    "running": work["wait_running"],
                    "errors": {"wait": work["wait_error_category"]},
                },
                "maintenance": {
                    "running": self._cleanup_task is not None and not self._cleanup_task.done(),
                    "errors": {"cleanup": self._cleanup_last_error},
                },
            }
            for name, health in (
                ("subagents", await self.subagent_scheduler.health()),
                ("sandbox_completions", await self.sandbox_completions.health()),
                ("sandbox_continuations", await self.sandbox_continuations.health()),
                ("plugin_background_turns", await self.plugin_background_turns.health()),
            ):
                facts[name] = {
                    "running": health.get("running"),
                    "errors": {"last": health.get("last_error_category")},
                }
            if self.settings.automation_enabled:
                facts["automation_worker"] = {"running": self.automation_worker.running}
            return facts

        async def components() -> dict[str, dict[str, object]]:
            facts: dict[str, dict[str, object]] = {}
            platforms = await platform_health(
                self.database,
                self.gateway_providers,
                self.gateway_registry,
                self.gateway_health_sources,
            )
            for platform, health in platforms.items():
                if health.enabled:
                    facts[f"gateway:{platform}"] = {
                        "healthy": health.healthy,
                        "state": "unhealthy",
                        "durable": False,
                    }
            dream = await self.conversation.memory_dream_worker.health()
            if dream.enabled:
                component = "memory_dream"
                if dream.last_failure_id is not None:
                    component += f":{dream.last_failure_id}"
                facts[component] = {
                    "healthy": dream.last_error_category is None,
                    "state": dream.last_error_category or "ok",
                    "durable": True,
                }
            embeddings = await self.memory_embeddings.health()
            if embeddings.enabled:
                facts["memory_embeddings"] = {
                    "healthy": embeddings.failed_job_count == 0,
                    "state": "failed_jobs",
                    "durable": True,
                }
            facts.update(await model_fallback_facts(self.models, self.model_invocations))
            return facts

        return Watchdog(
            self.database,
            self.proactive_turns,
            self.runtime_config,
            loops=loops,
            components=components,
            device_online=self.external_agents.connections.online,
        )

    def _register_platform_gateways(self) -> None:
        """Each platform key builds its gateway from the saved credentials alone."""
        from yuki.gateway.providers.feishu import FeishuClient
        from yuki.gateway.providers.feishu_ingress import FeishuGateway
        from yuki.gateway.providers.qq_official import QQOfficialClient
        from yuki.gateway.providers.qq_official_ingress import QQOfficialGateway
        from yuki.gateway.providers.telegram import TelegramClient
        from yuki.gateway.providers.telegram_ingress import TelegramGateway

        def telegram(config: PlatformConfig) -> TelegramGateway:
            return TelegramGateway(
                self.database,
                self.gateway_registry,
                self.presence_router,
                self.processor,
                self.scoped_events,
                TelegramClient(config.secrets["bot_token"]),
            )

        def feishu(domain: str) -> Callable[[PlatformConfig], FeishuGateway]:
            def build(config: PlatformConfig) -> FeishuGateway:
                return FeishuGateway(
                    database=self.database,
                    registry=self.gateway_registry,
                    router=self.presence_router,
                    processor=self.processor,
                    writer=self.scoped_events,
                    client=FeishuClient(
                        str(config.settings["app_id"]),
                        config.secrets["app_secret"],
                        domain=domain,
                    ),
                )

            return build

        self.platform_gateways.register("telegram", telegram)
        self.platform_gateways.register("feishu", feishu("https://open.feishu.cn"))
        self.platform_gateways.register("lark", feishu("https://open.larksuite.com"))

        def qq_official(config: PlatformConfig) -> QQOfficialGateway:
            return QQOfficialGateway(
                self.database,
                self.gateway_registry,
                self.presence_router,
                self.processor,
                self.scoped_events,
                QQOfficialClient(
                    str(config.settings["app_id"]),
                    config.secrets["app_secret"],
                    sandbox=bool(config.settings.get("sandbox", False)),
                ),
            )

        self.platform_gateways.register("qq_official", qq_official)

    async def _freeze_main_manifest(self) -> None:
        # Finish plugin registration before queued background turns can freeze a partial catalog.
        await self.main_agent_contract.freeze()

    async def _publish_started(self) -> None:
        await publish_notification(
            self.plugin_events,
            EventName.APPLICATION_STARTED,
            {"version": __version__},
        )

    async def _start_cleanup(self) -> None:
        self._cleanup_task = asyncio.create_task(
            self._cleanup_loop(),
            name="processed-event-cleanup",
        )

    async def _cleanup_health(self) -> dict[str, object]:
        return {
            "running": self._cleanup_task is not None and not self._cleanup_task.done(),
            "last_error_category": self._cleanup_last_error,
        }

    async def _close_cleanup(self) -> None:
        self._cleanup_stop.set()
        self._cleanup_wake.set()
        if self._cleanup_task is not None:
            await self._cleanup_task

    async def _initialize_identity(self) -> None:
        await bootstrap_settings_identity(self.database, self.settings)
        character = await self.character.current()
        self.settings.apply_character_name(character.display_name, character.revision)

    async def _close_onebot_lifecycle(self) -> None:
        self.onebot_monitor.on_recovered = None
        await self.onebot_catchup.close()
        await self.onebot_monitor.close()
        configure_process_onebot_monitor(None)

    async def start(self) -> None:
        """Start maintenance tasks after migrations have run."""

        await self.lifecycle.start()

    async def _cleanup_loop(self) -> None:  # noqa: C901
        while not self._cleanup_stop.is_set():
            self._cleanup_wake.clear()
            try:
                runtime = await self.runtime_config.snapshot()
                web_deleted = await self.persistence.web_sources.cleanup_expired(
                    retention_days=runtime.web.source_retention_days
                )
                if web_deleted:
                    logger.info("web_source_runs_cleaned count=%d", web_deleted)
                vision_deleted = await self.persistence.media_analyses.cleanup_expired()
                if vision_deleted:
                    logger.info("media_analyses_cleaned count=%d", vision_deleted)
                plugin_state_deleted = await self.plugins.state.cleanup_expired()
                await self.client_identity.cleanup_expired()
                media_artifacts_deleted = await self.plugin_media_artifacts.cleanup()
                if media_artifacts_deleted:
                    logger.info(
                        "plugin_media_artifacts_cleaned count=%d",
                        media_artifacts_deleted,
                    )
                if plugin_state_deleted:
                    logger.info("plugin_state_cleaned count=%d", plugin_state_deleted)
                artifact_deleted = await self.tool_artifacts.cleanup()
                if artifact_deleted:
                    logger.info("tool_artifacts_cleaned count=%d", artifact_deleted)
                plugin_sessions_expired = await self.plugins.session_repository.expire_due()
                if plugin_sessions_expired:
                    logger.info(
                        "plugin_sessions_expired count=%d",
                        plugin_sessions_expired,
                    )
                if self.models.traces is not None:
                    await self.models.traces.cleanup_expired()
                self._cleanup_last_error = None
            except Exception as exc:
                # Any pass failure is reported and retried next round; the loop never
                # ends silently (it was invisible to every health surface).
                self._cleanup_last_error = type(exc).__name__
                logger.error("processed_event_cleanup_failed", exc_info=exc)
            try:
                await asyncio.wait_for(
                    self._cleanup_wake.wait(),
                    timeout=self.settings.processed_event_cleanup_seconds,
                )
            except TimeoutError:
                continue

    async def close(self) -> None:
        """Gracefully stop tasks and close provider/database pools."""

        await publish_notification(
            self.plugin_events,
            EventName.APPLICATION_STOPPING,
            {"version": __version__},
        )
        await self.lifecycle.close()


_container: ApplicationContainer | None = None


def set_container(container: ApplicationContainer) -> None:
    """Publish the initialized lifespan container to adapter handlers."""

    global _container
    _container = container


def get_container() -> ApplicationContainer:
    """Return the initialized container or fail clearly during invalid lifecycle use."""

    if _container is None:
        raise RuntimeError("application container is not initialized")
    return _container
