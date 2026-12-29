"""Connector credentials identify a device, never an App Conversation."""

from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from yuki.identity.credentials import DeviceCredentials, DevicePrincipal
from yuki.identity.person_identity import current_person_ids
from yuki.persistence.commit_hints import mark_change
from yuki.persistence.database import Database


async def notify_people(session: AsyncSession, area: str, *people: str) -> None:
    """A grant or operation keeps its original actors. Notify their current devices."""
    for person in (await current_person_ids(session, people)).values():
        mark_change(session, area, person=person)


class ConnectorIdentityService:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.credentials = DeviceCredentials(database)

    async def authenticate(self, token: str) -> DevicePrincipal:
        async with self.database.read_session() as session:
            return await self.credentials.authenticate(session, token, purpose="connector")

    async def require_device(self, session: AsyncSession, device_id: str) -> DevicePrincipal:
        return await self.credentials.require_device(session, device_id, purpose="connector")

    async def pair(self, code: str, device_label: str) -> dict[str, str]:
        async with self.database.immediate_session() as session:
            now = datetime.now(UTC)
            issued = await self.credentials.code(session, code, now, purpose="connector")
            return await self.credentials.pair(session, issued, device_label, now=now)
