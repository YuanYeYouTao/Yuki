"""Own durable synchronous invocations and replay their original saved result."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from sqlalchemy import select

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.domain.messages import ChatMessage
from yuki.persistence.database import Database
from yuki.plugin_host.notification_repository import admit_background_turn_work
from yuki.runtime.activation_tasks import ActivationTasks
from yuki.runtime.work_activation import activate_work
from yuki.runtime.work_control import WorkDeployment
from yuki.runtime.work_recovery_schema import recovery
from yuki.runtime.work_repository import TERMINAL, WorkConflict, WorkRepository
from yuki.runtime.work_source import (
    PluginBackgroundWorkSource,
    PluginInvocationWorkSource,
    WorkSource,
    invocation_source,
    parse_work_source,
)
from yuki.services.agent_runner import AgentRunResult, AgentRuntime, AgentToolBackend

PreparedRun = Callable[
    [tuple[ChatMessage, ...], AgentRuntime, AgentToolBackend | None], Awaitable[AgentRunResult]
]


class DurableInvocations:
    def __init__(
        self,
        database: Database,
        execute: PreparedRun,
        executions: ActivationTasks,
        deployment: WorkDeployment,
    ) -> None:
        self.database = database
        self._execute = execute
        self.executions = executions
        self.deployment = deployment

    async def run(  # noqa: C901, PLR0912
        self,
        messages: tuple[ChatMessage, ...],
        runtime: AgentRuntime,
        backend: AgentToolBackend | None,
    ) -> AgentRunResult:
        with self.executions.track():
            if runtime.canonical_conversation_id is None:
                raise ValueError("invocation_conversation_required")

            database = self.database
            async with database.read_session() as session:
                conversation = await session.get(
                    CanonicalConversationModel, runtime.canonical_conversation_id
                )
                if conversation is None:
                    raise WorkConflict("work_conversation_unavailable")
                generation = conversation.generation
            if not runtime.execution_id:
                raise WorkConflict("invocation_execution_id_required")
            boundary = invocation_boundary(runtime)
            requested = runtime.invocation_source
            plugin_turn = runtime.plugin_turn

            async def validate() -> None:
                if runtime.before_model_request is not None:
                    await runtime.before_model_request()

            repository = WorkRepository(database)
            bound_id = plugin_turn.get("work_id") if plugin_turn is not None else None
            if bound_id is not None:
                return await self._resume_bound_plugin_work(
                    repository, messages, runtime, backend, bound_id, requested, validate
                )
            previous = await repository.by_source(f"invocation:{boundary}")
            if previous is not None and plugin_turn is not None:
                # Admission and binding commit together, so an unbound Job never
                # owns an existing Work; historical rows are resolved by 0100.
                raise WorkConflict("plugin_turn_work_unbound")
            if previous is not None:
                result = await self.read_result(runtime, previous, generation)
                if result is not None:
                    return result

            source = invocation_source(
                requested,
                origin=runtime.origin,
                actor_user_id=runtime.actor_user_id,
                execution_boundary=boundary,
                parent_execution_id=runtime.execution_id,
            )
            # Synchronous invocations return to their original caller.
            async with activate_work(
                repository,
                runtime.canonical_conversation_id,
                generation,
                f"invocation:{boundary}",
                source,
                validate,
                deployment=self.deployment,
            ) as bounded:
                if bounded.current is None and runtime.invocation_goal and plugin_turn is not None:
                    # The plugin Job owner admits and binds in one writer.
                    await validate()
                    if not isinstance(source, PluginBackgroundWorkSource):
                        raise WorkConflict("plugin_turn_source_mismatch")
                    bounded.adopt(
                        await admit_background_turn_work(
                            database,
                            bounded.lease,
                            job_id=int(plugin_turn["job_id"]),
                            attempt=int(plugin_turn["attempt"]),
                            generation=generation,
                            source_key=f"invocation:{boundary}",
                            source=source,
                            goal=runtime.invocation_goal,
                        )
                    )
                elif bounded.current is None and runtime.invocation_goal:
                    await bounded.admit_goal(runtime.invocation_goal)
                result = await self._execute(
                    messages, replace(runtime, work_control=bounded), backend
                )
                if bounded.current is not None:
                    result = replace(result, work_id=bounded.current["id"])
            # Settlement has committed. The stored Work, rather than an in-memory
            # candidate, decides the state and the only result the caller reads.
            if result.work_id is not None:
                settled = await repository.get(result.work_id)
                if settled is not None:
                    result = project_committed_result(result, settled)
            return replace(result, outcome=bounded.outcome)

    async def read_result(
        self, runtime: AgentRuntime, previous: dict[str, Any], generation: int
    ) -> AgentRunResult | None:
        """Read an existing invocation without preparing or activating its execution."""

        if runtime.before_model_request is not None:
            await runtime.before_model_request()
        prior = parse_work_source(previous["source_json"])
        requested = runtime.invocation_source
        if isinstance(prior, PluginInvocationWorkSource) and (
            not isinstance(requested, PluginInvocationWorkSource)
            or prior.approval_revision != requested.approval_revision
            or prior.plugin_id != requested.plugin_id
        ):
            raise WorkConflict("plugin_work_authority_changed")
        async with self.database.read_session() as session:
            wait_until = await session.scalar(
                select(recovery.c.not_before).where(recovery.c.work_id == previous["id"])
            )
        if (
            previous["generation"] != generation
            or previous["state"]
            in {"suspended", "failed", "cancelled", "waiting_user", "waiting_external"}
            or (wait_until and wait_until > time.time())
        ):
            return AgentRunResult(
                text="",
                tool_calls_used=0,
                model_requests=0,
                suppress_delivery=True,
                work_state="cancelled"
                if previous["generation"] != generation
                else previous["state"],
                work_id=previous["id"],
            )
        if previous["state"] == "completed":
            saved = json.loads(previous["checkpoint_json"])
            if saved.get("archived"):
                return AgentRunResult(
                    text="",
                    tool_calls_used=0,
                    model_requests=0,
                    work_id=previous["id"],
                    work_state="archived",
                    suppress_delivery=True,
                )
            return AgentRunResult(
                text=saved.get("sync_result") or "",
                suppress_delivery=False,
                tool_calls_used=0,
                model_requests=0,
                work_state="completed",
                work_id=previous["id"],
            )
        return None

    async def _resume_bound_plugin_work(
        self,
        repository: Any,
        messages: tuple[ChatMessage, ...],
        runtime: AgentRuntime,
        backend: AgentToolBackend | None,
        identity: str,
        requested: WorkSource | None,
        validate: Callable[[], Awaitable[None]],
    ) -> AgentRunResult:
        """Continue the exact Work bound to a plugin Job with its original source.

        The capability-bound boundary hash is not recomputed, and no new Work is
        admitted: a changed capability set keeps the original identity.
        """

        previous = await repository.get(identity)
        if previous is None:
            raise WorkConflict("plugin_turn_work_missing")
        original = parse_work_source(previous["source_json"])
        if (
            not isinstance(original, PluginBackgroundWorkSource)
            or not isinstance(requested, PluginBackgroundWorkSource)
            or original.plugin_id != requested.plugin_id
            or original.trigger_event_id != requested.trigger_event_id
            or original.conversation_id != requested.conversation_id
            or previous["conversation_id"] != runtime.canonical_conversation_id
        ):
            raise WorkConflict("plugin_turn_work_source_mismatch")
        await validate()
        async with self.database.read_session() as session:
            wait_until = await session.scalar(
                select(recovery.c.not_before).where(recovery.c.work_id == identity)
            )
        if (
            previous["state"] in TERMINAL
            or previous["state"] in {"suspended", "waiting_user", "waiting_external"}
            or previous["generation"] != requested.generation
            or (wait_until and wait_until > time.time())
        ):
            return AgentRunResult(
                text="",
                tool_calls_used=0,
                model_requests=0,
                suppress_delivery=True,
                work_state=previous["state"]
                if previous["generation"] == requested.generation
                else "cancelled",
                work_id=identity,
            )
        async with activate_work(
            repository,
            previous["conversation_id"],
            previous["generation"],
            previous["source_key"],
            original,
            validate,
            deployment=self.deployment,
            work_id=identity,
        ) as bounded:
            if bounded.current is None:
                raise WorkConflict("plugin_turn_work_changed")
            result = await self._execute(messages, replace(runtime, work_control=bounded), backend)
            result = replace(result, work_id=identity)
        settled = await repository.get(identity)
        if settled is not None:
            result = project_committed_result(result, settled)
        return replace(result, outcome=bounded.outcome)


def project_committed_result(result: AgentRunResult, settled: dict[str, Any]) -> AgentRunResult:
    """Return only the original persisted result after Work settlement."""
    stored = json.loads(settled["checkpoint_json"]).get("sync_result")
    return replace(
        result,
        work_state=settled["state"],
        text=stored if settled["state"] == "completed" and isinstance(stored, str) else "",
        suppress_delivery=settled["state"] != "completed",
    )


def invocation_boundary(runtime: AgentRuntime) -> str:
    return _hash(
        [
            runtime.origin.value,
            runtime.canonical_conversation_id,
            runtime.execution_id,
            sorted(runtime.allowed_capabilities),
        ]
    )


def _hash(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()
