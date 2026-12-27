"""Shared profile declarations for installation and subsequent private onboarding."""

import re

from yuki.deployment_setup.connection_check import ConnectionFacts
from yuki.model_runtime.models import ModelCapability, ModelSearchMode


def chat_capabilities(
    facts: ConnectionFacts,
    provider: str,
    protocol: str,
    base_url: str,
    model: str,
    search_mode: ModelSearchMode | None = None,
) -> list[str]:
    main_capabilities = ["tools", "structured_output", "long_context", "reasoning"]
    main_capabilities.extend(item.value for item in facts.media_capabilities)
    if search_mode in {ModelSearchMode.NATIVE, ModelSearchMode.BOTH}:
        main_capabilities.append("native_web_search")
    if (
        protocol == "responses"
        and provider == "openai"
        and base_url.rstrip("/") == "https://api.openai.com/v1"
    ):
        # OpenAI documents explicit breakpoints for GPT-5.6 and later. This is a
        # new-install default; adapters still obey the profile's declaration.
        version = re.match(r"gpt-(\d+)(?:\.(\d+))?(?:-|$)", model)
        if version and (int(version[1]), int(version[2] or 0)) >= (5, 6):
            main_capabilities.append(ModelCapability.PROMPT_CACHE_BREAKPOINTS.value)
    return main_capabilities
