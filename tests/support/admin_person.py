"""The seeded superuser of the test database."""

from yuki.identity.canonical_repository import find_identity_binding
from yuki.persistence.database import Database


async def admin_person(database: Database) -> str:
    async with database.read_session() as session:
        person_id = (await find_identity_binding(session, "9000")).person_id
        assert person_id is not None
        return person_id
