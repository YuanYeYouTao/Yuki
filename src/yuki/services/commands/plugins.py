"""Plugin commands over shared application operations."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from yuki.admin.queries import plugin_view
from yuki.services.commands.catalog import UsageProblem
from yuki.services.commands.results import Caller, changed, result_view

if TYPE_CHECKING:
    from yuki.admin.operations import AdminOperations
    from yuki.admin.queries import AdminQueries


class PluginAdminCommands:
    def __init__(self, operations: AdminOperations, queries: AdminQueries) -> None:
        self.operations, self.queries = operations, queries

    async def run(self, caller: Caller, action: str, argument: str) -> Any:  # noqa: C901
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
        if action == "configuration":
            return await queries.plugin_config(principal, plugin, "global", None)
        before: dict[str, Any] = {}
        if action == "configure":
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
