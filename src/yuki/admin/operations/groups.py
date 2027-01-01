"""Explicit Space admission and per-binding account settings."""

import json
from typing import Any

from sqlalchemy import exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.admin.authority.command_types import CommandOperation
from yuki.admin.authority.commands import ControlCommand, ControlResult
from yuki.admin.authority.json_types import JsonValue
from yuki.admin.authority.principal import ControlPrincipal
from yuki.admin.authority.problems import ProblemCode
from yuki.admin.models import AdminActor
from yuki.admin.operations.base import CommandExecutor, authorize_current, fail, outcome, revision
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.domain.messages import mention_snapshots
from yuki.identity.db_models import (
    AccountAssignmentModel,
    AccountModel,
    AccountSpaceProfileModel,
    CanonicalSpaceModel,
    SpaceBindingModel,
)
from yuki.persistence.command_receipts import CommandSuccess
from yuki.persistence.models import ChatEventModel
from yuki.persistence.repositories import GroupSettingsRepository


def _bot_account(event: ChatEventModel, argument: str) -> str:
    """Use only the original member mentions, never a displayed name or quoted text."""
    if argument:
        return argument
    accounts = {
        item["account_id"]
        for item in mention_snapshots(tuple(json.loads(event.segments_json)))
        if item["kind"] == "member"
    }
    if len(accounts) != 1 or None in accounts:
        raise fail(ProblemCode.BINDING_AMBIGUOUS)
    return str(accounts.pop())


async def _group_source(
    session: AsyncSession, principal: ControlPrincipal, actor: AdminActor
) -> tuple[ChatEventModel, SpaceBindingModel]:
    event, conversation, binding = ChatEventModel, CanonicalConversationModel, SpaceBindingModel
    row = (
        await session.execute(
            select(event, binding)
            .join(conversation, conversation.id == event.canonical_conversation_id)
            .join(binding, binding.id == conversation.space_binding_id)
            .where(
                event.id == actor.trigger_event_id,
                event.direction == "inbound",
                event.event_kind == "message",
                event.author_person_id == principal.principal_id.text,
                event.suppression_status == "keeper",
                conversation.id == actor.canonical_conversation_id,
                conversation.space_id == actor.space_id,
                binding.space_id == actor.space_id,
                binding.platform == actor.platform,
                binding.status == "active",
            )
        )
    ).one_or_none()
    if row is None:
        raise fail(ProblemCode.PRECONDITION_FAILED)
    return row[0], row[1]


async def _member(
    session: AsyncSession, binding: SpaceBindingModel, account_id: str
) -> AccountSpaceProfileModel:
    profile, account, assignment = AccountSpaceProfileModel, AccountModel, AccountAssignmentModel
    member = await session.scalar(
        select(profile)
        .join(account, account.id == profile.account_id)
        .where(
            profile.space_binding_id == binding.id,
            profile.account_id == account_id,
            account.platform == binding.platform,
            ~exists().where(
                assignment.account_id == account.id,
                assignment.kind == "yuki",
                assignment.status != "ended",
            ),
        )
    )
    if member is None:
        raise fail(ProblemCode.NOT_FOUND)
    return member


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

    async def bot_mark(
        self, principal: ControlPrincipal, actor: AdminActor, argument: str, *, marked: bool | None
    ) -> dict[str, Any]:
        """Select before writing. A known account need not belong to a Person."""
        database = self.executor.database
        capability = "control.group.mutate"
        async with database.read_session() as reader:
            await authorize_current(database, principal, capability, session=reader)
            event, binding = await _group_source(reader, principal, actor)
            account_id = _bot_account(event, argument)
            member = await _member(reader, binding, account_id)
            scope = {
                "space_id": binding.space_id,
                "binding_id": binding.id,
                "account_id": account_id,
            }
            if marked is None:
                return {**scope, "bot_marked": member.bot_marked, "revision": member.bot_revision}

        async def original_revision() -> int:
            return member.bot_revision

        command = await self.executor.prepare_chat_command(
            principal,
            actor,
            payload={**scope, "event_id": event.id, "bot_marked": marked},
            revision=original_revision,
        )
        target = f"{binding.id}:{account_id}"

        async def mutate(session: AsyncSession) -> CommandSuccess:
            current, source = await _group_source(session, principal, actor)
            if source.id != binding.id or (
                not argument and current.segments_json != event.segments_json
            ):
                raise fail(ProblemCode.PRECONDITION_FAILED)
            profile = await _member(session, source, account_id)
            revision(profile.bot_revision, command.expected_revision)
            before = profile.bot_marked
            if before != marked:
                profile.bot_marked = marked
                profile.bot_revision += 1
            state: dict[str, JsonValue] = {
                "resource": target,
                "revision": profile.bot_revision,
                "changed": before != marked,
                "change": {
                    **scope,
                    "event_id": event.id,
                    "key": f"群账号机器人标记 {target}",
                    "before": before,
                    "after": marked,
                },
            }
            return CommandSuccess(target, profile.bot_revision, "group", target, {}, state, state)

        result = await self.executor.database_command(
            principal, command, CommandOperation.GROUP_BOT_MUTATE.value, capability, target, mutate
        )
        modified = result.effective_state["changed"]
        change: Any = result.effective_state["change"]
        return {
            **scope,
            "before": change["before"],
            "bot_marked": change["after"],
            "revision": result.revision,
            "audit_id": result.audit_id,
            "status": "applied" if modified else "unchanged",
            "changed": modified,
        }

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
