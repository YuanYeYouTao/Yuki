"""Test-only provider injection; production services require ModelExecutor."""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager, AbstractContextManager, nullcontext

from yuki.domain.messages import ChatRequest, ChatResponse
from yuki.execution_trace.recorder import TraceRecorder
from yuki.model_runtime.capacity import ModelCapacity, estimate_request_tokens
from yuki.model_runtime.executor import (
    ModelCompleter,
    ModelExecutor,
    PreparedModelInput,
)
from yuki.model_runtime.models import (
    ModelCapability,
    ModelExecutionPriority,
    ModelProtocol,
    ModelSearchMode,
    ModelTask,
    StructuredOutputMode,
)
from yuki.model_runtime.request_accounting import before_provider_request


class InjectedModelExecutor:
    """Adapt an injected test provider without leaking it into business services."""

    def __init__(self, provider: ModelCompleter, *, model: str = "fake") -> None:
        self._provider = provider
        self._model = model

    async def execute(
        self,
        task: ModelTask,
        request: ChatRequest,
        *,
        priority: ModelExecutionPriority = ModelExecutionPriority.FOREGROUND,
        canonical_conversation_id: str | None = None,
        prepared_capacity: PreparedModelInput | None = None,
        # Untyped: conftest also loads against the released Bot sources in the
        # cross-version CI job, which predate ModelRequestKind.
        request_kind: object = None,
    ) -> ChatResponse:
        del task, priority, canonical_conversation_id, request_kind
        return await self._provider.complete(request)

    def model_name(self, task: ModelTask) -> str:
        del task
        return self._model

    def capacity_request(self, task: ModelTask, request: ChatRequest) -> ChatRequest:
        del task
        return request

    def prepare_capacity(self, task: ModelTask, request: ChatRequest) -> PreparedModelInput:
        normalized = self.capacity_request(task, request)
        return PreparedModelInput(normalized, estimate_request_tokens(normalized))

    def structured_output_mode(self, task: ModelTask) -> StructuredOutputMode:
        del task
        return StructuredOutputMode.TEXT_JSON

    def protocol(self, task: ModelTask) -> ModelProtocol:
        del task
        return ModelProtocol.CHAT_COMPLETIONS

    def capabilities(self, task: ModelTask) -> frozenset[ModelCapability]:
        del task
        return frozenset(ModelCapability)

    def capacity(self, task: ModelTask) -> ModelCapacity:
        del task
        return ModelCapacity()

    traces: TraceRecorder | None = None

    def profile_revision(self, task: ModelTask) -> str:
        return "legacy"

    def search_mode(self, task: ModelTask) -> ModelSearchMode | None:
        return None

    def pin(self, **_options: object) -> AbstractContextManager[None]:
        return nullcontext()

    def foreground_activity(self) -> AbstractAsyncContextManager[None]:
        return nullcontext()

    async def wait_for_background_idle(self) -> None:
        return None


class HttpBoundaryModelExecutor(InjectedModelExecutor):
    """Run the per-request accounting hook right before each dispatch, like ``json_http``.

    Dream reserves its run budget there; the selection step (core sets, episode
    comparisons, profiles) counts its own physical requests there.
    """

    async def execute(
        self, task: ModelTask, request: ChatRequest, **options: object
    ) -> ChatResponse:
        account = before_provider_request.get()
        if account is not None:
            await account()
        return await super().execute(task, request, **options)  # type: ignore[arg-type]


def require_model_executor(
    model_executor: ModelExecutor | None,
    *,
    provider: ModelCompleter | None = None,
    model: str = "fake",
) -> ModelExecutor:
    """Normalize old test injection at one migration boundary."""

    if model_executor is not None:
        return model_executor
    if provider is None:
        raise TypeError("model_executor is required")
    return InjectedModelExecutor(provider, model=model)
