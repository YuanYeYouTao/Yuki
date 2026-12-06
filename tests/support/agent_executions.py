"""Seed one native execution row of an external agent session."""

from __future__ import annotations

from yuki.external_agents.repository import AgentRepository


async def remember_execution(repository: AgentRepository, session_id: str, native_id: str) -> str:
    async with repository.database.immediate_session() as session:
        return await AgentRepository._execution(session, session_id, native_id)
