"""Preparation waits belong to the activation, not the context assembler."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import select

from yuki.capabilities.invocation import direct_operation_id
from yuki.runtime.work_journal import WorkJournal
from yuki.runtime.work_repository import WorkConflict
from yuki.runtime.work_schema_v1 import effects
from yuki.runtime.work_source_guard import WorkSourceGuard

if TYPE_CHECKING:
    from yuki.runtime.work_control import WorkControl
    from yuki.runtime.work_journal import JournalSnapshot
    from yuki.runtime.work_source_guard import WorkSourceGuard

type RecoveryContract = str | Callable[[], Awaitable[str | None]]


@dataclass(frozen=True, slots=True)
class ProtocolRecoveryPreparation:
    snapshot: JournalSnapshot
    guard: WorkSourceGuard
    journal: WorkJournal


async def select_protocol_recovery(
    control: WorkControl | None,
    contract: RecoveryContract | None,
) -> ProtocolRecoveryPreparation | None:
    """Choose exact private recovery before any fresh chat/material selection."""
    if control is None or control.current is None:
        return None
    contract = await contract() if callable(contract) else contract
    if contract is None:
        return None

    journal = WorkJournal(control.repository, storage_policy=control.deployment.storage_policy)
    snapshot = await journal.load(
        control.lease, control.current["id"], contract, source_control=control
    )
    if snapshot.reason != "resume" or snapshot.record is None:
        return None
    payload = json.loads(snapshot.record["payload_json"])
    metadata = payload.get("metadata", {})
    progress = metadata.get("progress", {})
    # A paired root Work resumes on freshly prepared public history (business
    # resume). Only a Provider pause replay, a child Work and original calls that
    # are not yet settled keep appending to the original chain.
    exact = bool(progress.get("provider_pause_replay") or control.lease.work_id)
    pending = payload.get("pending", [])
    if pending and not exact:
        keys = tuple(
            direct_operation_id(
                snapshot.record["chain_id"], metadata.get("sequence", 0), call["id"]
            )
            for call in pending
            if "readonly_result_key" not in call
        )
        async with control.repository.database.read_session() as reader:
            receipts = {
                row.effect_key: row
                for row in await reader.execute(
                    select(
                        effects.c.effect_key,
                        effects.c.state,
                        effects.c.receipt_json,
                    ).where(
                        effects.c.work_id == control.current["id"], effects.c.effect_key.in_(keys)
                    )
                )
            }
        for key in keys:
            row = receipts.get(key)
            if row is None:
                exact = True
                break
            invocation = json.loads(row.receipt_json).get("invocation")
            if (
                row.state == "prepared"
                and isinstance(invocation, dict)
                and invocation.get("version") == 1
                and invocation.get("dispatch_started") is False
            ):
                exact = True
                break
    saved_guard = metadata.get("source_guard")
    if not exact or not saved_guard:
        # Old records without the persisted actual read set retain the existing
        # conservative preparation path; fresh reads never certify an old guard.
        return None
    guard = WorkSourceGuard.restore(saved_guard)
    if not await guard.check(control):
        raise WorkConflict("work_source_changed")
    return ProtocolRecoveryPreparation(snapshot, guard, journal)


async def prepare_context[T](
    builder: Callable[[], Awaitable[T]],
    control: WorkControl | None,
    *,
    recovery_contract: RecoveryContract | None = None,
) -> T:
    """Select original protocol recovery before fresh public-history preparation."""
    recovery = await select_protocol_recovery(control, recovery_contract)
    if control is not None:
        control.hold_protocol_recovery(recovery)
    return await builder()
