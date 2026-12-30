"""Bounded in-process activation ownership backed by persistent scope leases."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import ExitStack, asynccontextmanager
from contextvars import ContextVar
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.persistence.database import write_failure_phase
from yuki.runtime.activation_bindings import ActiveWorkBindings
from yuki.runtime.activation_outcome import WorkActivationHandled, WorkRecoveryDeferred
from yuki.runtime.lease_heartbeat import supervise_lease
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_repository import WorkConflict, WorkRepository
from yuki.runtime.work_source import WorkSource, parse_work_source

logger = logging.getLogger(__name__)


current_work_control: ContextVar[WorkControl | None] = ContextVar(
    "current_work_control", default=None
)


def _select_work_candidate(
    candidates: list[dict[str, Any]],
    source_key: str,
    source: WorkSource,
    *,
    work_id: str | None = None,
) -> dict[str, Any] | None:
    assignments = []
    for candidate in candidates:
        if work_id is not None and candidate["id"] != work_id:
            continue
        if work_id is None and candidate["source_key"] != source_key:
            if candidate["source_key"].startswith("handoff:"):
                assigned = parse_work_source(candidate["source_json"])
                if (
                    source_key == f"event:{assigned.conversation_id}:{assigned.trigger_event_id}"
                    and assigned.trigger_event_id == source.trigger_event_id
                    and assigned.scope() == source.scope()
                ):
                    assignments.append(candidate)
            continue
        if work_id is None and json.loads(candidate["checkpoint_json"]).get("handoff_work_id"):
            # Explicit execution wakeups retain their ID; later messages cannot
            # select the owner that already handed its source to another Work.
            continue
        if parse_work_source(candidate["source_json"]).scope() == source.scope():
            return candidate
    return assignments[0] if len(assignments) == 1 else None


async def work_candidate_available(
    repository: WorkRepository,
    conversation_id: str,
    generation: int,
    source_key: str,
    source: WorkSource,
    *,
    session: AsyncSession | None = None,
) -> bool:
    """Read-only preparation hint; activation must reload under its own lease."""
    return (
        _select_work_candidate(
            await repository.active(
                conversation_id,
                generation,
                source_key=source_key,
                trigger_event_id=source.trigger_event_id,
                session=session,
            ),
            source_key,
            source,
        )
        is not None
    )


@asynccontextmanager
async def activate_work(
    repository: WorkRepository,
    conversation_id: str,
    generation: int,
    source_key: str,
    source: WorkSource,
    validate: Callable[[], Awaitable[None]],
    resolve_child: Callable[[str], Awaitable[dict[str, Any] | None]] | None = None,
    *,
    deployment: WorkDeployment,
    work_id: str | None = None,
    bindings: ActiveWorkBindings | None = None,
    scope_key: str | None = None,
) -> AsyncIterator[WorkControl]:
    with ExitStack() as admission:
        if bindings is not None:
            admission.enter_context(bindings.executions.track())
        lease = await repository.acquire(conversation_id, generation)
        if lease is None:
            raise WorkConflict("conversation_activation_busy")
        control = WorkControl(
            repository, lease, source_key, source, validate, resolve_child, deployment=deployment
        )
        if work_id is None and source.origin == "user_message":
            control.foreground_event_id = source.trigger_event_id
        async with bind_work_activation(control, bindings=bindings, scope_key=scope_key):
            # Authority is reconstructed by the caller, not copied out of a prior work.
            # A different actor cannot silently take over the original actor's goal.
            candidate = _select_work_candidate(
                await repository.active(
                    conversation_id,
                    generation,
                    source_key=source_key,
                    trigger_event_id=source.trigger_event_id,
                    work_id=work_id,
                ),
                source_key,
                source,
                work_id=work_id,
            )
            if candidate is not None:
                control.adopt(candidate)
                if candidate["state"] != "running":
                    control.adopt(
                        await repository.transition(
                            lease, candidate["id"], candidate["revision"], "running"
                        )
                    )
            yield control


@asynccontextmanager
async def bind_work_activation(  # noqa: C901, PLR0912
    control: WorkControl,
    *,
    finish: Callable[[WorkControl], Awaitable[None]] | None = None,
    release: Callable[[], Awaitable[None]] | None = None,
    bindings: ActiveWorkBindings | None = None,
    scope_key: str | None = None,
) -> AsyncIterator[WorkControl]:
    """Own one already-acquired root or child lease until activation exit.

    The caller reconstructs authority and selects the current Work. Settlement
    always runs first through the one Work writer; a finish callback only consumes
    the committed state and result (it also sees settled recovery, never an
    invalid lease or deferred recovery). It must not replay effects.
    """
    repository, lease = control.repository, control.lease
    with ExitStack() as local_bindings:
        try:
            if bindings is not None:
                local_bindings.enter_context(
                    bindings.bind(scope_key or lease.conversation_id, control)
                )
        except BaseException as exc:
            # Admission may close while the caller awaits acquire. No ContextVar
            # or heartbeat owns this lease yet, but it still needs releasing.
            try:
                if release is None:
                    await repository.release(lease)
                else:
                    await release()
            except BaseException as cleanup:  # noqa: BLE001
                exc.add_note(f"activation admission release failed: {type(cleanup).__name__}")
            raise
        token = current_work_control.set(control)
        try:
            async with supervise_lease(
                lambda: repository.renew(lease),
                lambda: repository.lease_expiry(lease),
            ):
                yield control
        except BaseException as exc:
            await _recover_activation(control, exc)
            raise
        finally:
            current_work_control.reset(token)
            try:
                if (
                    await repository.valid(lease)
                    and control.current is not None
                    and not control.recovery_deferred
                ):
                    if not control.settled:
                        pending = bool(await control.pending())
                        await control.settle(pending_inputs=pending)
                    if finish is not None:
                        await finish(control)
            except Exception as exc:
                if (
                    not isinstance(exc, (SQLAlchemyError, WorkConflict))
                    and write_failure_phase(exc) is None
                ):
                    raise
                # Confirmed effects stay confirmed even if derived cleanup fails.
                logger.warning("work_cleanup_deferred stage=settle category=%s", type(exc).__name__)
            finally:
                try:
                    if release is None:
                        await repository.release(lease)
                    else:
                        await release()
                except Exception as exc:
                    if not isinstance(exc, SQLAlchemyError) and write_failure_phase(exc) is None:
                        raise
                    # Leases expire independently; never resend or reset work here.
                    logger.warning(
                        "work_cleanup_deferred stage=release category=%s", type(exc).__name__
                    )


async def _recover_activation(control: WorkControl, exc: BaseException) -> None:
    if control.current is not None and not control.settled and not control.recovery_deferred:
        try:
            await control.recover_failure(exc)
        except BaseException as cleanup:  # noqa: BLE001
            exc.add_note(f"work recovery deferred: {type(cleanup).__name__}")
    if control.current is not None and isinstance(exc, Exception):
        if control.recovery_deferred:
            raise WorkRecoveryDeferred(
                "owned_activation_recovery_deferred", lease=control.lease, work=control.current
            ) from exc
        if control.settled:
            raise WorkActivationHandled("owned_activation_recovered") from exc
