"""Person-centric context assembly, bounded Agent loop, sending, and ledger writes."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Set
from contextlib import AbstractContextManager, AsyncExitStack, nullcontext
from dataclasses import dataclass, replace
from functools import partial
from typing import Any, Protocol, TypeVar, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.admin.config_service import RuntimeConfigService
from yuki.admin.models import RuntimeConfigSnapshot
from yuki.capabilities import (
    CapabilityTrustSource,
    InProcessToolProvider,
    ToolArtifactWriter,
    ToolExecutionResult,
    ToolProviderRegistry,
)
from yuki.capabilities.results import effective_result_character_budget
from yuki.concurrency import ConcurrencyManager
from yuki.config import Settings
from yuki.conversation.ordinary_admission import (
    OrdinaryAdmissionRepository,
    PreparedOrdinaryAdmission,
)
from yuki.conversation.scope import (
    ConversationTurnSnapshot,
    runtime_conversation_key,
)
from yuki.conversation.scope_models import ConversationCoverageError
from yuki.conversation.scope_repository import ConversationScopeRepository
from yuki.domain.conversations import ConversationScope, ScopeType
from yuki.domain.messages import (
    AttachmentKind,
    ChatImage,
    ChatMessage,
    ChatTool,
    InboundMessage,
    LocalDeliveryReceipt,
    OutboundMedia,
    OutboundMessage,
    OutboundSendReceipt,
    sanitize_input,
)
from yuki.domain.profiles import UserProfileSnapshot
from yuki.domain.tool_actor import notification_actor
from yuki.execution_trace.phases import collect_phase_metrics, timed_lock, turn_detail
from yuki.execution_trace.recorder import trace_span
from yuki.llm.base import LLMEmptyResponseError
from yuki.memory.context import MemoryContextService
from yuki.memory.episode_index import EpisodeIndex
from yuki.memory.partition import MemoryPartitionResolutionError
from yuki.memory.resident import ResidentMemory
from yuki.memory.runtime.partition_lookup import MemoryPartitionLookup
from yuki.memory.runtime.turn_session import (
    TurnMemorySession,
)
from yuki.memory.service import MemoryFactService
from yuki.model_runtime.executor import ModelExecutor
from yuki.persistence.event_repository import ConversationReadVersion
from yuki.persistence.repositories import (
    EventLedgerRepository,
    PeopleRepository,
)
from yuki.persistence.repository_records import EventRecord
from yuki.runtime.context_preparation import prepare_context
from yuki.runtime.observability import identifier_hash
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.origin import TurnOrigin as RuntimeTurnOrigin
from yuki.runtime.trigger import (
    ExternalEventTurnTrigger,
    SelfInitiativeTrigger,
    WorkResumeTrigger,
)
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_source import MessageWorkSource, PluginBackgroundWorkSource, WorkSource
from yuki.services.agent_runner import (
    AgentRunner,
    AgentRunResult,
)
from yuki.services.agent_tools import AgentToolService, ToolRuntime
from yuki.services.chat_preparation_timings import (
    collect_chat_preparation,
    emit_chat_preparation,
    preparation_detail,
)
from yuki.services.commands.ops_session import session_actions
from yuki.services.context_assembler import ContextAssembler
from yuki.services.context_boundary import ContextBoundaryReader, OrdinaryContextReader
from yuki.services.context_compaction import PublicCompactContext
from yuki.services.effect_gate import (
    ConversationEffectGate,
    EffectGateTimeoutError,
    EffectPermitRejectedError,
)
from yuki.services.invocation_context import InvocationContextFactory
from yuki.services.main_agent_backend import (
    _ARTIFACT_READER_NAME,
    MainAgentBackend,
)
from yuki.services.main_agent_turns import MainAgentTurnService
from yuki.services.management_tool import ManagementTool
from yuki.services.plugin_events import (
    LifecycleEventPublisher,
    publish_notification,
)
from yuki.services.processing_status import ProcessingStatusService
from yuki.services.prompt_composer import PromptComposer
from yuki.services.renderer import sanitize_model_output
from yuki.services.reply_hint import reply_hint
from yuki.services.turn_coordinator import (
    ConversationTurnCoordinator,
    TurnInterruptedError,
    TurnSupersededError,
    TurnToken,
)
from yuki.skills.directory import SkillDirectory
from yuki.web.models import WebMode
from yuki.web.native_sources import recover_native_web_response
from yuki.workspace.short_state import ShortState
from yuki_plugin_sdk.events import EventName

logger = logging.getLogger(__name__)

_EffectResult = TypeVar("_EffectResult")

_ARTIFACT_PROVIDER_ID = "artifacts"


def _private_schedule(origin: str | None, scope: ScopeType) -> bool:
    """A private occurrence receives new requests through explicit Work inputs."""
    return origin == TurnOrigin.SCHEDULED_AUTOMATION and scope is ScopeType.PRIVATE


class OutboundSender(Protocol):
    """Adapter-provided sender used by the business layer."""

    async def send(self, message: OutboundMessage) -> OutboundSendReceipt | LocalDeliveryReceipt:
        """Send one message and return proof of platform acceptance."""


class AutomationToolProvider(Protocol):
    """Safe directory reads and authorized automation mutations for real user turns."""

    def definitions(self) -> tuple[ChatTool, ...]: ...

    async def execute(
        self, name: str, arguments_json: str, runtime: ToolRuntime
    ) -> ToolExecutionResult: ...


class PluginToolProvider(Protocol):
    """Approved Plugin API tools merged into the existing Yuki Agent loop."""

    def definitions(self, runtime: ToolRuntime) -> tuple[ChatTool, ...]: ...

    def owns(self, name: str) -> bool: ...

    def is_mutating(self, name: str) -> bool: ...

    def is_read_only(self, name: str) -> bool: ...

    async def validate_images(
        self, images: tuple[ChatImage, ...], runtime: ToolRuntime
    ) -> None: ...

    async def execute(
        self,
        name: str,
        arguments_json: str,
        runtime: ToolRuntime,
        *,
        expected_contract: str | None = None,
    ) -> ToolExecutionResult: ...


class ToolReceiptRecorder(Protocol):
    async def record_receipt(
        self,
        *,
        provider_id: str,
        tool_name: str,
        success: bool,
        error_category: str | None,
        trigger_event_id: int | None = None,
        bot_user_id: str,
        result_excerpt: str,
        canonical_conversation_id: str | None = None,
        ingress_presence_id: str | None = None,
        initiative_run_id: str | None = None,
        principal_kind: str = "person",
        tool_call_id: str | None = None,
        execution_id: str | None = None,
        audit_source: tuple[str, int, int] | None = None,
        source_event_ids: tuple[int, ...] = (),
        source_privacy_generation: int | None = None,
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class _CompletedAgentRun:
    result: AgentRunResult
    messages_sent: int
    sent_current_texts: tuple[str, ...]


class ChatService:
    """Answer with cross-scope person memory and an event-bound Agent runtime."""

    def pin_model_runtime(self) -> AbstractContextManager[None]:
        """Keep admission media handling and its Agent run on one model catalog."""
        pin = getattr(self._models, "pin", None)
        return pin() if callable(pin) else nullcontext()

    async def _person_is_superuser(self, person_id: str | None) -> bool:
        from yuki.identity.authority import person_is_superuser

        async with self._ledger._database.read_session() as session:
            return await person_is_superuser(session, person_id)

    def __init__(
        self,
        *,
        settings: Settings,
        model_executor: ModelExecutor,
        concurrency: ConcurrencyManager,
        ledger: EventLedgerRepository,
        people: PeopleRepository,
        memories: MemoryFactService,
        tools: AgentToolService,
        runtime_config: RuntimeConfigService,
        short_state: ShortState,
        observe_main_response: Callable[..., Awaitable[None]],
        participation_runtime_context: Callable[[ToolRuntime], Awaitable[dict[str, Any] | None]],
        memory_context: MemoryContextService,
        memory_partition_lookup: MemoryPartitionLookup,
        prompt_composer: PromptComposer,
        turn_coordinator: ConversationTurnCoordinator,
        tool_artifacts: ToolArtifactWriter | None = None,
        tool_receipts: ToolReceiptRecorder | None = None,
        conversation_scopes: ConversationScopeRepository,
        effect_gate: ConversationEffectGate,
        processing_status: ProcessingStatusService,
        resident: ResidentMemory | None = None,
        episodes: EpisodeIndex | None = None,
        skills: SkillDirectory | None = None,
    ) -> None:
        self._memory_partition_lookup = memory_partition_lookup
        self._settings = settings
        models = model_executor
        self._models = models
        self._concurrency = concurrency
        self._ledger = ledger
        self._conversation_scopes = conversation_scopes
        self._effect_gate = effect_gate
        self._people = people
        self._memories = memories
        self._tools = tools
        self._runtime_config = runtime_config
        self._automation_tools: AutomationToolProvider | None = None
        self._plugin_tools: PluginToolProvider | None = None
        self._management_tools: ManagementTool | None = None
        self._tool_artifacts = tool_artifacts
        self._tool_receipts = tool_receipts
        self._memory_context = memory_context
        self._context_assembler = ContextAssembler(
            settings=settings,
            ledger=self._ledger,
            conversation_scopes=self._conversation_scopes,
            resident=resident,
            episodes=episodes,
            skills=skills,
        )
        self._prompt_composer = prompt_composer
        self._turn_coordinator = turn_coordinator
        # Attached by MessageProcessor before any turn runs.
        self._event_publisher: LifecycleEventPublisher | None = None
        self.observe_main_response = observe_main_response
        self.participation_runtime_context = participation_runtime_context
        from yuki.services.main_agent_contract import MainAgentContract

        self.main_contract = MainAgentContract(self, short_state)
        from yuki.runtime.work_control import WorkDeployment

        self.work_deployment = WorkDeployment(
            external_agents=tools.external_agent_service,
            subagents_enabled=settings.subagents_enabled,
            storage_policy=runtime_config.work_storage_policy,
        )
        runner = AgentRunner(models, concurrency, main_contract=self.main_contract)
        from yuki.runtime.activation_bindings import ActiveWorkBindings
        from yuki.services.yuki_runtime import YukiRuntime

        active_bindings = ActiveWorkBindings()
        self.runtime = YukiRuntime(
            MainAgentTurnService(
                self._prompt_composer,
                runner,
                self._ledger._database,
                projections=self._conversation_scopes.projections,
                executions=active_bindings.executions,
                processing_status=processing_status,
                deployment=self.work_deployment,
            ),
            runner,
            active_bindings,
        )
        from yuki.runtime.work_repository import WorkRepository

        self._work_repository = WorkRepository(self._ledger._database)

    def set_automation_tools(self, service: AutomationToolProvider) -> None:
        """Attach scheduling tools without introducing a second Agent."""

        self._automation_tools = service

    def set_plugin_tools(self, service: PluginToolProvider) -> None:
        """Attach approved plugin tools without a parallel chat router."""

        self._plugin_tools = service

    def set_management_tools(self, service: ManagementTool) -> None:
        """Attach Yuki's own management commands as one tool."""

        self._management_tools = service

    def _build_tool_registry(self, runtime: ToolRuntime) -> ToolProviderRegistry:  # noqa: C901
        """Adapt every domain service once; execution later uses bindings only."""

        registry = ToolProviderRegistry()

        def core_definitions(context: ToolRuntime) -> tuple[ChatTool, ...]:
            definitions = self._tools.definitions(context)
            return definitions

        async def core_execute(
            name: str, arguments: str, context: ToolRuntime
        ) -> ToolExecutionResult:
            return await self._tools.execute(name, arguments, context)

        registry.register(
            InProcessToolProvider(
                provider_id="core",
                source=CapabilityTrustSource.CORE,
                definitions=core_definitions,
                execute=core_execute,
            )
        )
        if self._management_tools is not None:
            registry.register(
                InProcessToolProvider(
                    provider_id="management",
                    source=CapabilityTrustSource.CORE,
                    definitions=self._management_tools.definitions,
                    execute=self._management_tools.execute,
                    target_descriptor=self._management_tools.target_descriptor,
                )
            )
        if self._tool_artifacts is not None:
            artifacts = self._tool_artifacts

            async def artifact_execute(
                name: str,
                arguments: str,
                context: ToolRuntime,
            ) -> ToolExecutionResult:
                del name
                decoded = json.loads(arguments)
                if not isinstance(decoded, dict):
                    raise ValueError("artifact arguments must be an object")
                handle = str(decoded.get("handle", ""))
                query = str(decoded.get("query", ""))
                if decoded.get("structure") and query:
                    return ToolExecutionResult(
                        ok=False,
                        error_code="invalid_arguments",
                        public_message="structure 与 query 二选一",
                        provider_id=_ARTIFACT_PROVIDER_ID,
                        tool_name=_ARTIFACT_READER_NAME,
                    )
                operation = "inspect" if decoded.get("structure") else "auto"
                raw_path = decoded.get("path", [])
                if not isinstance(raw_path, list) or any(
                    isinstance(part, bool) or not isinstance(part, (str, int)) for part in raw_path
                ):
                    return ToolExecutionResult(
                        ok=False,
                        error_code="artifact_path_invalid",
                        public_message="Artifact path 必须是字符串键和整数下标组成的数组",
                        provider_id=_ARTIFACT_PROVIDER_ID,
                        tool_name=_ARTIFACT_READER_NAME,
                    )
                cursor = decoded.get("cursor", "0")
                if not isinstance(cursor, str) or not cursor.isdigit():
                    return ToolExecutionResult(
                        ok=False,
                        error_code="invalid_cursor",
                        public_message="cursor 使用上一次结果返回的 next_cursor 原值",
                        provider_id=_ARTIFACT_PROVIDER_ID,
                        tool_name=_ARTIFACT_READER_NAME,
                    )
                offset = int(cursor)
                runtime = context.runtime_config or await self._runtime_config.snapshot()
                max_characters = cast(int, effective_result_character_budget(runtime))
                limit = int(decoded.get("limit", max_characters))
                from yuki.tool_results.access import access_from_runtime

                result = await artifacts.read(
                    handle,
                    operation=operation,
                    path=tuple(raw_path),
                    offset=offset,
                    limit=limit,
                    query=query,
                    max_characters=max_characters,
                    item_limit=(
                        runtime.tooling.result_item_limit if runtime.tooling is not None else None
                    ),
                    access=access_from_runtime(
                        context,
                        generation=control.lease.generation
                        if (control := current_work_control.get()) is not None
                        else None,
                    ),
                )
                if result is None:
                    return ToolExecutionResult(
                        ok=False,
                        error_code="artifact_not_found",
                        public_message="Artifact 不存在或已过期",
                        provider_id=_ARTIFACT_PROVIDER_ID,
                        tool_name=_ARTIFACT_READER_NAME,
                    )
                error_code = result.get("error_code")
                if isinstance(error_code, str):
                    detail = str(result.get("detail") or "Artifact 读取失败")
                    error_data = {
                        key: value
                        for key, value in result.items()
                        if key not in {"error_code", "detail"}
                    }
                    return ToolExecutionResult(
                        ok=False,
                        data=error_data or None,
                        error_code=error_code,
                        public_message=detail,
                        provider_id=_ARTIFACT_PROVIDER_ID,
                        tool_name=_ARTIFACT_READER_NAME,
                    )
                from yuki.capabilities.media import result_images
                from yuki.tool_results.access import ArtifactRead

                # The model reads pages by cursor; archive bookkeeping stays typed.
                view = {
                    key: value
                    for key, value in result.items()
                    if key
                    not in {
                        "provider_id",
                        "tool_name",
                        "logical_root",
                        "offset",
                        "offset_unit",
                        "next_offset",
                        "available_operations",
                        "mode",
                    }
                    and value is not None
                }
                if isinstance(result.get("next_offset"), int):
                    view["next_cursor"] = str(result["next_offset"])
                return ToolExecutionResult(
                    ok=True,
                    data=result,
                    view=view,
                    images=result_images(result),
                    mutation_committed=False,
                    provider_id=_ARTIFACT_PROVIDER_ID,
                    tool_name=_ARTIFACT_READER_NAME,
                    source_event_ids=result.source_event_ids
                    if isinstance(result, ArtifactRead)
                    else (),
                    source_privacy_generation=result.source_privacy_generation
                    if isinstance(result, ArtifactRead)
                    else None,
                )

            registry.register(
                InProcessToolProvider(
                    provider_id="artifacts",
                    source=CapabilityTrustSource.CORE,
                    definitions=lambda _context: (
                        ChatTool(
                            name="read_result",
                            namespace="kernel.artifact.read",
                            effect="read_state",
                            description=(
                                "继续读取被截断或存档的工具结果。handle、path、cursor 可直接用"
                                "结果中 read_more 的项；按内容自动读取 JSON、文本或图片。"
                                "query 在 JSON 中找含关键词的对象、在文本中定位；"
                                "structure=true 只看结构。用 next_cursor 翻下一页。"
                            ),
                            parameters={
                                "type": "object",
                                "properties": {
                                    "handle": {"type": "string"},
                                    "path": {
                                        "type": "array",
                                        "items": {
                                            "anyOf": [
                                                {"type": "string"},
                                                {"type": "integer"},
                                            ]
                                        },
                                        "description": "JSON 路径：对象键用字符串，数组下标用整数",
                                    },
                                    "query": {"type": "string"},
                                    "structure": {"type": "boolean"},
                                    "limit": {"type": "integer", "minimum": 1},
                                    "cursor": {"type": "string"},
                                },
                                "required": ["handle"],
                                "additionalProperties": False,
                            },
                            schema_version="2",
                        ),
                    ),
                    execute=artifact_execute,
                )
            )
        if self._automation_tools is not None:
            automation = self._automation_tools

            async def automation_execute(
                name: str,
                arguments: str,
                context: ToolRuntime,
            ) -> ToolExecutionResult:
                return await automation.execute(name, arguments, context)

            registry.register(
                InProcessToolProvider(
                    provider_id="automation",
                    source=CapabilityTrustSource.AUTOMATION,
                    definitions=lambda _context: automation.definitions(),
                    execute=automation_execute,
                )
            )
        if self._plugin_tools is not None:
            plugin = self._plugin_tools
            fingerprint = getattr(plugin, "contract_fingerprint", None)
            frozen_plugin_contracts = (
                self.runtime.runner.main_contract.plugin_contracts
                if self.runtime.runner.main_contract is not None
                else {}
            )

            async def plugin_execute(
                name: str,
                arguments: str,
                context: ToolRuntime,
            ) -> ToolExecutionResult:
                expected = frozen_plugin_contracts.get(name)
                if expected is not None and callable(fingerprint):
                    return await plugin.execute(
                        name,
                        arguments,
                        context,
                        expected_contract=expected,
                    )
                return await plugin.execute(
                    name,
                    arguments,
                    context,
                )

            registry.register(
                InProcessToolProvider(
                    provider_id="plugin",
                    source=CapabilityTrustSource.PLUGIN,
                    definitions=lambda context: plugin.definitions(
                        context,
                    ),
                    execute=plugin_execute,
                    plugin_read_only=plugin.is_read_only,
                )
            )
        return registry

    def set_event_publisher(self, publisher: LifecycleEventPublisher) -> None:
        """Attach the host notification bus without changing reply control flow."""

        self._event_publisher = publisher

    async def discard_work_input(self, identity: int | None) -> None:
        if identity is not None and identity > 0:
            await self._work_repository.discard_input(identity)

    def work_is_active(self, conversation_key: str) -> bool:
        control = self.runtime.bindings.get(conversation_key)
        return bool(control is not None and control.current is not None)

    async def stage_work_input(
        self,
        conversation_key: str,
        inbound: InboundMessage,
        event_id: int,
        *,
        admission: PreparedOrdinaryAdmission | None = None,
        direct: bool = False,
        prepare_source: Callable[[], Awaitable[PreparedOrdinaryAdmission | None]] | None = None,
        prepare_reply_media: Callable[[], Awaitable[str]] | None = None,
    ) -> int | None:
        from yuki.runtime.work_wait import WorkWaitRepository

        async def prepare() -> bool:
            nonlocal admission
            assert prepare_source is not None
            admission = await prepare_source()
            return admission is not None

        async def publish(session: AsyncSession, input_id: int) -> None:
            assert admission is not None
            await OrdinaryAdmissionRepository(self._ledger._database).publisher(admission)(
                session, input_id
            )

        with turn_detail("wait_matching"):
            match = await WorkWaitRepository(self._work_repository).match_input(
                event_id,
                direct=direct,
                on_delivery=publish if admission else None,
                prepare_source=prepare if prepare_source is not None else None,
                prepare_reply_media=prepare_reply_media,
            )
        if match is not None and match.kind == "reply":
            return match.input_id
        matched = match.input_id if match is not None else None
        if prepare_source is not None and admission is None:
            return None
        # A wait may opt into observing the conversation. Otherwise a passive
        # group message never becomes work merely because the author is busy.
        if not direct or (matched is not None and matched > 0):
            return matched
        control = self.runtime.bindings.get(conversation_key)
        if control is None or control.current is None:
            return matched
        from yuki.identity.person_identity import same_person_id

        # Replies and wait matches were handled above. Sharing a principal
        # with a private schedule does not assign it the person's next request.
        actor = control.source.actor_person_id
        if (
            not inbound.person_id
            or not actor
            or control.source.principal_kind == "self"
            or _private_schedule(control.source.origin, inbound.scope_type)
        ):
            return matched
        async with self._ledger._database.read_session() as session:
            if not await same_person_id(session, actor, inbound.person_id):
                return matched
        from yuki.runtime.work_repository import WorkCapacityError

        try:
            return await self._work_repository.enqueue(
                control.lease.conversation_id,
                control.lease.generation,
                f"event:{control.lease.conversation_id}:{event_id}",
                kind="message",
                event_id=event_id,
                work_id=control.current["id"],
                ready=False,
                foreground=True,
            )
        except WorkCapacityError:
            # Preserve a partial wait match when mailbox capacity is unavailable.
            return matched

    async def ready_work_input(
        self,
        conversation_key: str,
        identity: int,
        text: str,
        images: tuple[ChatImage, ...] = (),
        *,
        admission: PreparedOrdinaryAdmission | None = None,
    ) -> bool:
        # The durable parent owns this input even if its activation just yielded.
        return await self._work_repository.prepare_input(
            identity,
            {"text": text},
            images=images,
            before_publish=OrdinaryAdmissionRepository(self._ledger._database).publisher(admission)
            if admission
            else None,
        )

    async def respond(
        self,
        inbound: InboundMessage,
        identity: ConversationScope,
        profile: UserProfileSnapshot,
        content: str,
        sender: OutboundSender,
        *,
        runtime_snapshot: RuntimeConfigSnapshot | None = None,
        attachment_text: str = "",
        turn_token: TurnToken | None = None,
        turn_snapshot: ConversationTurnSnapshot | None = None,
        ordinary_inputs: OrdinaryContextReader | None = None,
        direct: bool = False,
    ) -> int:
        """Coalesce unowned chat retries; accepted work keeps its own recovery."""
        with self.runtime.executions.track():
            arguments: dict[str, Any] = dict(
                runtime_snapshot=runtime_snapshot,
                attachment_text=attachment_text,
                turn_token=turn_token,
                turn_snapshot=turn_snapshot,
                ordinary_inputs=ordinary_inputs,
                direct=direct,
            )
            async with session_actions(self, inbound, identity, profile, turn_snapshot):
                return await self._respond(inbound, identity, profile, content, sender, **arguments)

    async def _respond(  # noqa: C901
        self,
        inbound: InboundMessage,
        identity: ConversationScope,
        profile: UserProfileSnapshot,
        content: str,
        sender: OutboundSender,
        *,
        runtime_snapshot: RuntimeConfigSnapshot | None = None,
        attachment_text: str = "",
        turn_token: TurnToken | None = None,
        turn_snapshot: ConversationTurnSnapshot | None = None,
        ordinary_inputs: OrdinaryContextReader | None = None,
        direct: bool = False,
    ) -> int:
        """Run one ordered Agent turn and return the sent message count."""

        with self.runtime.executions.track():
            if turn_snapshot is not None:
                inbound = replace(inbound, source_event_id=turn_snapshot.trigger_event_id)
            turn_origin = TurnOrigin.USER_MESSAGE
            conversation_key = runtime_conversation_key(
                identity=identity,
                turn=turn_snapshot,
                inbound=inbound,
            )

            acquire = self._concurrency.direct_turn if direct else self._concurrency.conversation
            async with (
                timed_lock(
                    self._turn_coordinator.hold(conversation_key), "turn_coordinator"
                ) as coordinator_wait,
                timed_lock(acquire(conversation_key), "conversation") as conversation_wait,
                AsyncExitStack() as memory_cleanup,
            ):
                # Capture the diagnostic privacy generation before assembling history
                # and Memory, so an erasure during context building fences its copy too.
                await memory_cleanup.enter_async_context(
                    trace_span(
                        "chat_processing",
                        {},
                        recorder=getattr(self._models, "traces", None),
                        conversation_id=inbound.conversation_id,
                        source_event_id=inbound.source_event_id,
                        origin=turn_origin.value,
                    )
                )
                collect_phase_metrics(conversation_lock_wait_seconds=conversation_wait)
                from yuki.runtime.observability import current_runtime_turn_correlation

                correlation = current_runtime_turn_correlation()
                if correlation is not None:
                    collect_phase_metrics(**correlation.phase_seconds)
                from yuki.execution_trace.recorder import record_trace

                await record_trace(
                    "conversation_lock",
                    {
                        "phase_version": 1,
                        "coordinator_wait_seconds": coordinator_wait,
                        "conversation_wait_seconds": conversation_wait,
                    },
                )
                preparation = await memory_cleanup.enter_async_context(collect_chat_preparation())
                work_control = None
                start_work = None
                if (
                    self._settings.runtime_work_enabled
                    and inbound.conversation_id
                    and turn_snapshot
                ):
                    from yuki.identity.authority import person_is_superuser
                    from yuki.runtime.work_activation import (
                        activate_work,
                        current_work_control,
                        work_candidate_available,
                    )
                    from yuki.runtime.work_control import WorkControl

                    work_conversation_id = inbound.conversation_id
                    work_source_key = (
                        f"event:{inbound.conversation_id}:{turn_snapshot.trigger_event_id}"
                    )
                    async with self._ledger._database.read_session() as reader:
                        work_source = MessageWorkSource(
                            direct=direct,
                            actor_user_id=inbound.sender.user_id,
                            actor_person_id=inbound.person_id,
                            principal_kind="person",
                            origin=TurnOrigin.USER_MESSAGE,
                            trigger_event_id=turn_snapshot.trigger_event_id,
                            bot_user_id=inbound.bot_user_id,
                            generation=turn_snapshot.generation,
                            conversation_id=inbound.conversation_id,
                            actor_is_superuser=await person_is_superuser(reader, inbound.person_id),
                            presence_id=inbound.presence_id,
                        )
                        has_candidate = await work_candidate_available(
                            self._work_repository,
                            work_conversation_id,
                            turn_snapshot.generation,
                            work_source_key,
                            work_source,
                            session=reader,
                        )

                    async def validate_work() -> None:
                        if not await self.validate_turn_snapshot(turn_snapshot):
                            raise TurnSupersededError("work authority changed")

                    async def resolve_child(run_id: str) -> dict[str, Any] | None:
                        client = self._tools.sandbox_client
                        if client is None or client.tasks is None:
                            return None
                        child = await client.tasks.by_run(run_id)
                        control = current_work_control.get()
                        if child is None or control is None or control.current is None:
                            return None
                        source = json.loads(child.source_json)
                        if (
                            child.source_conversation_id != inbound.conversation_id
                            or source.get("work_id") != control.current["id"]
                        ):
                            return None
                        return await client.execute(
                            "terminal_read",
                            {"run_id": run_id},
                            request_id=f"work-check:{run_id}",
                            source=source,
                        )

                    work_scope = await memory_cleanup.enter_async_context(AsyncExitStack())

                    async def start_work() -> WorkControl:
                        return await work_scope.enter_async_context(
                            activate_work(
                                self._work_repository,
                                work_conversation_id,
                                turn_snapshot.generation,
                                work_source_key,
                                work_source,
                                validate_work,
                                resolve_child,
                                deployment=self.work_deployment,
                                bindings=self.runtime.bindings,
                                scope_key=conversation_key,
                            )
                        )

                    if has_candidate:
                        work_control = await start_work()
                        if work_control.current is None:
                            # The hint can become stale. Releasing the empty lease
                            # still leaves context preparation outside ownership.
                            await work_scope.aclose()
                            work_control = None
                preparation.advance("runtime_snapshot")
                runtime_config = runtime_snapshot or await self._runtime_config.snapshot(
                    user_id=inbound.person_id,
                    group_id=inbound.space_id,
                )
                preparation.advance("memory_and_repair")
                memory_session = self.open_memory_session(
                    autonomous=False,
                )

                preparation.advance("build_messages")
                (
                    messages,
                    visible_event_ids,
                    preparation_model_requests,
                    read_version,
                    commit_projection,
                    observation_boundary,
                    public_compaction,
                ) = await self._build_messages(
                    inbound,
                    identity,
                    profile,
                    content,
                    runtime_config,
                    attachment_text=attachment_text,
                    turn_snapshot=turn_snapshot,
                    ordinary_inputs=ordinary_inputs,
                )
                preparation.advance("work_activation")
                if start_work is not None and work_control is None:
                    work_control = await start_work()
                # Context preparation must not hold reset/privacy's
                # effect gate. Linearize only the completed snapshot and projection;
                # dispatch retains this same source guard across subsequent requests.
                preparation.advance("context_validation")
                validate_context = self._context_validator(
                    read_version,
                    commit_projection=commit_projection,
                    source_event_id=turn_snapshot.trigger_event_id if turn_snapshot else None,
                )
                await self.run_effect(turn_snapshot, validate_context)
                preparation.advance("agent_setup")
                runtime = ToolRuntime(
                    inbound=inbound,
                    conversation_key=conversation_key,
                    actor_is_superuser=await self._person_is_superuser(inbound.person_id),
                    runtime_config=runtime_config,
                    origin=turn_origin,
                    activation_context=reply_hint,
                    turn_token=turn_token,
                    turn_snapshot=turn_snapshot,
                    visible_event_ids=visible_event_ids,
                    selection_query=content,
                    memory_session=memory_session,
                    preparation_model_requests=preparation_model_requests,
                    before_model_request=validate_context,
                    observation_boundary=observation_boundary,
                    public_compaction=public_compaction,
                )
                if turn_token is not None:
                    async with self._turn_coordinator.track(turn_token, "generation"):
                        completed_agent = await self._run_agent(conversation_key, messages, runtime)
                else:
                    completed_agent = await self._run_agent(conversation_key, messages, runtime)
                agent_result = completed_agent.result
                if agent_result.native_tool_events:
                    native_response = recover_native_web_response(
                        events=agent_result.native_tool_events,
                        citations=agent_result.citations,
                        answer_text=agent_result.text,
                    )

                    # Native citations already belong to the response/protocol
                    # journal. The legacy URL index only serves local web tools;
                    # writing a duplicate here must not gate a confirmed send.
                    if not native_response.sources:
                        logger.warning(
                            "native_web_source_parse_failed conversation_hash=%s action_count=%d",
                            identifier_hash(conversation_key) or "missing",
                            len(agent_result.native_tool_events),
                        )

                return completed_agent.messages_sent

    def open_memory_session(
        self,
        *,
        autonomous: bool,
    ) -> TurnMemorySession | None:
        origin = (
            RuntimeTurnOrigin.AUTONOMOUS_GROUP if autonomous else RuntimeTurnOrigin.USER_MESSAGE
        )
        return TurnMemorySession.open(origin=origin)

    async def _record_tool_receipt(
        self,
        *,
        runtime: ToolRuntime,
        provider_id: str,
        tool_name: str,
        success: bool,
        error_category: str | None,
        result_excerpt: str,
        tool_call_id: str | None = None,
    ) -> None:
        if self._tool_receipts is None:
            return
        actor = runtime.actor_context
        if actor is not None and actor.proactive_turn_id is not None:
            # A tool receipt is Memory evidence of its original source: a trigger
            # event, a SELF initiative or a SELF scheduled run. A proactive private
            # turn has none of them, so, like a person turn without a trigger event,
            # it records none (resolving a SELF source for it would fail after the
            # tool already ran).
            return
        from yuki.services.invocation_service import defer_tool_audit, tool_audit_source

        audit_source = tool_audit_source(tool_call_id) if tool_call_id is not None else None
        from yuki.runtime.effect_outcomes import current_result_capture

        capture = current_result_capture.get()
        source_event_ids = capture.source_event_ids if capture is not None else ()
        source_privacy_generation = (
            capture.source_privacy_generation if capture is not None else None
        )

        async def record() -> None:
            assert self._tool_receipts is not None
            await self._tool_receipts.record_receipt(
                provider_id=provider_id,
                tool_name=tool_name,
                success=success,
                error_category=error_category,
                trigger_event_id=runtime.effective_trigger_event_id,
                bot_user_id=runtime.effective_bot_user_id or "bot",
                result_excerpt=result_excerpt,
                canonical_conversation_id=runtime.effective_conversation_id,
                ingress_presence_id=runtime.effective_presence_id,
                initiative_run_id=runtime.initiative_run_id,
                principal_kind=(
                    runtime.actor_context.principal_kind if runtime.actor_context else "person"
                ),
                tool_call_id=tool_call_id,
                execution_id=runtime.effective_execution_id,
                audit_source=audit_source,
                source_event_ids=source_event_ids,
                source_privacy_generation=source_privacy_generation,
            )

        if tool_call_id is None or not defer_tool_audit(tool_call_id, record):
            # Independent SDK/non-Work calls still enforce their source contract
            # synchronously; only a committed original Work effect permits deferral.
            try:
                await record()
            except MemoryPartitionResolutionError as exc:
                if provider_id != "management" or str(exc) != "tool_receipt_source_changed":
                    raise
                # The call itself may have disabled this group: the turn has no source left.
                raise TurnInterruptedError(str(exc)) from exc

    async def compact(
        self,
        inbound: InboundMessage,
        identity: ConversationScope,
        profile: UserProfileSnapshot,
        focus: str,
        turn_snapshot: ConversationTurnSnapshot,
    ) -> str:
        """Maintain public history in the existing Main slot, without accepting Work."""
        key = runtime_conversation_key(identity=identity, turn=turn_snapshot, inbound=inbound)
        async with self._turn_coordinator.hold(key), self._concurrency.conversation(key):
            config = await self._runtime_config.snapshot(
                user_id=inbound.person_id,
                group_id=inbound.space_id,
            )
            (
                messages,
                visible,
                preparation_model_requests,
                version,
                commit,
                boundary,
                public,
            ) = await self._build_messages(
                inbound,
                identity,
                profile,
                inbound.text,
                config,
                turn_snapshot=turn_snapshot,
            )

            async def authorize_manual_compact() -> None:
                if inbound.scope_type is ScopeType.GROUP and not await self._person_is_superuser(
                    inbound.person_id
                ):
                    raise PermissionError("manual_public_compaction_requires_current_superuser")

            validate = self._context_validator(
                version, authorize_manual_compact, commit_projection=commit
            )
            runtime = ToolRuntime(
                inbound=inbound,
                conversation_key=key,
                actor_is_superuser=await self._person_is_superuser(inbound.person_id),
                runtime_config=config,
                turn_snapshot=turn_snapshot,
                visible_event_ids=visible,
                preparation_model_requests=preparation_model_requests,
                before_model_request=validate,
                observation_boundary=boundary,
                public_compaction=public,
                compact_focus=focus,
            )
            result = await self._run_agent(key, messages, runtime)
            return result.result.text

    async def handle_turn(
        self,
        inbound: InboundMessage,
        identity: ConversationScope,
        profile: UserProfileSnapshot,
        content: str,
        sender: OutboundSender,
        **kwargs: Any,
    ) -> int:
        """Production ConversationRuntime entry that never accepts a PlannedTurn."""

        return await self.respond(inbound, identity, profile, content, sender, **kwargs)

    async def _build_messages(
        self,
        inbound: InboundMessage,
        identity: ConversationScope,
        profile: UserProfileSnapshot,
        content: str,
        runtime: RuntimeConfigSnapshot,
        *,
        attachment_text: str = "",
        turn_snapshot: ConversationTurnSnapshot | None = None,
        ordinary_inputs: OrdinaryContextReader | None = None,
    ) -> tuple[
        tuple[ChatMessage, ...],
        Set[int],
        int,
        ConversationReadVersion | None,
        Callable[[], Awaitable[None]] | None,
        ContextBoundaryReader | None,
        PublicCompactContext | None,
    ]:
        if turn_snapshot is None:
            raise ConversationCoverageError("chat turn requires a conversation snapshot")
        with preparation_detail("context_assembly"):
            context = await prepare_context(
                partial(
                    self._context_assembler.assemble,
                    inbound=inbound,
                    identity=identity,
                    profile=profile,
                    turn=turn_snapshot,
                    content=content,
                    runtime=runtime,
                ),
                current_work_control.get(),
                recovery_contract=partial(self.runtime.main_turns.recovery_contract, runtime),
            )
        # The trigger is sent and frozen in its pure event form; prepared quotes,
        # attachment indexes and voice material ride after it, like an interjection.
        tail = self.ordinary_input_message(inbound, content, attachment_text=attachment_text)

        async def validate_preparation() -> None:
            if not await self.validate_turn_snapshot(turn_snapshot):
                raise TurnSupersededError("turn changed during context preparation")

        with preparation_detail("main_turn_composition"):
            composition = await self.runtime.main_turns.compose(
                inbound=inbound,
                context=replace(context, current_inputs=(tail,) if tail is not None else ()),
                runtime=runtime,
                allowed_capabilities=self.web_capabilities(runtime),
                before_preparation=validate_preparation,
                ordinary_inputs=ordinary_inputs,
            )
        messages = composition.messages
        return (
            messages,
            composition.visible_event_ids,
            composition.preparation_model_requests,
            composition.read_version,
            composition.commit_projection,
            composition.observation_boundary,
            composition.public_compaction,
        )

    @staticmethod
    def ordinary_input_message(
        inbound: InboundMessage,
        content: str,
        *,
        attachment_text: str = "",
    ) -> ChatMessage | None:
        # Plain text is already present in its original public event fragment.
        # Prepared quotes/media belong only to this business request's tail.
        if not attachment_text and content == sanitize_input(inbound.text):
            return None
        return ChatService._with_input_material(
            ChatMessage("user", f"#{inbound.source_event_id}>{content}"),
            attachment_text=attachment_text,
        )

    @staticmethod
    def _with_input_material(
        current: ChatMessage,
        *,
        attachment_text: str,
    ) -> ChatMessage:
        if attachment_text:
            current = replace(
                current,
                content=(current.content or "")
                + "\n[本轮附件资料：截断表示仅提供部分内容。]\n"
                + attachment_text,
            )
        return current

    def _context_validator(  # noqa: C901
        self,
        version: ConversationReadVersion | None,
        upstream: Callable[[], Awaitable[None]] | None = None,
        commit_projection: Callable[[], Awaitable[None]] | None = None,
        source_event_id: int | None = None,
    ) -> Callable[[], Awaitable[None]]:
        from yuki.runtime.work_activation import current_work_control
        from yuki.runtime.work_source_guard import WorkSourceGuard
        from yuki.services.turn_transcript import dispatch_request

        active = current_work_control.get()
        if version is not None:
            trigger_id = (
                source_event_id
                if source_event_id is not None
                else active.source.trigger_event_id
                if active is not None
                else None
            )
            if trigger_id is not None:
                version = replace(
                    version,
                    visible_event_ids=tuple(sorted({*version.visible_event_ids, trigger_id})),
                )
        source_guard = WorkSourceGuard(version) if version is not None else None

        async def validate() -> None:
            if upstream is not None:
                await upstream()
            control = current_work_control.get()
            if source_guard is not None:
                selected_guard: WorkSourceGuard | None = source_guard
                if control is not None and control.session is not None:
                    if control.session.uses_recovery_transcript:
                        selected_guard = control.session.source_guard
                        if selected_guard is None:
                            # Legacy checkpoints did not persist their read set.
                            # Use the old journal's strict source revision, rather
                            # than blessing H0 with newly assembled H1 events.
                            assert version is not None
                            selected_guard = WorkSourceGuard(
                                replace(
                                    version,
                                    visible_event_ids=(),
                                    prompt_source_revision=control.session.source_revision,
                                    observation_sources=(),
                                    selected_summary_text=None,
                                    selected_summary_coverage=0,
                                )
                            )
                            control.session.source_guard = selected_guard
                    else:
                        control.session.source_guard = source_guard
                valid = selected_guard is not None and await selected_guard.check(
                    control, database=self._ledger._database
                )
            else:
                valid = True
            if not valid:
                from yuki.services.turn_coordinator import HistorySourceChangedError

                if version is not None:
                    raise HistorySourceChangedError(version)
                raise TurnSupersededError("context source changed before model invocation")
            sequence = dispatch_request()
            if commit_projection is not None and sequence is not None:
                await commit_projection()

        return validate

    @staticmethod
    def web_capabilities(config: RuntimeConfigSnapshot) -> frozenset[str]:
        """Prefix native-web binding follows WEB_MODE, not origin or tools_closed."""

        mode = config.web.mode
        if mode is WebMode.DISABLED:
            return frozenset()
        return frozenset({"web", "web_search"})

    async def _run_agent(
        self,
        conversation_key: str,
        initial_messages: tuple[ChatMessage, ...],
        runtime: ToolRuntime,
        *,
        invocation_goal: str | None = None,
        invocation_source: WorkSource | None = None,
        plugin_turn: dict[str, Any] | None = None,
    ) -> _CompletedAgentRun:
        config = runtime.runtime_config
        if config is None:
            if runtime.inbound is None:
                raise RuntimeError("actorless Main Agent turn requires a runtime snapshot")
            config = await self._runtime_config.snapshot(
                user_id=runtime.inbound.person_id,
                group_id=runtime.inbound.space_id,
            )
            runtime = replace(runtime, runtime_config=config)
        runtime = await self._prepare_tool_candidates(runtime)
        backend = MainAgentBackend(self, runtime)
        active_control = current_work_control.get()
        if active_control is not None:
            from yuki.tool_results.access import access_from_runtime

            active_control.bind_context_access(
                access_from_runtime(runtime, generation=active_control.lease.generation)
            )

        async def before_model_request() -> None:
            if runtime.before_model_request is not None:
                await runtime.before_model_request()
            actor = runtime.actor_context
            person = (
                actor.person_id if actor is not None and actor.principal_kind == "person" else None
            )
            snapshot = runtime.turn_snapshot
            if snapshot is not None:
                if not await self.validate_turn_snapshot(snapshot, actor_person_id=person):
                    raise TurnSupersededError("turn generation changed before model invocation")
            elif person is not None:
                from yuki.identity.person_identity import person_enabled_condition

                async with self._ledger._database.read_session() as session:
                    if not await session.scalar(select(person_enabled_condition(person))):
                        raise PermissionError("main_person_disabled")

        await emit_chat_preparation()
        result = await self.runtime.main_turns.run(
            initial_messages,
            replace(
                InvocationContextFactory.from_tools(
                    replace(runtime, conversation_key=conversation_key),
                    allowed_capabilities=self.web_capabilities(config),
                ),
                before_model_request=before_model_request,
                invocation_goal=invocation_goal,
                invocation_source=invocation_source,
                plugin_turn=plugin_turn,
            ),
            backend,
        )
        return _CompletedAgentRun(
            result=replace(result, messages_sent=backend.messages_sent),
            messages_sent=backend.messages_sent,
            sent_current_texts=tuple(backend.sent_current_texts),
        )

    async def validate_turn_snapshot(
        self, snapshot: ConversationTurnSnapshot, *, actor_person_id: str | None = None
    ) -> bool:
        control = current_work_control.get()
        # A shared generation survives erasure. Verify the specific Work still
        # exists and recheck its selected sources on a change, including inside
        # the effect permit after an already paid model response returns.
        current = control.current if control is not None else None
        revision = await self._conversation_scopes.turn_source_revision(
            snapshot.conversation_id,
            snapshot.generation,
            actor_person_id=actor_person_id,
            work_id=current["id"] if current is not None else None,
        )
        if revision is None:
            return False
        if control is not None and current is not None:
            session = control.session
            if session and session.source_guard and session.source_revision != revision:
                return await session.source_guard.check(control)
            return True
        return (
            snapshot.automation_run_id is not None
            or snapshot.proactive_turn_id is not None
            or self._turn_coordinator.version_matches(
                snapshot.scope_key,
                snapshot.coordinator_version,
            )
        )

    async def run_effect(
        self,
        snapshot: ConversationTurnSnapshot | None,
        effect: Callable[[], Awaitable[_EffectResult]],
        *,
        shared: bool = False,
    ) -> _EffectResult:
        if snapshot is None:
            return await effect()
        try:
            async with self._effect_gate.permit(
                snapshot,
                validate=self.validate_turn_snapshot,
                shared=shared,
                timeout_seconds=self._settings.conversation_effect_gate_timeout_seconds,
            ):
                return await effect()
        except (EffectGateTimeoutError, EffectPermitRejectedError) as exc:
            raise TurnSupersededError("turn effect permit was rejected") from exc

    async def open_self_memory_session(
        self,
        trigger: SelfInitiativeTrigger,
    ) -> TurnMemorySession | None:
        return await TurnMemorySession.open_self_origin(
            initiative_run_id=trigger.run_id,
            canonical_conversation_id=trigger.conversation_id,
            identity=trigger.scope(),
            partition_lookup=self._memory_partition_lookup,
        )

    async def generate_origin_turn(
        self,
        *,
        content: str,
        identity: ConversationScope,
        runtime: RuntimeConfigSnapshot,
        turn_token: TurnToken,
        turn_snapshot: ConversationTurnSnapshot,
        source_runtime: ToolRuntime,
        before_model_request: Callable[[], Awaitable[None]] | None = None,
        memory_session: TurnMemorySession | None = None,
    ) -> AgentRunResult:
        """Compose a real non-message activation through the ordinary Main path."""
        with self.runtime.executions.track():
            context = await prepare_context(
                partial(
                    self._context_assembler.assemble,
                    inbound=None,
                    profile=None,
                    identity=identity,
                    turn=turn_snapshot,
                    content=content,
                    runtime=runtime,
                ),
                current_work_control.get(),
                recovery_contract=partial(self.runtime.main_turns.recovery_contract, runtime),
            )
            composition = await self.runtime.main_turns.compose(
                inbound=None,
                context=context,
                runtime=runtime,
                allowed_capabilities=self.web_capabilities(runtime),
                before_preparation=before_model_request,
            )
            tools = replace(
                source_runtime,
                actor_is_superuser=await self._person_is_superuser(source_runtime.actor_person_id),
                runtime_config=runtime,
                turn_token=turn_token,
                turn_snapshot=turn_snapshot,
                read_scope=identity,
                memory_session=memory_session,
                visible_event_ids=composition.visible_event_ids,
                # Keep the activation's public history. A queued private
                # request belongs to its own turn, not the schedule's tool loop.
                observation_boundary=(
                    None
                    if _private_schedule(source_runtime.origin, identity.scope_type)
                    else composition.observation_boundary
                ),
                public_compaction=composition.public_compaction,
                selection_query=content,
                preparation_model_requests=composition.preparation_model_requests,
                before_model_request=self._context_validator(
                    composition.read_version,
                    before_model_request,
                    composition.commit_projection,
                ),
            )
            return (
                await self._run_agent(source_runtime.conversation_key, composition.messages, tools)
            ).result

    async def generate_self_initiative(
        self,
        *,
        trigger: SelfInitiativeTrigger,
        runtime: RuntimeConfigSnapshot,
        turn_token: TurnToken,
        turn_snapshot: ConversationTurnSnapshot,
        before_model_request: Callable[[], Awaitable[None]],
        source_runtime: ToolRuntime,
    ) -> AgentRunResult:
        from yuki.conversation.self_initiative import validate_self_initiative

        async def validate() -> None:
            await before_model_request()
            await validate_self_initiative(
                self._ledger._database,
                trigger.run_id,
                conversation_id=trigger.conversation_id,
                space_id=trigger.space_id,
                presence_id=trigger.presence_id,
            )

        await validate()
        memory = await self.open_self_memory_session(trigger)
        return await self.generate_origin_turn(
            content=trigger.instruction,
            identity=trigger.scope(),
            runtime=runtime,
            turn_token=turn_token,
            turn_snapshot=turn_snapshot,
            before_model_request=validate,
            source_runtime=source_runtime,
            memory_session=memory,
        )

    async def generate_main_agent_wakeup(
        self,
        *,
        event: EventRecord,
        trigger: ExternalEventTurnTrigger | WorkResumeTrigger,
        identity: ConversationScope,
        runtime: RuntimeConfigSnapshot,
        turn_token: TurnToken,
        turn_snapshot: ConversationTurnSnapshot,
        gateway: object | None,
        person_id: str | None = None,
        space_id: str | None = None,
        presence_id: str | None = None,
        conversation_id: str | None = None,
        actor_person_id: str | None = None,
        before_model_request: Callable[[], Awaitable[None]] | None = None,
        source_runtime: ToolRuntime | None = None,
        plugin_turn: dict[str, Any] | None = None,
    ) -> AgentRunResult:
        """Wake the normal Main Agent without inventing a message.

        ``actor_person_id`` is the recipient a private notification acts for. It decides
        execution authority only; the composed context never names an actor.
        ``plugin_turn`` carries the owning Job attempt and its bound Work ID so
        the first admission binds atomically and later turns resume that Work.
        """

        with self.runtime.executions.track():
            conversation_key = runtime_conversation_key(
                identity=identity,
                turn=turn_snapshot,
            )
            if not conversation_id or conversation_id != event.canonical_conversation_id:
                raise TurnSupersededError("external turn snapshot scope mismatch")
            context = await prepare_context(
                partial(
                    self._context_assembler.assemble,
                    inbound=None,
                    profile=None,
                    identity=identity,
                    turn=turn_snapshot,
                    content=event.content,
                    runtime=runtime,
                    external_event=event,
                    external_trigger=trigger,
                ),
                current_work_control.get(),
                recovery_contract=partial(self.runtime.main_turns.recovery_contract, runtime),
            )
            composition = await self.runtime.main_turns.compose(
                inbound=None,
                context=context,
                runtime=runtime,
                allowed_capabilities=self.web_capabilities(runtime),
                before_preparation=before_model_request,
            )
            external_source = (
                PluginBackgroundWorkSource(
                    owner="plugin_background",
                    origin=TurnOrigin.PLUGIN_BACKGROUND,
                    plugin_id=trigger.plugin_id,
                    trigger_event_id=event.id,
                    conversation_id=conversation_id,
                    generation=turn_snapshot.generation,
                    presence_id=presence_id,
                    space_id=space_id,
                    bot_user_id=event.bot_user_id,
                    actor_person_id=actor_person_id,
                    principal_kind="person" if actor_person_id else None,
                )
                if isinstance(trigger, ExternalEventTurnTrigger)
                else None
            )
            execution_id = f"event:{event.id}"
            tool_runtime = ToolRuntime(
                inbound=None,
                actor_context=notification_actor(
                    person_id=actor_person_id,
                    user_id=event.private_peer_user_id or "",
                    bot_user_id=event.bot_user_id,
                    instruction=event.content,
                    execution_id=execution_id,
                    conversation_id=conversation_id,
                    presence_id=presence_id,
                    platform=identity.platform,
                ),
                actor_is_superuser=await self._person_is_superuser(actor_person_id),
                execution_id=execution_id,
                sandbox_source=external_source,
                conversation_key=conversation_key,
                runtime_config=runtime,
                origin=TurnOrigin.PLUGIN_BACKGROUND,
                read_scope=identity,
                target_presence_id=presence_id,
                tools_closed=False,
                turn_token=turn_token,
                turn_snapshot=turn_snapshot,
                visible_event_ids=composition.visible_event_ids,
                observation_boundary=composition.observation_boundary,
                public_compaction=composition.public_compaction,
                selection_query=f"{event.content}\n{trigger.agent_intent}".strip(),
                preparation_model_requests=composition.preparation_model_requests,
                before_model_request=self._context_validator(
                    composition.read_version, before_model_request, composition.commit_projection
                ),
                scope_type=event.scope_type,
                conversation_id=conversation_id,
                person_id=person_id,
                space_id=space_id,
                external_target_id=trigger.target_id,
            )
            if source_runtime is not None:
                if not isinstance(trigger, WorkResumeTrigger):
                    raise ValueError("source runtime requires a work resume")
                tool_runtime = replace(
                    source_runtime,
                    runtime_config=runtime,
                    before_model_request=tool_runtime.before_model_request,
                    preparation_model_requests=tool_runtime.preparation_model_requests,
                    visible_event_ids=tool_runtime.visible_event_ids,
                    observation_boundary=tool_runtime.observation_boundary,
                    public_compaction=tool_runtime.public_compaction,
                    turn_token=turn_token,
                    turn_snapshot=turn_snapshot,
                    selection_query=tool_runtime.selection_query,
                )
            completed = await self._run_agent(
                conversation_key,
                composition.messages,
                tool_runtime,
                invocation_goal=(trigger.agent_intent or "处理原插件事件")
                if isinstance(trigger, ExternalEventTurnTrigger)
                else None,
                invocation_source=external_source,
                plugin_turn=plugin_turn,
            )
            result = completed.result
            try:
                rendered = sanitize_model_output(
                    result.text,
                    max_characters=self._settings.max_output_characters,
                )
            except LLMEmptyResponseError:
                rendered = ""
            return replace(result, text=rendered)

    async def _prepare_tool_candidates(self, runtime: ToolRuntime) -> ToolRuntime:
        """Apply artifact retention; capability runtime owns discovery and exposure."""

        config = runtime.runtime_config
        assert config is not None
        if self._tool_artifacts is not None and config.tooling is not None:
            self._tool_artifacts.configure_retention(
                config.tooling.result_artifact_retention_seconds
            )
        return runtime

    async def _record_outbound_message(
        self,
        inbound: InboundMessage,
        message: OutboundMessage,
        receipt: OutboundSendReceipt,
        *,
        origin: str = TurnOrigin.USER_MESSAGE.value,
    ) -> bool:
        """Persist text and ledger-safe media metadata after confirmed delivery."""

        if not isinstance(receipt, OutboundSendReceipt):
            raise TypeError("confirmed outbound recording requires a delivery receipt")
        platform_message_id = receipt.platform_message_id
        media_segments = tuple(self._ledger_media_segment(media) for media in message.media)
        content = self._ledger_content(message)
        recorded = False
        try:
            await self._ledger._writer.append(
                scope=inbound.scope(),
                origin_key=platform_message_id,
                native_message_id=platform_message_id,
                sender_user_id=inbound.bot_user_id,
                direction="outbound",
                content=content,
                segments=(
                    *(
                        ({"type": "reply", "data": {"id": message.reply_to_message_id}},)
                        if message.reply_to_message_id
                        else ()
                    ),
                    *(({"type": "text", "data": {"text": message.text}},) if message.text else ()),
                    *media_segments,
                ),
                reply_to_message_id=message.reply_to_message_id,
                origin=origin,
                source_event_id=inbound.source_event_id,
            )
            recorded = True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception(
                "confirmed_outbound_record_failed transport=%s exception_category=%s",
                receipt.transport,
                type(exc).__name__,
            )
        await publish_notification(
            self._event_publisher,
            EventName.REPLY_SENT,
            {
                "trigger_event_id": inbound.source_event_id,
                "native_message_id": platform_message_id,
                "scope_type": inbound.scope_type.value,
                "character_count": len(content),
                "delivered": True,
                "recorded": recorded,
            },
        )
        return recorded

    async def record_confirmed_outbound(
        self,
        inbound: InboundMessage,
        message: OutboundMessage,
        receipt: OutboundSendReceipt | LocalDeliveryReceipt,
    ) -> bool:
        """Share the same ledger boundary with deterministic media commands."""

        if isinstance(receipt, LocalDeliveryReceipt):
            return True
        return await self._record_outbound_message(inbound, message, receipt)

    @staticmethod
    def _ledger_content(message: OutboundMessage) -> str:
        """Return only the user-visible text of a confirmed outbound message."""

        return message.text

    @staticmethod
    def _ledger_media_segment(media: OutboundMedia) -> dict[str, object]:
        if media.kind not in {AttachmentKind.IMAGE, AttachmentKind.FILE}:
            raise ValueError("unsupported outbound media kind")
        return {
            "type": media.kind.value,
            "data": {
                "emoji_id": media.emoji_id or "",
                "summary": media.summary[:2000],
                "mime_type": media.mime_type,
                "animated": media.animated,
            },
        }
