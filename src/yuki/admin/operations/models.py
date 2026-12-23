"""Management commands reuse domain services and the original receipt writer."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from yuki.admin.authority.command_types import (
    CommandOperation,
)
from yuki.admin.authority.commands import ControlCommand, ControlResult
from yuki.admin.authority.principal import ControlPrincipal
from yuki.admin.authority.problems import ProblemCode
from yuki.admin.config_files import ConfigFileError, ConfigFileService
from yuki.admin.model_connections import (
    ModelDiscoverInput,
    ModelDiscoverResult,
    ModelTestInput,
    ModelTestResult,
    discover_models,
    test_connection,
)
from yuki.admin.operations.base import CommandExecutor, authorize_current, fail, outcome
from yuki.model_runtime.dispatch_guard import model_dispatch_guard
from yuki.model_runtime.oauth_accounts import OAuthAccountError, OAuthAccountView
from yuki.model_runtime.plan_usage import PlanUsage, plan_usage
from yuki.model_runtime.repository import ModelInvocationRepository
from yuki.model_runtime.usage import ModelStatsView, ModelUsageQuery
from yuki.persistence.command_receipts import (
    CommandSuccess,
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
