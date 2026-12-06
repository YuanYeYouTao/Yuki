"""Materialize exact SELF initiative Memory sources through the production SQL condition."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.memory.models import MemoryFact
from yuki.memory.projections import project_memory_fact_rows
from yuki.memory.repository import readable_evidence_count_expression
from yuki.memory.self_origin import self_initiative_fact_condition
from yuki.persistence.database import Database
from yuki.persistence.models import MemoryFactModel
from yuki.persistence.unit_of_work import optional_session


async def read_self_initiative_facts(
    database: Database,
    *,
    canonical_conversation_id: str,
    fact_ids: tuple[int, ...],
    session: AsyncSession | None = None,
) -> tuple[MemoryFact, ...]:
    if not fact_ids:
        return ()
    now = datetime.now(UTC)
    async with optional_session(database, session, write=False) as session:
        conversation = await session.get(CanonicalConversationModel, canonical_conversation_id)
        if (
            conversation is None
            or conversation.kind != "space"
            or not conversation.space_id
            or conversation.person_id is not None
        ):
            return ()
        rows = (
            await session.execute(
                select(MemoryFactModel, readable_evidence_count_expression())
                .where(
                    MemoryFactModel.id.in_(fact_ids),
                    self_initiative_fact_condition(conversation.space_id, now),
                )
                .order_by(MemoryFactModel.id)
            )
        ).all()
        return await project_memory_fact_rows(session, ((fact, count) for fact, count in rows))
