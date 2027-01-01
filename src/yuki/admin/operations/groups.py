"""Explicit shared Space admission changes."""

from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.admin.authority.command_types import CommandOperation
from yuki.admin.authority.commands import ControlCommand, ControlResult
from yuki.admin.authority.principal import ControlPrincipal
from yuki.admin.authority.problems import ProblemCode
from yuki.admin.operations.base import CommandExecutor, authorize_current, fail, outcome, revision
from yuki.identity.db_models import CanonicalSpaceModel, SpaceBindingModel
from yuki.persistence.command_receipts import CommandSuccess
from yuki.persistence.repositories import GroupSettingsRepository


class GroupOperations:
    def __init__(self, executor: CommandExecutor, groups: GroupSettingsRepository) -> None:
        self.executor, self.groups = executor, groups

    async def directory(self, principal: ControlPrincipal, query: str) -> dict[str, Any]:
        """Local, including disabled Spaces and old bindings. No gateway discovery."""
        space, binding = CanonicalSpaceModel, SpaceBindingModel
        statement = select(space, binding).outerjoin(binding, binding.space_id == space.id)
        if query:
            # Match the subject first, then return all its bindings, even if only
            # one of its original group numbers or names matched.
            matching = select(binding.space_id).where(
                or_(binding.external_space_id == query, func.instr(binding.display_name, query) > 0)
            )
            statement = statement.where(
                or_(space.id == query, func.instr(space.name, query) > 0, space.id.in_(matching))
            )
        database = self.executor.database
        groups: dict[str, dict[str, Any]] = {}
        async with database.read_session() as session:
            await authorize_current(database, principal, "control.group.mutate", session=session)
            for row, item in await session.execute(statement.order_by(space.id, binding.id)):
                group = groups.setdefault(
                    row.id,
                    {
                        "space_id": row.id,
                        "name": row.name,
                        "enabled": row.enabled,
                        "revision": row.revision,
                        "bindings": [],
                    },
                )
                if item is not None:
                    group["bindings"].append(
                        {
                            "binding_id": item.id,
                            "platform": item.platform,
                            "external_space_id": item.external_space_id,
                            "display_name": item.display_name,
                            "status": item.status,
                        }
                    )
        return {"source": "local", "groups": list(groups.values())}

    async def set_enabled(
        self, principal: ControlPrincipal, identity: str, command: ControlCommand, *, enabled: bool
    ) -> ControlResult:
        operation = CommandOperation.GROUP_MUTATE.value

        async def mutate(session: AsyncSession) -> CommandSuccess:
            row = await session.get(CanonicalSpaceModel, identity)
            if row is None:
                raise fail(ProblemCode.NOT_FOUND)
            revision(row.revision, command.expected_revision)
            await self.groups.set_enabled(identity, enabled, session=session)
            await session.flush()
            return outcome(identity, row.revision, "enabled" if enabled else "disabled", operation)

        return await self.executor.database_command(
            principal, command, operation, "control.group.mutate", identity, mutate
        )
