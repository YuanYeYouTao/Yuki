"""Fenced delivery identities and receipts, without a send-frequency quota."""

from __future__ import annotations

import time
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any

from sqlalchemy import select, true, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.persistence.unit_of_work import optional_session
from yuki.runtime.work_recovery_schema import deliveries
from yuki.runtime.work_repository import TERMINAL, WorkConflict, encode_json
from yuki.runtime.work_schema_v1 import work

if TYPE_CHECKING:
    from yuki.runtime.work_control import WorkControl


async def reserve(
    control: WorkControl,
    key: str,
    kind: str,
    payload: dict[str, Any] | str,
    *,
    count: int = 1,
    session: AsyncSession | None = None,
) -> bool:
    if control.current is None:
        return True
    now = time.time()
    identity = control.current["id"]
    if isinstance(count, bool) or not isinstance(count, int) or count < 1:
        raise WorkConflict("delivery_message_count_invalid")
    encoded_payload = payload if isinstance(payload, str) else encode_json(payload)
    async with (
        control.repository.database.immediate_session() if session is None else nullcontext(session)
    ) as session:
        await control.repository._assert_lease(session, control.lease)
        active = await session.scalar(
            select(work.c.id).where(
                work.c.id == identity,
                work.c.conversation_id == control.lease.conversation_id,
                work.c.generation == control.lease.generation,
                work.c.state.not_in(TERMINAL),
            )
        )
        if active is None:
            raise WorkConflict("work_delivery_obsolete")
        prior = (
            (await session.execute(select(deliveries).where(deliveries.c.id == key)))
            .mappings()
            .first()
        )
        if prior:
            if (
                prior["work_id"] != identity
                or prior["kind"] != kind
                or prior["message_count"] != count
                or prior["payload_json"] != encoded_payload
            ):
                raise WorkConflict("delivery_intent_conflict")
            if prior["state"] == "reserved":
                sent = await session.execute(
                    select(work.c.sent_messages).where(work.c.id == identity)
                )
                control.observe_sent_messages(sent.scalar_one())
                return True
            if prior["state"] in {"accepted", "unknown", "dispatching"}:
                raise WorkConflict("delivery_replay_forbidden")
        if prior:
            await session.execute(
                update(deliveries)
                .where(deliveries.c.id == key)
                .values(
                    state="reserved",
                    created=now,
                    updated=now,
                )
            )
        else:
            await session.execute(
                insert(deliveries).values(
                    id=key,
                    work_id=identity,
                    kind=kind,
                    message_count=count,
                    state="reserved",
                    payload_json=encoded_payload,
                    created=now,
                    updated=now,
                )
            )
        total = await session.execute(
            update(work)
            .where(work.c.id == identity)
            .values(sent_messages=work.c.sent_messages + count)
            .returning(work.c.sent_messages)
        )
        control.observe_sent_messages(total.scalar_one())
    return True


async def record(
    control: WorkControl,
    key: str,
    state: str,
    receipt: dict[str, Any],
    *,
    session: AsyncSession | None = None,
) -> None:
    encoded_receipt = encode_json(receipt)
    async with optional_session(control.repository.database, session, write=True) as session:
        await session.execute(
            update(deliveries)
            .where(
                deliveries.c.id == key,
                deliveries.c.state != "accepted",
                (deliveries.c.state != "unknown") if state != "accepted" else true(),
            )
            .values(state=state, receipt_json=encoded_receipt, updated=time.time())
        )
