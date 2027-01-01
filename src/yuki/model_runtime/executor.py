"""Execute model requests through explicit tasks and profiles."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import weakref
from collections.abc import AsyncIterator, Iterator
from contextlib import (
    AbstractAsyncContextManager,
    AbstractContextManager,
    asynccontextmanager,
    contextmanager,
)
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Protocol

from yuki.domain.messages import (
    ChatMessage,
    ChatRequest,
    ChatResponse,
    NativeToolType,
)
from yuki.execution_trace.phases import (
    ModelPhases,
    current_model_phases,
    model_detail,
    switch_model_phase,
)
from yuki.execution_trace.recorder import TraceRecorder, record_trace, trace_span
from yuki.llm.anthropic_messages import AnthropicMessagesProvider
from yuki.llm.base import (
    LLMAuthenticationError,
    LLMConfigurationError,
    LLMError,
    LLMModelUnavailableError,
    LLMProvider,
    LLMQuotaExhaustedError,
    LLMRateLimitError,
    LLMTimeoutError,
    LLMUnavailableError,
    LLMUnsupportedFeatureError,
)
from yuki.llm.gemini import GeminiProvider
from yuki.llm.vendor_policy import supports_native_search, wire_options
from yuki.model_runtime.capacity import ModelCapacity, estimate_request_tokens
from yuki.model_runtime.image_routes import ImageConnection, ImageRoute, image_route
from yuki.model_runtime.models import (
    ModelCapability,
    ModelExecutionPriority,
    ModelProfile,
    ModelProtocol,
    ModelRequestKind,
    ModelSearchMode,
    ModelTask,
    StructuredOutputMode,
)
from yuki.model_runtime.plan_usage import plan_usage
from yuki.model_runtime.pool import ModelClientPool
from yuki.model_runtime.profiles import ModelProfileCatalog
from yuki.model_runtime.repository import ModelInvocationRepository
from yuki.model_runtime.request_accounting import (
    ProviderAttemptCounter,
    current_provider_attempts,
)
from yuki.model_runtime.routes import ModelRouter
from yuki.runtime.work_activation import current_work_control

if TYPE_CHECKING:
    from yuki.runtime.work_control import WorkControl

logger = logging.getLogger(__name__)

# Logical failures that may continue to the next fallback hop, and only when every
# physical attempt of the hop was counted as not accepted upstream (or none was made).
_NOT_ACCEPTED_FAILURES = (
    LLMUnavailableError,
    LLMTimeoutError,
    LLMRateLimitError,
    LLMQuotaExhaustedError,
    LLMAuthenticationError,
    LLMModelUnavailableError,
    LLMConfigurationError,
)


def _failure_category(exc: BaseException) -> str:
    status = exc.diagnostics.get("http_status") if isinstance(exc, LLMError) else None
    if type(status) is int:
        return f"HTTP{status}"
    return type(exc.__cause__ if exc.__cause__ is not None else exc).__name__


def _chain_diagnostics(
    exc: BaseException,
    hops: list[dict[str, object]],
    physical: int,
    not_accepted: int,
    unknown_usage: int,
) -> None:
    """A failure after several hops reports every hop and the chain's physical total."""
    diagnostics = getattr(exc, "diagnostics", None)
    if len(hops) < 2 or not isinstance(diagnostics, dict):
        return
    exc.diagnostics = {  # type: ignore[attr-defined]
        **diagnostics,
        "fallback_hops": list(hops),
        "physical_request_count": physical,
        "not_accepted_request_count": not_accepted,
        "unknown_usage_request_count": unknown_usage,
    }


def _effective_capabilities(profile: ModelProfile) -> frozenset[ModelCapability]:
    if not supports_native_search(
        profile.provider.casefold(),
        profile.protocol.value,
        profile.wire_options,
        has_functions=ModelCapability.TOOLS in profile.capabilities,
    ):
        return profile.capabilities - {ModelCapability.NATIVE_WEB_SEARCH}
    return profile.capabilities


def profile_request(request: ChatRequest, profile: ModelProfile) -> ChatRequest:
    """Apply the same provider fields to capacity planning and actual dispatch."""
    return replace(
        request,
        model=profile.model,
        temperature=profile.default_temperature
        if request.temperature is None
        else request.temperature,
        max_output_tokens=(
            profile.default_max_output_tokens
            if request.max_output_tokens is None
            else request.max_output_tokens
        ),
        thinking_enabled=(
            profile.thinking_enabled
            if request.thinking_enabled is None
            else request.thinking_enabled
        ),
        reasoning_effort=(
            profile.reasoning_effort
            if request.reasoning_effort is None
            else request.reasoning_effort
        ),
    )


@dataclass(frozen=True, slots=True)
class PreparedModelInput:
    """One owned normalized request and its complete local capacity estimate."""

    request: ChatRequest
    input_tokens: int
    profile: ModelProfile | None = None
    # The caller's request before the head profile's defaults, for a fallback hop.
    source: ChatRequest | None = None


@dataclass(slots=True, weakref_slot=True)
class _PinnedModelRuntime:
    router: ModelRouter
    pool: ModelClientPool


def _json_hash(value: object) -> str:
    serialized = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _serialized_profile(profile: ModelProfile) -> dict[str, Any]:
    """The provider-facing settings of one profile, as fingerprinted for continuations."""
    # Capacity policy and connect timing are not serialized to the provider and
    # must not split a previously submitted prefix when operators tune them.
    excluded = {
        "max_input_tokens",
        "context_window_tokens",
        "connect_timeout_seconds",
        # A local page reader never changes the provider-facing request.
        "read_backend",
        "credit_rates",
        # Image requests are independent of a chat continuation on the same profile.
        "image_auto",
        "image_edit_model",
        "image_aspect",
        "image_format",
    }
    # An unset optional field keeps the fingerprint it had before the field existed.
    excluded.update(
        name
        for name in (
            "oauth_account",
            "max_output_tokens_limit",
            "wire_options",
            "headers",
            "search_mode",
            "search_connection",
            "search_backend",
        )
        if getattr(profile, name) in (None, "", {})
    )
    serialized = profile.model_dump(mode="json", exclude=excluded)
    wire_provider = profile.provider.casefold()
    if wire_provider != "fake":
        if profile.protocol is ModelProtocol.GEMINI:
            wire_provider = GeminiProvider.provider_name
            serialized["provider"] = wire_provider
        elif profile.protocol is ModelProtocol.ANTHROPIC_MESSAGES:
            wire_provider = AnthropicMessagesProvider.provider_name
            serialized["provider"] = wire_provider
    serialized["capabilities"] = sorted(item.value for item in profile.capabilities)
    if profile.protocol is not ModelProtocol.RESPONSES:
        # Native serializers fix the wire dialect independently of the
        # connection label; Chat still uses its selected vendor preset.
        effective_wire_options = wire_options(wire_provider, profile.wire_options)
        serialized["wire_options"] = effective_wire_options.model_dump(mode="json")
    return serialized


class BackgroundModelPreempted(RuntimeError):
    """A best-effort provider call yielded to newly arrived foreground work."""


class ModelCompleter(Protocol):
    """Provider owns its physical dispatch fence; Executor owns admission."""

    async def complete(self, request: ChatRequest) -> ChatResponse: ...


class ModelExecutor(Protocol):
    """Business-facing task executor contract."""

    async def execute(
        self,
        task: ModelTask,
        request: ChatRequest,
        *,
        priority: ModelExecutionPriority = ModelExecutionPriority.FOREGROUND,
        canonical_conversation_id: str | None = None,
        prepared_capacity: PreparedModelInput | None = None,
        request_kind: ModelRequestKind | None = None,
    ) -> ChatResponse: ...

    def model_name(self, task: ModelTask) -> str: ...

    def structured_output_mode(self, task: ModelTask) -> StructuredOutputMode: ...

    def protocol(self, task: ModelTask) -> ModelProtocol: ...

    def capabilities(self, task: ModelTask) -> frozenset[ModelCapability]: ...

    def capacity(self, task: ModelTask) -> ModelCapacity: ...

    def capacity_request(self, task: ModelTask, request: ChatRequest) -> ChatRequest: ...

    def prepare_capacity(self, task: ModelTask, request: ChatRequest) -> PreparedModelInput: ...

    def profile_revision(self, task: ModelTask) -> str: ...

    def search_mode(self, task: ModelTask) -> ModelSearchMode | None: ...

    def pin(
        self, *, task: ModelTask = ModelTask.CHAT_AGENT, control: WorkControl | None = None
    ) -> AbstractContextManager[None]: ...

    def foreground_activity(self) -> AbstractAsyncContextManager[None]: ...

    async def wait_for_background_idle(self) -> None: ...

    @property
    def traces(self) -> TraceRecorder | None: ...


class TaskModelExecutor:
    """The only main-model entry point used by business services."""

    def __init__(
        self,
        *,
        router: ModelRouter,
        pool: ModelClientPool,
        invocations: ModelInvocationRepository | None = None,
        traces: TraceRecorder | None = None,
        max_concurrency: int | None = None,
        self_reflection_timeout_seconds: float = 180.0,
        self_reflection_quiet_seconds: float = 0.0,
    ) -> None:
        if max_concurrency is not None and max_concurrency <= 0:
            raise ValueError("max_concurrency must be positive when configured")
        self._router = router
        self._pool = pool
        self._active_runtime = (router, pool)
        self._pinned_runtime: ContextVar[_PinnedModelRuntime | None] = ContextVar(
            "pinned_model_runtime", default=None
        )
        self._retired_pools: dict[int, ModelClientPool] = {}
        self._pool_lease_counts: dict[int, int] = {}
        self._pool_close_tasks: set[asyncio.Task[None]] = set()
        self._closing = False
        self._self_reflection_timeout_seconds = self_reflection_timeout_seconds
        self._self_reflection_quiet_seconds = self_reflection_quiet_seconds
        self._foreground_turns_active = 0
        self._last_foreground_activity = time.monotonic()
        self._invocations = invocations
        self.fallback_event: asyncio.Event | None = None
        self.traces = traces
        self._invocation_record_failures = 0
        self._max_concurrency = max_concurrency
        self._provider_active = 0
        self._nonforeground_active = 0
        self._provider_foreground_waiting = 0
        self._priority_condition = asyncio.Condition()
        self._ordinary_active = 0
        self._foreground_waiting = 0
        self._background_slot = asyncio.Lock()
        self._background_provider_task: asyncio.Task[ChatResponse] | None = None

    @property
    def router(self) -> ModelRouter:
        return self._router

    def matches_profile_keys(self, saved: ModelClientPool) -> bool:
        return all(
            self._pool.api_key_for(profile) == saved.api_key_for(profile)
            for profile in self._router.catalog.profiles.values()
            if profile.api_key_env
        )

    def configured(self, task: ModelTask) -> bool:
        """Report current route/credential configuration without probing a provider."""
        _route, profile = self._router.route(task)
        return self._pool.configured(profile)

    @asynccontextmanager
    async def foreground_activity(self) -> AsyncIterator[None]:
        """Keep chat preparation, tools and delivery ahead of best-effort work."""
        async with self._priority_condition:
            self._foreground_turns_active += 1
            self._last_foreground_activity = time.monotonic()
            self._cancel_best_effort_background()
            self._priority_condition.notify_all()
        try:
            yield
        finally:
            async with self._priority_condition:
                self._foreground_turns_active -= 1
                self._last_foreground_activity = time.monotonic()
                self._priority_condition.notify_all()

    async def wait_for_background_idle(self) -> None:
        """Wait for a quiet chat interval before preparing another SELF batch."""
        async with self._priority_condition:
            await self._wait_for_background_idle_locked()

    def set_concurrency(self, limit: int) -> None:
        """Keep active calls and queued priorities, recheck capacity on the same gate."""
        self._max_concurrency = limit
        self._priority_wakeup = asyncio.create_task(self._notify_priority())

    async def _notify_priority(self) -> None:
        async with self._priority_condition:
            self._priority_condition.notify_all()

    def update_reflection_settings(self, *, timeout_seconds: float, quiet_seconds: float) -> None:
        """Future calls choose the new timeout. Re-evaluate any pending quiet interval."""
        self._self_reflection_timeout_seconds = timeout_seconds
        if self._self_reflection_quiet_seconds != quiet_seconds:
            self._self_reflection_quiet_seconds = quiet_seconds
            self._priority_wakeup = asyncio.create_task(self._notify_priority())

    async def _wait_for_background_idle_locked(self) -> None:
        while True:
            remaining = (
                self._last_foreground_activity
                + self._self_reflection_quiet_seconds
                - time.monotonic()
            )
            if (
                remaining <= 0
                and self._foreground_turns_active == 0
                and self._ordinary_active == 0
                and self._foreground_waiting == 0
            ):
                return
            if remaining > 0:
                try:
                    async with asyncio.timeout(remaining):
                        await self._priority_condition.wait()
                except TimeoutError:
                    pass
            else:
                await self._priority_condition.wait()

    def _runtime(self) -> tuple[ModelRouter, ModelClientPool]:
        pinned = self._pinned_runtime.get()
        return (pinned.router, pinned.pool) if pinned is not None else self._active_runtime

    def _work_router(
        self, router: ModelRouter, task: ModelTask, control: WorkControl
    ) -> ModelRouter:
        """Keep the original order only while the same profile contracts still exist."""
        catalog = router.catalog
        route = catalog.routes[task]
        saved = control.model_route
        if saved:
            chain = tuple(saved["chain"])
            missing = [name for name in chain if name not in catalog.profiles]
            if not missing:
                selected = router
                if route.chain != chain:
                    original = route.model_copy(
                        update={"profile_id": chain[0], "fallback_profile_ids": chain[1:]}
                    )
                    routes = {**catalog.routes, task: original}
                    selected = ModelRouter(catalog.model_copy(update={"routes": routes}))
                if self._profile_revision(selected, task) == saved["revision"]:
                    return selected
            logger.warning(
                "work_model_route_changed reason=%s original=%s active=%s",
                "missing" if missing else "edited",
                chain,
                route.chain,
            )
        control.model_route = {
            "chain": route.chain,
            "revision": self._profile_revision(router, task),
        }
        return router

    @contextmanager
    def pin(
        self, *, task: ModelTask = ModelTask.CHAT_AGENT, control: WorkControl | None = None
    ) -> Iterator[None]:
        """Keep one Agent activation on one provider catalog across its requests."""
        router, pool = self._runtime()
        if control is not None:
            router = self._work_router(router, task, control)
        pinned = self._pinned_runtime.get()
        if pinned is not None and pinned.router is router:
            yield
            return
        lease = _PinnedModelRuntime(router, pool)
        pool_id = id(pool)
        self._pool_lease_counts[pool_id] = self._pool_lease_counts.get(pool_id, 0) + 1
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        weakref.finalize(lease, self._release_pool_lease, weakref.ref(self), pool_id, loop)
        token = self._pinned_runtime.set(lease)
        try:
            yield
        finally:
            self._pinned_runtime.reset(token)
            # A child Task may still hold the inherited ContextVar value. Its
            # strong reference keeps the lease (and old pool) alive until safe.
            del lease

    @staticmethod
    def _release_pool_lease(
        owner_ref: weakref.ReferenceType[TaskModelExecutor],
        pool_id: int,
        loop: asyncio.AbstractEventLoop | None,
    ) -> None:
        owner = owner_ref()
        if owner is None:
            return
        remaining = owner._pool_lease_counts[pool_id] - 1
        if remaining:
            owner._pool_lease_counts[pool_id] = remaining
        else:
            del owner._pool_lease_counts[pool_id]
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(owner._retire_idle_pool, pool_id)
            except RuntimeError:
                pass

    def _retire_idle_pool(self, pool_id: int) -> None:
        if (
            self._closing
            or self._pool_lease_counts.get(pool_id)
            or pool_id == id(self._active_runtime[1])
        ):
            return
        pool = self._retired_pools.get(pool_id)
        if pool is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(pool.close(), name="retired-model-pool-close")
        del self._retired_pools[pool_id]
        self._pool_close_tasks.add(task)

        def finished(done: asyncio.Task[None]) -> None:
            self._pool_close_tasks.discard(done)
            try:
                done.result()
            except Exception:
                logger.exception("retired model client pool close failed")

        task.add_done_callback(finished)

    def apply_catalog(self, catalog: ModelProfileCatalog, pool: ModelClientPool) -> None:
        """Switch new requests atomically; pinned work retains its old clients."""
        router = ModelRouter(catalog)
        old_pool = self._active_runtime[1]
        if old_pool is not pool:
            self._retired_pools[id(old_pool)] = old_pool
        self._active_runtime = (router, pool)
        self._router, self._pool = router, pool
        if old_pool is not pool:
            self._retire_idle_pool(id(old_pool))

    async def execute(
        self,
        task: ModelTask,
        request: ChatRequest,
        *,
        priority: ModelExecutionPriority = ModelExecutionPriority.FOREGROUND,
        canonical_conversation_id: str | None = None,
        prepared_capacity: PreparedModelInput | None = None,
        request_kind: ModelRequestKind | None = None,
    ) -> ChatResponse:
        """``request_kind`` is recorded with the call; it never enters the request."""
        phases = ModelPhases(
            metadata={
                "task": task.value,
                "request_kind": request_kind.value if request_kind is not None else None,
                "request_chain_id": request.request_chain_id,
            }
        )
        phase_token = current_model_phases.set(phases)
        outcome = "terminated"
        try:
            with self.pin():
                async with trace_span(
                    "model",
                    {},
                    recorder=self.traces,
                    conversation_id=canonical_conversation_id,
                    record_start=False,
                ):
                    try:
                        response = await self._execute(
                            task,
                            request,
                            priority=priority,
                            canonical_conversation_id=canonical_conversation_id,
                            prepared_capacity=prepared_capacity,
                            request_kind=request_kind,
                        )
                    except asyncio.CancelledError:
                        outcome = "cancelled"
                        raise
                    except Exception as exc:
                        outcome = "error"
                        phases.metadata["error_category"] = type(exc).__name__
                        raise
                    else:
                        outcome = "success"
                        phases.metadata.update(
                            {
                                "status": response.status.value,
                                "provider_request_id": response.provider_request_id,
                                "latency_seconds": response.latency_seconds,
                                "prompt_tokens": response.prompt_tokens,
                                "completion_tokens": response.completion_tokens,
                                "total_tokens": response.total_tokens,
                                "cached_prompt_tokens": response.cached_prompt_tokens,
                                "cache_creation_input_tokens": response.cache_creation_input_tokens,
                                "cache_creation_5m_input_tokens": (
                                    response.cache_creation_5m_input_tokens
                                ),
                                "cache_creation_1h_input_tokens": (
                                    response.cache_creation_1h_input_tokens
                                ),
                                "reasoning_tokens": response.reasoning_tokens,
                                "incomplete_reason": response.incomplete_reason,
                                "tool_calls": [
                                    {"id": call.id, "name": call.function.name}
                                    for call in response.tool_calls
                                ],
                                "native_tool_event_count": len(response.native_tool_events),
                                "citation_count": len(response.citations),
                            }
                        )
                        return response
                    finally:
                        # The same scope/operation contains all outcomes. This
                        # enqueues compact route/usage/timing facts, never the request body.
                        if outcome != "terminated":
                            await record_trace("model_phases", phases.snapshot(outcome))
        finally:
            current_model_phases.reset(phase_token)

    async def _execute(  # noqa: C901, PLR0912
        self,
        task: ModelTask,
        request: ChatRequest,
        *,
        priority: ModelExecutionPriority,
        canonical_conversation_id: str | None,
        prepared_capacity: PreparedModelInput | None,
        request_kind: ModelRequestKind | None,
    ) -> ChatResponse:
        required: set[ModelCapability] = set()
        if request.tools:
            required.add(ModelCapability.TOOLS)
        if request.response_format is not None:
            required.add(ModelCapability.STRUCTURED_OUTPUT)
        if request.native_tools:
            required.add(ModelCapability.NATIVE_WEB_SEARCH)
        for message in (
            *request.messages,
            *(item for item in request.continuation_items if isinstance(item, ChatMessage)),
        ):
            if message.pictures:
                required.add(ModelCapability.IMAGE_INPUT)
            if message.videos:
                required.add(ModelCapability.VIDEO_INPUT)
        router, pool = self._runtime()
        route = router.catalog.routes[task]
        continuations = (
            *((request.continuation,) if request.continuation is not None else ()),
            *(
                message.response_item
                for message in (
                    *request.messages,
                    *(item for item in request.continuation_items if isinstance(item, ChatMessage)),
                )
                if message.response_item is not None
            ),
        )
        # Provider state belongs to the profile that produced it: a request carrying it
        # stays on that hop. Only a request without it may walk the explicit chain.
        chain = route.chain if not continuations else (continuations[0].profile_id,)
        if chain[0] not in route.chain:
            raise ValueError("continuation cannot be routed to a different model profile")
        source = (
            prepared_capacity.source
            if prepared_capacity is not None
            and prepared_capacity.request is request
            and prepared_capacity.source is not None
            else request
        )
        phases = current_model_phases.get()
        hops: list[dict[str, object]] = []
        if phases is not None and len(route.chain) > 1:
            phases.metadata["route_hops"] = hops
        physical = not_accepted = unknown_usage = 0
        failure: Exception | None = None
        for index, profile_id in enumerate(chain):
            profile = router.catalog.profiles[profile_id]
            if phases is not None:
                phases.metadata.update(
                    profile_id=profile.id,
                    provider=profile.provider,
                    protocol=profile.protocol.value,
                    model=profile.model,
                )
            refusal = self._hop_refusal(profile, route.required_capabilities | required)
            skipped = "skipped_capability"
            if refusal is None and any(
                continuation.profile_id != profile.id
                or continuation.protocol != profile.protocol.value
                for continuation in continuations
            ):
                raise ValueError("continuation cannot be routed to a different model profile")
            reused = (
                prepared_capacity is not None
                and prepared_capacity.request is request
                and prepared_capacity.profile is profile
            )
            normalized = request if reused else profile_request(source, profile)
            if refusal is None:
                refusal = self._capacity_refusal(
                    profile,
                    normalized,
                    prepared_capacity.input_tokens
                    if reused and prepared_capacity is not None
                    else None,
                )
                skipped = "skipped_capacity"
            if refusal is not None:
                if index == 0:
                    # The head (or the continuation's owner) keeps today's errors: a
                    # request the selected profile cannot take never selects another.
                    raise refusal
                hops.append({"profile_id": profile.id, "outcome": skipped})
                continue
            if not continuations and (limited := await self._plan_limit(router, profile)):
                # Only a new chain is held back: one already running on the plan finishes.
                hops.append({"profile_id": profile.id, "outcome": "skipped_usage_limit"})
                failure = failure or limited
                continue
            if physical:
                # Like a transport retry: another paid attempt of the same logical request.
                work = current_work_control.get()
                if work is not None:
                    await work.reserve_request(auxiliary=True)
            attempts = ProviderAttemptCounter()
            try:
                response = await self._execute_profile(
                    task,
                    profile,
                    pool,
                    normalized,
                    attempts,
                    route_head_id=route.profile_id,
                    notify_fallback=(
                        task == ModelTask.CHAT_AGENT
                        and isinstance(failure, (LLMModelUnavailableError, LLMAuthenticationError))
                    ),
                    chained=len(route.chain) > 1,
                    priority=priority,
                    canonical_conversation_id=canonical_conversation_id,
                    request_kind=request_kind,
                )
            except (Exception, asyncio.CancelledError) as exc:
                physical += attempts.requests
                not_accepted += attempts.not_accepted
                unknown_usage += attempts.unknown_usage_requests
                switchable = (
                    isinstance(exc, _NOT_ACCEPTED_FAILURES)
                    and attempts.requests == attempts.not_accepted
                )
                hops.append(
                    {
                        "profile_id": profile.id,
                        "outcome": "failed_not_accepted" if switchable else "failed",
                        "category": _failure_category(exc),
                        "error_category": type(exc).__name__,
                        "physical": attempts.requests,
                    }
                )
                if isinstance(exc, LLMError) and "retry_after_seconds" in exc.diagnostics:
                    hops[-1]["retry_after_seconds"] = exc.diagnostics["retry_after_seconds"]
                    if phases is not None:
                        phases.metadata["route_hops"] = hops
                if not switchable or isinstance(exc, asyncio.CancelledError):
                    _chain_diagnostics(exc, hops, physical, not_accepted, unknown_usage)
                    raise
                assert isinstance(exc, Exception)
                if failure is None or attempts.requests:
                    # The raised error is the last hop that actually dispatched.
                    failure = exc
                if index + 1 < len(chain):
                    logger.warning(
                        "model_fallback task=%s from=%s to=%s reason=%s",
                        task.value,
                        profile.id,
                        chain[index + 1],
                        hops[-1]["category"],
                    )
                continue
            hops.append({"profile_id": profile.id, "outcome": "success"})
            return response
        assert failure is not None
        if continuations and len(route.chain) > 1 and isinstance(failure, LLMError):
            # Only this chain's private state holds the request here. A Work that opens
            # a new chain may still be answered by the route's other profiles.
            failure.diagnostics = {**failure.diagnostics, "new_chain_may_switch": True}
        _chain_diagnostics(failure, hops, physical, not_accepted, unknown_usage)
        raise failure

    async def _plan_limit(self, router: ModelRouter, profile: ModelProfile) -> LLMError | None:
        account = router.catalog.oauth_accounts.get(profile.oauth_account)
        if account is None or account.weekly_credit_limit is None or self._invocations is None:
            return None
        usage = await plan_usage(router.catalog, self._invocations, profile.oauth_account)
        if not usage.reached:
            return None
        return LLMQuotaExhaustedError(
            "Yuki's weekly limit for this ChatGPT plan account is reached",
            diagnostics={
                "reason": "weekly_credit_limit",
                "oauth_account": profile.oauth_account,
                "credits": round(usage.credits, 1),
                "limit": usage.limit,
                "resets_at": usage.resets_at.isoformat(),
            },
        )

    @staticmethod
    def _hop_refusal(
        profile: ModelProfile, required: frozenset[ModelCapability] | set[ModelCapability]
    ) -> Exception | None:
        if (
            ModelCapability.NATIVE_WEB_SEARCH in required
            and ModelCapability.NATIVE_WEB_SEARCH not in _effective_capabilities(profile)
        ):
            return LLMUnsupportedFeatureError(
                "native web search is unavailable in the effective model contract"
            )
        unavailable = set(required).difference(profile.capabilities)
        if unavailable:
            names = ", ".join(sorted(item.value for item in unavailable))
            return ValueError(f"profile {profile.id} does not support: {names}")
        return None

    @staticmethod
    def _capacity_refusal(
        profile: ModelProfile, normalized: ChatRequest, estimated: int | None
    ) -> Exception | None:
        if (
            profile.max_output_tokens_limit is not None
            and (normalized.max_output_tokens or profile.default_max_output_tokens)
            > profile.max_output_tokens_limit
        ):
            return LLMUnsupportedFeatureError("request exceeds configured provider output limit")
        capacity = ModelCapacity(
            input_tokens=profile.max_input_tokens,
            context_tokens=profile.context_window_tokens,
            output_tokens=profile.default_max_output_tokens,
        )
        budget = capacity.input_budget(output_tokens=normalized.max_output_tokens)
        if budget is None:
            return None
        if estimated is None:
            with model_detail("token_estimation"):
                estimated = estimate_request_tokens(normalized)
        if estimated > budget:
            return LLMUnsupportedFeatureError("request exceeds configured provider input capacity")
        return None

    async def _execute_profile(  # noqa: C901
        self,
        task: ModelTask,
        profile: ModelProfile,
        pool: ModelClientPool,
        normalized: ChatRequest,
        attempts: ProviderAttemptCounter,
        *,
        route_head_id: str,
        notify_fallback: bool,
        chained: bool,
        priority: ModelExecutionPriority,
        canonical_conversation_id: str | None,
        request_kind: ModelRequestKind | None,
    ) -> ChatResponse:
        """One logical call on one profile: its own transport retries and invocation row.

        Without a chain a missing credential raises before any record, as before; in a
        chain it is this hop's recorded 0-request failure and may continue the chain.
        """
        provider = None if chained else self._provider(task, profile, pool)
        if profile.protocol is ModelProtocol.RESPONSES:
            logger.info(
                "responses_request_routed task=%s profile_id=%s provider=%s protocol=%s "
                "model=%s native_tool_types=%s function_tool_count=%d web_scope_approved=%s",
                task.value,
                profile.id,
                profile.provider,
                profile.protocol.value,
                profile.model,
                ",".join(tool.type.value for tool in normalized.native_tools) or "none",
                len(normalized.tools),
                bool(normalized.native_tools),
            )

        started = time.perf_counter()
        switch_model_phase("slot_wait")
        native_search_requested = any(
            tool.type is NativeToolType.WEB_SEARCH for tool in normalized.native_tools
        )
        attempt_token = current_provider_attempts.set(attempts)
        try:
            if provider is None:
                provider = self._provider(task, profile, pool)
            response = await self._execute_provider(
                provider,
                normalized,
                priority=priority,
            )
        except (Exception, asyncio.CancelledError) as exc:
            if isinstance(exc, asyncio.CancelledError):
                exc.diagnostics = {  # type: ignore[attr-defined]
                    "physical_request_count": attempts.requests,
                    "not_accepted_request_count": attempts.not_accepted,
                    "unknown_usage_request_count": attempts.unknown_usage_requests,
                }
                raise
            if isinstance(exc, LLMError):
                # The actual transport counter survives the executor boundary;
                # zero remains a predispatch failure, not an unknown paid effect.
                usage = attempts.usage_totals()
                prior_usage = exc.diagnostics.get("usage")
                # Preserve the adapter's diagnostic field shape; aggregation
                # adds reported values, not previously absent optional NULLs.
                reported = {
                    name: value
                    for name, value in usage.items()
                    if value is not None or (isinstance(prior_usage, dict) and name in prior_usage)
                }
                exc.diagnostics = {
                    **exc.diagnostics,
                    **({"usage": reported} if attempts.requests else {}),
                    "physical_request_count": attempts.requests,
                    "not_accepted_request_count": attempts.not_accepted,
                    "unknown_usage_request_count": attempts.unknown_usage_requests,
                }
            if self._invocations is not None:
                diagnostic_usage = (
                    exc.diagnostics.get("usage") if isinstance(exc, LLMError) else None
                )

                def reported_tokens(name: str) -> int | None:
                    value = (
                        diagnostic_usage.get(name) if isinstance(diagnostic_usage, dict) else None
                    )
                    return value if type(value) is int and value >= 0 else None

                await self._record_invocation(
                    task=task,
                    profile_id=profile.id,
                    provider=profile.provider,
                    model=profile.model,
                    plan_account=profile.oauth_account,
                    credit_rates=profile.credit_rates,
                    success=False,
                    prompt_tokens=reported_tokens("prompt_tokens"),
                    completion_tokens=reported_tokens("completion_tokens"),
                    total_tokens=reported_tokens("total_tokens"),
                    cached_prompt_tokens=reported_tokens("cached_prompt_tokens"),
                    cache_creation_input_tokens=reported_tokens("cache_creation_input_tokens"),
                    cache_creation_5m_input_tokens=reported_tokens(
                        "cache_creation_5m_input_tokens"
                    ),
                    cache_creation_1h_input_tokens=reported_tokens(
                        "cache_creation_1h_input_tokens"
                    ),
                    latency_seconds=time.perf_counter() - started,
                    error_category=type(exc).__name__,
                    physical_request_count=attempts.requests,
                    unknown_usage_request_count=attempts.unknown_usage_requests,
                    native_search_requested=native_search_requested,
                    canonical_conversation_id=canonical_conversation_id,
                    request_kind=request_kind,
                    request_chain_id=normalized.request_chain_id,
                    route_head_id=route_head_id,
                )
            raise
        finally:
            current_provider_attempts.reset(attempt_token)
            switch_model_phase("response_preparation")
        if attempts.requests:
            # Adapters report physical usage; only this boundary combines it.
            # Claude pause may already return a combined logical response, so
            # replace these fields instead of adding its totals a second time.
            usage = attempts.usage_totals()
            response = replace(
                response,
                prompt_tokens=usage["prompt_tokens"],
                completion_tokens=usage["completion_tokens"],
                total_tokens=usage["total_tokens"],
                cached_prompt_tokens=usage["cached_prompt_tokens"],
                reasoning_tokens=usage["reasoning_tokens"],
                cache_creation_input_tokens=usage["cache_creation_input_tokens"],
                cache_creation_5m_input_tokens=usage["cache_creation_5m_input_tokens"],
                cache_creation_1h_input_tokens=usage["cache_creation_1h_input_tokens"],
            )
        if response.continuation is not None:
            response = replace(
                response,
                continuation=replace(response.continuation, profile_id=profile.id),
            )
        if profile.protocol is ModelProtocol.RESPONSES:
            logger.info(
                "responses_request_recorded task=%s profile_id=%s provider=%s protocol=%s "
                "response_status=%s input_tokens=%s output_tokens=%s reasoning_tokens=%s "
                "cached_tokens=%s native_action_count=%d citation_count=%d",
                task.value,
                profile.id,
                profile.provider,
                profile.protocol.value,
                response.status.value,
                response.prompt_tokens,
                response.completion_tokens,
                response.reasoning_tokens,
                response.cached_prompt_tokens,
                len(response.native_tool_events),
                len(response.citations),
            )
        if self._invocations is not None:
            await self._record_invocation(
                task=task,
                profile_id=profile.id,
                provider=profile.provider,
                model=profile.model,
                plan_account=profile.oauth_account,
                credit_rates=profile.credit_rates,
                success=True,
                prompt_tokens=response.prompt_tokens,
                completion_tokens=response.completion_tokens,
                total_tokens=response.total_tokens,
                cached_prompt_tokens=response.cached_prompt_tokens,
                cache_creation_input_tokens=response.cache_creation_input_tokens,
                cache_creation_5m_input_tokens=response.cache_creation_5m_input_tokens,
                cache_creation_1h_input_tokens=response.cache_creation_1h_input_tokens,
                latency_seconds=time.perf_counter() - started,
                error_category=None,
                physical_request_count=attempts.requests,
                unknown_usage_request_count=attempts.unknown_usage_requests,
                native_search_requested=native_search_requested,
                canonical_conversation_id=canonical_conversation_id,
                request_kind=request_kind,
                request_chain_id=normalized.request_chain_id,
                route_head_id=route_head_id,
                # The watchdog reads this row. Wake it only after the success is visible.
                on_commit=(
                    self.fallback_event.set if notify_fallback and self.fallback_event else None
                ),
            )
        return response

    def _provider(
        self, task: ModelTask, profile: ModelProfile, pool: ModelClientPool
    ) -> LLMProvider:
        return (
            pool.get(profile, timeout_seconds=self._self_reflection_timeout_seconds)
            if task is ModelTask.MEMORY_SELF_REFLECTION
            else pool.get(profile)
        )

    def image_route(self) -> ImageRoute:
        """The connections that draw now, from the configuration in force."""
        # Each new draw selects its own route, independently of a pinned chat response.
        # Already started draws hold the original ImageRoute, including the fallback chain.
        router, pool = self._active_runtime
        return image_route(router.catalog, pool)

    async def record_image_request(
        self,
        connection: ImageConnection,
        *,
        model: str,
        request_chain_id: str,
        route_head_id: str | None,
        tokens: dict[str, int],
        reported_cost: float | None,
        latency_seconds: float,
        error_category: str | None,
        sent: bool,
        conversation_id: str | None,
    ) -> None:
        """One physical drawing request, in the same usage records as every model call."""
        await self._record_invocation(
            task=ModelTask.IMAGE_GENERATION,
            request_chain_id=request_chain_id,
            route_head_id=route_head_id,
            profile_id=connection.profile.id,
            provider=connection.profile.provider,
            model=model,
            success=error_category is None,
            reported_cost=reported_cost,
            prompt_tokens=tokens.get("prompt_tokens"),
            completion_tokens=tokens.get("completion_tokens"),
            total_tokens=tokens.get("total_tokens"),
            cached_prompt_tokens=None,
            latency_seconds=latency_seconds,
            error_category=error_category,
            physical_request_count=int(sent),
            unknown_usage_request_count=int(sent and "total_tokens" not in tokens),
            canonical_conversation_id=conversation_id,
        )

    async def _record_invocation(self, **values: Any) -> None:
        if self._invocations is None:
            return
        try:
            await self._invocations.record(**values)
        except Exception as exc:  # noqa: BLE001
            # Telemetry is not the durable execution/HTTP budget. A database
            # outage must not discard a successful provider response; when the
            # provider failed, retain that original exception even if auditing
            # has an independent bug. Never retry an uncertain telemetry commit.
            self._invocation_record_failures += 1
            logger.error(
                "model_invocation_record_failed task=%s category=%s provider_success=%s "
                "coverage_incomplete=true record_failures_in_process=%d",
                values["task"].value,
                type(exc).__name__,
                values["success"],
                self._invocation_record_failures,
            )

    async def _execute_provider(
        self,
        provider: ModelCompleter,
        request: ChatRequest,
        *,
        priority: ModelExecutionPriority,
    ) -> ChatResponse:
        if priority is ModelExecutionPriority.BEST_EFFORT_BACKGROUND:
            return await self._execute_background_provider(provider, request)
        if priority is ModelExecutionPriority.BACKGROUND:
            return await self._execute_foreground_provider(provider, request, background=True)
        return await self._execute_foreground_provider(provider, request)

    def _cancel_best_effort_background(self) -> None:
        background = self._background_provider_task
        if background is not None and not background.done():
            background.cancel()

    async def _execute_foreground_provider(
        self,
        provider: ModelCompleter,
        request: ChatRequest,
        *,
        background: bool = False,
    ) -> ChatResponse:
        waiting = False
        active = False
        try:
            async with self._priority_condition:
                if not background:
                    self._foreground_waiting += 1
                    waiting = True
                    self._last_foreground_activity = time.monotonic()
                    self._cancel_best_effort_background()
                self._priority_condition.notify_all()
                await self._priority_condition.wait_for(
                    lambda: not background or self._foreground_waiting == 0
                )
                if waiting:
                    self._foreground_waiting -= 1
                    waiting = False
                self._ordinary_active += 1
                active = True
                self._priority_condition.notify_all()
            return await self._complete_provider(provider, request, background=background)
        finally:
            async with self._priority_condition:
                if active:
                    self._ordinary_active -= 1
                    if not background:
                        self._last_foreground_activity = time.monotonic()
                elif waiting:
                    self._foreground_waiting -= 1
                self._priority_condition.notify_all()

    async def _execute_background_provider(
        self,
        provider: ModelCompleter,
        request: ChatRequest,
    ) -> ChatResponse:
        async with self._background_slot:
            async with self._priority_condition:
                await self._wait_for_background_idle_locked()
                provider_task = asyncio.create_task(
                    self._complete_provider(provider, request, background=True),
                    name="best-effort-model-provider",
                )
                self._background_provider_task = provider_task
            try:
                return await provider_task
            except asyncio.CancelledError as exc:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
                raise BackgroundModelPreempted("background model request preempted") from exc
            finally:
                async with self._priority_condition:
                    if self._background_provider_task is provider_task:
                        self._background_provider_task = None
                    self._priority_condition.notify_all()

    async def _complete_provider(
        self,
        provider: ModelCompleter,
        request: ChatRequest,
        *,
        background: bool = False,
    ) -> ChatResponse:
        async with self._priority_condition:
            if not background:
                self._provider_foreground_waiting += 1
            try:
                await self._priority_condition.wait_for(
                    lambda: (
                        (
                            self._max_concurrency is None
                            or self._provider_active < self._max_concurrency
                        )
                        and (
                            not background
                            or (
                                self._provider_foreground_waiting == 0
                                and (
                                    self._max_concurrency is None
                                    or self._nonforeground_active
                                    < max(1, self._max_concurrency - 1)
                                )
                            )
                        )
                    )
                )
                self._provider_active += 1
                if background:
                    self._nonforeground_active += 1
            finally:
                if not background:
                    self._provider_foreground_waiting -= 1
                self._priority_condition.notify_all()
        switch_model_phase("slot_hold")
        try:
            return await provider.complete(request)
        finally:
            async with self._priority_condition:
                self._provider_active -= 1
                if background:
                    self._nonforeground_active -= 1
                self._priority_condition.notify_all()
                switch_model_phase("response_preparation")

    def profile_id(self, task: ModelTask) -> str:
        route, _profile = self._runtime()[0].route(task)
        return route.profile_id

    def profile_revision(self, task: ModelTask) -> str:
        return self._profile_revision(self._runtime()[0], task)

    @staticmethod
    def _profile_revision(router: ModelRouter, task: ModelTask) -> str:
        """Fingerprint routing/serialization settings without exposing configuration.

        Covers the whole chain: a changed fallback must not receive a persisted
        continuation of its previous configuration. An empty chain keeps the original
        fingerprint, so enabling nothing splits no existing Work chain.
        """
        route = router.catalog.routes[task]
        profile = router.catalog.profiles[route.profile_id]
        serialized_route = route.model_dump(mode="json", exclude={"fallback_profile_ids"})
        serialized_route["required_capabilities"] = sorted(
            item.value for item in route.required_capabilities
        )
        fingerprint: dict[str, object] = {
            "route": serialized_route,
            "profile": _serialized_profile(profile),
        }
        if route.fallback_profile_ids:
            fingerprint["fallbacks"] = [
                _serialized_profile(router.catalog.profiles[profile_id])
                for profile_id in route.fallback_profile_ids
            ]
        return _json_hash(fingerprint)

    def model_name(self, task: ModelTask) -> str:
        _route, profile = self._runtime()[0].route(task)
        return profile.model

    def capacity(self, task: ModelTask) -> ModelCapacity:
        _route, profile = self._runtime()[0].route(task)
        return ModelCapacity(
            input_tokens=profile.max_input_tokens,
            context_tokens=profile.context_window_tokens,
            output_tokens=profile.default_max_output_tokens,
        )

    def capacity_request(self, task: ModelTask, request: ChatRequest) -> ChatRequest:
        _route, profile = self._runtime()[0].route(task)
        return profile_request(request, profile)

    def prepare_capacity(self, task: ModelTask, request: ChatRequest) -> PreparedModelInput:
        _route, profile = self._runtime()[0].route(task)
        normalized = profile_request(request, profile)
        return PreparedModelInput(
            normalized, estimate_request_tokens(normalized), profile, source=request
        )

    def structured_output_mode(self, task: ModelTask) -> StructuredOutputMode:
        _route, profile = self._runtime()[0].route(task)
        return profile.structured_output_mode

    def protocol(self, task: ModelTask) -> ModelProtocol:
        _route, profile = self._runtime()[0].route(task)
        return profile.protocol

    def search_mode(self, task: ModelTask) -> ModelSearchMode | None:
        _route, profile = self._runtime()[0].route(task)
        return profile.search_mode

    def capabilities(self, task: ModelTask) -> frozenset[ModelCapability]:
        _route, profile = self._runtime()[0].route(task)
        return _effective_capabilities(profile)

    async def close(self) -> None:  # noqa: C901
        self._closing = True
        async with self._priority_condition:
            background = self._background_provider_task
            if background is not None and not background.done():
                background.cancel()
        if background is not None:
            await asyncio.gather(background, return_exceptions=True)
        errors: list[BaseException] = []
        if self._pool_close_tasks:
            results = await asyncio.gather(*self._pool_close_tasks, return_exceptions=True)
            errors.extend(result for result in results if isinstance(result, BaseException))
        pools = (*self._retired_pools.values(), self._active_runtime[1])
        self._retired_pools.clear()
        closed: set[int] = set()
        for pool in pools:
            if id(pool) in closed:
                continue
            closed.add(id(pool))
            try:
                await pool.close()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)
        if errors:
            cancellation = next(
                (error for error in errors if not isinstance(error, Exception)), None
            )
            if cancellation is not None:
                for error in errors:
                    if error is not cancellation:
                        cancellation.add_note(f"close failed: {type(error).__name__}")
                raise cancellation
            raise BaseExceptionGroup("model executor close failed", errors)
