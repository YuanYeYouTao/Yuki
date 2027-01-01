"""Explicit one-shot model connection checks; no Work, saves or invocation ledger."""

from time import perf_counter
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator
from pydantic.json_schema import SkipJsonSchema

from yuki.admin.config_files import ConfigFileError, ConfigFileService
from yuki.domain.messages import ChatMessage, ChatRequest, ChatResponse, ChatTool
from yuki.llm.base import (
    LLMAuthenticationError,
    LLMConfigurationError,
    LLMEmptyResponseError,
    LLMError,
    LLMQuotaExhaustedError,
    LLMRateLimitError,
    LLMTimeoutError,
    LLMUnavailableError,
    LLMUnsupportedFeatureError,
    ProviderModel,
)
from yuki.model_runtime.executor import profile_request
from yuki.model_runtime.models import ModelProfile, ModelProtocol
from yuki.model_runtime.pool import ModelClientPool
from yuki.model_runtime.provider_presets import chatgpt_plan_profiles

type ModelConnectionError = Literal[
    "authentication",
    "rate_limit",
    "quota",
    "timeout",
    "protocol",
    "unavailable",
    "configuration",
    "unsupported",
]


class SavedModelConnection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_id: str = Field(min_length=1)


class DraftModelProfile(ModelProfile):
    headers: SkipJsonSchema[dict[str, str]] = Field(default_factory=dict, repr=False)


class DraftModelTest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draft_profile: DraftModelProfile
    api_key: SecretStr | None = None

    @model_validator(mode="after")
    def _public_profile(self) -> Self:
        if "headers" in self.draft_profile.model_fields_set:
            raise ValueError("headers are not accepted through model administration")
        return self


class DraftConnection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str = Field(min_length=1)
    protocol: ModelProtocol
    base_url: str = Field(min_length=1)
    api_key_env: str = ""
    timeout_seconds: float = Field(gt=0)


class DraftModelDiscovery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    draft_connection: DraftConnection
    api_key: SecretStr | None = None


class AccountModelDiscovery(BaseModel):
    """The models of a signed-in ChatGPT plan account, before any profile uses it."""

    model_config = ConfigDict(extra="forbid")
    oauth_account: str = Field(min_length=1)


type ModelTestInput = SavedModelConnection | DraftModelTest
type ModelDiscoverInput = SavedModelConnection | DraftModelDiscovery | AccountModelDiscovery


class ModelTestResult(BaseModel):
    ok: bool
    latency_seconds: float
    error_category: ModelConnectionError | None = None


class ModelDiscoverResult(BaseModel):
    models: list[ProviderModel] = Field(default_factory=list)
    error_category: ModelConnectionError | None = None


def error_category(error: LLMError) -> ModelConnectionError:
    if isinstance(error, LLMAuthenticationError):
        return "authentication"
    if isinstance(error, LLMQuotaExhaustedError):
        return "quota"
    if isinstance(error, LLMRateLimitError):
        return "rate_limit"
    if isinstance(error, LLMTimeoutError):
        return "timeout"
    if isinstance(error, LLMUnsupportedFeatureError):
        return "unsupported"
    if isinstance(error, LLMConfigurationError):
        return "configuration"
    if isinstance(error, LLMUnavailableError):
        return "unavailable"
    return "protocol"


def _draft_key(profile: ModelProfile, api_key: SecretStr | None) -> dict[str, str]:
    # The caller chose this address, so it receives only the key typed with it, never
    # the saved, Settings or process value of the alias the draft names.
    return {profile.api_key_env: "" if api_key is None else api_key.get_secret_value()}


def _require_answer(response: ChatResponse) -> None:
    if not response.content.strip() and not response.tool_calls:
        raise LLMEmptyResponseError("model returned no text or tool call")


async def test_connection(files: ConfigFileService, source: ModelTestInput) -> ModelTestResult:
    started = perf_counter()
    accounts = None
    if isinstance(source, SavedModelConnection):
        profile, secrets = await files.model_connection(source.profile_id)
        accounts = files.oauth_accounts
    else:
        profile = source.draft_profile
        secrets = _draft_key(profile, source.api_key)
    pool = ModelClientPool(secret_overrides=secrets, accounts=accounts)
    try:
        provider = pool.get(profile.model_copy(update={"max_retries": 0}))
        maximum = min(16, profile.default_max_output_tokens)
        if profile.max_output_tokens_limit is not None:
            maximum = min(maximum, profile.max_output_tokens_limit)
        response = await provider.complete(
            ChatRequest(
                messages=(ChatMessage(role="user", content="Reply OK."),),
                model=profile.model,
                max_output_tokens=maximum,
                thinking_enabled=False,
            )
        )
        _require_answer(response)
        return ModelTestResult(ok=True, latency_seconds=perf_counter() - started)
    except LLMError as exc:
        return ModelTestResult(
            ok=False, latency_seconds=perf_counter() - started, error_category=error_category(exc)
        )
    finally:
        await pool.close()


async def check_chat_profile(
    files: ConfigFileService,
    profile_id: str,
    expected_revision: int,
    tools: tuple[ChatTool, ...],
    changes: dict[str, str] | None = None,
) -> None:
    """One real request shaped like a chat turn of a saved profile, tools included.

    The short check above cannot see a model that refuses tool declarations.
    """
    profile, secrets = await files.model_connection(profile_id, expected_revision=expected_revision)
    if changes:
        try:
            profile = ModelProfile.model_validate({**dict(profile), **changes})
        except ValidationError:
            raise ConfigFileError("validation_error") from None
    pool = ModelClientPool(secret_overrides=secrets, accounts=files.oauth_accounts)
    try:
        response = await pool.get(profile.model_copy(update={"max_retries": 0})).complete(
            profile_request(
                ChatRequest(messages=(ChatMessage(role="user", content="Reply OK."),), tools=tools),
                profile,
            )
        )
        _require_answer(response)
    finally:
        await pool.close()


async def discover_models(
    files: ConfigFileService, source: ModelDiscoverInput
) -> ModelDiscoverResult:
    accounts = None
    if isinstance(source, SavedModelConnection):
        profile, secrets = await files.model_connection(source.profile_id)
        accounts = files.oauth_accounts
    elif isinstance(source, AccountModelDiscovery):
        profile = ModelProfile(
            **chatgpt_plan_profiles()[0], id="discovery", oauth_account=source.oauth_account
        )
        secrets, accounts = {}, files.oauth_accounts
    else:
        profile = ModelProfile(
            id="discovery",
            model="discovery",
            max_retries=0,
            default_temperature=0,
            default_max_output_tokens=1,
            **source.draft_connection.model_dump(),
        )
        secrets = _draft_key(profile, source.api_key)
    pool = ModelClientPool(secret_overrides=secrets, accounts=accounts)
    try:
        return ModelDiscoverResult(models=await pool.get(profile).list_models())
    except LLMError as exc:
        return ModelDiscoverResult(error_category=error_category(exc))
    finally:
        await pool.close()
