"""One fenced decision for every activation, independent of its entrypoint."""

from __future__ import annotations

import logging
import time
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select, update

from yuki.runtime.activation_outcome import (
    ActivationOutcome,
    ExitReason,
    classify_failure,
)
from yuki.runtime.work_budget import WorkBudgetExceeded
from yuki.runtime.work_journal import JournalUnavailable
from yuki.runtime.work_recovery_schema import recovery
from yuki.runtime.work_repository import WorkCapacityError, WorkConflict, encode_json
from yuki.runtime.work_schema_v1 import work

if TYPE_CHECKING:
    from yuki.runtime.work_control import WorkControl

from yuki.runtime.work_control import ACCEPTED_ENDINGS
from yuki.runtime.work_schema_v1 import inputs, journal

logger = logging.getLogger(__name__)

ACCEPTED_REASONS = {
    "completed": ExitReason.COMPLETED,
    "failed": ExitReason.FAILED,
    "cancelled": ExitReason.CANCELLED,
    "suspended": ExitReason.PAUSED,
    "waiting_user": ExitReason.INPUT,
    "waiting_external": ExitReason.EXTERNAL,
}


async def recover_failure(control: WorkControl, exc: BaseException) -> ActivationOutcome:  # noqa: C901, PLR0912
    assert control.current is not None
    observed = await control.repository.get(control.current["id"])
    if observed is not None and observed["state"] == "cancelled":
        return _cancelled(control, observed)
    failure = classify_failure(exc)
    reason = ExitReason.FAILED
    if isinstance(exc, WorkBudgetExceeded):
        reason = ExitReason.BUDGET
    elif isinstance(exc, WorkCapacityError):
        reason = ExitReason.CAPACITY
    elif isinstance(exc, WorkConflict):
        # A stale owner must never commit a new state over its replacement.
        if not await control.repository.valid(control.lease):
            observed = await control.repository.get(control.current["id"])
            if observed is not None and observed["state"] == "cancelled":
                return _cancelled(control, observed)
            raise exc
    await control.refresh_effects()
    assert control.current is not None
    identity = control.current["id"]
    failure_json = encode_json(asdict(failure))
    async with control.repository.database.immediate_session() as session:
        current = (
            (await session.execute(select(work).where(work.c.id == identity))).mappings().first()
        )
        if current is not None and current["state"] == "cancelled":
            return _cancelled(control, dict(current))
        await control.repository._assert_lease(session, control.lease)
        if isinstance(exc, JournalUnavailable) and exc.dispatched_input_ids:
            # Same settlement as a live unknown outcome. Keep the original rows
            # as material without treating their old delivery as a fresh request.
            await session.execute(
                update(inputs)
                .where(
                    inputs.c.work_id == identity,
                    inputs.c.state == "staged",
                    inputs.c.id.in_(exc.dispatched_input_ids),
                )
                .values(state="consumed")
            )
        if failure.code == "activation_cancelled":
            # Yuki herself cut this request (a newer message, a restart), so its answer
            # will never be read. Leave the same boundary as a request never sent: the
            # Work resumes there and asks again. An unknown outcome stays dispatched.
            await session.execute(
                update(journal)
                .where(journal.c.work_id == identity, journal.c.phase == "dispatched")
                .values(phase="paired")
            )
        deferred = control.deferred_failure
        if deferred is not None:
            failed = deferred.work
            if (
                failed is None
                or current is None
                or current["state"] != "running"
                or current["generation"] != failed["generation"]
                or current["revision"] != failed["revision"]
                or current["model_requests"] != failed["model_requests"]
                or current["tool_calls"] != failed["tool_calls"]
                or await session.scalar(
                    select(inputs.c.id)
                    .where(
                        inputs.c.work_id == identity,
                        inputs.c.state == "pending",
                        control.repository._business_input_clause(),
                    )
                    .limit(1)
                )
                is not None
            ):
                raise WorkConflict("deferred_failure_superseded")
        prior = (
            (
                await session.execute(
                    select(
                        recovery,
                        func.json_extract(recovery.c.failure_json, "$.code").label("failure_code"),
                    ).where(recovery.c.work_id == identity)
                )
            )
            .mappings()
            .first()
        )
        attempts = 1
        if prior and prior["failure_code"] == failure.code:
            attempts += int(prior["attempts"])
        not_before = 0.0
        # A root Work resumes on a new model chain, which may use the route's fallback.
        # A child keeps its private chain and would only meet the same refusal again.
        if failure.retryable or (
            failure.diagnostics.get("new_chain_may_switch") is True and not control.lease.work_id
        ):
            reason = ExitReason.RETRY
            delay = (
                (0.25, 0.75, 1.5)[min(attempts, 3) - 1]
                if failure.code == "sqlite_busy"
                else (2, 10, 30)[min(attempts, 3) - 1]
            )
            supplied_delay = failure.diagnostics.get("retry_after_seconds", 0)
            if isinstance(supplied_delay, (int, float)):
                delay = max(delay, supplied_delay)
            not_before = time.time() + delay
        state = (
            "queued"
            if reason is ExitReason.RETRY
            else "suspended"
            if reason in {ExitReason.BUDGET, ExitReason.CAPACITY}
            else "failed"
        )
        # Accepted lifecycle decisions survive auxiliary failures. The writer
        # settles input ownership and gathers the original owned execution.
        action = await session.scalar(
            select(func.json_extract(work.c.checkpoint_json, "$.accepted_control.action")).where(
                work.c.id == identity
            )
        )
        proposed = ACCEPTED_ENDINGS.get(str(action)) if action is not None else None
        resume_batch = False
        if proposed == "completed":
            if control.session is not None and control.session.interrupted_batch:
                # Pairing failed after a known refusal. The obsolete finish
                # cannot override the actual failure (including permanent ones).
                proposed = None
            elif reason is ExitReason.RETRY:
                # A finish may precede other calls in its paid response.
                phase = await session.scalar(
                    select(journal.c.phase).where(journal.c.work_id == identity)
                )
                resume_batch = phase == "response"
        if proposed is not None and not resume_batch:
            state, reason, not_before = proposed, ACCEPTED_REASONS[proposed], 0
        values = dict(
            activation_id=control.lease.owner,
            exit_reason=reason.value,
            stage=failure.stage,
            failure_json=failure_json,
            attempts=attempts,
            not_before=not_before,
            updated=time.time(),
        )
        committed: dict[str, Any] | None
        requested_state = state
        try:
            committed = await control.repository.commit_state(
                session,
                control.lease,
                identity,
                state,
                revision=None,
                # The watchdog tells a runtime-failed Work by this reason equalling the
                # recorded failure code (``work_repository.runtime_failed_works``).
                reason=failure.code if proposed is None else None,
                # Only a journal actually read without input evidence excludes
                # staged mail. An orphan first needs normal journal recovery.
                include_staged=not isinstance(exc, JournalUnavailable)
                or exc.dispatched_input_ids is not None,
                recovery_detail=values,
                resume_batch=resume_batch,
                exit_reason=reason.value,
            )
        except WorkConflict:
            committed = None
        if committed is None:
            raise WorkConflict("work_recovery_obsolete")
        state = committed["state"]
        if state != requested_state:
            if state == "queued":
                reason = ExitReason.INPUT
            elif state == "waiting_external":
                reason = ExitReason.EXTERNAL
            elif state == "suspended":
                reason = ExitReason.PAUSED
    outcome = control.record_exit(committed, reason, failure)
    logger.warning(
        "work_activation_exit work_id=%s reason=%s failure=%s attempt=%s",
        identity,
        reason.value,
        failure.code,
        attempts,
    )
    return outcome


def _cancelled(control: WorkControl, current: dict[str, Any]) -> ActivationOutcome:
    """A committed cancellation is an exit, never a second failure notice."""
    return control.record_exit(current, ExitReason.CANCELLED)


async def settle(control: WorkControl, *, pending_inputs: bool) -> None:  # noqa: C901, PLR0912
    if control.settled or control.current is None:
        return
    await control.refresh_effects()
    if await control.retire_fulfilled_wait():
        pending_inputs = bool(await control.pending())
    proposed = control.accepted_ending()
    state: str | None
    if proposed is not None:
        state, reason = proposed, ACCEPTED_REASONS[proposed]
    elif control.handoff_work_id is not None:
        state = (
            "queued"
            if pending_inputs
            or control.admission_calls
            # The handoff ended this round before Main got to the other messages.
            or await control.pending_foreground_events()
            else await control.background_state()
        )
        if state is None:
            # The paired journal acknowledges the handoff. Yield this activation
            # so the independent request can run, then continue the original goal.
            state = "waiting_external" if await control.has_owned_execution() else "queued"
        reason = ExitReason.INPUT
    elif control.ending == "foreground_yield":
        state, reason = "queued", ExitReason.INPUT
    elif pending_inputs:
        pending = await control.pending()
        ready = bool(pending and pending[0]["ready"])
        state, reason = ("queued" if ready else "waiting_external"), ExitReason.INPUT
    elif control.ending == "work_input_preparing":
        state, reason = "waiting_external", ExitReason.EXTERNAL
    elif control.ending in {"waiting_external", "waiting_user"}:
        # Host-owned waits (input preparation, a child's question) are not
        # business controls and carry no accepted decision.
        state = control.ending
        reason = ExitReason.EXTERNAL if state == "waiting_external" else ExitReason.INPUT
    else:
        state = await control.background_state()
        if state is None and await control.has_owned_execution():
            state = "waiting_external"
        if state is None:
            state, reason = "suspended", ExitReason.PAUSED
        else:
            reason = ExitReason.EXTERNAL
    committed = await control.repository.transition(
        control.lease,
        control.current["id"],
        control.current["revision"],
        state,
        reason=(
            "work_input_preparing"
            if control.ending == "work_input_preparing" and proposed in {None, "waiting_external"}
            else reason.value
        ),
        exit_reason=reason.value,
    )
    if committed["state"] == "queued" and state != "queued":
        reason = ExitReason.INPUT
    elif committed["state"] == "waiting_external" and state != "waiting_external":
        reason = ExitReason.EXTERNAL
    elif committed["state"] == "suspended" and state != "suspended":
        reason = ExitReason.PAUSED
    control.record_exit(committed, reason)
