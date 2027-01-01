"""Management commands reuse domain services and the original receipt writer."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel
from sqlalchemy import func, select

from yuki.admin.authority.command_types import (
    CommandOperation,
    ControlCommandError,
)
from yuki.admin.authority.commands import ControlCommand, ControlResult
from yuki.admin.authority.json_types import JsonValue
from yuki.admin.authority.principal import ControlPrincipal
from yuki.admin.authority.problems import Problem, ProblemCode
from yuki.admin.config_files import ConfigFileError, ConfigFileService
from yuki.admin.model_connections import (
    ModelDiscoverInput,
    ModelDiscoverResult,
    ModelTestInput,
    ModelTestResult,
    check_chat_profile,
    discover_models,
    test_connection,
)
from yuki.admin.operations.base import CommandExecutor, authorize_current, fail, outcome, revision
from yuki.admin.operations.model_profiles import ProfileEdit
from yuki.domain.messages import ChatTool
from yuki.llm.base import LLMError, LLMInvalidRequestError
from yuki.llm.failure_words import failure_words
from yuki.model_runtime.dispatch_guard import model_dispatch_guard
from yuki.model_runtime.models import ModelTask
from yuki.model_runtime.oauth_accounts import OAuthAccountError, OAuthAccountView
from yuki.model_runtime.plan_usage import PlanUsage, plan_usage
from yuki.model_runtime.repository import ModelInvocationRepository
from yuki.model_runtime.usage import ModelStatsView, ModelUsageQuery
from yuki.persistence.command_receipts import (
    CommandSuccess,
)
from yuki.persistence.models import AdminOperationEventModel

CHAT_ROUTE = ModelTask.CHAT_AGENT.value


@dataclass(frozen=True, slots=True)
class ChatRoute:
    """The main chat model and the profiles that answer when it cannot."""

    profile: str
    fallbacks: tuple[str, ...]

    def view(self) -> dict[str, JsonValue]:
        return {"profile": self.profile, "fallbacks": self.fallbacks}


def chat_route(document: dict[str, Any]) -> ChatRoute:
    return ChatRoute(
        document["routes"][CHAT_ROUTE], tuple(document["fallbacks"].get(CHAT_ROUTE, ()))
    )


class OAuthAccountStatus(BaseModel):
    account: OAuthAccountView
    # Yuki's own record of the current week; OpenAI does not report the plan's remainder.
    usage: PlanUsage | None = None


class OAuthLogin(BaseModel):
    authorize_url: str


class OAuthResult(BaseModel):
    ok: bool
    error_category: str | None = None
    account: OAuthAccountView | None = None
    # False after a sign-out that OpenAI did not confirm; the local tokens are gone anyway.
    revocation_confirmed: bool | None = None


class ModelOperations:
    def __init__(self, executor: CommandExecutor, files: ConfigFileService) -> None:
        self.executor = executor
        self.database = executor.database
        self.receipts = executor.receipts
        self.files = files

    async def test(self, principal: ControlPrincipal, source: ModelTestInput) -> ModelTestResult:
        async def check() -> None:
            await authorize_current(self.database, principal, "control.config.file.mutate")

        await check()
        with model_dispatch_guard(check):
            return await test_connection(self.files, source)

    async def check_chat(
        self,
        principal: ControlPrincipal,
        profile_id: str,
        expected_revision: int,
        tools: Callable[[], Awaitable[tuple[ChatTool, ...]]],
        changes: dict[str, str] | None = None,
    ) -> str | None:
        """Why this saved profile cannot hold a chat with the fixed tools; None when it can."""

        async def check() -> None:
            await authorize_current(self.database, principal, "control.config.file.mutate")

        await check()
        try:
            with model_dispatch_guard(check):
                await check_chat_profile(
                    self.files, profile_id, expected_revision, await tools(), changes
                )
        except LLMInvalidRequestError:
            return "服务商拒绝了带工具的请求"
        except LLMError as exc:
            reason = failure_words(exc) or "服务商没有返回可用的回答"
            if (delay := exc.diagnostics.get("retry_after_seconds")) is not None:
                reason += f"，服务商建议本次拒绝后 {delay:g} 秒再试"
            return reason
        except ConfigFileError as exc:
            raise fail(ProblemCode(exc.category)) from None
        return None

    async def _require_chat(
        self,
        principal: ControlPrincipal,
        profile_id: str,
        expected_revision: int,
        tools: Callable[[], Awaitable[tuple[ChatTool, ...]]],
        changes: dict[str, str] | None = None,
    ) -> None:
        reason = await self.check_chat(principal, profile_id, expected_revision, tools, changes)
        if reason is not None:
            raise ControlCommandError(
                Problem(
                    ProblemCode.PRECONDITION_FAILED,
                    {
                        "error": "model_test_failed",
                        "reason": f"{profile_id} 试连失败：{reason}。没有修改，仍用原来的模型。",
                    },
                )
            )

    async def _authorize_save(self, principal: ControlPrincipal) -> None:
        # A role can be revoked while the provider is handling a probe.
        try:
            await authorize_current(self.database, principal, "control.config.file.mutate")
        except ControlCommandError as exc:
            raise ControlCommandError(
                Problem(
                    ProblemCode.PRECONDITION_FAILED,
                    {"error": exc.problem.code.value, "reason": "管理资格已失效，没有修改模型。"},
                )
            ) from exc

    async def edit_profile(
        self,
        principal: ControlPrincipal,
        command: ControlCommand,
        edit: ProfileEdit,
        tools: Callable[[], Awaitable[tuple[ChatTool, ...]]],
    ) -> ControlResult:
        """Replay the original change before consulting a possibly different current profile."""
        resource = "model_profiles"

        async def effect() -> CommandSuccess:
            current = await self.files.read()
            revision(current["revision"], command.expected_revision)
            if not current["valid"]:
                raise fail(ProblemCode.PRECONDITION_FAILED)
            document = current["document"]
            route = chat_route(document)
            live = edit.name in (route.profile, *route.fallbacks)
            previous = document["profiles"].get(edit.name, {}).copy()
            if (
                edit.account
                and edit.restore is None
                and (edit.field != "week" or edit.account not in document["oauth_accounts"])
            ):
                accounts = await self.files.oauth_accounts.views()
                if not any(
                    view.label == edit.account and view.status == "active" for view in accounts
                ):
                    raise ControlCommandError(
                        Problem(
                            ProblemCode.PRECONDITION_FAILED,
                            {"reason": "请先在桌面端或管理命令行登录目标订阅账户。"},
                        )
                    )
            change = edit.apply(document)
            if edit.account and edit.field != "week":
                policy = document["oauth_accounts"][edit.account]
                if policy.get("weekly_credit_limit") is not None and not document["profiles"][
                    edit.name
                ].get("credit_rates"):
                    raise ControlCommandError(
                        Problem(
                            ProblemCode.PRECONDITION_FAILED,
                            {"reason": "目标账户有周上限，请先用 model rates 设置费率。"},
                        )
                    )
            if (
                live
                and edit.field in {"model", "protocol", "oauth_account"}
                and edit.restore is None
            ):
                updated = document["profiles"][edit.name]
                # A model named "env" may replace a binding with that public placeholder.
                if previous.get(edit.field) != updated.get(edit.field) or (
                    edit.field == "model" and "model_env" in previous
                ):
                    candidate = {edit.field: updated.get(edit.field, "chat_completions")}
                    await self._require_chat(
                        principal, edit.name, command.expected_revision, tools, candidate
                    )
            await self._authorize_save(principal)
            try:
                saved = await self.files.save(
                    command.expected_revision,
                    {"document": document},
                    clone_headers=(edit.source, edit.name) if edit.source else None,
                )
            except ConfigFileError as exc:
                raise fail(ProblemCode(exc.category)) from None
            state: dict[str, JsonValue] = {
                "resource": resource,
                "revision": saved,
                "status": "applied"
                if current["apply_mode"] == "hot_reload"
                else "saved_pending_restart",
                "change": change,
            }
            return CommandSuccess(resource, saved, "model", resource, {}, state, state)

        return await self.executor.external_command(
            principal,
            command,
            CommandOperation.MODEL_PROFILE.value,
            "control.config.file.mutate",
            resource,
            "save",
            effect,
        )

    async def test_chat_once(
        self,
        principal: ControlPrincipal,
        command: ControlCommand,
        profiles: tuple[str, ...],
        tools: Callable[[], Awaitable[tuple[ChatTool, ...]]],
        limit: int,
    ) -> ControlResult:
        operation = CommandOperation.MODEL_TEST.value
        target = profiles[0] if len(profiles) == 1 else "model_profiles"

        async def effect() -> CommandSuccess:
            version = command.expected_revision
            if len(profiles) == 1:
                await self._require_chat(principal, target, version, tools)
                return outcome(target, version, "answered", operation)

            fixed = await tools()
            slots = asyncio.Semaphore(limit)

            async def declarations() -> tuple[ChatTool, ...]:
                return fixed

            async def probe(profile: str) -> str | None:
                async with slots:
                    try:
                        return await self.check_chat(principal, profile, version, declarations)
                    except ControlCommandError as exc:
                        return exc.problem.code.value

            async with asyncio.TaskGroup() as group:
                checks = {name: group.create_task(probe(name)) for name in profiles}
            state: dict[str, JsonValue] = {
                "resource": target,
                "revision": version,
                "status": "tested",
                "diagnostics": {name: check.result() for name, check in checks.items()},
            }
            return CommandSuccess(target, version, "model", target, {}, state, state)

        return await self.executor.external_command(
            principal, command, operation, "control.config.file.mutate", target, "test", effect
        )

    async def set_chat_route(
        self,
        principal: ControlPrincipal,
        command: ControlCommand,
        route: ChatRoute,
        *,
        check: tuple[str, ...],
        tools: Callable[[], Awaitable[tuple[ChatTool, ...]]],
    ) -> ControlResult:
        """Save one main model and its fallbacks after every new profile answered."""
        operation = CommandOperation.MODEL_ROUTE.value

        async def effect() -> CommandSuccess:
            current = await self.files.read()
            if current["revision"] != command.expected_revision:
                raise fail(ProblemCode.VERSION_CONFLICT)
            if not current["valid"]:
                raise fail(ProblemCode.PRECONDITION_FAILED)
            before = chat_route(current["document"])
            if route == before:
                state_same: dict[str, JsonValue] = {
                    "resource": CHAT_ROUTE,
                    "revision": command.expected_revision,
                    "status": "unchanged",
                    "change": {"before": before.view(), "after": before.view()},
                }
                return CommandSuccess(
                    CHAT_ROUTE,
                    command.expected_revision,
                    "model",
                    CHAT_ROUTE,
                    {},
                    state_same,
                    state_same,
                )
            for profile_id in check:
                await self._require_chat(principal, profile_id, command.expected_revision, tools)
            await self._authorize_save(principal)
            document = current["document"]
            document["routes"][CHAT_ROUTE] = route.profile
            document["fallbacks"] = {
                **document["fallbacks"],
                CHAT_ROUTE: list(route.fallbacks),
            }
            try:
                saved = await self.files.save(command.expected_revision, {"document": document})
            except ConfigFileError as exc:
                raise fail(ProblemCode(exc.category)) from None
            hot = current["apply_mode"] == "hot_reload"
            state: dict[str, JsonValue] = {
                "resource": CHAT_ROUTE,
                "revision": saved,
                "status": "applied" if hot else "saved_pending_restart",
                "change": {"before": before.view(), "after": route.view()},
            }
            return CommandSuccess(CHAT_ROUTE, saved, "model", CHAT_ROUTE, {}, state, state)

        return await self.executor.external_command(
            principal,
            command,
            operation,
            "control.config.file.mutate",
            CHAT_ROUTE,
            "save",
            effect,
        )

    async def previous_chat_route(self) -> ChatRoute | None:
        """The route before the latest successful change made through a command."""
        async with self.database.read_session() as session:
            saved = await session.scalar(
                select(AdminOperationEventModel.after_json)
                .where(
                    AdminOperationEventModel.target_type == "model",
                    AdminOperationEventModel.target_id == CHAT_ROUTE,
                    AdminOperationEventModel.operation == CommandOperation.MODEL_ROUTE.value,
                    func.json_extract(AdminOperationEventModel.after_json, "$.status")
                    != "unchanged",
                    AdminOperationEventModel.success.is_(True),
                )
                .order_by(AdminOperationEventModel.id.desc())
                .limit(1)
            )
        if saved is None:
            return None
        before = json.loads(saved)["change"]["before"]
        return ChatRoute(before["profile"], tuple(before["fallbacks"]))

    async def discover(
        self, principal: ControlPrincipal, source: ModelDiscoverInput
    ) -> ModelDiscoverResult:
        async def check() -> None:
            await authorize_current(self.database, principal, "control.config.file.mutate")

        await check()
        with model_dispatch_guard(check):
            return await discover_models(self.files, source)

    async def stats(self, principal: ControlPrincipal, query: ModelUsageQuery) -> ModelStatsView:
        await authorize_current(self.database, principal, "control.config.file.content.read")
        repository = ModelInvocationRepository(self.database)
        return await repository.usage(query)

    async def oauth_accounts(self, principal: ControlPrincipal) -> list[OAuthAccountStatus]:
        await authorize_current(self.database, principal, "control.config.file.content.read")
        catalog = self.files.catalog
        configured = catalog.oauth_accounts if catalog is not None else {}
        accounts = {view.label: view for view in await self.files.oauth_accounts.views()}
        for label in configured:
            accounts.setdefault(label, OAuthAccountView(label, "signed_out", False, None))
        repository = ModelInvocationRepository(self.database)
        return [
            OAuthAccountStatus(
                account=view,
                usage=await plan_usage(catalog, repository, label)
                if catalog is not None and label in configured
                else None,
            )
            for label, view in sorted(accounts.items())
        ]

    async def oauth_login(self, principal: ControlPrincipal, label: str) -> OAuthLogin:
        await authorize_current(self.database, principal, "control.config.file.mutate")
        return OAuthLogin(authorize_url=await self.files.oauth_accounts.begin(label))

    async def oauth_complete(
        self, principal: ControlPrincipal, label: str, callback_url: str
    ) -> OAuthResult:
        await authorize_current(self.database, principal, "control.config.file.mutate")
        try:
            account = await self.files.oauth_accounts.complete(label, callback_url)
        except OAuthAccountError as exc:
            return OAuthResult(ok=False, error_category=exc.category)
        return OAuthResult(ok=True, account=account)

    async def oauth_logout(self, principal: ControlPrincipal, label: str) -> OAuthResult:
        await authorize_current(self.database, principal, "control.config.file.mutate")
        try:
            confirmed = await self.files.oauth_accounts.sign_out(label)
        except OAuthAccountError as exc:
            return OAuthResult(ok=False, error_category=exc.category)
        return OAuthResult(ok=True, revocation_confirmed=confirmed)

    async def apply_models(
        self,
        principal: ControlPrincipal,
        command: ControlCommand,
        spec: dict[str, Any],
        *,
        change: dict[str, Any] | None = None,
    ) -> ControlResult:
        operation = CommandOperation.CONFIG_FILE_SAVE.value

        async def effect() -> CommandSuccess:
            try:
                selected = spec
                if "document" not in selected:
                    current = await self.files.read()
                    selected = {"document": current["document"], **spec}
                applied: dict[str, Any] = {}
                saved = await self.files.save(command.expected_revision, selected, applied=applied)
            except ConfigFileError as exc:
                raise fail(ProblemCode(exc.category)) from None
            status = applied["models"]
            if change is None:
                return outcome("model_profiles", saved, status, operation)
            detail = {**change, "consumers": applied}
            # A pending restart can leave the complete original chain in force.
            # Freeze what ran at save time, including on later command replay.
            catalog = self.files.catalog
            for task, usage in detail.get("purposes", {}).items():
                active = catalog.routes.get(ModelTask(task)) if catalog else None
                usage["running"] = list(active.chain) if active else []
            if status == "applied":
                detail.setdefault("effective", "已保存并加载，未验证业务请求")
            if status == "saved_pending_restart":
                detail["effective"] = (
                    "语义连接已立即加载，其他模型设置待重启"
                    if applied["semantic"]
                    and (
                        command.payload.get("action") == "semantic"
                        or any(key.startswith("semantic.") for key in change.get("key_targets", []))
                    )
                    else "已保存，重启后生效"
                )
            args = command.payload.get("args")
            if (
                command.payload.get("action") == "connection"
                and isinstance(args, tuple)
                and args[:2] == ("edit", "embedding")
                and change.get("from") != change.get("to")
            ):
                detail["effective"] += "。向量模型或维度变化会使用独立索引，保留原有向量。"
            state: dict[str, JsonValue] = {
                "resource": "model_profiles",
                "revision": saved,
                "status": status,
                "change": detail,
            }
            return CommandSuccess(
                "model_profiles", saved, "config", "model_profiles", {}, state, state
            )

        return await self.executor.external_command(
            principal,
            command,
            operation,
            "control.config.file.mutate",
            "model_profiles",
            "save",
            effect,
        )
