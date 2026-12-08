"""E2E: an unconfirmed lease renewal is not a lease expiry (#773).

The heartbeat keeps a local lower bound of the lease deadline (the time it sampled
before the last confirmed renewal, plus the renewal length). SQLite sets the real
deadline when the renewal executes, so the real one is later whenever that renewal
waited for the writer. Reaching the bound without a new confirmation (the renewal timed
out, or SQLite stayed BUSY) said nothing about the original lease, yet the heartbeat
concluded ``work_heartbeat_lease_expired``; the supervisor then saw a still-valid lease
and committed the Work as ``failed`` (production: rare ``work: failed
work_heartbeat_lease_expired``, certainty unknown, watchdog, manual resume).

Real SQLite, the real ``WorkRepository`` lease (``acquire``/``renew``/``lease_expiry``),
the real ``bind_work_activation`` with its ``supervise_lease`` and recovery; no model
provider. Only the lease timing is shortened (1 s renewals every 0.4 s instead of 60 s
every 15 s), and each case puts one writer fault in front of the real renewal: another
writer holding the queue, SQLite BUSY or LOCKED raised inside a real writer
transaction, or a committed renewal whose confirmation never comes back.

Failure cases, written before the fix:
  U1  confirmation lost: a renewal committed in SQLite, but its result reaches the
      heartbeat only after the last confirmed bound; the activation is interrupted and
      the Work committed ``failed`` while its lease is valid;
  U2  writer queued: a renewal waited behind another writer and committed late, so the
      bound passes before the next renewal; the activation is interrupted and the Work
      committed ``failed`` while its lease is valid;
  U3  BUSY past the bound: SQLite stays BUSY until the bound passes while the real
      lease (extended by an earlier queued renewal) is still valid; the identified BUSY
      retry gives up and the Work is committed ``failed``;
  U4  in U1-U3 the same activation must keep its original lease (no new owner, no
      reset) and renew it again, ending the activation normally;
  U5  transient BUSY inside the bound is retried and renewed, without interruption;
  U6  the lease really expires while every renewal stays unconfirmed (the writer is
      held past the real deadline): the activation must still be interrupted, while
      the writer is still held (reading the original lease must not wait for a
      writer), only once the lease row's deadline has passed, and the stale owner must
      not commit the Work (it stays ``running`` for the next owner);
  U7  in U6 the heartbeat must stop: no hot loop of reads and renewals once the lease is
      gone (at most three reads of the lease row);
  U8  a non-retryable renewal error (SQLITE_LOCKED) still interrupts at once and the
      Work is committed ``failed`` with ``work_heartbeat_renew_failed``: only identified
      BUSY retries;
  U9  a renewal the lease no longer authorizes (released or replaced) still ends with
      ``work_heartbeat_lease_obsolete``; covered by
      ``tests/unit/test_runtime_recovery.py::test_model_cancellation_preserves_original_owner_and_lease_failure``.

Each case writes normalized JSON to
``test-results/lease-heartbeat-unconfirmed-renewal/<case>.json``; identical code gives
byte-identical artifacts.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import Awaitable, Callable
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from tests.support.social_identity_cases import social_env
from tests.support.work_sources import message_source

from yuki.runtime import work_activation
from yuki.runtime.activation_outcome import WorkActivationHandled, WorkRecoveryDeferred
from yuki.runtime.lease_heartbeat import supervise_lease
from yuki.runtime.work_activation import bind_work_activation
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_recovery_schema import recovery
from yuki.runtime.work_repository import WorkLease, WorkRepository
from yuki.runtime.work_schema_v1 import scope

RESULTS = (
    Path(__file__).resolve().parents[2] / "test-results" / "lease-heartbeat-unconfirmed-renewal"
)
SECONDS = 1.0
INTERVAL = 0.4

Renew = Callable[[], Awaitable[bool]]


class Scene(WorkRepository):
    """The real repository and SQLite lease; each renewal passes the case's fault."""

    def __init__(self, database, fault) -> None:
        super().__init__(database)
        self.fault = fault
        self.calls = 0
        self.first_renewal = 0.0
        self.reads = 0
        self.faulted = 0
        self.recovered = 0
        self.renewed_after_fault = asyncio.Event()
        self.holds: list[asyncio.Task[None]] = []

    async def lease_expiry(self, lease: WorkLease) -> float | None:
        self.reads += 1
        return await super().lease_expiry(lease)

    async def renew(self, lease: WorkLease, *, seconds: float = SECONDS) -> bool:
        self.calls += 1
        call = self.calls
        if call == 1:
            self.first_renewal = time.time()
        renewed = await self.fault(
            self, call, partial(WorkRepository.renew, self, lease, seconds=seconds)
        )
        if renewed and self.faulted and call > self.faulted:
            self.recovered += 1
            if self.recovered == 2:
                self.renewed_after_fault.set()
        return renewed

    async def hold_writer(self, seconds: float) -> None:
        """Another writer occupies the FIFO writer queue for ``seconds``."""
        held = asyncio.Event()

        async def hold() -> None:
            async with self.database.immediate_session():
                held.set()
                await asyncio.sleep(seconds)

        self.holds.append(asyncio.create_task(hold()))
        await held.wait()

    async def raise_in_writer(self, code: int) -> None:
        """The renewal's writer fails with ``code``; Database records the rollback."""
        original = sqlite3.OperationalError("database is locked")
        original.sqlite_errorcode = code  # type: ignore[attr-defined]
        async with self.database.immediate_session():
            raise OperationalError("UPDATE work lease", {}, original)


async def confirmation_lost(scene: Scene, call: int, renew: Renew) -> bool:
    if call != 2:
        return await renew()
    scene.faulted = call
    assert await renew()
    # Committed; the result never returns before the heartbeat's bound.
    await asyncio.Event().wait()
    raise AssertionError("unreachable")


async def writer_queued(scene: Scene, call: int, renew: Renew) -> bool:
    if call == 1:
        # Queued 0.8 s: the next sleep reaches the bound 0.8 s before the real deadline.
        scene.faulted = call
        await scene.hold_writer(0.8)
    return await renew()


async def busy_past_bound(scene: Scene, call: int, renew: Renew) -> bool:
    if call == 1:
        # Queued 0.4 s: the real deadline is 0.4 s past the heartbeat's bound.
        scene.faulted = call
        await scene.hold_writer(0.4)
        return await renew()
    # The heartbeat's bound is the first renewal's start plus its length.
    if time.time() < scene.first_renewal + SECONDS:
        scene.faulted = call
        await scene.raise_in_writer(sqlite3.SQLITE_BUSY)
    return await renew()


async def transient_busy(scene: Scene, call: int, renew: Renew) -> bool:
    if call <= 2:
        scene.faulted = call
        await scene.raise_in_writer(sqlite3.SQLITE_BUSY)
    return await renew()


async def really_expired(scene: Scene, call: int, renew: Renew) -> bool:
    if call == 2:
        # Held past the real deadline, set by the prompt first renewal.
        scene.faulted = call
        await scene.hold_writer(1.0)
    return await renew()


async def renew_locked(scene: Scene, call: int, renew: Renew) -> bool:
    scene.faulted = call
    await scene.raise_in_writer(sqlite3.SQLITE_LOCKED)
    return await renew()


async def _activate(database, tmp_path, monkeypatch, fault) -> tuple[dict[str, Any], Scene]:
    env = await social_env(database, tmp_path)
    scene = Scene(database, fault)
    lease = await scene.acquire(env.context.conversation_id, 1)
    assert lease is not None

    async def validate() -> None:
        assert await scene.valid(lease)

    control = WorkControl(
        scene,
        lease,
        "heartbeat-773",
        message_source(trigger_event_id=1),
        validate,
        deployment=WorkDeployment(),
    )
    control.current = await scene.accept(
        lease, source_key="heartbeat-773", source=message_source(), goal="renew"
    )
    identity = control.current["id"]
    monkeypatch.setattr(
        work_activation,
        "supervise_lease",
        partial(supervise_lease, seconds=SECONDS, interval=INTERVAL),
    )
    observed: dict[str, Any] = {"interrupted": False}
    try:
        async with bind_work_activation(control):
            try:
                await asyncio.wait_for(scene.renewed_after_fault.wait(), 5)
            except asyncio.CancelledError:
                observed["interrupted"] = True
                # The row's deadline against the clock: a fenced read uses SQLite's
                # millisecond ``now``, which can lag the clock.
                async with database.read_session() as reader:
                    until = await reader.scalar(
                        select(scope.c.lease_until).where(
                            scope.c.conversation_id == lease.conversation_id
                        )
                    )
                observed["lease_time_left_at_interrupt"] = until > time.time()
                observed["writer_held_at_interrupt"] = any(not h.done() for h in scene.holds)
                raise
            observed["lease_valid_at_end"] = await scene.valid(lease)
        observed["activation"] = "exited"
    except (WorkActivationHandled, WorkRecoveryDeferred) as exc:
        observed["activation"] = type(exc).__name__
    finally:
        await asyncio.gather(*scene.holds)
    work = await scene.get(identity)
    assert work is not None
    async with database.read_session() as reader:
        failure = await reader.scalar(
            select(recovery.c.failure_json).where(recovery.c.work_id == identity)
        )
    observed["work_state"] = work["state"]
    # A settled Work keeps the recovery row with an empty failure.
    observed["failure_code"] = json.loads(failure).get("code") if failure else None
    return observed, scene


def _artifact(case: str, observed: dict[str, Any]) -> None:
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / f"{case}.json").write_text(
        json.dumps({"case": case, **observed}, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    )


@pytest.mark.parametrize(
    "case, fault",
    [
        ("U1_confirmation_lost", confirmation_lost),
        ("U2_writer_queued", writer_queued),
        ("U3_busy_past_bound", busy_past_bound),
        ("U5_transient_busy", transient_busy),
    ],
)
async def test_unconfirmed_renewal_of_valid_lease_keeps_activation(
    database, tmp_path, monkeypatch, case, fault
):
    observed, _ = await _activate(database, tmp_path, monkeypatch, fault)
    _artifact(case, observed)
    assert observed == {
        "interrupted": False,
        "lease_valid_at_end": True,
        "activation": "exited",
        "work_state": "suspended",
        "failure_code": None,
    }


async def test_really_expired_lease_interrupts_once_row_is_gone(database, tmp_path, monkeypatch):
    observed, scene = await _activate(database, tmp_path, monkeypatch, really_expired)
    _artifact("U6_really_expired", observed)
    assert observed == {
        "interrupted": True,
        "lease_time_left_at_interrupt": False,
        "writer_held_at_interrupt": True,
        "activation": "WorkRecoveryDeferred",
        "work_state": "running",
        "failure_code": None,
    }
    assert scene.reads <= 3


async def test_non_retryable_renewal_error_fails_work(database, tmp_path, monkeypatch):
    observed, _ = await _activate(database, tmp_path, monkeypatch, renew_locked)
    _artifact("U8_renew_locked", observed)
    assert observed == {
        "interrupted": True,
        "lease_time_left_at_interrupt": True,
        "writer_held_at_interrupt": False,
        "activation": "WorkActivationHandled",
        "work_state": "failed",
        "failure_code": "work_heartbeat_renew_failed",
    }
