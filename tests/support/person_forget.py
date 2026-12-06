"""Forget a Person addressed by one of its platform accounts, through the real privacy path."""

from __future__ import annotations

from yuki.identity.canonical_repository import external_id, find_identity_binding
from yuki.persistence.people_repository import PeopleRepository


async def delete_person(people: PeopleRepository, user_id: str) -> bool:
    async with people._database.read_session() as reader:
        binding = await find_identity_binding(reader, external_id(user_id))
        if binding is None:
            return False
        person_id = binding.person_id
    return await people.delete_person_id(person_id)
