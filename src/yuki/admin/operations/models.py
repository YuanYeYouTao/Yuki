"""Management commands reuse domain services and the original receipt writer."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel
from sqlalchemy import select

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
from yuki.admin.operations.base import CommandExecutor, authorize_current, fail, outcome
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
        tools: Callable[[], Awaitable[tuple[ChatTool, ...]]],
    ) -> str | None:
        """Why this saved profile cannot hold a chat with the fixed tools; None when it can."""

        async def check() -> None:
            await authorize_current(self.database, principal, "control.config.file.mutate")

        await check()
        try:
            with model_dispatch_guard(check):
                await check_chat_profile(self.files, profile_id, await tools())
        except LLMInvalidRequestError:
            return "服务商拒绝了带工具的请求"
        except LLMError as exc:
            return failure_words(exc) or "服务商没有返回可用的回答"
        except ConfigFileError as exc:
            raise fail(ProblemCode(exc.category)) from None
        return None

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
            for profile_id in check:
                if (reason := await self.check_chat(principal, profile_id, tools)) is not None:
                    raise ControlCommandError(
                        Problem(
                            ProblemCode.PRECONDITION_FAILED,
                            {
                                "error": "model_test_failed",
                                "reason": f"{profile_id} 试连失败：{reason}。没有修改，"
                                "仍用原来的模型。",
                            },
                        )
                    )
            # A probe may have been waiting on the provider while the role was revoked.
            # At this point the file is known not to have been written.
            try:
                await authorize_current(self.database, principal, "control.config.file.mutate")
            except ControlCommandError as exc:
                raise ControlCommandError(
                    Problem(
                        ProblemCode.PRECONDITION_FAILED,
                        {
                            "error": exc.problem.code.value,
                            "reason": "试连期间管理资格已失效，没有修改模型。",
                        },
                    )
                ) from exc
            document = current["document"]
            before = chat_route(document)
            document["routes"][CHAT_ROUTE] = route.profile
            document["fallbacks"] = {
                **document["fallbacks"],
                CHAT_ROUTE: list(route.fallbacks),
            }
            try:
                saved = await self.files.save(command.expected_revision, {"document": document})
            except ConfigFileError as exc:
                raise fail(ProblemCode(exc.category)) from None
            hot = (await self.files.read())["apply_mode"] == "hot_reload"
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
        self, principal: ControlPrincipal, command: ControlCommand, spec: dict[str, Any]
    ) -> ControlResult:
        operation = CommandOperation.CONFIG_FILE_SAVE.value

        async def effect() -> CommandSuccess:
            try:
                selected = spec
                if "document" not in selected:
                    current = await self.files.read()
                    selected = {"document": current["document"], **spec}
                saved = await self.files.save(command.expected_revision, selected)
            except ConfigFileError as exc:
                raise fail(ProblemCode(exc.category)) from None
            apply_mode = (await self.files.read())["apply_mode"]
            return outcome(
                "model_profiles",
                saved,
                "applied" if apply_mode == "hot_reload" else "saved_pending_restart",
                operation,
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
