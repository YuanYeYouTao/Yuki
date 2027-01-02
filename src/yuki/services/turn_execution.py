"""Per-activation turn state and the three typed Pi core boundaries."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from itertools import chain
from typing import Any

from yuki.agent_core import (
    Continue,
    End,
    ToolBatchOutcome,
    ToolCallOutcome,
    TurnDecision,
    run_agent_loop,
)
from yuki.capabilities.coordinator import (
    CoordinatedToolResult,
)
from yuki.concurrency import RequestCancelledError
from yuki.conversation.ordinary_admission import OrdinaryAdmissionRepository
from yuki.domain.messages import (
    ChatImage,
    ChatMessage,
    ChatRequest,
    ChatResponse,
    ChatTool,
    ModelResponseStatus,
    NativeToolDefinition,
    NativeToolEvent,
    ResponseCitation,
    ToolCall,
    prompt_json,
)
from yuki.execution_trace.phases import turn_detail
from yuki.execution_trace.tool_disposition import observed_execution
from yuki.llm.base import (
    LLMEmptyResponseError,
    LLMError,
    LLMIncompleteResponseError,
    LLMInvalidResponseError,
    LLMMalformedFunctionCallError,
    LLMNativeToolError,
    LLMTimeoutError,
    LLMUnavailableError,
    provider_may_have_accepted,
)
from yuki.llm.request_media import (
    MediaSourceUnavailable,
    ObservationKey,
    carry_request_media,
    source_groups,
)
from yuki.model_runtime.capacity import RequestTokenCounter, estimate_request_tokens
from yuki.model_runtime.dispatch_guard import model_dispatch_guard
from yuki.model_runtime.executor import PreparedModelInput
from yuki.model_runtime.models import (
    ModelCapability,
    ModelExecutionPriority,
    ModelRequestKind,
)
from yuki.runtime.execution_receipts import current_receipts
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.work_control import WORK_CONTROL_NAMES, WorkControl, WorkInputsPreparing
from yuki.runtime.work_ready import another_mailbox_ready
from yuki.runtime.work_repository import WorkCapacityError
from yuki.services.agent_runner import (
    AgentRunner,
    AgentRunResult,
    AgentRuntime,
    AgentToolBackend,
    _RequestNotStarted,
    observe_tool_completion,
)
from yuki.services.context_boundary import ContextBoundary
from yuki.services.evidence_observation import EVIDENCE_TOOLS, EvidenceObservation
from yuki.services.turn_transcript import (
    DispatchOrigin,
    TranscriptRequest,
    TurnTranscript,
    initial_order,
    validating_request,
)
from yuki.time.formatting import runtime_current_time
from yuki.web.models import WebMode

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _MeasuredInput:
    request_chain_id: str
    estimated_tokens: int
    actual_tokens: int


@dataclass(slots=True)
class TurnState:
    """Mutable state belonging to one activation and its original Work only."""

    transcript: TurnTranscript
    evidence_observation: EvidenceObservation
    fixed_definitions: tuple[ChatTool, ...] = ()
    staged_evidence_results: int = 0
    calls_used: int = 0
    native_events: list[NativeToolEvent] = field(default_factory=list)
    citations: list[ResponseCitation] = field(default_factory=list)
    response_status: ModelResponseStatus = ModelResponseStatus.COMPLETED
    continuation_tools: tuple[ChatTool, ...] = ()
    continuation_native_tools: tuple[NativeToolDefinition, ...] = ()
    provider_pause_replay: bool = False
    observed_event_ids: set[int] = field(default_factory=set)
    public_tail: dict[ChatMessage, None] = field(default_factory=dict)
    presented_work_id: str | None = None
    admission_update: ChatMessage | None = None
    control: WorkControl | None = None
    boundary: ContextBoundary | None = None
    definitions: tuple[ChatTool, ...] = ()
    response_observation: dict[str, Any] = field(default_factory=dict)
    # This activation's responses when no Work session records them.
    response_observations: list[dict[str, Any]] = field(default_factory=list)
    coordinated: CoordinatedToolResult = field(default_factory=lambda: CoordinatedToolResult((), 0))
    # Tool observations whose source failed validation, by occurrence: their
    # pixels stop riding along in this activation; the reason stays visible.
    withheld_media: dict[ObservationKey, str] = field(default_factory=dict)
    # Tool observations cut to make room; they stay text afterwards.
    replaced_media: set[ObservationKey] = field(default_factory=set)
    # The last Main request with provider usage: its chain, local estimate and
    # the provider's actual input tokens. Lives only in this activation.
    measured_input: _MeasuredInput | None = None


@dataclass(frozen=True, slots=True)
class _PreparedRequest:
    sequence: TranscriptRequest
    request: ChatRequest
    priority: ModelExecutionPriority
    capacity: PreparedModelInput


def _dispatch_media(
    request: ChatRequest, transcript: TurnTranscript
) -> tuple[tuple[ChatImage, ...], tuple[str, ...]]:
    """Use the actual, budgeted request for normal and compact dispatch alike."""
    if request.continuation is None:
        images = tuple(image for message in request.messages for image in message.images)
        return images, tuple(image.data_url for image in images)
    images = tuple(
        image for _, group in source_groups(request, transcript.replay_media) for image in group
    )
    return images, tuple(image.data_url for image in images)


@dataclass(slots=True)
class _PrimaryDispatch:
    """One admitted model request; retries share its original reservation/CAS."""

    runner: AgentRunner
    runtime: AgentRuntime
    request_index: int
    execute: Callable[[], Awaitable[ChatResponse]]
    sequence: TranscriptRequest
    boundary: ContextBoundary | None
    observed_event_ids: set[int]
    tools: AgentToolBackend | None = None
    # Sources to recheck, and every image this request sends (continuation included).
    selected_media: tuple[ChatImage, ...] = ()
    carried_media: tuple[str, ...] = ()
    has_native_effects: bool = False
    on_dispatch: Callable[[], Awaitable[None]] | None = None
    business_inputs: bool = True
    prepared: bool = field(default=False, init=False)
    selected_boundary: ContextBoundary | None = field(default=None, init=False)

    def _missing_renderings(self, boundary: ContextBoundary) -> set[ChatMessage]:
        # Candidate renderings normally sit at the tail. Index only that batch,
        # and stop once the frozen request accounts for all of it. Compaction
        # can replace a candidate, or leave a different but equal instance.
        missing = {message for _, message in boundary.fragments if message.response_item is None}
        if self.business_inputs:
            missing.update(item for item in boundary.current_inputs if item.response_item is None)
        for item in chain(reversed(self.sequence.items), reversed(self.sequence.messages)):
            if not missing:
                break
            if isinstance(item, ChatMessage) and item.response_item is None:
                missing.discard(item)
        return missing

    def __post_init__(self) -> None:
        # Capacity compaction may replace a candidate with a summary. Only a
        # rendering present in this frozen primary request can be published.
        if self.boundary is None:
            return
        missing = self._missing_renderings(self.boundary)

        def included(message: ChatMessage) -> bool:
            if message.response_item is not None:
                # Opaque provider payloads can contain dictionaries.
                return message in self.sequence.messages or message in self.sequence.items
            return message not in missing

        if not all(included(message) for _, message in self.boundary.fragments):
            return
        inputs = self.boundary.ordinary_inputs
        if self.business_inputs:
            # An execution compact can cover one private input while retaining
            # another. Each admission still requires its own original material.
            inputs = tuple(
                candidate
                for candidate in inputs
                if candidate.message is None or included(candidate.message)
            )
            if self.boundary.ordinary_inputs and not inputs:
                return
        self.selected_boundary = replace(self.boundary, ordinary_inputs=inputs)

    async def complete(self) -> ChatResponse:
        with model_dispatch_guard(self.admit):
            return await self.execute()

    async def admit(self) -> None:  # noqa: C901, PLR0912
        self.runner._check_request_media_budget(self.carried_media, self.runtime, self.tools)
        try:
            await self.runner._validate_tool_media(self.tools, self.runtime, self.selected_media)
        except MediaSourceUnavailable as exc:
            # An HTTP retry of an admitted request keeps its original reservation.
            exc.after_admission = self.prepared
            raise
        # The executor invokes this only after real admission.
        # HTTP retries must not reserve this logical request again.
        if self.runtime.before_model_request is not None:
            try:
                with validating_request(self.sequence):
                    await self.runtime.before_model_request()
            except LLMError as exc:
                raise _RequestNotStarted(exc) from exc
        if self.prepared:
            return
        if self.runtime.work_control is not None:
            await self.runtime.work_control.reserve_request()
            candidate = None
            work_session = self.runtime.work_control.session
            prior_event_ids = None
            if self.selected_boundary is not None:
                if (
                    work_session is not None
                    and self.runtime.work_control.current is not None
                    and self.selected_boundary.prepare is not None
                ):
                    candidate = await self.selected_boundary.prepare(
                        self.business_inputs, self.selected_boundary.ordinary_inputs
                    )
                    candidate.stage()
                    prior_event_ids = list(work_session.event_ids)
                    work_session.event_ids.extend(
                        sorted(self.selected_boundary.event_ids.difference(work_session.event_ids))
                    )
                else:
                    await self.selected_boundary.commit(
                        self.business_inputs, self.selected_boundary.ordinary_inputs
                    )
            if work_session is not None:
                try:
                    await work_session.save(
                        "dispatched",
                        publication=candidate.publication if candidate is not None else None,
                    )
                except BaseException:
                    if candidate is not None:
                        candidate.rollback()
                        assert prior_event_ids is not None
                        work_session.event_ids[:] = prior_event_ids
                    raise
                if candidate is not None:
                    candidate.finalize()
            if self.selected_boundary is not None:
                self.observed_event_ids.update(self.selected_boundary.event_ids)
                if work_session is not None:
                    work_session.public_event_ids.update(self.selected_boundary.event_ids)
        else:
            if self.selected_boundary is not None:
                await self.selected_boundary.commit(
                    self.business_inputs, self.selected_boundary.ordinary_inputs
                )
                self.observed_event_ids.update(self.selected_boundary.event_ids)
        if self.has_native_effects:
            # Mark the original private task before real native dispatch. SDK
            # backends without an ordinary private token have no protection hook.
            protect_native = getattr(self.tools, "protect_dispatch", None)
            if callable(protect_native):
                await protect_native(self.runtime)
        if self.on_dispatch is not None:
            await self.on_dispatch()
        self.runner._record_failure_usage(
            self.tools,
            tool_calls=0,
            model_requests=self.request_index + 1 + sum(self.runtime.auxiliary_requests or ()),
        )
        self.prepared = True


@dataclass(frozen=True, slots=True)
class _RequestHost:
    """Use the same runtime facts to pack the inbox and to submit the request."""

    messages: tuple[ChatMessage, ...]
    initial: bool
    fork: tuple[int, ...] | None = None


class TurnExecution:
    """Typed model, invocation and settlement boundaries for one core activation."""

    def __init__(
        self,
        runner: AgentRunner,
        initial_messages: tuple[ChatMessage, ...],
        runtime: AgentRuntime,
        tools: AgentToolBackend | None,
    ) -> None:
        self.runner = runner
        self.initial_messages = initial_messages
        self._initial_layout_finalized = False
        self._prepared_host: _RequestHost | None = None
        self._initial_inputs: list[ChatMessage] = []
        self._execution_checkpoint_summary: str | None = None
        self.runtime = runtime
        self.tools = tools
        self.state = TurnState(
            transcript=TurnTranscript(initial_messages),
            evidence_observation=EvidenceObservation(runtime.origin.value),
            observed_event_ids=set(runtime.visible_event_ids),
            control=runtime.work_control,
        )

    async def activate(self) -> AgentRunResult:  # noqa: C901, PLR0912
        if self.runtime.fixed_tools is not None:
            self.state.fixed_definitions = self.runtime.fixed_tools
        elif self.runner.main_contract is not None:
            manifest = self.runner.main_contract
            self.state.fixed_definitions = await manifest.definitions()
            self.runtime = replace(self.runtime, manifest_revision=manifest.revision)
            if not self.runtime.dynamic_context_prepared:
                raise LLMError("main_agent_composition_required")
            if self.tools is None:
                raise LLMError("main_agent_executor_required")
        await self.runner._prepare_tools(self.tools, self.runtime)
        if self.runtime.work_control is not None:
            contract = self.runner.work_contract(
                self.runtime.runtime_config,
                self.initial_messages,
                self.state.fixed_definitions,
                manifest_revision=self.runtime.manifest_revision,
            )
            session = self.runtime.work_control.open_session(contract)
            main = self.runner.main_contract
            session.manifest_revision = self.runtime.manifest_revision or (
                main.revision if main else ""
            )
            if main is not None:
                session.plugin_contracts = main.plugin_contracts
            session.definitions = self.state.fixed_definitions or ()
            public_count = (
                len(self.runtime.public_compaction.messages)
                if self.runtime.public_compaction is not None
                else 0
            )
            self.state.transcript = await session.restore(
                self.state.transcript,
                visible_event_ids=self.runtime.visible_event_ids,
                public_compaction=self.runtime.public_compaction,
            )
            if self.runtime.public_compaction is not None:
                self.initial_messages = (
                    *self.runtime.public_compaction.messages,
                    *self.initial_messages[public_count:],
                )
            pending_response = session.pending
            if pending_response:
                # Original undispatched calls finish before an ending can
                # settle or another model request can be bought.
                await self.runner._resume_tool_response(
                    pending_response,
                    self.state.transcript,
                    self.tools,
                    self.runtime,
                    self.state.fixed_definitions,
                )
                # A changed contract settles the old call but presents its
                # portable result only on the freshly prepared chain.
                assert session.transcript is not None
                self.state.transcript = session.transcript
                self.state.calls_used = self.runtime.work_control.tools_started
            self._execution_checkpoint_summary = session.progress.get("task_material", {}).get(
                "execution_checkpoint"
            )
            if session.uses_recovery_transcript and session.source_guard is not None:
                observed = set(session.source_guard.version.visible_event_ids) | set(
                    session.event_ids
                )
                session.public_event_ids = observed
                self.state.observed_event_ids = set(observed)
            self.state.provider_pause_replay = bool(
                session.progress.get("provider_pause_replay", False)
            )
            await self.runtime.work_control.retire_fulfilled_wait()
            pending = await self.runtime.work_control.pending()
            if (
                pending
                and pending[0]["ready"]
                and await self.runtime.work_control.has_pending_business_inputs(
                    completing=self.runtime.work_control.accepted_ending() == "completed"
                )
            ):
                await self.runtime.work_control.retire_accepted()
            ending = self.runtime.work_control.accepted_ending()
            # An unread message can wake a waiting owner without cancelling
            # the original wait.
            if ending is not None and not (
                ending in {"waiting_external", "waiting_user"}
                and any(item["disposition"] == "open" for item in pending)
            ):
                await self.runtime.work_control.validate()
                await session.save("paired")
                return self._accepted_result(0)
            if pending_response:
                await self._yield_after_pairing(self.runtime.work_control)
            if (
                self.runtime.work_control.handoff_work_id is not None
                or self.runtime.work_control.ending == "foreground_yield"
            ):
                # _resume_tool_response already paired and saved the whole batch.
                if not pending_response:
                    await session.save("paired")
                return AgentRunResult(
                    text="",
                    tool_calls_used=0,
                    model_requests=0,
                    suppress_delivery=True,
                )

        recovered = await self.restore_compact_receipt()
        if recovered is not None:
            return recovered
        result = await run_agent_loop(
            model=self,
            invocation=self,
            settlement=self,
        )
        assert isinstance(result, AgentRunResult)
        control = self.state.control
        if control and control.interrupted_events and self.state.response_observation:
            # A prepared answer may still be truncated or fail before dispatch.
            # Only the settled turn retires the exact events it was shown.
            await OrdinaryAdmissionRepository(control.repository.database).observed_private(
                control.interrupted_events
            )
        return result

    async def restore_compact_receipt(self) -> AgentRunResult | None:  # noqa: C901, PLR0912
        """Reuse ordinary maintenance by its internal execution owner."""
        from yuki.conversation.frozen_fragments import FrozenFragments
        from yuki.runtime.work_journal import JournalUnavailable, decode_transcript
        from yuki.services.context_compaction import (
            CompactReceipt,
            context_checkpoint_message,
            current_public_compact,
            public_compact_publication,
        )

        context = self.runtime.public_compaction
        control = self.state.control
        if (
            context is None
            or not self.runtime.execution_id
            or (control is not None and control.current is not None)
        ):
            return None
        receipt = CompactReceipt(context, self.runtime.execution_id, self.runtime.actor_user_id)
        saved = await receipt.read()
        if saved is None:
            return None
        if saved["phase"] == "dispatched":
            raise JournalUnavailable("context_compaction_outcome_unknown")
        contract = self.runner.work_contract(
            self.runtime.runtime_config,
            self.initial_messages,
            self.state.fixed_definitions,
            manifest_revision=self.runtime.manifest_revision,
        )
        # A valid summary is already portable. An invalid result may need the
        # original provider's opaque input, which cannot cross a contract.
        if saved["main_contract"] != contract and not saved["valid"]:
            from yuki.runtime.work_repository import WorkConflict

            raise WorkConflict("context_compaction_contract_changed")
        public = saved.get("public")
        summary = saved.get("response", "")
        if saved["valid"] and public is not None:
            public, summary = await current_public_compact(context, public, summary)
        if saved["phase"] == "response":
            publication = (
                await public_compact_publication(context.repository, public, summary)
                if saved["valid"] and public is not None
                else None
            )
            saved.update(phase="paired")
            await receipt.write(saved, publication=publication)
        # A valid result continues from its checkpoint and retained tail; an
        # invalid one from the original paid input. Both are derived from the
        # receipt instead of a stored candidate copy.
        original = None if saved["valid"] else decode_transcript(saved["original"])
        if original is None or original.continuation is None:
            fresh = self.state.transcript.request().messages
            retained = decode_transcript(saved["retained"]).request().messages
            if original is None and public is not None:
                adopted = await context.adopt(
                    summary, public["coverage"], FrozenFragments.load(public["items"])
                )
                self.state.transcript = TurnTranscript(
                    (*adopted, *fresh[len(self.initial_messages) :])
                )
                self.initial_messages = adopted
                tail = retained
            elif original is None:
                tail = (context_checkpoint_message(saved), *retained)
                self._execution_checkpoint_summary = saved["response"]
            else:
                # The saved initial block is paid-request evidence. Current
                # history and activation material belong to this fresh run.
                old_count = len(decode_transcript(saved["prefix"]).request().messages)
                tail = original.request().messages[old_count:]
            await self._finalize_initial_layout()
            for message in tail:
                self.state.transcript.append(message)
        else:
            self.state.transcript = original
            self.initial_messages = decode_transcript(saved["prefix"]).request().messages
        self.state.response_observation = saved.get("response_observation", {})
        if self.state.response_observation:
            self.state.response_observations = [self.state.response_observation]
        if self.runtime.auxiliary_requests is not None:
            self.runtime.auxiliary_requests[0] = saved["model_requests"]
        if saved["valid"] and saved.get("public") is not None:
            if self.runtime.compact_focus is not None:
                return AgentRunResult(
                    text="已压缩当前会话的公共上下文。",
                    tool_calls_used=0,
                    model_requests=saved["model_requests"],
                    suppress_delivery=True,
                )
        return None

    async def adopt_public_compact(self, public: dict[str, Any], summary: str) -> None:
        from yuki.conversation.frozen_fragments import FrozenFragments

        context = self.runtime.public_compaction
        assert context is not None
        self.initial_messages = self.state.transcript.request().messages[
            : len(self.initial_messages)
            - public["public_count"]
            + public["static_count"]
            + 1
            + len(public["items"])
        ]
        await context.adopt(summary, public["coverage"], FrozenFragments.load(public["items"]))

    async def _work_input_budget(self, request_index: int) -> Callable[[ChatMessage], bool]:
        """Append in mailbox order until the next whole message no longer fits."""
        limit = self.runner._models.capacity(self.runner._task).input_budget()
        counter = await self._work_input_counter(request_index) if limit is not None else None
        media: tuple[int, int] | None = None

        def fits(message: ChatMessage) -> bool:
            nonlocal media
            if counter is not None and limit is not None:
                counter.append(message)
                if counter.estimate() > limit:
                    return False
            if message.images:
                frames, size = media or self.runner._media_room(
                    self.state.transcript, self.runtime, self.tools
                )
                frames -= len(message.images)
                size -= sum(len(image.data_url) for image in message.images)
                media = frames, size
                return frames >= 0 and size >= 0
            return True

        return fits

    async def _work_input_counter(self, request_index: int) -> RequestTokenCounter:
        """Measure the same request prefix once for all candidates."""
        host = await self._initial_host() or await self._request_tail(request_index)
        self._prepared_host = host
        sequence = self.state.transcript.request()
        if host.initial:
            sequence = replace(
                sequence,
                messages=initial_order(self.initial_messages, host.messages, (), host.fork),
            )
        request = self._chat_request(sequence, *self._request_tools())
        normalized = self.runner._capacity_request(self._carry_media(request, preview=True))
        counter = RequestTokenCounter(normalized)
        for message in normalized.messages:
            counter.append(message)
        if normalized.continuation is not None:
            counter.append(normalized.continuation)
        for entry in normalized.continuation_items:
            counter.append(entry)
        # Subsequent runtime updates follow the new inputs. Their serialized
        # cost in the same list is additive regardless of order.
        if not host.initial:
            for message in host.messages:
                counter.append(message)
        return counter

    def _request_tools(self) -> tuple[tuple[ChatTool, ...], tuple[NativeToolDefinition, ...]]:
        definitions, native_definitions = self.runner.prepare_request_tools(
            self.state.fixed_definitions,
            runtime_config=self.runtime.runtime_config,
            allowed_capabilities=self.runtime.allowed_capabilities,
        )
        if self.state.transcript.continuation is not None:
            # Responses continuations are one cumulative request chain.
            # Keep previously declared tools paired with their function outputs.
            # The Main Agent manifest is fixed for the submitted chain.
            definitions = self.runner._merge_function_tools(
                self.state.continuation_tools, definitions
            )
            native_definitions = self.runner._merge_native_tools(
                self.state.continuation_native_tools, native_definitions
            )
        return definitions, native_definitions

    def _chat_request(
        self,
        sequence: TranscriptRequest,
        definitions: tuple[ChatTool, ...],
        native_definitions: tuple[NativeToolDefinition, ...],
    ) -> ChatRequest:
        control = self.state.control
        work_id = (
            control.current["id"]
            if control is not None and control.current is not None
            else control.lease.work_id
            if control is not None
            else None
        )
        generation = (
            control.lease.generation
            if control is not None
            else self.runtime.conversation_generation
        )
        conversation_id = (
            control.lease.conversation_id
            if control is not None
            else self.runtime.canonical_conversation_id
        )
        return ChatRequest(
            messages=sequence.messages,
            provider_session_id=(
                f"yuki:{conversation_id}:g{generation}:"
                + (f"work:{work_id}" if work_id else "main")
                if conversation_id is not None and generation is not None
                else None
            ),
            request_chain_id=self.state.transcript.chain_id,
            continuation_items=sequence.items,
            model=self.runtime.runtime_config.llm.model or "fake",
            tools=definitions,
            # Recovery and compaction keep the submitted declaration/settings.
            # Their local response fences, not provider tool_choice support,
            # prevent local function execution in those phases. Native
            # tools, where supported, execute at the provider boundary.
            tool_choice="auto" if definitions or native_definitions else None,
            native_tools=native_definitions,
            continuation=sequence.continuation,
        )

    async def take_boundary_inputs(
        self, request_index: int, boundary: ContextBoundary | None
    ) -> AgentRunResult | None:

        control = self.runtime.work_control
        assert control is not None
        # Ingress may have used a newer catalog. Size and present images
        # according to the provider pinned to this activation.
        capabilities = self.runner._models.capabilities(self.runner._task)
        try:
            added = await control.take_inputs(
                f"{self.state.transcript.chain_id}:{request_index}",
                observed_event_ids=boundary.event_ids if boundary is not None else frozenset(),
                input_budget=partial(self._work_input_budget, request_index),
                image_input=ModelCapability.IMAGE_INPUT in capabilities,
            )
        except WorkInputsPreparing:
            return AgentRunResult(
                text="",
                suppress_delivery=True,
                work_state="waiting_external",
                tool_calls_used=self.state.calls_used,
                model_requests=request_index,
            )
        if not self._initial_layout_finalized:
            self._initial_inputs.extend(added)
        for message in added:
            self.state.transcript.append(message)
        return None

    async def begin(self, request_index: int) -> None:
        self.state.control = self.runtime.work_control
        self.state.boundary = None
        if (
            (
                request_index > 0
                or (
                    self.state.control is not None
                    and self.state.control.session is not None
                    and self.state.control.session.uses_recovery_transcript
                )
            )
            and self.runtime.observation_boundary is not None
            and not self.state.provider_pause_replay
            and not (
                self.state.control is not None
                and self.state.control.current is not None
                and self.state.control.lease.work_id
            )
        ):
            known = self.state.observed_event_ids | (
                self.state.control.session.public_event_ids
                if self.state.control and self.state.control.session
                else set()
            )
            with turn_detail("turn_observation"):
                self.state.boundary = await self.runtime.observation_boundary(frozenset(known))
            if self.state.boundary is not None:
                for _, message in self.state.boundary.fragments:
                    self.state.transcript.append(message)
                    # Public renderings contain no provider-owned opaque state.
                    self.state.public_tail[message] = None
                for message in self.state.boundary.current_inputs:
                    self.state.transcript.append(message)

    async def steer(self, request_index: int) -> End | None:
        if self.state.control is not None and not self.state.provider_pause_replay:
            with turn_detail("turn_inputs"):
                waiting = await self.take_boundary_inputs(request_index, self.state.boundary)
            if waiting is not None:
                return End(waiting)
        return None

    async def request(self, request_index: int) -> ChatResponse | End:
        """Prepare and send one request; stale observed media is withheld, never fatal."""
        while True:
            try:
                return await self._request(request_index)
            except MediaSourceUnavailable as exc:
                withheld = self._withheld_observations(exc)
                if withheld is None:
                    raise
                # Nothing was reserved or sent: validation is admission's first step.
                self.state.withheld_media.update(withheld)
            except LLMError as exc:
                await self._interrupt_private(request_index, exc)
                raise

    async def _interrupt_private(self, request_index: int, exc: LLMError) -> None:
        control = self.state.control
        if (
            request_index == 0
            and control is not None
            and control.current is None
            and self.runtime.current_group_id is None
            and (trigger := control.source.trigger_event_id)
            and not self.state.native_events
            and not isinstance(exc, LLMNativeToolError)
        ):
            await OrdinaryAdmissionRepository(control.repository.database).interrupt_private(
                trigger, type(exc).__name__
            )

    def _withheld_observations(
        self, exc: MediaSourceUnavailable
    ) -> dict[ObservationKey, str] | None:
        """Only newly failed observations may be omitted before admission."""
        if exc.after_admission:
            return None
        transcript = self.state.transcript
        sequence = transcript.request()
        request = self._carry_media(
            ChatRequest(
                messages=sequence.messages,
                continuation=sequence.continuation,
                continuation_items=sequence.items,
                request_chain_id=transcript.chain_id,
            )
        )
        remaining = dict(exc.failures)
        found: dict[ObservationKey, str] = {}
        for key, images in source_groups(request, transcript.replay_media):
            for image in images:
                if image in exc.failures:
                    if key is None:
                        return None
                    found.setdefault(key, exc.failures[image])
                    remaining.pop(image, None)
        return found if found and not remaining else None

    async def _request(self, request_index: int) -> ChatResponse | End:  # noqa: C901, PLR0912

        if self.tools is not None:
            self.tools.refresh_catalog(self.runtime)
        web_config = self.runtime.runtime_config.web
        try:
            web_mode = WebMode(web_config.mode)
        except ValueError:
            web_mode = WebMode.DISABLED
        self.state.definitions, native_definitions = self._request_tools()
        prepared_request: _PreparedRequest | None = None
        try:
            candidate = await self.prepare_request(request_index, native_definitions, web_mode)
            if isinstance(candidate, End):
                return candidate
            prepared_request = candidate
            execute = (
                partial(
                    self.runner._models.execute,
                    self.runner._task,
                    candidate.request,
                    priority=candidate.priority,
                    canonical_conversation_id=self.runtime.canonical_conversation_id,
                    prepared_capacity=candidate.capacity,
                    request_kind=ModelRequestKind.MAIN,
                )
                if self.runtime.canonical_conversation_id is not None
                else partial(
                    self.runner._models.execute,
                    self.runner._task,
                    candidate.request,
                    priority=candidate.priority,
                    prepared_capacity=candidate.capacity,
                    request_kind=ModelRequestKind.MAIN,
                )
            )

            selected, carried = _dispatch_media(candidate.request, self.state.transcript)
            dispatch = _PrimaryDispatch(
                runner=self.runner,
                selected_media=selected,
                carried_media=carried,
                runtime=self.runtime,
                request_index=request_index,
                execute=execute,
                sequence=candidate.sequence,
                boundary=self.state.boundary,
                observed_event_ids=self.state.observed_event_ids,
                tools=self.tools,
                has_native_effects=bool(candidate.request.native_tools),
            )

            response = await self.runner._concurrency.run_llm(
                self.runtime.conversation_key,
                dispatch.complete,
            )
            if response.prompt_tokens is not None:
                self.state.measured_input = _MeasuredInput(
                    candidate.request.request_chain_id,
                    candidate.capacity.input_tokens,
                    response.prompt_tokens,
                )
            if self.runtime.work_control is not None:
                await self.runtime.work_control.confirm_inputs()
            receipts = current_receipts.get()
            if receipts is not None:
                await receipts.confirm()
            # A prepared request may be cancelled while waiting for the LLM
            # slot or rejected by the transport budget before dispatch.
            # Confirm conservatively only after a response was received.
            self.state.evidence_observation.emit(
                "response_received",
                request_index=request_index + 1,
                confirmed_prior_results=self.state.staged_evidence_results,
                native_completed=sum(
                    event.status.value == "completed" for event in response.native_tool_events
                ),
                native_failed=sum(
                    event.status.value == "failed" for event in response.native_tool_events
                ),
                source_count=len(response.citations),
            )
            self.state.staged_evidence_results = 0
            self.runner._record_failure_usage(
                self.tools,
                tool_calls=self.state.calls_used,
                model_requests=request_index + 1 + (self.runtime.auxiliary_requests or [0])[0],
            )
        except _RequestNotStarted as exc:
            self.runner._record_failure_usage(
                self.tools, tool_calls=self.state.calls_used, model_requests=request_index
            )
            raise exc.cause from exc
        except (LLMTimeoutError, LLMUnavailableError, RequestCancelledError) as exc:
            self.runner._record_failure_usage(
                self.tools, tool_calls=self.state.calls_used, model_requests=request_index + 1
            )
            unknown = not isinstance(exc, RequestCancelledError) and provider_may_have_accepted(exc)
            if unknown and self.state.control is not None:
                # The staged inputs rode the possibly accepted request. They stay in the
                # ledger as material; left staged they would reopen the failed Work and
                # be sent again on a new chain, without end.
                await self.state.control.confirm_inputs()
            physical_count = exc.diagnostics.get("physical_request_count")
            if (
                prepared_request is not None
                and prepared_request.request.native_tools
                and (physical_count > 0 if type(physical_count) is int else dispatch.prepared)
            ):
                raise LLMNativeToolError(
                    "provider-native request transport outcome is unknown",
                    diagnostics=exc.diagnostics,
                ) from exc
            if (
                not isinstance(exc, RequestCancelledError)
                and not unknown
                and self.state.control is not None
                and self.state.control.session is not None
            ):
                # A possibly accepted request keeps ``dispatched``, as after a crash at
                # this point: the lost response is never bought again.
                await self.state.control.session.save("paired")
            raise
        except (LLMEmptyResponseError, LLMMalformedFunctionCallError) as exc:
            malformed = isinstance(exc, LLMMalformedFunctionCallError)
            if (
                not malformed
                and prepared_request is not None
                and prepared_request.request.native_tools
            ):
                self.runner._record_failure_usage(
                    self.tools, tool_calls=self.state.calls_used, model_requests=request_index + 1
                )
                raise LLMNativeToolError(
                    "provider-native request returned no resumable output",
                    diagnostics=exc.diagnostics,
                ) from exc
            if malformed:
                # This typed provider failure confirms a response with no usable
                # calls or native effects; prior receipts stay authoritative.
                if self.state.control is not None:
                    await self.state.control.confirm_inputs()
                receipts = current_receipts.get()
                if receipts is not None:
                    await receipts.confirm()
            if self.state.control is not None and self.state.control.session is not None:
                await self.state.control.session.save_failed_request()
            self.runner._record_failure_usage(
                self.tools, tool_calls=self.state.calls_used, model_requests=request_index + 1
            )
            raise
        except LLMError as exc:
            self.runner._record_failure_usage(
                self.tools, tool_calls=self.state.calls_used, model_requests=request_index + 1
            )
            if exc.diagnostics.get("rejection_reported_usage"):
                # A refusal with usage still carried the staged inputs. Keep its
                # dispatch and original error category just as for a billed 5xx.
                if self.state.control is not None:
                    await self.state.control.confirm_inputs()
                raise
            if (
                self.state.control is not None
                and self.state.control.session is not None
                and not isinstance(exc, LLMNativeToolError)
                and (
                    prepared_request is None
                    or not prepared_request.request.native_tools
                    or not isinstance(exc, (LLMInvalidResponseError, LLMIncompleteResponseError))
                )
            ):
                await self.state.control.session.save_failed_request()
            raise
        response = await self.observe_response(
            request_index,
            response,
            candidate.request.native_tools,
            sent_request=candidate.request,
        )
        await self.guard_native_response(request_index, response)
        return response

    async def guard_native_response(
        self,
        request_index: int,
        response: ChatResponse,
    ) -> None:
        """A paid native response grants no generic empty/truncation replay."""
        native_empty = (
            response.native_tool_events
            and not response.content.strip()
            and not response.tool_calls
            and not self.state.provider_pause_replay
        )
        if response.incomplete_reason == "duplicate_tool_call_id" or native_empty:
            # These are paid responses with retained protocol evidence, not
            # confirmed effect-free empty generations. Only a supported
            # pause may automatically continue a server tool. A generic
            # empty/truncation retry could repeat already-dispatched work.
            self.runner._record_failure_usage(
                self.tools, tool_calls=self.state.calls_used, model_requests=request_index + 1
            )
            failure = (
                LLMInvalidResponseError("provider returned duplicate local tool call IDs")
                if response.incomplete_reason == "duplicate_tool_call_id"
                else LLMNativeToolError("provider-native result has no final response")
            )
            if self.state.control is not None and self.state.control.session is not None:
                try:
                    await self.state.control.session.save("paired")
                except Exception as exc:
                    # A failure to publish the received server-tool state
                    # cannot grant a database retry that repeats its HTTP
                    # dispatch. The paid request budget is already durable.
                    failure.diagnostics["checkpoint_saved"] = False
                    raise failure from exc
            raise failure
        return None

    async def _participation_context(self, request_index: int) -> dict[str, Any] | None:
        control = self.runtime.work_control
        session = control.session if control is not None else None
        if (
            self.tools is None
            or self.state.provider_pause_replay
            or (request_index == 0 and session is not None and session.uses_recovery_transcript)
        ):
            return None
        return await self.tools.participation_context(self.runtime)

    @staticmethod
    def _runtime_message(state: dict[str, Any]) -> ChatMessage:
        # Every prepared runtime context carries the absolute time it was prepared at.
        state = {"current_time": runtime_current_time(datetime.now(UTC)), **state}
        content = f"\n\n<runtime_context>\n{prompt_json(state)}\n</runtime_context>\n\n"
        return ChatMessage("user", content, chat_span=(len(content), len(content)))

    async def _initial_host(self) -> _RequestHost | None:
        if self._initial_layout_finalized:
            return None
        control = self.runtime.work_control
        session = control.session if control is not None else None
        if session is not None and session.uses_recovery_transcript:
            return None
        transcript = self.state.transcript
        initial = self.initial_messages
        sequence = transcript.request()
        if not initial or sequence.continuation is not None:
            return None
        if sequence.messages[: len(initial)] != initial:
            return None
        extras = sequence.messages[len(initial) :]
        input_ids = {id(message) for message in self._initial_inputs}
        host = tuple(message for message in extras if id(message) not in input_ids)
        # These are exact Host-appended initialization blocks, not text-label
        # detection. Opaque/protocol entries can only belong to an old chain.
        if any(message.tool_calls or message.role in {"assistant", "tool"} for message in host):
            return None
        layout = session.wake_layout if session is not None else None
        fork = None
        if layout is not None:
            host, fork = layout.split(host, initial)
        host = tuple(
            replace(message, content=f"\n\n{message.content or ''}\n\n", chat_span=(0, 0))
            for message in host
        )
        state = (
            await control.runtime_state(private=self.runtime.current_group_id is None)
            if control is not None
            else {}
        )
        self.state.presented_work_id = state.get("work_id")
        participation = await self._participation_context(0)
        if participation:
            state["participation"] = participation
        if self.runtime.activation_context is not None:
            state.update(self.runtime.activation_context())
        runtime = self._runtime_message(state)
        if layout is not None:
            assert session is not None
            session.progress["wake_layout"] = layout.hint
            session.wake_layout = None
            hosts = (*host, runtime)
        else:
            hosts = (runtime, *host)
        return _RequestHost(hosts, initial=True, fork=fork)

    async def _request_tail(self, request_index: int) -> _RequestHost:
        messages: list[ChatMessage] = []
        control = self.state.control
        # Automatic admission has no tool result announcing its owner. A root
        # resuming an unpaired batch also skipped this activation's initial layout.
        if (
            control is not None
            and control.current is not None
            and not control.lease.work_id
            and not self.state.provider_pause_replay
            and self.state.presented_work_id != control.current["id"]
        ):
            admission = control.activation_state()
            self.state.presented_work_id = admission["work_id"]
            self.state.admission_update = self._runtime_message(admission)
            messages.append(self.state.admission_update)
        participation = await self._participation_context(request_index)
        if participation:
            messages.append(self._runtime_message({"participation": participation}))
        return _RequestHost(tuple(messages), initial=False)

    async def _finalize_initial_layout(self) -> bool:
        """Freeze Host initialization only after restore/rebase and first steer."""
        if self._initial_layout_finalized:
            return False
        host = self._prepared_host or await self._initial_host()
        self._initial_layout_finalized = True
        if host is None or not host.initial:
            return False
        transcript = self.state.transcript
        transcript.finalize_initial(
            self.initial_messages, host.messages, tuple(self._initial_inputs), fork=host.fork
        )
        self.initial_messages = transcript.request().messages
        return True

    async def prepare_request(  # noqa: C901
        self,
        request_index: int,
        native_definitions: tuple[NativeToolDefinition, ...],
        web_mode: WebMode,
    ) -> _PreparedRequest | End:
        """Prepare capacity/compaction before the original request admission."""
        if not await self._finalize_initial_layout():
            tail = self._prepared_host or await self._request_tail(request_index)
            for message in tail.messages:
                self.state.transcript.append(message)
        self._prepared_host = None
        sequence = self.state.transcript.request()
        if self.state.control is not None and self.state.control.session is not None:
            sequence = replace(
                sequence,
                origin=(
                    DispatchOrigin.WORK_RECOVERY
                    if self.state.control.session.uses_recovery_transcript
                    else DispatchOrigin.COMPOSED_INITIAL
                ),
            )
        request = self._chat_request(sequence, self.state.definitions, native_definitions)
        self.state.evidence_observation.request(
            request_index + 1,
            self.state.definitions,
            native_definitions,
            finalization=False,
            web_mode=web_mode.value,
        )
        priority = (
            ModelExecutionPriority.BACKGROUND
            if self.runtime.origin
            in {
                TurnOrigin.SCHEDULED_AUTOMATION,
                TurnOrigin.PLUGIN_BACKGROUND,
                TurnOrigin.AUTONOMOUS_GROUP,
                TurnOrigin.SELF_INITIATIVE,
                TurnOrigin.SYSTEM_TASK,
            }
            or bool(self.runtime.work_control and self.runtime.work_control.lease.work_id)
            else ModelExecutionPriority.FOREGROUND
        )
        capacity = self.runner._models.capacity(self.runner._task)
        context = self.runtime.runtime_config.context
        input_budget = capacity.input_budget(output_tokens=request.max_output_tokens)
        prepared_capacity = self._prepare_capacity(request)
        request = prepared_capacity.request
        predicted_tokens = prepared_capacity.input_tokens
        if self.runtime.compact_focus is not None:
            public = self.runtime.public_compaction
            if public is None or not public.fragments:
                return End(
                    AgentRunResult(
                        text="当前会话没有可压缩的公共历史。",
                        tool_calls_used=0,
                        model_requests=0,
                        suppress_delivery=True,
                    )
                )
            original = self.state.transcript
            await self.compact_current(request_index, request, priority, input_budget)
            return End(
                AgentRunResult(
                    text="已压缩当前会话的公共上下文。"
                    if self.state.transcript.chain_id != original.chain_id
                    else "本次压缩没有产生有效检查点。",
                    tool_calls_used=0,
                    model_requests=sum(self.runtime.auxiliary_requests or ()),
                    suppress_delivery=True,
                )
            )
        # The soft trigger reads the provider's real input of this chain's
        # previous Main request plus the local estimate of what was added since;
        # without one (a new chain, no usage) the local estimate stands alone.
        # Hard capacity and the compaction prechecks keep the local estimate.
        measured = self.state.measured_input
        trigger_input = (
            measured.actual_tokens + predicted_tokens - measured.estimated_tokens
            if measured is not None and measured.request_chain_id == request.request_chain_id
            else predicted_tokens
        )
        if (
            trigger_input >= context.compact_trigger_tokens
            and (input_budget is None or predicted_tokens <= input_budget)
            and not self.state.provider_pause_replay
        ):
            original = self.state.transcript
            request = await self.compact_current(
                request_index,
                request,
                priority,
                input_budget,
                trigger_tokens=context.compact_trigger_tokens,
            )
            if request is not prepared_capacity.request:
                prepared_capacity = self._prepare_capacity(request)
                request = prepared_capacity.request
            predicted_tokens = prepared_capacity.input_tokens
            if self.state.transcript.chain_id != original.chain_id:
                sequence = self.state.transcript.request()
                self.state.continuation_tools = ()
                self.state.continuation_native_tools = ()
        while input_budget is not None and predicted_tokens > input_budget:
            if self.state.provider_pause_replay:
                raise WorkCapacityError("model_request_capacity")
            request = await self.compact_current(request_index, request, priority, input_budget)
            sequence = self.state.transcript.request()
            prepared_capacity = self._prepare_capacity(request)
            request = prepared_capacity.request
            predicted_tokens = prepared_capacity.input_tokens
            self.state.continuation_tools = ()
            self.state.continuation_native_tools = ()
        return _PreparedRequest(sequence, request, priority, prepared_capacity)

    def _carry_media(
        self,
        request: ChatRequest,
        transcript: TurnTranscript | None = None,
        *,
        preview: bool = False,
    ) -> ChatRequest:
        """Replace old tool media observations in this outgoing request only."""
        frames, limit = self.runner._media_limits(self.runtime, self.tools)
        return carry_request_media(
            request,
            max_frames=frames,
            max_bytes=limit,
            replaced=self.state.replaced_media.copy() if preview else self.state.replaced_media,
            withheld=self.state.withheld_media,
            replay=(transcript or self.state.transcript).replay_media,
        )

    def _prepare_capacity(self, request: ChatRequest) -> PreparedModelInput:
        return self.runner._models.prepare_capacity(self.runner._task, self._carry_media(request))

    async def compact_current(  # noqa: C901, PLR0912
        self,
        request_index: int,
        request: ChatRequest,
        priority: ModelExecutionPriority,
        input_budget: int | None,
        *,
        trigger_tokens: int | None = None,
    ) -> ChatRequest:
        """Maintain the actual Main chain under its original dispatch and journal."""
        from yuki.conversation.observations import privacy_generation
        from yuki.runtime.work_journal import encode_transcript
        from yuki.services.context_compaction import (
            CompactReceipt,
            compact_input_digest,
            compacted_transcript,
            execution_compact_plan,
            public_compact_plan,
            public_compact_publication,
            receipt_input_digest,
        )

        public_context = self.runtime.public_compaction
        from yuki.services.turn_transcript import recorded_response, tool_result_evidence

        active_session = self.state.control.session if self.state.control is not None else None
        recorded = (
            active_session.progress.get("model_observations", [])
            if active_session is not None
            else self.state.response_observations
        )
        responses = tuple(recorded_response(value) for value in recorded)
        call_key = (
            self.state.control.session.call_key
            if self.state.control is not None and self.state.control.session is not None
            else None
        )
        # A provider continuation does not exclude P: like E, P starts a new
        # chain and continues this turn's settled rounds as portable evidence.
        public_eligible = (
            public_context is not None
            and bool(public_context.fragments)
            and self.state.transcript.request().matches_public(
                public_context.messages, with_trigger=False
            )
        )
        public_requested = self.runtime.compact_focus is not None
        try:
            plan = None
            if public_eligible:
                assert public_context is not None
                try:
                    plan = public_compact_plan(
                        public_context,
                        self.state.transcript,
                        request,
                        initial=self.initial_messages,
                        input_budget=input_budget,
                        prepare=self.runner._capacity_request,
                        focus=self.runtime.compact_focus or "",
                        responses=responses,
                        call_key=call_key,
                        trigger_tokens=trigger_tokens,
                    )
                except WorkCapacityError:
                    if public_requested:
                        raise
            elif public_requested:
                raise WorkCapacityError("model_request_capacity")
            if plan is None:
                current = self.state.control.current if self.state.control is not None else None
                focus = prompt_json(
                    {
                        "current_work": (
                            {"id": current["id"], "goal": current["goal"]}
                            if current is not None
                            else None
                        ),
                        "source_event_id": self.runtime.source_event_id,
                    },
                    separators=None,
                )
                unobserved_tool_round = None
                if recorded and (results := recorded[-1].get("results")):
                    result_facts = {result["call_id"]: result for result in results}
                    unobserved_tool_round = tool_result_evidence(
                        recorded_response(recorded[-1]),
                        {identity: fact["output"] for identity, fact in result_facts.items()},
                        call_key=lambda identity: result_facts[identity].get("effect_key"),
                    )
                protected = list(self.state.public_tail)
                # Execution compaction retains the initial no_active_work block.
                # Its private correction must survive the same cut.
                if self.state.admission_update is not None:
                    protected.append(self.state.admission_update)
                if active_session is not None:
                    protected.extend(
                        message
                        for event_id, message in active_session.control.staged_public_inputs.items()
                        if event_id not in active_session.public_event_ids
                    )
                plan = execution_compact_plan(
                    self.state.transcript,
                    self.initial_messages,
                    request,
                    input_budget=input_budget,
                    prepare=self.runner._capacity_request,
                    retained_public=tuple(protected),
                    responses=responses,
                    call_key=call_key,
                    focus="本轮程序持有的目标归属（null 表示没有当前业务 Work）：" + focus,
                    checkpoint_summary=self._execution_checkpoint_summary,
                    unobserved_tool_round=unobserved_tool_round,
                    trigger_tokens=trigger_tokens,
                )
        except WorkCapacityError:
            # A soft watermark is a maintenance policy, not an input-capacity
            # error. Only planning failures are optional: no legal prefix, or no
            # summary could bring the request below the trigger. Paid/unknown
            # outcomes, source changes and cancellation keep their recovery path.
            if trigger_tokens is None:
                raise
            return request
        # The summary request reads the same transcript images under the same limits.
        plan = replace(plan, request=self._carry_media(plan.request, plan.transcript))
        original = self.state.transcript
        control = self.state.control
        # A compact call does not consume a Work input. If its public copy
        # goes into the summary, carry the elided text on the private side of
        # the cut until Main actually sees it, including across a second cut.
        if plan.public is not None and control is not None:
            assert public_context is not None
            unread = tuple(
                message
                for event_id, message in control.staged_public_inputs.items()
                if event_id <= plan.public["coverage"]
                and event_id in public_context.fragments.event_ids
            )
            plan = replace(plan, retained=(*unread, *plan.retained))
        session = control.session if control is not None and control.current is not None else None
        receipt = (
            CompactReceipt(public_context, self.runtime.execution_id, self.runtime.actor_user_id)
            if session is None and public_context is not None and self.runtime.execution_id
            else None
        )
        if not public_requested:
            previous = (
                session.progress.get("context_compaction")
                if session is not None
                else await receipt.read()
                if receipt is not None
                else None
            )
            if (
                previous is not None
                and previous.get("phase") == "paired"
                and previous.get("valid") is False
            ):
                # Reuse the original paid failure for this exact candidate.
                # A cold activation changes chain/diagnostic metadata, not the
                # model input. New source content or settings are a new input.
                if compact_input_digest(asdict(plan.request)) == receipt_input_digest(previous):
                    if (
                        input_budget is not None
                        and estimate_request_tokens(self.runner._capacity_request(request))
                        > input_budget
                    ):
                        raise WorkCapacityError("model_request_capacity")
                    return request
        if session is not None:
            await session.prepare_context_compaction(
                self.initial_messages,
                plan.retained,
                plan.public,
            )
            state = session.progress["context_compaction"]
            session.transcript = plan.transcript
        else:
            state = {
                "ordinal": sum(self.runtime.auxiliary_requests or ()) + 1,
                "prefix": encode_transcript(TurnTranscript(self.initial_messages)),
                "retained": encode_transcript(TurnTranscript(plan.retained)),
                "public": plan.public,
                "original": encode_transcript(original),
                "response_observation": self.state.response_observation,
                "phase": "dispatched",
            }
            sequence = original.request()
            if sequence.layout_public_initial is not None:
                state["layout"] = {
                    "public": encode_transcript(TurnTranscript(sequence.layout_public_initial)),
                    "host": encode_transcript(TurnTranscript(sequence.layout_host_initial)),
                    "inputs": encode_transcript(TurnTranscript(sequence.layout_current_inputs)),
                }
            if public_context is not None:
                state["source_revision"] = public_context.version.prompt_source_revision
                async with public_context.repository.database.read_session() as reader:
                    state["privacy_generation"] = await privacy_generation(reader)
        state["request"] = asdict(plan.request)
        state["covered_entries"] = len(plan.transcript.entries()) - 1
        state["main_contract"] = self.runner.work_contract(
            self.runtime.runtime_config,
            self.initial_messages,
            self.state.fixed_definitions,
            manifest_revision=self.runtime.manifest_revision,
        )
        self.state.transcript = plan.transcript

        async def execute() -> ChatResponse:
            return await self.runner._models.execute(
                self.runner._task,
                plan.request,
                priority=priority,
                canonical_conversation_id=self.runtime.canonical_conversation_id,
                request_kind=(
                    ModelRequestKind.PUBLIC_COMPACT
                    if plan.public is not None
                    else ModelRequestKind.EXECUTION_COMPACT
                ),
            )

        async def persist_dispatch() -> None:
            if receipt is not None:
                await receipt.write(state)

        selected, carried = _dispatch_media(plan.request, plan.transcript)
        dispatch = _PrimaryDispatch(
            self.runner,
            self.runtime,
            request_index,
            execute,
            plan.transcript.request(),
            self.state.boundary,
            self.state.observed_event_ids,
            self.tools,
            selected_media=selected,
            carried_media=carried,
            has_native_effects=bool(plan.request.native_tools),
            on_dispatch=persist_dispatch if receipt is not None else None,
            business_inputs=False,
        )
        response: ChatResponse | None = None
        try:
            response = await self.runner._concurrency.run_llm(
                self.runtime.conversation_key,
                dispatch.complete,
            )
        except (LLMEmptyResponseError, LLMMalformedFunctionCallError) as exc:
            if plan.request.native_tools:
                raise
            # The adapter confirmed a response without usable local output.
            # Keep this paid failure, then resume the original input; no model
            # response, usage or provider continuation is invented here.
            state["error_category"] = type(exc).__name__
        except BaseException:
            if not dispatch.prepared:
                self.state.transcript = original
                if session is not None:
                    session.transcript = original
                    session.progress.pop("context_compaction", None)
            raise
        finally:
            if dispatch.prepared and self.runtime.auxiliary_requests is not None:
                self.runtime.auxiliary_requests[0] += 1
        valid = (
            response is not None
            and bool(response.content.strip())
            and not response.tool_calls
            and response.status is ModelResponseStatus.COMPLETED
        )
        if response is not None:
            plan.transcript.accept(response.continuation, sent_request=plan.request)
            plan.transcript.append(
                ChatMessage("assistant", response.content, tool_calls=response.tool_calls),
            )
            state["model_response"] = asdict(response)
        state.update(
            response=response.content if response is not None else "",
            valid=valid,
            phase="response",
            model_requests=sum(self.runtime.auxiliary_requests or ()),
        )
        if session is not None:
            await session.save("response")
            self.state.transcript = await session.finish_context_compaction()
        else:
            if receipt is not None:
                await receipt.write(state)
            self.state.transcript = compacted_transcript(state) if valid else original
            if valid and plan.public is not None:
                assert public_context is not None
                publication = await public_compact_publication(
                    public_context.repository,
                    plan.public,
                    state["response"],
                )
            else:
                publication = None
            if receipt is not None:
                state.update(phase="paired")
                await receipt.write(state, publication=publication)
            elif publication is not None:
                assert public_context is not None
                async with public_context.repository.database.immediate_session() as writer:
                    await publication(writer)
        if not valid:
            if (
                input_budget is not None
                and estimate_request_tokens(self.runner._capacity_request(request)) > input_budget
            ):
                raise WorkCapacityError("model_request_capacity")
            return request
        if plan.public is not None:
            await self.adopt_public_compact(plan.public, state["response"])
        else:
            self._execution_checkpoint_summary = state["response"]
        sequence = self.state.transcript.request()
        candidate = replace(
            request,
            messages=sequence.messages,
            continuation=sequence.continuation,
            continuation_items=sequence.items,
            request_chain_id=self.state.transcript.chain_id,
        )
        if (
            not plan.has_uncovered_execution
            and plan.public is None
            and input_budget is not None
            and estimate_request_tokens(self.runner._capacity_request(candidate)) > input_budget
        ):
            raise WorkCapacityError("model_request_capacity")
        return candidate

    async def observe_response(
        self,
        request_index: int,
        response: ChatResponse,
        native_definitions: tuple[NativeToolDefinition, ...],
        *,
        sent_request: ChatRequest | None = None,
    ) -> ChatResponse:
        """Record the response and original private/provider continuation once."""
        self.state.native_events.extend(response.native_tool_events)
        self.state.citations.extend(response.citations)
        if (
            self.state.control is not None
            and self.state.control.session is not None
            and response.citations
        ):
            self.state.control.session.record_search_sources(
                [(item.url, item.title) for item in response.citations]
            )
        self.state.response_status = response.status
        self.state.continuation_native_tools = native_definitions
        if self.tools is not None:
            await self.tools.observe_response(
                response,
                replace(self.runtime, visible_event_ids=frozenset(self.state.observed_event_ids)),
            )
        self.state.transcript.accept(response.continuation, sent_request=sent_request)
        self.state.provider_pause_replay = response.incomplete_reason == "pause_turn"
        self.state.response_observation = {
            "sequence": request_index + 1,
            "content": response.content,
            "tool_calls": [asdict(call) for call in response.tool_calls],
            "citations": [asdict(item) for item in response.citations],
            "native_tool_events": [asdict(item) for item in response.native_tool_events],
            "status": response.status.value,
        }
        if self.state.control is not None and self.state.control.session is not None:
            if self.state.provider_pause_replay:
                self.state.control.session.progress["provider_pause_replay"] = True
            else:
                self.state.control.session.progress.pop("provider_pause_replay", None)
            if response.prompt_tokens is not None:
                self.state.control.session.progress["context_tokens"] = response.prompt_tokens
            self.state.control.session.progress.pop("unobserved_receipts", None)
            observations = self.state.control.session.progress.setdefault("model_observations", [])
            self.state.response_observation["sequence"] = self.state.control.session.sequence
            observations.append(self.state.response_observation)
            self.state.continuation_tools = self.state.definitions
        else:
            self.state.response_observations.append(self.state.response_observation)
        return response

    async def settle_truncated(
        self,
        request_index: int,
        response: ChatResponse,
        outcomes: tuple[ToolCallOutcome, ...],
    ) -> TurnDecision:

        # Truncated calls never execute. Pair non-execution receipts before
        # recovery so either protocol retains a valid, append-only history.
        if response.continuation is None:
            self.state.transcript.append(
                ChatMessage(
                    role="assistant",
                    content=response.content or None,
                    tool_calls=response.tool_calls,
                    reasoning_content=response.reasoning_content,
                )
            )
        # Pi failToolCallsFromTruncatedMessage: the core produced these
        # non-execution receipts; nothing was dispatched.
        for outcome in outcomes:
            self.state.transcript.append_result(outcome.call.id, outcome.result)
        if self.state.control is not None and self.state.control.session is not None:
            await self.state.control.session.save("paired")
        if response.incomplete_reason != "pause_turn":
            # A paid incomplete response buys no correction request; the paired
            # receipts let an explicit resume continue from here.
            error = LLMIncompleteResponseError("provider response was incomplete")
            await self._interrupt_private(request_index, error)
            raise error
        if response.continuation is None:
            raise LLMIncompleteResponseError("paused provider response has no resumable checkpoint")
        # Resume the paid server tool using its original checkpoint. The main
        # loop still owns the current request budget and cancellation boundary.
        return Continue()

    async def settle_final(self, request_index: int, response: ChatResponse) -> TurnDecision:

        content = response.content
        assistant_recorded = False
        assistant_message = ChatMessage(
            role="assistant",
            content=response.content,
            reasoning_content=response.reasoning_content,
        )
        self.state.control = self.runtime.work_control
        if self.state.control is not None and await self.state.control.has_interrupting_inputs():
            if response.continuation is None and not assistant_recorded:
                self.state.transcript.append(assistant_message)
            self.state.transcript.append(
                ChatMessage(
                    role="system",
                    content="收到新的输入，请区分临时问题和对原目标的补充。",
                )
            )
            return Continue()
        if self.tools is not None:
            content = self.tools.finalize(content, self.runtime)
        control = self.state.control
        if control is not None and control.current is not None and control.ending is None:
            # The sanitized internal final uses the original complete decision.
            await control.complete_final(content, f"final-answer:{request_index}")
        if self.state.control is not None and self.state.control.session is not None:
            if response.continuation is None and not assistant_recorded:
                self.state.transcript.append(assistant_message)
            await self.state.control.session.save("paired")
            if self.state.control.accepted_ending() in {"waiting_external", "waiting_user"}:
                return End(self._accepted_result(request_index + 1))
        return self._final_result(request_index, content)

    def _final_result(self, request_index: int, content: str) -> End:
        return End(
            AgentRunResult(
                text=content,
                tool_calls_used=self.state.calls_used,
                model_requests=request_index + 1,
                native_tool_events=tuple(self.state.native_events),
                citations=tuple(self.state.citations),
                response_status=self.state.response_status,
            )
        )

    async def admit_execution(self, response: ChatResponse) -> bool:
        """Return whether this admission atomically published the response."""
        control = self.runtime.work_control
        if (
            control is None
            or control.current is not None
            or control.lease.work_id
            or self.runtime.origin is not TurnOrigin.USER_MESSAGE
        ):
            return False
        calls = response.tool_calls
        control.admission_calls = calls
        # An explicit first start owns its paid response. A later control cannot
        # take ownership of a preceding tool, even if the control succeeds.
        for call in calls:
            if call.function.name == "manage_task":
                try:
                    args = json.loads(call.function.arguments)
                except ValueError:
                    continue
                if isinstance(args, dict) and args.get("action") in {"start", "resume"}:
                    return False
            if call.function.name == "start_subtask" and await self._admit_subtask(call, calls):
                return True
            if call.function.name != "send" and call.function.name not in WORK_CONTROL_NAMES:
                return await control.admit_business_segment(self.tools, self.runtime, calls)
        return False

    async def _admit_subtask(self, call: ToolCall, calls: tuple[ToolCall, ...]) -> bool:
        control, contract = self.runtime.work_control, self.runner.main_contract
        name = call.function.name
        assert control is not None
        if (
            contract is None
            or self.tools is None
            or not self.tools.work_control_allowed(name)
            or all(name != tool.name for tool in self.state.definitions)
            or not contract.schema_view.validate(name, call.function.arguments).ok
        ):
            # The call is refused at its own boundary.
            return False
        return await control.admit_subtask(
            self.tools, self.runtime, json.loads(call.function.arguments), calls
        )

    async def execute_tools(self, request_index: int, response: ChatResponse) -> ToolBatchOutcome:

        responses_path = response.continuation is not None
        if not responses_path:
            self.state.transcript.append(
                ChatMessage(
                    role="assistant",
                    content=response.content or None,
                    tool_calls=response.tool_calls,
                    reasoning_content=response.reasoning_content,
                )
            )
        response_saved = await self.admit_execution(response)
        tooling = self.runtime.runtime_config.tooling
        self.state.coordinated = await self.runner._execute_tool_batch(
            response.tool_calls,
            self.tools,
            self.runtime,
            response_saved=response_saved,
            max_parallel_calls=tooling.max_parallel_calls if tooling is not None else 1,
            declared_names=frozenset(t.name for t in self.state.definitions),
            chain_id=self.state.transcript.chain_id,
            request_sequence=request_index + 1,
        )
        self.state.coordinated = replace(
            self.state.coordinated,
            calls=self.runner._budget_tool_media(
                self.state.coordinated.calls,
                self.state.transcript,
                self.runtime,
                self.tools,
                self.state.coordinated.evidence,
            ),
        )
        batch, executed = self.state.coordinated.calls, self.state.coordinated.executed_count
        self.state.calls_used += executed
        self.runner._record_failure_usage(
            self.tools, tool_calls=self.state.calls_used, model_requests=0
        )
        return ToolBatchOutcome(
            tuple(ToolCallOutcome(c, r, e) for c, r, e in batch),
            executed_count=executed,
            reused_count=self.state.coordinated.reused_count,
        )

    async def _yield_after_pairing(self, control: WorkControl) -> None:
        # Another Main can queue after the last dispatch check. Workers do
        # not hold the conversation lock. An aside inside a timer must finish
        # here: settling it early would put the owner back to sleep.
        if (
            control.current is not None
            and not control.lease.work_id
            and control.ending is None
            and control.handoff_work_id is None
            and not self.state.provider_pause_replay
            and control.accepted is None
            and (
                self.runner._concurrency.has_waiting_direct_turn(self.runtime.conversation_key)
                or await another_mailbox_ready(
                    control.repository,
                    control.lease,
                    control.current["id"],
                    control.session.event_ids if control.session is not None else [],
                )
            )
        ):
            control.ending = "foreground_yield"

    async def finish_tool_turn(  # noqa: C901
        self, request_index: int, response: ChatResponse, _outcome: ToolBatchOutcome
    ) -> TurnDecision:

        coordinated = self.state.coordinated
        batch = coordinated.calls
        public_results = []
        control = self.runtime.work_control
        # A Work has its own decisions, even when its send is the last call.
        end_turn = (
            self.runtime.origin is TurnOrigin.USER_MESSAGE
            and (control is None or (control.current is None and control.lease.work_id is None))
            and bool(batch)
        )
        for call, result, _ in batch:
            fact = coordinated.evidence.get(call.id, {})
            end_turn = end_turn and fact.get("end_turn") is True
            outcome = coordinated.outcomes.get(call.id)
            reused = call.id in coordinated.reused_ids
            if (
                call.function.name == "web_search"
                and fact.get("ok") is True
                and outcome is not None
                and self.runtime.work_control is not None
                and self.runtime.work_control.session is not None
            ):
                # Sources come from the live typed outcome, never the model's
                # display text; the accepted typed fact decides success.
                data = outcome.data
                sources = data.get("sources") if isinstance(data, dict) else None
                if isinstance(sources, list):
                    self.runtime.work_control.session.record_search_sources(
                        [
                            (source["url"], source.get("title", ""), source.get("snippet", ""))
                            for source in sources
                            if isinstance(source, dict)
                            and isinstance(source.get("url"), str)
                            and isinstance(source.get("title", ""), str)
                            and isinstance(source.get("snippet", ""), str)
                        ]
                    )
            if call.function.name in EVIDENCE_TOOLS:
                self.state.evidence_observation.emit(
                    "tool_result_staged",
                    request_index=request_index + 1,
                    tool=call.function.name,
                    reused=reused,
                    ok=fact.get("ok") is True,
                )
                self.state.staged_evidence_results += 1
            await observe_tool_completion(call, fact, reused=reused, batch=coordinated)
            self.state.transcript.append_result(call.id, result)
            # The paired send receipt already carries these exact ledger events.
            self.state.observed_event_ids.update(fact.get("observed_event_ids", ()))
            public_result = {
                "call_id": call.id,
                "name": call.function.name,
                "arguments": call.function.arguments,
                # Host-selected pixels belong only to the separate media observation.
                "output": str(result),
                "executed": observed_execution(fact, reused=reused),
            }
            if self.state.control is not None and self.state.control.session is not None:
                session = self.state.control.session
                public_result["effect_key"] = session.pending_readonly_keys.get(
                    call.id
                ) or session.call_key(call.id)
            public_results.append(public_result)
        self.state.transcript.append_tool_media(
            tuple((call.id, result) for call, result, _ in batch)
        )
        self.state.response_observation["results"] = public_results
        if control is not None and control.session is not None:
            await control.session.save("paired")
            # Only a decision made in this activation ends its tool loop.
            # An older wait may still be active while Main answers an aside.
            if control.ending is not None and control.accepted_ending() is not None:
                return End(self._accepted_result(request_index + 1))
            if control.handoff_work_id is not None:
                return End(
                    AgentRunResult(
                        text="",
                        tool_calls_used=self.state.calls_used,
                        model_requests=request_index + 1,
                        suppress_delivery=True,
                    )
                )
            await self._yield_after_pairing(control)
            if control.ending in {
                "foreground_yield",
                "waiting_user",
                "waiting_external",
            }:
                return End(
                    AgentRunResult(
                        text="",
                        tool_calls_used=self.state.calls_used,
                        model_requests=request_index + 1,
                        suppress_delivery=True,
                        work_state="queued"
                        if control.ending == "foreground_yield"
                        else control.ending,
                    )
                )
        if end_turn:
            return self._final_result(request_index, "")
        if self.state.coordinated.reused_count == len(batch) and batch:
            logger.info(
                "agent_tool_batch_reused reused_calls=%d tool_calls_used=%d",
                self.state.coordinated.reused_count,
                self.state.calls_used,
            )
        return Continue()

    def _accepted_result(self, model_requests: int) -> AgentRunResult:
        control = self.runtime.work_control
        assert control is not None
        accepted = control.accepted or {}
        result = accepted.get("result")
        return AgentRunResult(
            text=result if isinstance(result, str) else "",
            tool_calls_used=self.state.calls_used,
            model_requests=model_requests,
            # The internal result returns to its owner; it is never sent by itself.
            suppress_delivery=True,
            work_state=control.accepted_ending(),
        )
