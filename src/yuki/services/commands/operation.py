"""Only a live domain operation can be changed. A control receipt is immutable."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from yuki.admin.authority.command_types import CommandOperation
from yuki.admin.operations.base import CommandExecutor
from yuki.memory.dream.repository import DreamRepository
from yuki.persistence.command_receipts import CommandSuccess
from yuki.persistence.unit_of_work import state_revision
from yuki.services.commands.family import CommandRefused
from yuki.services.commands.results import Caller, changed


async def change_operation(
    executor: CommandExecutor, caller: Caller, action: str, identity: str
) -> str:
    kind, _, public_id = identity.partition(":")
    if kind != "dream":
        raise CommandRefused(
            "receipt_only", "管理回执只记录原结果。请查原操作的状态，不能凭回执重放或取消。"
        )
    repo = DreamRepository(executor.database)

    async def revision() -> int:
        run = await repo.get_run(public_id)
        if run is None:
            raise CommandRefused("not_found", "找不到这项整理任务。")
        return state_revision(run.updated_at)

    async def write(session: AsyncSession) -> CommandSuccess:
        run = await repo.get_run(public_id, session=session)
        if run is None:
            raise CommandRefused("not_found", "找不到这项整理任务。")
        if action == "cancel":
            if not await repo.cancel(public_id, session=session):
                raise CommandRefused("not_running", "当前状态不能取消。")
            undo = f"memory dream resume {public_id}"
        else:
            if not await repo.retry_failed(public_id, session=session):
                raise CommandRefused("no_failed_clusters", "没有可重试的失败组。")
            if not await repo.start_run(public_id, session=session):
                raise CommandRefused("not_started", "当前无法重试，原任务未改动。")
            undo = f"operation cancel {identity}"
        after = await repo.get_run(public_id, session=session)
        assert after is not None
        rev = state_revision(after.updated_at)
        state: dict[str, Any] = {
            "resource": identity,
            "revision": rev,
            "status": after.status.value,
            "change": changed("Dream", run.status.value, after.status.value, undo=undo),
        }
        return CommandSuccess(identity, rev, "operation", identity, {}, state, state)

    capability = f"control.operation.{action}"
    command = await executor.prepare_chat_command(
        caller.person, caller.actor, payload={"action": action, "id": identity}, revision=revision
    )
    result = await executor.database_command(
        caller.person, command, CommandOperation.DREAM_OPERATION.value, capability, identity, write
    )
    facts: Any = result.effective_state["change"]
    return (
        f"Dream {public_id}：{facts['from']} → {facts['to']}，已立即生效。"
        f"撤回：{caller.prefix}{facts['undo']}。已完成的组保持原结果。"
    )
