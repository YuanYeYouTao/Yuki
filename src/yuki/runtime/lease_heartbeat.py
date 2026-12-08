"""Supervise renewal in the existing activation task without changing its identity."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from sqlalchemy.exc import OperationalError

from yuki.persistence.database import write_failure_retryable
from yuki.runtime.activation_outcome import record_model_requests, recorded_model_requests
from yuki.runtime.work_repository import WorkConflict

logger = logging.getLogger(__name__)


async def lease_heartbeat(  # noqa: C901
    renew: Callable[[], Awaitable[bool]],
    expiry: Callable[[], Awaitable[float | None]],
    *,
    seconds: float,
    interval: float,
    clock: Callable[[], float] = time.time,
) -> None:
    """Renew until the original lease row shows it gone; retry only identified SQLITE_BUSY."""
    stage = "expiry"

    async def confirmed() -> float:
        deadline = await expiry()
        if deadline is None:
            raise WorkConflict("work_heartbeat_lease_obsolete")
        if deadline <= clock():
            raise WorkConflict("work_heartbeat_lease_expired")
        return deadline

    try:
        deadline = await confirmed()
        while True:
            await asyncio.sleep(min(interval, max(0, deadline - clock())))
            delay = 0.05
            while True:
                stage = "renew"
                started = clock()
                remaining = deadline - started
                if remaining > 0:
                    try:
                        async with asyncio.timeout(remaining):
                            valid = await renew()
                    except OperationalError as exc:
                        if not write_failure_retryable(exc):
                            raise WorkConflict("work_heartbeat_renew_failed") from exc
                        await asyncio.sleep(min(delay, max(0, deadline - clock())))
                        delay = min(delay * 2, 0.5)
                        continue
                    except TimeoutError:
                        pass
                    else:
                        if not valid:
                            raise WorkConflict("work_heartbeat_lease_obsolete")
                        # Renewal is executed after this sample, so this lower bound
                        # never invents extra lease time while SQLite waits for a writer.
                        deadline = started + seconds
                        break
                # The bound passed without a confirmed renewal. That renewal may
                # have committed, and the real deadline is later whenever a renewal
                # waited for the writer, so the original lease row decides.
                stage = "expiry"
                deadline = await confirmed()
    except Exception as exc:
        original = exc.__cause__ or exc
        logger.warning(
            "lease_heartbeat_failed stage=%s category=%s sqlite_code=%s",
            stage,
            type(original).__name__,
            getattr(getattr(original, "orig", None), "sqlite_errorcode", None),
        )
        raise


@asynccontextmanager
async def supervise_lease(  # noqa: C901
    renew: Callable[[], Awaitable[bool]],
    expiry: Callable[[], Awaitable[float | None]],
    *,
    seconds: float = 60,
    interval: float = 15,
    clock: Callable[[], float] = time.time,
) -> AsyncIterator[None]:
    """Interrupt the parent on pulse failure and expose it to existing recovery."""
    owner = asyncio.current_task()
    assert owner is not None
    pulse = asyncio.create_task(
        lease_heartbeat(renew, expiry, seconds=seconds, interval=interval, clock=clock),
        name="lease-heartbeat",
    )
    interrupted = False
    active = True

    def failed(task: asyncio.Task[None]) -> None:
        nonlocal interrupted
        if active and not task.cancelled() and task.exception() is not None:
            interrupted = owner.cancel("lease_heartbeat_failed")

    pulse.add_done_callback(failed)
    try:
        yield
    except asyncio.CancelledError as cancelled:
        active = False
        if interrupted:
            owner.uncancel()
            interrupted = False
            if owner.cancelling() == 0:
                try:
                    await pulse
                except BaseException as failure:
                    # The pulse failure replaces the interruption; keep the
                    # requests the interrupted activation actually paid.
                    count = recorded_model_requests(cancelled)
                    if count is not None:
                        record_model_requests(failure, count)
                    raise
        raise
    else:
        active = False
        if pulse.done() and not pulse.cancelled():
            await pulse
    finally:
        active = False
        pulse.remove_done_callback(failed)
        pulse.cancel()
        await asyncio.gather(pulse, return_exceptions=True)
        if interrupted:
            owner.uncancel()
