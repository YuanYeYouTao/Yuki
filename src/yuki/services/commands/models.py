"""Chat model commands: what answers now, switching it safely, and aggregated usage."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from yuki.admin.authority.commands import ControlResult
from yuki.admin.operations.models import CHAT_ROUTE, ChatRoute, chat_route
from yuki.config import Settings
from yuki.domain.messages import ChatTool
from yuki.model_runtime.health import model_fallback_facts
from yuki.model_runtime.models import ModelCapability, ModelTask
from yuki.model_runtime.profiles import ModelProfileCatalog, fallback_problem
from yuki.model_runtime.repository import ModelInvocationRepository
from yuki.services.commands.catalog import CommandRefused, UsageProblem, near
from yuki.services.commands.results import Caller

if TYPE_CHECKING:
    from yuki.admin.operations.models import ModelOperations
    from yuki.model_runtime.executor import TaskModelExecutor


class ModelCommands:
    def __init__(
        self,
        settings: Settings,
        invocations: ModelInvocationRepository,
        operations: ModelOperations,
        executor: TaskModelExecutor,
        tools: Callable[[], Awaitable[tuple[ChatTool, ...]]],
    ) -> None:
        self._settings = settings
        self._model_invocations = invocations
        self._operations, self._executor, self._tools = operations, executor, tools

    async def run(self, caller: Caller, action: str, argument: str) -> Any:
        if action == "show":
            return await self.show()
        if action == "stats":
            return await self.stats(errors=caller.superuser)
        if action == "rollback":
            return await self._rollback(caller)
        names = argument.split()
        if not names or (action != "fallback" and len(names) > 1):
            raise UsageProblem("" if names else "缺少模型配置名。")
        if action == "test":
            catalog = await self._saved()
            self._chat_profile(catalog, names[0])
            reason = await self._operations.check_chat(caller.person, names[0], self._tools)
            if reason is not None:
                raise CommandRefused("model_test_failed", f"{names[0]} 试连失败：{reason}。")
            return f"{names[0]} 可用：带全部工具的请求得到了正常回答。没有修改任何配置。"
        if action == "use":
            return await self._use(caller, names[0])
        return await self._fallback(caller, () if names == ["none"] else tuple(names))

    async def show(self) -> dict[str, Any]:
        """The running configuration; names and order only, never addresses or keys."""
        catalog = self._executor.router.catalog
        route = catalog.routes[ModelTask.CHAT_AGENT]
        fact = (await model_fallback_facts(self._executor, self._model_invocations)).get(
            f"model_fallback:{CHAT_ROUTE}"
        )
        return {
            "main": {"profile": route.profile_id, "model": self._model(catalog, route.profile_id)},
            "fallbacks": list(route.fallback_profile_ids),
            # The profile of the latest success, only when it was not the main one.
            "answering_now": fact["state"] if fact and fact["healthy"] is False else None,
            "profiles": [
                {
                    "profile": name,
                    "model": profile.model,
                    "can_chat": ModelCapability.TOOLS in profile.capabilities,
                }
                for name, profile in sorted(catalog.profiles.items())
            ],
            "other_uses": {
                task.value: item.profile_id
                for task, item in catalog.routes.items()
                if task is not ModelTask.CHAT_AGENT and item.profile_id != route.profile_id
            },
        }

    @staticmethod
    def _model(catalog: ModelProfileCatalog, name: str) -> str:
        return catalog.profiles[name].model

    async def _saved(self) -> ModelProfileCatalog:
        """The saved file is what a switch edits; a running process may lag behind it."""
        return await self._operations.files.saved_catalog()

    @staticmethod
    def _chat_profile(catalog: ModelProfileCatalog, name: str) -> None:
        profile = catalog.profiles.get(name)
        if profile is None:
            names = tuple(sorted(catalog.profiles))
            shown = "、".join((near(name, names) or names)[:20])
            raise UsageProblem(f"没有“{name[:60]}”这个模型配置。已配置：{shown}。")
        missing = catalog.routes[ModelTask.CHAT_AGENT].required_capabilities.difference(
            profile.capabilities
        )
        if missing:
            raise CommandRefused(
                "model_without_tools",
                f"{name} 没有声明工具能力，不能用来聊天。没有修改。",
            )

    def _split(
        self, catalog: ModelProfileCatalog, main: str, wanted: tuple[str, ...]
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Fallbacks that can follow the main model, and why the others cannot."""
        required = catalog.routes[ModelTask.CHAT_AGENT].required_capabilities
        kept: list[str] = []
        refused: list[str] = []
        for name in wanted:
            problem = fallback_problem(catalog.profiles[main], catalog.profiles[name], required)
            if problem is None:
                kept.append(name)
            elif problem == "protocol":
                refused.append(f"{name} 用 chat_completions 协议，接不上 {main} 的对话，不能兜底")
            else:
                refused.append(f"{name} 缺少 {problem}，不能兜底")
        return tuple(kept), tuple(refused)

    async def _use(self, caller: Caller, name: str) -> str:
        catalog = await self._saved()
        self._chat_profile(catalog, name)
        seen: list[ChatRoute] = []

        async def revision() -> int:
            current = await self._operations.files.read()
            seen.append(chat_route(current["document"]))
            return int(current["revision"])

        command = await self._operations.executor.prepare_chat_command(
            caller.person,
            caller.actor,
            payload={"action": "use", "profile": name},
            revision=revision,
        )
        # A redelivered call reads nothing here: its receipt already holds the outcome.
        route = ChatRoute(name, ())
        refused: tuple[str, ...] = ()
        if seen:
            if seen[0].profile == name:
                return f"{name} 已经是主模型，没有修改。"
            order = (seen[0].profile, *(item for item in seen[0].fallbacks if item != name))
            kept, refused = self._split(catalog, name, order)
            route = ChatRoute(name, kept)
        result = await self._operations.set_chat_route(
            caller.person, command, route, check=(name,), tools=self._tools
        )
        return self._changed(caller, result, refused)

    async def _fallback(self, caller: Caller, names: tuple[str, ...]) -> str:
        catalog = await self._saved()
        main = catalog.routes[ModelTask.CHAT_AGENT].profile_id
        for name in names:
            self._chat_profile(catalog, name)
        if main in names:
            raise UsageProblem(f"{main} 是主模型，不能同时当兜底。")
        if len(set(names)) != len(names):
            raise UsageProblem("同一个模型写了两次。")
        _, refused = self._split(catalog, main, names)
        if refused:
            raise CommandRefused("fallback_incompatible", "；".join(refused) + "。没有修改。")
        known = catalog.routes[ModelTask.CHAT_AGENT].fallback_profile_ids

        async def revision() -> int:
            return int((await self._operations.files.read())["revision"])

        command = await self._operations.executor.prepare_chat_command(
            caller.person,
            caller.actor,
            payload={"action": "fallback", "profiles": list(names)},
            revision=revision,
        )
        result = await self._operations.set_chat_route(
            caller.person,
            command,
            ChatRoute(main, names),
            check=tuple(name for name in names if name not in known),
            tools=self._tools,
        )
        return self._changed(caller, result, ())

    async def _rollback(self, caller: Caller) -> str:
        """Back to the route before the latest change; the last resort asks no model."""
        previous = await self._operations.previous_chat_route()
        if previous is None:
            raise CommandRefused("nothing_to_roll_back", "还没有用命令切换过模型，没有可撤回的。")

        async def revision() -> int:
            return int((await self._operations.files.read())["revision"])

        command = await self._operations.executor.prepare_chat_command(
            caller.person, caller.actor, payload={"action": "rollback"}, revision=revision
        )
        result = await self._operations.set_chat_route(
            caller.person, command, previous, check=(), tools=self._tools
        )
        return self._changed(caller, result, ())

    @staticmethod
    def _changed(caller: Caller, result: ControlResult, refused: tuple[str, ...]) -> str:
        if not result.success:
            operation = result.operation.operation_id if result.operation is not None else ""
            raise CommandRefused(
                "operation_unconfirmed",
                f"切换结果尚未确认；查询 {caller.prefix}operation {operation}。",
            )
        change: Any = result.effective_state["change"]
        before, after = change["before"], change["after"]
        order = "、".join(after["fallbacks"]) or "无"
        lines = [f"主模型：{before['profile']} → {after['profile']}"]
        if before["profile"] == after["profile"]:
            lines = [f"主模型：{after['profile']}（没变）"]
            lines.append(f"兜底：{'、'.join(before['fallbacks']) or '无'} → {order}")
        else:
            lines.append(f"兜底：{order}")
        if refused:
            lines.append("；".join(refused) + "。")
        if not after["fallbacks"]:
            lines.append("现在没有兜底，主模型出错时无法回答。用 model fallback 加一个。")
        lines.append(
            "新对话立即生效，正在进行的任务继续用原来的模型。"
            if result.effective_state["status"] == "applied"
            else "已保存，需要重启 Bot 后生效。"
        )
        lines.append(f"撤回：{caller.prefix}model rollback")
        return "\n".join(lines)

    async def stats(self, *, errors: bool = True) -> str:
        stats, by_task, by_profile = await self._model_invocations.stats_summary()
        lines = [
            f"模型调用：{stats.invocations} 次（成功 {stats.successes}，失败 {stats.failures}）",
            f"Token：输入 {stats.prompt_tokens}，输出 {stats.completion_tokens}，"
            f"缓存命中 {stats.cached_prompt_tokens}，合计 {stats.total_tokens}；"
            f"缺少 usage {stats.unknown_usage} 次",
            f"平均延迟：{stats.average_latency_seconds:.3f} 秒",
            "按任务：",
        ]
        lines.extend(
            f"- {task}: {item.invocations} 次 / {item.total_tokens} Token"
            for task, item in sorted(by_task.items(), key=lambda pair: pair[0])
        )
        lines.append("按档案：")
        lines.extend(
            f"- {profile_id}: {item.invocations} 次 / {item.total_tokens} Token"
            for profile_id, item in sorted(by_profile.items())
        )
        if not errors:
            return "\n".join(lines)
        recent_errors = await self._model_invocations.recent_errors(
            limit=self._settings.model_stats_recent_error_limit
        )
        lines.append("最近错误：")
        lines.extend(
            f"- {item.created_at.isoformat()} {item.task}/{item.profile_id}: {item.error_category}"
            for item in recent_errors
        )
        if not recent_errors:
            lines.append("- 无")
        return "\n".join(lines)
