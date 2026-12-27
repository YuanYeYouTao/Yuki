"""Discover and try models only on the connection named by the operator."""

from __future__ import annotations

import re

from pydantic import SecretStr

from yuki.admin.config_files import ConfigFileService
from yuki.admin.model_connections import (
    DraftConnection,
    DraftModelDiscovery,
    discover_models,
    error_category,
)
from yuki.deployment_setup.connection_check import (
    PROBE_TIMEOUT_SECONDS,
    ConnectionFacts,
    connection_candidates,
    connection_preset,
    probe_connection,
)
from yuki.llm.base import LLMInvalidRequestError, LLMModelUnavailableError
from yuki.model_runtime.models import ModelCapability, ModelProfile, ModelProtocol
from yuki.model_runtime.provider_presets import PROVIDER_PRESETS

_AUXILIARY_MODELS = {
    defaults.model.casefold(): role
    for preset in PROVIDER_PRESETS
    for role, defaults in (
        ("embedding", preset.embedding_defaults),
        ("asr", preset.speech_defaults),
        ("other", preset.image_defaults),
    )
    if defaults and defaults.model
}


class ProviderSetupError(Exception):
    """Only a machine category may cross the private input boundary."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


async def _listing(files: ConfigFileService, profile: ModelProfile, key: SecretStr) -> list[str]:
    found = connection_preset(profile)
    if found and not found[0].supports_model_listing:
        return []
    result = await discover_models(
        files,
        DraftModelDiscovery(
            draft_connection=DraftConnection(
                provider=profile.provider,
                protocol=profile.protocol,
                base_url=profile.base_url,
                api_key_env=profile.api_key_env,
                timeout_seconds=PROBE_TIMEOUT_SECONDS,
            ),
            api_key=key,
        ),
    )
    if result.error_category and result.error_category not in {"unsupported", "protocol"}:
        raise ProviderSetupError(result.error_category)
    # A list is untrusted provider input. Never copy a reflected key into a model ID.
    ids = (item["id"] for item in result.models)
    if profile.protocol is ModelProtocol.GEMINI:
        ids = (name.removeprefix("models/") for name in ids)
    return [
        name
        for name in ids
        if name.strip() and name.isprintable() and key.get_secret_value() not in name
    ]


def _known_chat(files: ConfigFileService, profile: ModelProfile) -> list[str]:
    catalog = files.catalog
    if catalog is None:
        return []
    return [
        saved.model
        for saved in catalog.profiles.values()
        if not saved.oauth_account
        and saved.protocol == profile.protocol
        and saved.base_url.rstrip("/") == profile.base_url.rstrip("/")
        and ModelCapability.TOOLS in saved.capabilities
        and catalog.public_model(saved.id) == saved.model
    ]


def _role(name: str) -> str:
    """Names suggest which tiny probe to send. Only an accepted request proves it works."""
    if name.casefold() in _AUXILIARY_MODELS:
        return _AUXILIARY_MODELS[name.casefold()]
    parts = set(re.split(r"[^a-z0-9]+", name.casefold()))
    if parts & {"embed", "embedding", "embeddings"}:
        return "embedding"
    if parts & {"asr", "whisper", "transcribe", "transcription"}:
        return "asr"
    if parts & {"image", "images", "tts", "speech", "moderation", "rerank", "realtime", "video"}:
        return "other"
    return "chat"


async def probe_provider(
    files: ConfigFileService,
    profile: ModelProfile,
    *,
    model: str | None,
    api_key: SecretStr,
    embedding: bool,
    asr: bool,
) -> tuple[str, ConnectionFacts]:
    key = api_key.get_secret_value()
    offered = await _listing(files, profile, api_key) if model is None else []
    roles = {name: _role(name) for name in offered}
    if model is not None:
        candidates = [model]
    else:
        candidates = [m for m in _known_chat(files, profile) if not offered or m in roles]
        candidates.extend(name for name, role in roles.items() if role == "chat")
    embedding_model = next((n for n, role in roles.items() if role == "embedding"), "")
    asr_model = next((n for n, role in roles.items() if role == "asr"), "")
    for name in dict.fromkeys(candidates):
        if not name or key in name:
            continue
        selected = profile.model_copy(update={"model": name})
        vector, speech, _ = connection_candidates(
            selected,
            embedding_model=embedding_model,
            asr_model=asr_model,
        )
        facts = await probe_connection(
            selected, key, embedding=vector if embedding else None, speech=speech if asr else None
        )
        if facts.answered:
            return name, facts
        assert facts.problem is not None
        # A listing can contain models this key cannot use. Only a clear rejection
        # of the exact ID lets us move on. Never walk a long list of paid probes.
        problem = facts.problem
        if not problem.diagnostics.get("usage") and not problem.diagnostics.get(
            "rejection_reported_usage"
        ):
            if isinstance(problem, LLMModelUnavailableError):
                continue
            if isinstance(problem, LLMInvalidRequestError):
                raise ProviderSetupError("model_required")
        raise ProviderSetupError(error_category(problem))
    raise ProviderSetupError("model_required")
