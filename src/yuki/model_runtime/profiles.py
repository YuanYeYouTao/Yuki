"""Load validated model profiles and task routes from TOML."""

from __future__ import annotations

import logging
import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, model_validator

from yuki.model_runtime.connections import (
    ASRConnection,
    EmbeddingConnection,
    SearchConnection,
    VisionConnection,
)
from yuki.model_runtime.models import (
    OPTIONAL_TASKS,
    ModelCapability,
    ModelProfile,
    ModelProtocol,
    ModelRoute,
    ModelTask,
    OAuthAccount,
    StructuredOutputMode,
)
from yuki.model_runtime.search_defaults import normalize_model_search_document
from yuki.web.models import WebMode

if TYPE_CHECKING:
    from yuki.config import Settings
    from yuki.settings_domains import ModelRuntimeSettings


def model_profile_environment(settings: Settings | ModelRuntimeSettings) -> dict[str, str]:
    """Startup, CLI and management resolve the same public Settings aliases."""
    return {
        "LLM_BASE_URL": settings.llm_base_url,
        "LLM_MODEL": settings.llm_model,
        "LLM_REASONING_EFFORT": settings.llm_reasoning_effort.value
        if settings.llm_reasoning_effort
        else "",
        "LLM_FLASH_BASE_URL": settings.llm_flash_base_url,
        "LLM_FLASH_MODEL": settings.llm_flash_model,
    }


logger = logging.getLogger(__name__)


class ModelRuntimeConfigurationError(ValueError):
    """The profile file or compatibility configuration is unusable."""


class _ProfileDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[3]
    profiles: dict[str, dict[str, Any]]
    routes: dict[str, str]
    # Optional ordered fallback profiles per task; absent or empty means none.
    fallbacks: dict[str, list[str]] = Field(default_factory=dict)
    oauth_accounts: dict[str, OAuthAccount] = Field(default_factory=dict)
    search_backend: Literal["tavily", "model"] | None = None
    search_connection: str | None = None
    embedding: EmbeddingConnection | None = None
    vision: VisionConnection | None = None
    asr: ASRConnection | None = None
    search: SearchConnection | None = None


class ModelProfileCatalog(BaseModel):
    """Immutable, fully validated model configuration."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profiles: dict[str, ModelProfile]
    routes: dict[ModelTask, ModelRoute]
    oauth_accounts: dict[str, OAuthAccount] = Field(default_factory=dict)
    search_backend: Literal["tavily", "model"] | None = None
    search_connection: str | None = None
    embedding: EmbeddingConnection | None = None
    vision: VisionConnection | None = None
    asr: ASRConnection | None = None
    search: SearchConnection | None = None

    # Keep field provenance with the loaded catalog. Disk may already hold a later revision.
    _environment_fields: dict[str, frozenset[str]] = PrivateAttr(default_factory=dict)

    def public_model(self, name: str) -> str:
        return (
            "env"
            if "model" in self._environment_fields.get(name, ())
            else self.profiles[name].model
        )

    def public_effort(self, name: str) -> str | None:
        if "reasoning_effort" in self._environment_fields.get(name, ()):
            return "env"
        return self.profiles[name].reasoning_effort

    def missing_capabilities(self) -> dict[str, list[str]]:
        return {
            task.value: sorted(cap.value for cap in missing)
            for task, route in self.routes.items()
            if (
                missing := route.required_capabilities
                - self.profiles[route.profile_id].capabilities
            )
        }

    def validate_changes(self, previous: ModelProfileCatalog | None = None) -> None:
        """Reject new mismatches, while keeping unrelated edits and partial repairs possible."""
        old = previous.missing_capabilities() if previous else {}
        for name, missing in self.missing_capabilities().items():
            task = ModelTask(name)
            if (
                previous
                and old.get(name) == missing
                and previous.routes[task].profile_id == self.routes[task].profile_id
            ):
                continue
            raise ModelRuntimeConfigurationError(
                f"model route {name} requires unsupported capabilities: {', '.join(missing)}"
            )

    @model_validator(mode="after")
    def _validate_routes(self) -> ModelProfileCatalog:  # noqa: C901, PLR0912
        if self.search_connection is not None and self.search_connection not in self.profiles:
            raise ValueError("search connection references an unknown model connection")
        for configured_profile in self.profiles.values():
            if (
                configured_profile.search_connection is not None
                and configured_profile.search_connection not in self.profiles
            ):
                raise ValueError(
                    f"profile {configured_profile.id} search connection references "
                    "an unknown model connection"
                )
        for configured_profile in self.profiles.values():
            if not configured_profile.oauth_account:
                continue
            account = self.oauth_accounts.get(configured_profile.oauth_account)
            if account is None:
                raise ValueError(f"profile {configured_profile.id} names an unknown OAuth account")
            if account.weekly_credit_limit is not None and configured_profile.credit_rates is None:
                raise ValueError(
                    f"profile {configured_profile.id} needs credit_rates for its account's "
                    "weekly_credit_limit"
                )
        missing = set(ModelTask).difference(self.routes, OPTIONAL_TASKS)
        if missing:
            names = ", ".join(sorted(task.value for task in missing))
            raise ValueError(f"missing model routes: {names}")
        for task, route in self.routes.items():
            profile = self.profiles.get(route.profile_id)
            if profile is None:
                raise ValueError(
                    f"model route {task.value} references unknown profile {route.profile_id}"
                )
            unavailable = route.required_capabilities.difference(profile.capabilities)
            # A stored structured-output mismatch is local to its consumer. The
            # router enforces the original requirement before sending a request.
            if unavailable and task not in _MEMORY_TASKS:
                names = ", ".join(sorted(item.value for item in unavailable))
                raise ValueError(
                    f"model route {task.value} requires unsupported capabilities: {names}"
                )
            if len(set(route.chain)) != len(route.chain):
                raise ValueError(
                    f"model route {task.value} fallbacks must be distinct and differ from "
                    "its head profile"
                )
            for fallback_id in route.fallback_profile_ids:
                fallback = self.profiles.get(fallback_id)
                if fallback is None:
                    raise ValueError(
                        f"model route {task.value} fallback references unknown profile "
                        f"{fallback_id}"
                    )
                if task is ModelTask.IMAGE_GENERATION:
                    continue  # Pictures use none of the chat protocol or its capabilities.
                problem = fallback_problem(
                    profile, fallback, route.required_capabilities, task=task
                )
                if problem == "protocol":
                    raise ValueError(
                        f"model route {task.value} fallback {fallback_id} uses chat_completions "
                        "but the head does not"
                    )
                if problem is not None:
                    raise ValueError(
                        f"model route {task.value} fallback {fallback_id} lacks: {problem}"
                    )
        return self


def fallback_problem(
    head: ModelProfile,
    fallback: ModelProfile,
    required: frozenset[ModelCapability],
    *,
    task: ModelTask = ModelTask.CHAT_AGENT,
) -> str | None:
    """Why this profile cannot follow the head: ``protocol`` or the capabilities it lacks."""
    if (
        task in {ModelTask.CHAT_AGENT, ModelTask.PLUGIN_AGENT_SESSION}
        and fallback.protocol is ModelProtocol.CHAT_COMPLETIONS
        and head.protocol is not ModelProtocol.CHAT_COMPLETIONS
    ):
        # Plain Chat tool calls carry no continuation, so the chain's next
        # request would return to a head that cannot replay that history.
        return "protocol"
    # The route carries the head's request requirements. A fallback does not
    # rebuild a structured request in its own preferred output mode.
    lacking = required.difference(fallback.capabilities)
    return ", ".join(sorted(item.value for item in lacking)) or None


_DEFAULT_REQUIREMENTS: dict[ModelTask, frozenset[ModelCapability]] = {
    ModelTask.CHAT_AGENT: frozenset({ModelCapability.TOOLS}),
    ModelTask.MEMORY_SELF_REFLECTION: frozenset(),
    ModelTask.MEMORY_DREAM: frozenset(),
    ModelTask.PLUGIN_AGENT_SESSION: frozenset({ModelCapability.TOOLS}),
    ModelTask.IMAGE_GENERATION: frozenset(),
}
# Deleted tasks that deployed TOML files may still route or chain.
_RETIRED_ROUTES = frozenset({"conversation_compaction", "memory_extraction", "utility_structured"})


_MEMORY_TASKS = frozenset({ModelTask.MEMORY_DREAM, ModelTask.MEMORY_SELF_REFLECTION})


def route_requirements(task: ModelTask, profile: ModelProfile | None) -> frozenset[ModelCapability]:
    required = _DEFAULT_REQUIREMENTS[task]
    if task in _MEMORY_TASKS and profile:
        if profile.structured_output_mode is StructuredOutputMode.FUNCTION_TOOL:
            return frozenset({ModelCapability.TOOLS})
        if profile.structured_output_mode is StructuredOutputMode.JSON_SCHEMA:
            return frozenset({ModelCapability.STRUCTURED_OUTPUT})
    return required


def load_model_profile_catalog(
    path: Path,
    *,
    environment: Mapping[str, str] | None = None,
    web_mode: WebMode = WebMode.NATIVE,
    search_backend: str = "model",
) -> ModelProfileCatalog:
    """Load an explicit, complete v3 TOML model configuration."""
    if not path.is_file():
        raise ModelRuntimeConfigurationError(
            f"model profile configuration is missing: {path}; create model_profiles.toml with setup"
        )

    try:
        content = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ModelRuntimeConfigurationError("cannot read model profile configuration") from exc
    return parse_model_profile_catalog(
        content,
        environment=environment,
        web_mode=web_mode,
        search_backend=search_backend,
        stored=True,
    )


def normalize_model_profile_document(
    document: dict[str, Any],
    *,
    environment: Mapping[str, str] | None = None,
    web_mode: WebMode = WebMode.NATIVE,
    search_backend: str = "model",
) -> dict[str, Any]:
    """Validate the stored choices. Runtime-only search defaults are derived on load."""
    document = dict(document)
    document.pop("semantic_observation", None)
    validated = _ProfileDocument.model_validate(document)
    for retired in sorted(_RETIRED_ROUTES.intersection({*validated.routes, *validated.fallbacks})):
        # Admin's next save of an upgraded file omits the deleted task.
        validated.routes.pop(retired, None)
        validated.fallbacks.pop(retired, None)
        logger.warning(
            "Ignoring retired model route %s; remove it from model_profiles.toml", retired
        )
    for profile_id, payload in validated.profiles.items():
        # An unset editable document field is absent in TOML; runtime defaults
        # remain owned by ModelProfile, not by another frontend configuration.
        payload = {key: value for key, value in payload.items() if value is not None}
        validated.profiles[profile_id] = payload
        ModelProfile.model_validate(
            {"id": profile_id, **_resolve_profile_environment(payload, environment=environment)}
        )
    unknown = set(validated.fallbacks).difference(task.value for task in ModelTask)
    if unknown:
        raise ValueError(f"fallbacks name unknown model tasks: {', '.join(sorted(unknown))}")
    normalized = validated.model_dump(exclude_none=True)
    normalized["fallbacks"] = {task: ids for task, ids in validated.fallbacks.items() if ids}
    if not normalized["fallbacks"]:
        del normalized["fallbacks"]
    if not normalized["oauth_accounts"]:
        del normalized["oauth_accounts"]
    return normalized


def parse_model_profile_catalog(
    content: str,
    *,
    environment: Mapping[str, str] | None = None,
    web_mode: WebMode = WebMode.NATIVE,
    search_backend: str = "model",
    stored: bool = False,
) -> ModelProfileCatalog:
    """Parse a stored catalog or validate a proposed one, without file I/O."""
    try:
        raw = normalize_model_profile_document(
            tomllib.loads(content),
            environment=environment,
            web_mode=web_mode,
            search_backend=search_backend,
        )
        raw = normalize_model_search_document(
            raw,
            environment=environment,
            web_mode=WebMode(raw.get("search", {}).get("mode", web_mode)),
            search_backend=search_backend,
        )
        # An auxiliary connection copied from a profile keeps the same address
        # indirection on disk. Only resolve it when building a runtime catalog.
        for name in ("embedding", "vision", "asr"):
            if name in raw and "base_url_env" in raw[name]:
                raw[name] = _resolve_profile_environment(raw[name], environment=environment)
        document = _ProfileDocument.model_validate(raw)
        profiles = {
            profile_id: ModelProfile.model_validate(
                {
                    "id": profile_id,
                    **_resolve_profile_environment(payload, environment=environment),
                }
            )
            for profile_id, payload in document.profiles.items()
        }
        routes = {
            ModelTask(task_name): ModelRoute(
                task=ModelTask(task_name),
                profile_id=profile_id,
                required_capabilities=route_requirements(
                    ModelTask(task_name), profiles.get(profile_id)
                ),
                fallback_profile_ids=tuple(document.fallbacks.get(task_name, ())),
            )
            for task_name, profile_id in document.routes.items()
        }
        unknown = set(document.fallbacks).difference(task.value for task in routes)
        if unknown:
            raise ValueError(f"fallbacks name unrouted model tasks: {', '.join(sorted(unknown))}")
        catalog = ModelProfileCatalog(
            profiles=profiles,
            routes=routes,
            oauth_accounts=document.oauth_accounts,
            search_backend=document.search_backend,
            search_connection=document.search_connection,
            embedding=document.embedding,
            vision=document.vision,
            asr=document.asr,
            search=document.search,
        )
        if not stored:
            catalog.validate_changes()
        catalog._environment_fields = {
            name: frozenset(
                field for field in ("model", "reasoning_effort") if f"{field}_env" in profile
            )
            for name, profile in document.profiles.items()
            if "model_env" in profile or "reasoning_effort_env" in profile
        }
        return catalog
    except ModelRuntimeConfigurationError:
        raise
    except (OSError, tomllib.TOMLDecodeError, ValidationError, KeyError, ValueError) as exc:
        raise ModelRuntimeConfigurationError(f"invalid model profile configuration: {exc}") from exc


def _resolve_profile_environment(
    payload: dict[str, Any],
    *,
    environment: Mapping[str, str] | None,
) -> dict[str, Any]:
    """Resolve public endpoint/model indirections while leaving API keys unread."""

    resolved = dict(payload)
    for value_name, env_name_key in (("base_url", "base_url_env"), ("model", "model_env")):
        env_name = resolved.pop(env_name_key, None)
        if env_name is None:
            continue
        if not isinstance(env_name, str) or not env_name:
            raise ValueError(f"{env_name_key} must name an environment variable")
        value = (environment or {}).get(env_name) or os.environ.get(env_name)
        if not value:
            raise ValueError(f"environment variable {env_name} is required")
        resolved[value_name] = value

    reasoning_effort_env = resolved.pop("reasoning_effort_env", None)
    if reasoning_effort_env is not None:
        if not isinstance(reasoning_effort_env, str) or not reasoning_effort_env:
            raise ValueError("reasoning_effort_env must name an environment variable")
        value = (environment or {}).get(reasoning_effort_env) or os.environ.get(
            reasoning_effort_env
        )
        if value:
            resolved["reasoning_effort"] = value

    thinking_mode = resolved.pop("thinking_mode", None)
    if thinking_mode is not None:
        modes = {"configurable": None, "disabled": False, "enabled": True}
        try:
            resolved["thinking_enabled"] = modes[thinking_mode]
        except (KeyError, TypeError) as exc:
            raise ValueError(f"unknown thinking_mode: {thinking_mode}") from exc
    return resolved
