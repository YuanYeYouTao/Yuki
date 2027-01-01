"""Chat model commands: what answers now, switching it safely, and aggregated usage."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any, cast

from yuki.admin.authority.commands import ControlResult
from yuki.admin.operations.model_profiles import ProfileEdit, deletable, thinking_parameters
from yuki.admin.operations.models import CHAT_ROUTE, ChatRoute
from yuki.config import Settings
from yuki.domain.messages import ChatTool
from yuki.model_runtime.health import model_fallback_facts
from yuki.model_runtime.models import (
    ModelCapability,
    ModelTask,
)
from yuki.model_runtime.oauth_accounts import USAGE_URL
from yuki.model_runtime.plan_usage import plan_usage
from yuki.model_runtime.profiles import ModelProfileCatalog, fallback_problem
from yuki.model_runtime.repository import ModelInvocationRepository
from yuki.model_runtime.search_routes import search_consumers
from yuki.services.commands.catalog import CommandRefused, UsageProblem, near
from yuki.services.commands.confirmation import Confirmable
from yuki.services.commands.lookup import Entry, entry
from yuki.services.commands.model_auxiliary import auxiliary, profile_search
from yuki.services.commands.model_discovery import discover_models
from yuki.services.commands.model_images import image_status
from yuki.services.commands.model_secrets import key_status
from yuki.services.commands.model_settings import describe, providers, setting
from yuki.services.commands.provider_input import apply_changes, inventory
from yuki.services.commands.results import Caller, changed, result_view

if TYPE_CHECKING:
    from yuki.admin.config_service import RuntimeConfigService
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
        runtime_config: RuntimeConfigService,
    ) -> None:
        self._settings = settings
        self._model_invocations = invocations
        self._operations, self._executor, self._tools = operations, executor, tools
        self._runtime_config = runtime_config

    async def entries(self, caller: Caller) -> list[Entry]:
        """Use the same public names as model show, including after a hot reload."""
        catalog = self._executor.router.catalog
        required = catalog.routes[ModelTask.CHAT_AGENT].required_capabilities
        found = []
        for name, profile in catalog.profiles.items():
            model = catalog.public_model(name)
            actions = []
            if caller.superuser:
                actions.append(f"model inspect {name}")
                if required <= profile.capabilities and caller.actor.trigger_event_id is not None:
                    actions.append(f"model test {name}（带工具试连，可能收费）")
            found.append(
                entry(
                    "setting",
                    name,
                    f"模型 {model}",
                    "model show",
                    ("，".join(actions),),
                    keywords=(model,),
                )
            )
        return found

    async def run(self, caller: Caller, action: str, argument: str) -> Any:
        if action in {"show", "list", "inspect", "options", "image", "plan", "stats", "keys"}:
            return await self._read(caller, action, argument)
        if action == "inventory":
            return await inventory(self._operations, caller, self._settings, self._executor)
        if action == "apply":
            return await apply_changes(self._operations, caller, argument)
        if action in {"search", "connection", "semantic"}:
            return await auxiliary(self._operations, caller, action, argument)
        if action == "provider" and not argument:
            return providers()
        if action == "discover":
            return await discover_models(self._operations, caller, argument)
        if action in {
            "effort",
            "thinking",
            "add",
            "edit",
            "delete",
            "unset",
            "account",
            "rates",
            "bind",
            "provider",
        }:
            return await self._edit(caller, action, argument)
        if action in {"route", "limit"}:
            return await self._configure(caller, action, argument)
        return await self._chat_command(caller, action, argument)

    async def _read(self, caller: Caller, action: str, argument: str) -> Any:
        if action == "keys":
            if argument:
                raise UsageProblem()
            return key_status(await self._operations.files.read())
        if action == "show":
            return await self.show()
        if action == "list":
            return {"profiles": self._profiles(self._executor.router.catalog)}
        if action in {"inspect", "options"}:
            return describe(self._executor.router.catalog, action, argument.strip())
        if action == "image":
            if argument:
                raise UsageProblem()
            return image_status(self._executor)
        if action == "plan":
            return await self._plan(caller)
        return await self.stats(errors=caller.superuser)

    async def _chat_command(self, caller: Caller, action: str, argument: str) -> str:
        if action == "rollback":
            return await self._rollback(caller)
        names = argument.split()
        if not names or (action == "use" and len(names) > 1):
            raise UsageProblem("" if names else "缺少模型配置名。")
        if action == "test":
            return await self._test(caller, tuple(dict.fromkeys(names)))
        if action == "use":
            return await self._use(caller, names[0])
        return await self._fallback(caller, () if names == ["none"] else tuple(names))

    async def _test(self, caller: Caller, names: tuple[str, ...]) -> str:
        async def revision() -> int:
            catalog, version = await self._operations.files.saved_route_snapshot()
            for name in names:
                self._chat_profile(catalog, name)
            return version

        # Keep the original single-target receipt identity.
        target = {"profile": names[0]} if len(names) == 1 else {"profiles": names}
        command = await self._operations.executor.prepare_chat_command(
            caller.person,
            caller.actor,
            payload={"action": "test", **target},
            revision=revision,
        )
        limit = 1
        if len(names) > 1:
            limit = cast(
                int, (await self._runtime_config.get_effective("tooling.max_parallel_calls")).value
            )
        result = await self._operations.test_chat_once(
            caller.person, command, names, self._tools, limit
        )
        if not result.success:
            raise CommandRefused("operation_unconfirmed", "试连结果未知，请先查原操作。")
        failures = cast(Mapping[str, str | None], result.effective_state.get("diagnostics", {}))
        lines = [
            f"{name} 试连失败：{failures[name]}"
            if failures.get(name)
            else f"{name} 可用：带全部工具的请求得到了正常回答。"
            for name in names
        ]
        return "\n".join([*lines, "没有修改任何配置。"])

    async def show(self) -> dict[str, Any]:
        """The running configuration; names and order only, never addresses or keys."""
        catalog = self._executor.router.catalog
        route = catalog.routes[ModelTask.CHAT_AGENT]
        consumers = search_consumers(catalog, self._settings.web)
        main_search = consumers[ModelTask.CHAT_AGENT]
        facts = await model_fallback_facts(self._executor, self._model_invocations)
        fact = facts.get(f"model_fallback:{CHAT_ROUTE}")
        return {
            "main": {"profile": route.profile_id, "model": catalog.public_model(route.profile_id)},
            "fallbacks": list(route.fallback_profile_ids),
            # The profile of the latest success, only when it was not the main one.
            "answering_now": fact["state"] if fact and fact["healthy"] is False else None,
            "latest_success": {
                key.removeprefix("model_fallback:"): item["state"]
                for key, item in facts.items()
                if item["healthy"] is not None
            },
            "profiles": self._profiles(catalog),
            "routes": {task.value: list(item.chain) for task, item in catalog.routes.items()},
            "image_generation": image_status(self._executor),
            "connections": {
                "search_consumers": consumers,
                "search": {
                    "backend": main_search["search"],
                    "mode": main_search["mode"],
                    "profile": main_search["connection"],
                },
                "embedding": catalog.embedding.model
                if catalog.embedding and catalog.embedding.enabled
                else None,
                "vision": catalog.vision.model
                if catalog.vision and catalog.vision.enabled
                else None,
                "asr": catalog.asr.model if catalog.asr and catalog.asr.enabled else None,
            },
        }

    @staticmethod
    def _profiles(catalog: ModelProfileCatalog) -> list[dict[str, Any]]:
        return [
            {
                "profile": name,
                "model": catalog.public_model(name),
                "connection": "subscription" if profile.oauth_account else "api",
                "thinking_enabled": profile.thinking_enabled,
                **thinking_parameters(profile.provider, profile.protocol, profile.wire_options),
                "reasoning_effort": catalog.public_effort(name),
                "protocol": profile.protocol.value,
                "can_chat": ModelCapability.TOOLS in profile.capabilities,
            }
            for name, profile in sorted(catalog.profiles.items())
        ]

    async def _plan(self, caller: Caller) -> dict[str, Any]:
        catalog = self._executor.router.catalog
        accounts = []
        private = caller.superuser and caller.actor.space_id is None
        logins = (
            {
                view.label: view.status
                for view in await self._operations.files.oauth_accounts.views()
            }
            if private
            else {}
        )
        for name in sorted(catalog.oauth_accounts):
            used = await plan_usage(catalog, self._model_invocations, name)
            accounts.append(
                {
                    **(
                        {
                            "account": name,
                            "status": logins.pop(name, "signed_out"),
                            **catalog.oauth_accounts[name].model_dump(
                                mode="json", exclude={"weekly_credit_limit"}
                            ),
                            "profiles": {
                                p.id: p.credit_rates.model_dump() if p.credit_rates else None
                                for p in catalog.profiles.values()
                                if p.oauth_account == name
                            },
                        }
                        if private
                        else {}
                    ),
                    "estimated_credits": used.credits,
                    "limit": used.limit,
                    "unreported": used.unreported_calls,
                    "resets": used.resets_at.isoformat(),
                }
            )
        accounts.extend({"account": label, "status": status} for label, status in logins.items())
        return {
            "accounts": accounts,
            "note": f"按 Yuki 本地记录估算，重置时间为本地统计周期。官方额度见 {USAGE_URL}",
        }

    async def delete_impact(self, caller: Caller, action: str, argument: str) -> Confirmable:
        parts = argument.split()
        if len(parts) != 1:
            raise UsageProblem()
        name = parts[0]
        current = await self._operations.files.read()
        if not current["valid"]:
            raise CommandRefused("invalid_configuration", "当前模型配置有误，未修改。")
        deletable(current["document"], name)
        return Confirmable(
            f"将删除模型配置 {name}，无法撤回。不会删除密钥或退出订阅。",
            f"model delete {name} {current['revision']}",
        )

    async def _edit(self, caller: Caller, action: str, argument: str) -> Any:
        parts = argument.split()
        expected = None
        if action == "delete":
            # Only the confirmed command carries the revision the person reviewed.
            if len(parts) != 2:
                raise UsageProblem()
            expected = int(parts[1])
            edit = ProfileEdit(parts[0], "delete")
        elif action == "add":
            image = len(parts) == 4 and parts[-1] == ModelTask.IMAGE_GENERATION
            if not image and len(parts) != 3:
                raise UsageProblem()
            name, source, model = parts[:3]
            edit = ProfileEdit(name, "model", model, source=source, image=image)
        else:
            edit = setting(action, parts)
        return await self._save_edit(caller, edit, {"action": action, "args": parts}, expected)

    async def undo_profile(self, caller: Caller, number: int, state: dict[str, Any]) -> Any:
        change = state["change"]
        if (
            change["field"] in {"oauth_account", "week", "credit_rates", "provider"}
            or "credit_rates" in change.get("restore", {})
        ) and caller.actor.space_id is not None:
            raise CommandRefused("private_chat_required", "订阅配置请在私聊撤回。")
        remove = change.get("created_account", "")
        if change.get("undo_add"):
            edit = ProfileEdit(change["profile"], "delete", remove_account=remove)
        elif "restore" in change:
            edit = ProfileEdit(
                change["profile"], change["field"], restore=change["restore"], remove_account=remove
            )
        else:
            raise CommandRefused("not_reversible", "已删除的模型配置不能撤回。")
        return await self._save_edit(
            caller, edit, {"action": "undo", "change_id": number}, state["revision"]
        )

    async def _save_edit(
        self, caller: Caller, edit: ProfileEdit, payload: dict[str, Any], expected: int | None
    ) -> Any:
        async def revision() -> int:
            if expected is not None:
                return expected
            return int((await self._operations.files.read())["revision"])

        command = await self._operations.executor.prepare_chat_command(
            caller.person, caller.actor, payload=payload, revision=revision
        )
        result = await self._operations.edit_profile(caller.person, command, edit, self._tools)
        view = result_view(result)
        if not result.success:
            return view
        state = view["effective_state"]
        # The inverse stays in the management receipt. Never echo environment references.
        detail = state.pop("change")
        effective = "已立即生效"
        if state["status"] == "saved_pending_restart":
            effective = "已保存，重启后生效"
        elif detail.get("sends_temperature") is False:
            effective = "已保存，当前协议设置不发送温度参数"
        elif detail.get("enabled") is False:
            effective = "已保存，思考请求未开启"
        elif detail["field"] == "reasoning_effort":
            if detail["thinking_control"] == "effort":
                effective = "新请求使用该档位，实际支持情况以服务商为准"
            else:
                effective = "已保存档位，当前连接不发送档位参数"
                if detail["thinking_control"] == "budget":
                    effective += "，请改 thinking_budget_tokens"
        view["change"] = changed(
            detail["what"],
            detail["from"],
            detail["to"],
            effective=effective,
            undo="不可撤回"
            if detail["field"] == "delete"
            else f"{caller.prefix}undo {result.audit_id}",
        )
        return view

    async def _configure(self, caller: Caller, action: str, argument: str) -> Any:
        """Use the same revision and file writer as Desktop, never editing credentials."""
        parts = argument.split()
        if len(parts) < 2:
            raise UsageProblem()
        key, *values = parts
        document: dict[str, Any] = {}
        change: dict[str, Any] | None = None

        async def revision() -> int:
            nonlocal document, change
            current = await self._operations.files.read()
            if not current["valid"]:
                raise CommandRefused("invalid_configuration", "当前模型配置有误，未修改。")
            document = current["document"]
            change = (self._route if action == "route" else self._limit)(
                document, key, values, caller.prefix
            )
            return int(current["revision"])

        command = await self._operations.executor.prepare_chat_command(
            caller.person,
            caller.actor,
            payload={"action": action, "key": key, "values": values},
            revision=revision,
        )
        result = await self._operations.apply_models(
            caller.person, command, {"document": document}, change=change
        )
        return result_view(result)

    @staticmethod
    def _route(
        document: dict[str, Any], key: str, values: list[str], prefix: str
    ) -> dict[str, object]:
        if key == "search":
            return ModelCommands._search(document, values, prefix)
        if key in {"embedding", "vision", "asr"}:
            connection = document.get(key)
            if not connection or not connection.get("enabled"):
                raise UsageProblem(f"没有启用的 {key} 连接。先在桌面端配置。")
            if len(values) != 1:
                raise UsageProblem("独立连接只接受一个模型名称。")
            before_model = connection["model"]
            connection["model"] = values[0]
            return changed(
                key, before_model, values[0], undo=f"{prefix}model route {key} {before_model}"
            )
        if key not in ModelTask or key == CHAT_ROUTE:
            raise UsageProblem("没有这个非聊天用途。聊天用 model use，其他用途见 model show。")
        routes, fallbacks = document["routes"], document["fallbacks"]
        before = [routes.get(key, "auto"), *fallbacks.get(key, ())]
        if key == ModelTask.IMAGE_GENERATION and values == ["auto"]:
            routes.pop(key, None)
            fallbacks.pop(key, None)
        else:
            for name in values:
                profile = document["profiles"].get(name)
                if profile is None:
                    raise UsageProblem(f"没有“{name}”这个模型配置。请用 model list 查看。")
                if key == ModelTask.IMAGE_GENERATION and profile.get("oauth_account"):
                    raise UsageProblem("画图只支持 API 连接。")
            routes[key] = values[0]
            fallbacks[key] = values[1:]
        return changed(key, before, values, undo=f"{prefix}model route {key} {' '.join(before)}")

    @staticmethod
    def _search(document: dict[str, Any], values: list[str], prefix: str) -> dict[str, object]:
        return profile_search(
            document, document["routes"][CHAT_ROUTE], values, prefix, current=True
        )

    @staticmethod
    def _limit(
        document: dict[str, Any], key: str, values: list[str], prefix: str
    ) -> dict[str, object]:
        account = document["oauth_accounts"].get(key)
        if account is None:
            raise UsageProblem("没有这个订阅账户。请在私聊使用 model plan 查看。")
        before = account.get("weekly_credit_limit")
        try:
            if len(values) != 1:
                raise ValueError
            value = None if values[0] == "none" else float(values[0])
        except ValueError:
            raise UsageProblem("写正数或 none。") from None
        account["weekly_credit_limit"] = value
        return changed(
            "每周额度", before, value, undo=f"{prefix}model limit {key} {before or 'none'}"
        )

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
        route = ChatRoute(name, ())
        refused: tuple[str, ...] = ()

        async def revision() -> int:
            nonlocal route, refused
            catalog, version = await self._operations.files.saved_route_snapshot()
            self._chat_profile(catalog, name)
            current = catalog.routes[ModelTask.CHAT_AGENT]
            if current.profile_id == name:
                route = ChatRoute(name, current.fallback_profile_ids)
            else:
                order = tuple(item for item in current.chain if item != name)
                kept, refused = self._split(catalog, name, order)
                route = ChatRoute(name, kept)
            return version

        command = await self._operations.executor.prepare_chat_command(
            caller.person,
            caller.actor,
            payload={"action": "use", "profile": name},
            revision=revision,
        )
        result = await self._operations.set_chat_route(
            caller.person, command, route, check=(name,), tools=self._tools
        )
        return self._changed(caller, result, refused)

    async def _fallback(self, caller: Caller, names: tuple[str, ...]) -> str:
        main = ""
        known: tuple[str, ...] = ()

        async def revision() -> int:
            nonlocal main, known
            catalog, version = await self._operations.files.saved_route_snapshot()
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

            return version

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
        previous = ChatRoute("", ())

        async def revision() -> int:
            nonlocal previous
            version = int((await self._operations.files.read())["revision"])
            route = await self._operations.previous_chat_route()
            if route is None:
                raise CommandRefused(
                    "nothing_to_roll_back", "还没有用命令切换过模型，没有可撤回的。"
                )
            previous = route
            return version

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
        if result.effective_state["status"] == "unchanged":
            return f"{after['profile']} 已经是主模型，备用顺序不变，没有修改。"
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
            "新对话立即生效，正在进行的任务沿用原模型和备用顺序，除非原模型配置已删除或变更。"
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
