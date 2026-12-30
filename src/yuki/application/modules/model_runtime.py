"""Model runtime module and immutable bundle."""

from __future__ import annotations

from dataclasses import dataclass

from yuki.application.lifecycle import LifecycleRegistry
from yuki.execution_trace.recorder import TraceRecorder
from yuki.model_runtime import (
    ModelClientPool,
    ModelInvocationRepository,
    ModelProfileCatalog,
    ModelRouter,
    TaskModelExecutor,
)
from yuki.model_runtime.oauth_accounts import OAuthAccounts, oauth_accounts_path
from yuki.model_runtime.secrets import model_secret_environment, read_model_secrets
from yuki.persistence.database import Database
from yuki.persistence.diagnostic_writer import DiagnosticWriter
from yuki.settings_domains import ModelRuntimeSettings


@dataclass(frozen=True, slots=True)
class ModelRuntimeBundle:
    profiles: ModelProfileCatalog
    clients: ModelClientPool
    invocations: ModelInvocationRepository
    router: ModelRouter
    executor: TaskModelExecutor
    accounts: OAuthAccounts


class ModelRuntimeModule:
    def __init__(
        self,
        settings: ModelRuntimeSettings,
        profiles: ModelProfileCatalog,
        database: Database,
        *,
        lifecycle: LifecycleRegistry,
    ) -> None:
        self._settings = settings
        self._profiles = profiles
        self._database = database
        self._lifecycle = lifecycle

    def build(self) -> ModelRuntimeBundle:
        settings = self._settings
        profiles = self._profiles
        accounts = OAuthAccounts(oauth_accounts_path(settings.model_profiles_file))
        self._lifecycle.register("oauth_accounts", start=accounts.start, close=accounts.close)
        clients = ModelClientPool(
            accounts=accounts,
            secret_overrides={
                **model_secret_environment(settings),
                **read_model_secrets(settings.model_profiles_file)[1],
            },
        )
        diagnostics = DiagnosticWriter()
        self._lifecycle.register(
            "diagnostic_writer",
            start=diagnostics.start,
            close=diagnostics.close,
            health=diagnostics.health,
        )
        invocations = ModelInvocationRepository(self._database, writer=diagnostics)
        router = ModelRouter(profiles)
        executor = TaskModelExecutor(
            router=router,
            pool=clients,
            invocations=invocations,
            traces=TraceRecorder(
                self._database,
                retention_days=settings.execution_trace_retention_days,
                max_payload_bytes=settings.execution_trace_max_payload_bytes,
                writer=diagnostics,
            ),
            max_concurrency=settings.global_llm_concurrency,
            self_reflection_timeout_seconds=settings.memory_self_reflection_timeout_seconds,
            self_reflection_quiet_seconds=settings.memory_self_reflection_quiet_seconds,
        )
        self._lifecycle.register("model_runtime", close=executor.close)
        return ModelRuntimeBundle(
            profiles,
            clients,
            invocations,
            router,
            executor,
            accounts,
        )
