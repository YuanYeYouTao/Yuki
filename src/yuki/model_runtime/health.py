"""Read-only watchdog facts for explicit model fallback chains."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from yuki.model_runtime.executor import TaskModelExecutor
    from yuki.model_runtime.repository import ModelInvocationRepository


async def model_fallback_facts(
    executor: TaskModelExecutor, invocations: ModelInvocationRepository
) -> dict[str, dict[str, object]]:
    """Report, per task with a configured chain, whether its latest success was a fallback.

    An older Work's successful call with its own head says nothing about the
    current head. Only an observed success on the current head clears an alert.
    """
    facts: dict[str, dict[str, object]] = {}
    for task, route in executor.router.catalog.routes.items():
        if not route.fallback_profile_ids:
            continue
        latest = await invocations.latest_success_profile(task, route.profile_id)
        facts[f"model_fallback:{task.value}"] = {
            "healthy": None if latest is None else latest == route.profile_id,
            "state": latest or "unknown",
            "durable": True,
        }
    return facts
