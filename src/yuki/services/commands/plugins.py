"""Plugin commands over shared application operations."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from yuki.admin.operations.base import authorize_current
from yuki.admin.queries import plugin_view
from yuki.persistence.unit_of_work import state_revision
from yuki.plugin_host.db_models import PluginNotificationOutboxModel as Outbox
from yuki.plugin_host.manager import PluginManagementRejected
from yuki.services.commands.catalog import CommandRefused, UsageProblem
from yuki.services.commands.results import PAGE, Caller, changed, result_view
from yuki_plugin_sdk.observation import PluginObservationRequest

if TYPE_CHECKING:
    from yuki.admin.operations import AdminOperations
    from yuki.admin.queries import AdminQueries


class PluginAdminCommands:
    def __init__(self, operations: AdminOperations, queries: AdminQueries) -> None:
        self.operations, self.queries = operations, queries

    async def run(self, caller: Caller, action: str, argument: str) -> Any:
        queries = self.queries
        if action == "list":
            return {"plugins": [plugin_view(row) for row in await queries.plugins.list()]}
        plugin, _, value = argument.partition(" ")
        value = value.strip()
        if action != "discover" and not plugin:
            raise UsageProblem("缺少插件 ID。")
        if action == "show":
            return await queries.plugin_state(plugin)
        principal = caller.person
        if action in {"outbox", "observe"}:
            await authorize_current(
                self.operations.executor.database, principal, "control.plugin.config.content.read"
            )
            if action == "outbox":
                return await self._outbox(plugin, value)
            try:
                return await queries.plugins.observe(
                    plugin, PluginObservationRequest(cursor=value or None, limit=10)
                )
            except (PluginManagementRejected, TimeoutError) as exc:
                raise CommandRefused(
                    "operation_unavailable", "这个插件暂时没有可用的运行记录。"
                ) from exc
        if action == "retry":
            return await self._retry(caller, argument)
        if action == "configuration":
            return await queries.plugin_config(principal, plugin, "global", None)
        if action == "configure":
            return await self._configure(caller, plugin, value)
        return await self._action(caller, action, plugin, value)

    async def _action(self, caller: Caller, action: str, plugin: str, value: str) -> Any:
        before: dict[str, Any] = {}
        queries, principal = self.queries, caller.person
        permissions = value.split() if action == "approve" else []
        if action == "approve" and not permissions:
            raise UsageProblem("缺少要批准的权限。")
        target = "yuki" if action == "discover" else plugin
        payload: dict[str, Any] = {"resource_id": target, "action": action}
        if action == "approve":
            payload["spec"] = {"permissions": permissions}

        async def revision() -> int:
            if action == "discover":
                return 0
            before.update(await queries.plugin(principal, plugin))
            return int(before["revision"])

        command = await self.operations.executor.prepare_chat_command(
            principal, caller.actor, payload=payload, revision=revision
        )
        result = await self.operations.plugin.plugin_action(
            principal, target, action, command, permissions
        )
        if action == "discover":
            return result_view(result)
        if action == "approve":
            change = changed(
                f"{plugin} 的权限",
                before.get("approved_permissions"),
                permissions,
                undo=f"{caller.prefix}plugin approve {plugin} <原来的权限>",
            )
        else:
            back = "disable" if action == "enable" else "enable"
            change = changed(
                plugin,
                before.get("status"),
                "启用" if action == "enable" else "停用",
                undo=f"{caller.prefix}plugin {back} {plugin}",
            )
        return result_view(result, change)

    async def _outbox(self, plugin: str, cursor: str) -> dict[str, Any]:
        if cursor and not cursor.isdecimal():
            raise UsageProblem()
        query = select(
            Outbox.id,
            Outbox.status,
            Outbox.attempts,
            Outbox.max_attempts,
            Outbox.last_error_category,
        ).where(Outbox.plugin_id == plugin, Outbox.status.in_(("failed", "uncertain")))
        if cursor:
            query = query.where(Outbox.id < int(cursor))
        async with self.operations.executor.database.read_session() as reader:
            rows = await reader.execute(query.order_by(Outbox.id.desc()).limit(PAGE + 1))
            items = [dict(row) for row in rows.mappings()]
        return {
            "items": items[:PAGE],
            "next_cursor": items[PAGE - 1]["id"] if len(items) > PAGE else None,
        }

    async def _retry(self, caller: Caller, argument: str) -> Any:
        if not argument.isdecimal():
            raise UsageProblem()
        identity = int(argument)

        async def revision() -> int:
            async with self.operations.executor.database.read_session() as reader:
                updated = await reader.scalar(
                    select(Outbox.updated_at).where(Outbox.id == identity)
                )
                if updated is None:
                    raise CommandRefused("not_found", "没有找到这个通知分段。")
                return state_revision(updated)

        command = await self.operations.executor.prepare_chat_command(
            caller.person,
            caller.actor,
            payload={"resource_id": str(identity), "action": "retry"},
            revision=revision,
        )
        return result_view(
            await self.operations.plugin.retry_outbox(caller.person, identity, command),
            changed(
                f"插件通知 {identity}",
                "发送失败",
                "已重新排队",
                effective="等待发送回执",
                undo="消息送达后不能通过重试撤回",
            ),
        )

    async def _configure(self, caller: Caller, plugin: str, value: str) -> Any:
        queries, principal = self.queries, caller.person
        before: dict[str, Any] = {}
        try:
            values = json.loads(value)
        except ValueError:
            raise UsageProblem("新配置要写成 JSON。") from None
        spec = {"scope_type": "global", "owner_id": None, "values": values}

        async def config_revision() -> int:
            before.update(await queries.plugin_config(principal, plugin, "global", None))
            return int(before["revision"])

        command = await self.operations.executor.prepare_chat_command(
            principal,
            caller.actor,
            payload={"resource_id": plugin, "action": "save", "spec": spec},
            revision=config_revision,
        )
        return result_view(
            await self.operations.plugin.configure_plugin(principal, plugin, command, spec),
            changed(
                f"{plugin} 的配置",
                before.get("values"),
                values,
                undo=f"{caller.prefix}plugin configure {plugin} <原来的 JSON>",
            ),
        )
