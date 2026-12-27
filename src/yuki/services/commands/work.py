"""Work commands over shared application operations."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from yuki.runtime.work_schema_v1 import WORK_STATES
from yuki.services.commands.catalog import UsageProblem
from yuki.services.commands.results import PAGE, Caller, changed, result_view

if TYPE_CHECKING:
    from yuki.admin.operations import AdminOperations
    from yuki.admin.queries import AdminQueries


class WorkAdminCommands:
    def __init__(self, operations: AdminOperations, queries: AdminQueries) -> None:
        self.operations, self.queries = operations, queries

    async def run(self, caller: Caller, action: str, argument: str) -> Any:
        principal, queries = caller.person, self.queries
        if action == "list":
            state, _, after = argument.partition(" ")
            if state not in {"", "all", *WORK_STATES}:
                raise UsageProblem(f"没有“{state[:40]}”这个状态。")
            return await queries.works(
                principal,
                state=None if state in {"", "all"} else state,
                after=after,
                limit=PAGE,
                person_id=None if caller.superuser else principal.principal_id.text,
            )
        if not argument:
            raise UsageProblem("缺少任务 ID。")
        if action == "show":
            return await queries.work(principal, argument)
        before: dict[str, Any] = {}

        async def revision() -> int:
            before.update(await queries.work(principal, argument))
            return int(before["revision"])

        command = await self.operations.executor.prepare_chat_command(
            principal,
            caller.actor,
            payload={"resource_id": argument, "action": action},
            revision=revision,
        )
        result = await self.operations.work.work_action(principal, argument, action, command)
        return result_view(
            result,
            changed(
                "任务",
                before.get("state"),
                result.effective_state.get("status") if result.effective_state else None,
                undo="不能撤回" if action == "cancel" else f"{caller.prefix}work cancel {argument}",
            ),
        )
