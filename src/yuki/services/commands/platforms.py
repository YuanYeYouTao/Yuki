"""Public connection facts and secret-free edits of an existing platform setup."""

from __future__ import annotations

from typing import Any

from yuki.admin.operations.platforms import PlatformOperations
from yuki.admin.platform_files import PLATFORM_SCHEMAS
from yuki.gateway.health import platform_health
from yuki.services.commands.family import CommandRefused, UsageProblem
from yuki.services.commands.results import Caller, changed, result_view


class PlatformCommands:
    def __init__(self, operations: PlatformOperations) -> None:
        self._operations = operations

    async def run(self, caller: Caller, action: str, argument: str) -> Any:
        ops = self._operations
        if action == "list":
            health = await platform_health(
                ops.database, ops.providers, ops.registry, ops.gateways.health_sources
            )
            return {
                "platforms": {
                    name: {**item.summary(), "connected": item.connected}
                    for name, item in health.items()
                }
            }
        name, _, arguments = argument.partition(" ")
        if name not in PLATFORM_SCHEMAS:
            raise UsageProblem("没有可修改的接入。可选：" + "、".join(PLATFORM_SCHEMAS))
        if action != "set" and arguments:
            raise UsageProblem()
        snapshot = await ops.read(caller.person)
        config = snapshot["platforms"][name]
        if action == "show":
            return {
                field: config[field]
                for field in ("enabled", "settings", "configured", "apply_mode")
            }
        enabled = config["enabled"]
        settings: dict[str, str | bool] = {}
        if action == "set":
            key, _, raw = arguments.partition(" ")
            fields, secrets = PLATFORM_SCHEMAS[name]
            if key in secrets:
                raise CommandRefused("secret", "密钥只能通过桌面端设置。")
            if key not in fields or not raw:
                raise UsageProblem("请先用 platform show 查看可改的字段。")
            if fields[key] is bool and raw not in {"true", "false"}:
                raise UsageProblem("开关写 true 或 false。")
            before = config["settings"][key]
            after = settings[key] = raw if fields[key] is str else raw == "true"
            old = str(before).lower() if isinstance(before, bool) else before
            undo = f"{caller.prefix}platform set {name} {key} {old}"
        else:
            key = "enabled"
            before, enabled = enabled, action == "enable"
            after = enabled
            undo = f"{caller.prefix}platform {'enable' if before else 'disable'} {name}"

        async def revision() -> int:
            return int(snapshot["revision"])

        command = await ops.executor.prepare_chat_command(
            caller.person,
            caller.actor,
            payload={"platform": name, "action": action, "settings": settings},
            revision=revision,
        )
        result = await ops.apply(
            caller.person,
            command,
            {
                "platform": name,
                "enabled": enabled,
                "settings": settings,
                "secrets": {},
            },
        )
        effective = (
            "已立即生效" if result.effective_state.get("status") == "applied" else "重启后生效"
        )
        return result_view(
            result, changed(f"{name} {key}", before, after, undo=undo, effective=effective)
        )
