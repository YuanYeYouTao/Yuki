"""Explicit non-chat model connections in the existing configuration bundle."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from yuki.domain.audio import ASRProtocol
from yuki.web.models import ExternalSearchBackend, WebMode


class _ModelConnection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool = True
    base_url: str = ""
    base_url_env: str | None = None
    api_key_env: str = ""
    model: str = ""

    @model_validator(mode="after")
    def _configured(self) -> _ModelConnection:
        if self.enabled and (not (self.base_url or self.base_url_env) or not self.model):
            raise ValueError("enabled model connection requires a base URL and model")
        return self


class EmbeddingConnection(_ModelConnection):
    provider: Literal["qwen_dashscope", "openai_compatible"] = "qwen_dashscope"
    dimensions: int = Field(default=1024, gt=0)
    output_type: Literal["dense"] = "dense"
    document_template_version: int = Field(default=2, ge=1, le=2)
    query_instruct: str = "Retrieve personal memory facts relevant to the conversational query."


class VisionConnection(_ModelConnection):
    protocol: Literal["chat_completions"] = "chat_completions"


class ASRConnection(_ModelConnection):
    protocol: ASRProtocol = "chat_completions"


class SearchConnection(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: WebMode | None = None
    tavily_api_key_env: str = ""
    deepseek_api_key_env: str | None = None


# Only seed a new section. An explicit section can omit either service.
SEARCH_ENV_ALIASES = {
    "tavily_api_key_env": "TAVILY_API_KEY",
    "deepseek_api_key_env": "DEEPSEEK_SEARCH_API_KEY",
}

# Existing "search" key references belong to Tavily regardless of the active route.
SEARCH_TARGETS: dict[str, ExternalSearchBackend] = {
    "search": "tavily",
    "search.deepseek": "deepseek",
}


CONNECTION_MODELS: dict[
    str,
    type[EmbeddingConnection]
    | type[VisionConnection]
    | type[ASRConnection]
    | type[SearchConnection],
] = {
    "embedding": EmbeddingConnection,
    "vision": VisionConnection,
    "asr": ASRConnection,
    "search": SearchConnection,
}


# Public credential destination -> document section and alias field.
CONNECTION_KEYS = {
    **{name: (name, "api_key_env") for name in CONNECTION_MODELS if name != "search"},
    **{name: ("search", f"{backend}_api_key_env") for name, backend in SEARCH_TARGETS.items()},
}
