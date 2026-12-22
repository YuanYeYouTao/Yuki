"""Provider-neutral ordered execution for one model tool-call batch."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from typing import Any, Protocol

from yuki.capabilities.invocation import Invocation, direct_invocations
from yuki.capabilities.results import ToolExecutionResult
from yuki.domain.messages import ToolCall
from yuki.execution_trace.recorder import trace_span
from yuki.services.invocation_service import BatchPlan, InvocationService

logger = logging.getLogger(__name__)
TOOL_RESULT_MISSING = "tool_result_missing"
MISSING_TOOL_RESULT = json.dumps(
    {
        "ok": False,
        "error": TOOL_RESULT_MISSING,
        "detail": "工具批次缺少这次调用的回执，已跳过而不是中断整轮。",
    },
    ensure_ascii=False,
)


def refusal_evidence(code: str) -> dict[str, Any]:
    """Pre-dispatch decisions with no backend result to capture."""
    return {"ok": False, "error_code": code, "executed": False}


class CoordinatedToolBackend(Protocol):
    async def execute_call(self, invocation: Invocation) -> str: ...

    def parallel_safe(self, name: str, runtime: Any) -> bool: ...

    def is_side_effecting(self, name: str, arguments: str, runtime: Any) -> bool:
        return True

    def counts_toward_limit(self, name: str, runtime: Any) -> bool:
        return True


@dataclass(frozen=True, slots=True)
class CoordinatedToolResult:
    calls: tuple[tuple[ToolCall, str, bool], ...]
    executed_count: int
    # Only the journal reader establishes reuse. Neither a refusal nor a
    # budget-exempt control implies that an original receipt was read.
    reused_ids: frozenset[str] = frozenset()
    evidence: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Live typed outcomes by call id; an original receipt read back has none.
    outcomes: dict[str, ToolExecutionResult] = field(default_factory=dict)

    @property
    def reused_count(self) -> int:
        return len(self.reused_ids)


class ToolInvocationCoordinator:
    """Run read-safe stretches concurrently while preserving model call order."""

    async def execute_batch(  # noqa: C901
        self,
        calls: tuple[ToolCall, ...],
        backend: CoordinatedToolBackend | None,
        runtime: Any,
        *,
        max_parallel_calls: int,
        remaining_calls: int | None = None,
        before_execute: Callable[[ToolCall], Awaitable[str | None]] | None = None,
        chain_id: str = "",
        request_sequence: int = 0,
        manifest_revision: str = "",
    ) -> CoordinatedToolResult:
        if max_parallel_calls <= 0:
            raise ValueError("tool call parallelism must be positive")
        if backend is None:
            unavailable = json.dumps(
                {
                    "ok": False,
                    "error": "tools_unavailable",
                    "executed": False,
                    "mutation_committed": False,
                },
                ensure_ascii=False,
            )
            return CoordinatedToolResult(
                tuple((call, unavailable, False) for call in calls),
                0,
                evidence={call.id: refusal_evidence("tools_unavailable") for call in calls},
            )

        def counts_toward_limit(call: ToolCall) -> bool:
            return backend.counts_toward_limit(call.function.name, runtime)

        overflow_ids: set[str] = set()
        rejected_ids: set[str] = set()
        reused_ids: set[str] = set()
        counted_executions = 0
        results: dict[str, str] = {}
        facts: dict[str, dict[str, Any]] = {}
        outcomes: dict[str, ToolExecutionResult] = {}
        plan = BatchPlan.prepare(calls)
        invocations = {
            invocation.call.id: invocation
            for invocation in direct_invocations(
                calls,
                runtime,
                chain_id=chain_id,
                request_sequence=request_sequence,
                manifest_revision=manifest_revision,
            )
        }
        service = InvocationService()

        async def admit(call: ToolCall) -> bool:
            nonlocal counted_executions
            if call.id in plan.conflicting_ids:
                results[call.id] = json.dumps(
                    {"ok": False, "executed": False, "error": "duplicate_provider_call_id"}
                )
                rejected_ids.add(call.id)
                facts[call.id] = refusal_evidence("duplicate_provider_call_id")
                return False
            if before_execute is not None:
                rejection = await before_execute(call)
                if rejection is not None:
                    results[call.id] = rejection
                    rejected_ids.add(call.id)
                    return False
            counted = counts_toward_limit(call)
            if counted and remaining_calls is not None and counted_executions >= remaining_calls:
                # The explicit root budget cannot cover this call: refuse it
                # before dispatch instead of cancelling it into uncertainty.
                overflow_ids.add(call.id)
                return False
            if counted:
                counted_executions += 1
            return True

        semaphore = asyncio.Semaphore(max_parallel_calls)

        async def execute_one(call: ToolCall) -> None:
            async with semaphore:
                async with trace_span("tool", {"call": asdict(call)}) as span:
                    await execute_recorded(call)
                    span.result = results[call.id]

        async def execute_recorded(call: ToolCall) -> None:
            nonlocal counted_executions

            async def invoke() -> str:
                return await backend.execute_call(invocations[call.id])

            side_effecting = backend.is_side_effecting(
                call.function.name, call.function.arguments, runtime
            )
            from yuki.runtime.effect_outcomes import (
                ResultCapture,
                captured_evidence,
                current_result_capture,
            )

            capture = ResultCapture("", invocations[call.id].identity.operation_id)
            token = current_result_capture.set(capture)
            try:
                results[call.id] = await service.invoke(
                    invocations[call.id], invoke, side_effecting=side_effecting
                )
            finally:
                current_result_capture.reset(token)
            fact = captured_evidence(
                capture,
                tool=call.function.name,
                side_effecting=side_effecting,
                arguments=call.function.arguments,
            )
            if fact is not None:
                facts[call.id] = fact
            if capture.evidence is not None:
                reused_ids.add(call.id)
            if capture.outcome is not None:
                outcomes[call.id] = capture.outcome
            if facts.get(call.id, {}).get("executed") is False:
                rejected_ids.add(call.id)
                if counts_toward_limit(call):
                    counted_executions -= 1

        def is_parallel_safe(call: ToolCall) -> bool:
            # Delivery must finish before a subsequent read-safe stretch can start.
            if call.function.name == "send":
                return False
            return backend.parallel_safe(call.function.name, runtime)

        index = 0
        while index < len(calls):
            call = calls[index]
            if not is_parallel_safe(call):
                if await admit(call):
                    await execute_one(call)
                index += 1
                continue
            end = index + 1
            while end < len(calls) and is_parallel_safe(calls[end]):
                end += 1
            admitted = [candidate for candidate in calls[index:end] if await admit(candidate)]
            await _execute_stretch(admitted, execute_one)
            index = end

        for identity in overflow_ids:
            results[identity] = json.dumps(
                {
                    "ok": False,
                    "error": "work_total_budget_exhausted",
                    "executed": False,
                    "mutation_committed": False,
                },
                ensure_ascii=False,
            )
            rejected_ids.add(identity)
            facts[identity] = refusal_evidence("work_total_budget_exhausted")
        return CoordinatedToolResult(
            _attach_batch_results(calls, results=results, rejected_ids=rejected_ids),
            counted_executions,
            reused_ids=frozenset(reused_ids),
            evidence=facts,
            outcomes=outcomes,
        )


async def _execute_stretch(
    calls: list[ToolCall], execute_one: Callable[[ToolCall], Awaitable[None]]
) -> None:
    """Run one read-safe stretch concurrently; it ends the turn as a serial batch would.

    A serial batch stops at its first failing call and raises that call's own exception,
    a call cancelled from inside included. Here the first failure cancels the calls still
    running and is raised itself: never wrapped in an ExceptionGroup, never dropped as a
    missing result. A call cancelled by the stretch or by the turn is not a failure. The
    turn's own cancellation, which reaches it while it awaits the stretch, propagates as
    it would into an awaited serial call, even if a call failed meanwhile: its canceller
    (a lease supervisor, a deadline) handles it within its own scope.
    """
    failure: BaseException | None = None
    children: list[asyncio.Task[None]] = []

    def abort() -> None:
        for child in children:
            child.cancel()  # a no-op for the failed call, which has finished

    async def run(call: ToolCall) -> None:
        nonlocal failure
        try:
            await execute_one(call)
        except (Exception, asyncio.CancelledError) as error:
            if isinstance(error, asyncio.CancelledError) and _cancel_requested():
                raise
            if failure is None:
                failure = error
                # After this call finishes, as a TaskGroup aborts: a sibling whose
                # database statement already returned still gets its step first.
                asyncio.get_running_loop().call_soon(abort)

    try:
        async with asyncio.TaskGroup() as group:
            children.extend(group.create_task(run(call)) for call in calls)
    finally:
        # A raised exception's traceback keeps this frame; a cancelled call's frames
        # must not live on through it.
        children.clear()
    if failure is not None:
        # Outside the handler, so the call keeps its own cause and context.
        raise failure


def _cancel_requested() -> bool:
    """Whether this task was cancelled, rather than raising CancelledError itself."""
    task = asyncio.current_task()
    assert task is not None
    return task.cancelling() > 0


def _attach_batch_results(
    calls: tuple[ToolCall, ...],
    *,
    results: dict[str, str],
    rejected_ids: set[str],
) -> tuple[tuple[ToolCall, str, bool], ...]:
    """Map each model call id back to a payload without raising on a missing key."""

    ordered: list[tuple[ToolCall, str, bool]] = []
    for call in calls:
        payload = results.get(call.id)
        if payload is None:
            logger.error("tool_result_missing call_id=%s", call.id)
            ordered.append((call, MISSING_TOOL_RESULT, False))
            continue
        ordered.append((call, payload, call.id not in rejected_ids))
    return tuple(ordered)
