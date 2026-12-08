"""Forget a Person addressed by one of its platform accounts, through the real privacy path."""

from __future__ import annotations

from typing import Any

from yuki.identity.canonical_repository import external_id, find_identity_binding
from yuki.persistence.people_repository import PeopleRepository


class NoNativeTasks:
    """Retirement for fixtures without native agents: a task to retire is a fixture error."""

    async def cleanup_tasks(
        self, tasks: tuple[Any, ...], operation_id: str, *, purge: bool
    ) -> list[dict[str, Any]]:
        raise AssertionError(f"unexpected native tasks to retire: {tasks!r}")


NO_NATIVE_TASKS = NoNativeTasks()


async def delete_person(people: PeopleRepository, user_id: str) -> bool:
    async with people._database.read_session() as reader:
        binding = await find_identity_binding(reader, external_id(user_id))
        if binding is None:
            return False
        person_id = binding.person_id
    return await people.delete_person_id(person_id, NO_NATIVE_TASKS)
