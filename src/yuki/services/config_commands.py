"""Commands for reviewed runtime configuration."""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, cast

from yuki.admin.authority.commands import ControlResult
from yuki.admin.config_registry import CATEGORY_NAMES
from yuki.admin.models import (
    AdminActor,
    ConfigApplyMode,
    ConfigScopeType,
    ConfigSpec,
    ConfigValue,
)
from yuki.domain.identity import PersonId
from yuki.services.commands.catalog import CommandRefused, UsageProblem, near
from yuki.services.commands.results import Caller, others_refused

if TYPE_CHECKING:
    from yuki.admin.config_service import RuntimeConfigService
    from yuki.admin.operations import AdminOperations

APPLIES = {
    ConfigApplyMode.HOT: "修改后立即生效",
    ConfigApplyMode.FUTURE_ONLY: "修改后只影响之后新建的记录或任务",
    ConfigApplyMode.RESTART_REQUIRED: "修改后需要重启 Bot 才生效",
    ConfigApplyMode.IMMUTABLE: "不能在运行中修改，只在部署配置里改",
    ConfigApplyMode.SECRET: "不能在聊天里读取或修改，只在部署配置里改",
}
SCOPES = {
    ConfigScopeType.GLOBAL: "全局",
    ConfigScopeType.GROUP: "群",
    ConfigScopeType.USER: "个人",
}


def shown(value: ConfigValue) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return "默认" if value is None else str(value) or "空"


class ConfigCommandHandler:
    """Render configuration commands using the shared runtime service."""

    def __init__(
        self,
        *,
        runtime_config: RuntimeConfigService,
        operations: AdminOperations,
    ) -> None:
        self._operations = operations
        self._runtime_config = runtime_config
        self.registry = runtime_config.registry

    async def run(self, caller: Caller, action: str, argument: str) -> str:
        if action == "list":
            return await self._list(argument)
        if action == "search":
            return self._search(argument)
        if action == "history":
            return await self._history(argument)
        if action == "rollback":
            return await self._rollback(caller, argument)
        parts = argument.split()
        if not parts or (action == "set" and len(parts) < 2):
            raise UsageProblem()
        spec = self._spec(parts.pop(0))
        value = parts.pop(0) if action == "set" else None
        scope = self._scope(parts, caller.actor)
        if action == "get":
            if scope[0] == "user" and not caller.superuser and scope[1] != caller.actor.person_id:
                raise others_refused()
            return await self._get(spec, scope)
        return await self._change(caller, spec, value, scope)

    def _spec(self, key: str) -> ConfigSpec:
        spec = self.registry.maybe_get(key)
        if spec is not None:
            return spec
        close = near(key, self.registry.keys)
        raise UsageProblem(
            f"没有“{key[:60]}”这一项。"
            + (f"最接近的是：{'、'.join(close)}。" if close else "用 config search <词> 找。")
        )

    async def _list(self, category: str) -> str:
        if not category:
            counts: dict[str, int] = {}
            for spec in self.registry.list():
                counts[spec.category] = counts.get(spec.category, 0) + 1
            return "\n".join(
                (
                    *(
                        f"{name}：{CATEGORY_NAMES[name]}，{counts[name]} 项"
                        for name in sorted(counts)
                    ),
                    "config list <类别>：看该类别的配置项。config search <词>：按名称和说明找。",
                )
            )
        specs = self.registry.list(category)
        if not specs:
            close = near(category.casefold(), tuple(CATEGORY_NAMES))
            raise UsageProblem(
                f"没有“{category[:40]}”这个类别。"
                + (f"最接近的是：{'、'.join(close)}。" if close else "用 config list 看全部类别。")
            )
        return "\n".join(
            (*(await self._lines(specs)), "config get <配置名>：看说明、可选值和生效方式。")
        )

    async def _lines(self, specs: tuple[ConfigSpec, ...]) -> tuple[str, ...]:
        found = await self._runtime_config.inspect_configs(tuple(spec.key for spec in specs))
        return tuple(
            f"{spec.key}（{spec.display_name}）= "
            + (
                shown(item.effective.value)
                if item.effective.configured is None
                else ("已配置" if item.effective.configured else "未配置")
            )
            for spec, item in zip(specs, found, strict=True)
        )

    def _search(self, argument: str) -> str:
        words = argument.casefold().split()
        if not words:
            raise UsageProblem()

        def named(spec: ConfigSpec) -> str:
            return " ".join((spec.key, spec.display_name, *spec.aliases)).casefold()

        hits = [
            spec
            for spec in self.registry.list()
            if all(word in f"{named(spec)} {spec.description.casefold()}" for word in words)
        ]
        hits.sort(key=lambda spec: not all(word in named(spec) for word in words))
        if not hits:
            return f"没有名称或说明含“{argument[:40]}”的配置项。用 config list 看全部类别。"
        page = hits[:20]
        rest = len(hits) - len(page)
        return "\n".join(
            (
                *(f"{spec.key}：{spec.display_name}" for spec in page),
                *((f"还有 {rest} 项，多写几个字缩小范围。",) if rest else ()),
                "config get <配置名>：看说明和当前值。",
            )
        )

    async def _get(self, spec: ConfigSpec, scope: tuple[str, str]) -> str:
        scope_type, scope_id = scope
        value = await self._runtime_config.get_effective(
            spec.key,
            user_id=scope_id if scope_type == "user" else None,
            group_id=scope_id if scope_type == "group" else None,
        )
        if value.configured is not None:
            current = "已配置" if value.configured else "未配置"
        else:
            current = shown(value.value)
        choices = (
            "、".join(spec.choices)
            if spec.choices
            else {"boolean": "true、false", "integer": "整数", "number": "数字"}.get(
                spec.value_type, "文字"
            )
        )
        scopes = "、".join(SCOPES[item] for item in spec.allowed_scopes)
        return "\n".join(
            (
                f"{spec.key} = {current}",
                f"{spec.display_name}：{spec.description}",
                f"来源：{value.source}",
                f"可选值：{choices}；范围：{scopes}",
                APPLIES[spec.apply_mode] + "。",
            )
        )

    async def _change(
        self, caller: Caller, spec: ConfigSpec, value: str | None, scope: tuple[str, str]
    ) -> str:
        scope_type, scope_id = scope
        if spec.apply_mode is ConfigApplyMode.SECRET:
            raise CommandRefused(
                "secret_protected", f"{spec.key} 是密钥，{APPLIES[spec.apply_mode]}。"
            )
        if not spec.mutable:
            raise CommandRefused("not_changeable", f"{spec.key} {APPLIES[spec.apply_mode]}。")
        if value is not None:
            try:
                self.registry.convert(spec, value)
            except ValueError as exc:
                raise UsageProblem(f"{spec.key} 的值{exc}。") from None
        if scope_type not in {item.value for item in spec.allowed_scopes}:
            raise UsageProblem(
                f"{spec.key} 只能按{'、'.join(SCOPES[item] for item in spec.allowed_scopes)}设置。"
            )
        principal = caller.person
        payload = {
            "action": "unset" if value is None else "set",
            "key": spec.key,
            **({} if value is None else {"value": value}),
            "scope_type": scope_type,
            "scope_id": scope_id,
        }

        async def revision() -> int:
            return await self._operations.config.revision(
                principal, spec.key, scope_type=scope_type, scope_id=scope_id
            )

        command = await self._operations.executor.prepare_chat_command(
            principal, caller.actor, payload=payload, revision=revision
        )
        if value is None:
            result = await self._operations.config.unset(
                principal,
                command,
                actor=caller.actor,
                key=spec.key,
                scope_type=scope_type,
                scope_id=scope_id,
            )
        else:
            result = await self._operations.config.set(
                principal,
                command,
                actor=caller.actor,
                key=spec.key,
                value=value,
                scope_type=scope_type,
                scope_id=scope_id,
            )
        return self._render_change(caller, result)

    async def _history(self, argument: str) -> str:
        rows = await self._runtime_config.history(
            key=self._spec(argument).key if argument else None, limit=20
        )
        if not rows:
            return "暂无配置修改记录。"

        def value(state: object) -> str:
            return shown(cast(dict[str, ConfigValue], state)["value"])

        return "\n".join(
            f"{row.id}. {row.created_at:%Y-%m-%d %H:%M} {row.target_id}："
            f"{value(row.before)} → {value(row.after)}"
            + (
                ""
                if row.target_type == "config.global"
                else f"（{SCOPES[ConfigScopeType(row.target_type[7:])]}）"
            )
            for row in rows
        )

    async def _rollback(self, caller: Caller, argument: str) -> str:
        if not argument.isdigit():
            raise UsageProblem("" if not argument else "变更编号是数字。")
        principal, change_id = caller.person, int(argument)

        async def revision() -> int:
            return await self._operations.config.rollback_revision(principal, change_id)

        command = await self._operations.executor.prepare_chat_command(
            principal,
            caller.actor,
            payload={"action": "rollback", "change_id": change_id},
            revision=revision,
        )
        result = await self._operations.config.rollback(
            principal, command, actor=caller.actor, change_id=change_id
        )
        return self._render_change(caller, result)

    @staticmethod
    def _scope(parts: list[str], actor: AdminActor) -> tuple[str, str]:
        if not parts:
            return "global", ""
        if len(parts) == 2 and parts[0].casefold() == "group":
            if parts[1].casefold() != "current":
                raise UsageProblem("群范围只接受 group current。")
            if actor.space_id is None:
                raise UsageProblem("当前消息不在群聊中。")
            return "group", actor.space_id
        if len(parts) == 2 and parts[0].casefold() == "user":
            try:
                return "user", PersonId.parse(parts[1]).text
            except (TypeError, ValueError):
                raise UsageProblem("目标 Person ID 格式错误。") from None
        raise UsageProblem("范围只能写 group current 或 user <Person ID>。")

    @staticmethod
    def _render_change(caller: Caller, result: ControlResult) -> str:
        if not result.success:
            operation = result.operation.operation_id if result.operation is not None else ""
            raise CommandRefused(
                "operation_unconfirmed",
                f"配置结果尚未确认；查询 {caller.prefix}operation {operation}。",
            )
        change = result.effective_state["change"]
        assert isinstance(change, Mapping)
        apply_mode = change["apply_mode"]
        suffix = (
            "，需要重启 Bot 后生效"
            if apply_mode == ConfigApplyMode.RESTART_REQUIRED and change["pending_restart"]
            else (
                "，只影响之后新建的记录或任务"
                if apply_mode == ConfigApplyMode.FUTURE_ONLY
                else (
                    "，有效值未变化，无需重启"
                    if apply_mode == ConfigApplyMode.RESTART_REQUIRED
                    else "，已立即生效"
                )
            )
        )
        before, after = (cast(ConfigValue, change[name]) for name in ("before", "after"))
        return (
            f"配置 {change['key']} 已处理：{shown(before)} → {shown(after)}{suffix}。"
            f"变更编号：{change['change_id']}。"
            f"撤回：{caller.prefix}config rollback {change['change_id']}"
        )
