"""Resolve provider search defaults while preparing a model configuration."""

from __future__ import annotations

import os
from collections.abc import Mapping
from copy import deepcopy
from typing import Any

from yuki.llm.vendor_policy import search_endpoint
from yuki.model_runtime.connections import SEARCH_TARGETS
from yuki.web.models import WebMode


def _search_profile(
    profile: dict[str, Any], endpoint: str, found: tuple[str, str]
) -> dict[str, Any]:
    """The main connection's key and model, at the address and protocol that search."""
    search = deepcopy(profile)
    for field in (
        "wire_options",
        "search_mode",
        "read_backend",
        "search_connection",
        "thinking_mode",
        "reasoning_effort",
        "reasoning_effort_env",
    ):
        search.pop(field, None)
    protocol, address = found
    if address != endpoint:
        search.pop("base_url_env", None)
        search["base_url"] = address
    search.update(protocol=protocol, thinking_enabled=False, capabilities=["native_web_search"])
    return search


def _endpoint(profile: dict[str, Any], environment: Mapping[str, str] | None) -> str:
    if "base_url_env" not in profile:
        return str(profile.get("base_url", ""))
    name = profile["base_url_env"]
    return (environment or {}).get(name) or os.environ.get(name, "")


def normalize_model_search_document(  # noqa: C901
    document: dict[str, Any],
    *,
    environment: Mapping[str, str] | None = None,
    web_mode: WebMode = WebMode.NATIVE,
    search_backend: str = "model",
) -> dict[str, Any]:
    """Fill missing search choices without changing explicit connections or protocols.

    Apply only to the runtime catalog. Never persist generated connections.
    """
    result = deepcopy(document)
    backend = result.get("search_backend") or search_backend
    if web_mode is WebMode.DISABLED or backend == "deepseek_anthropic":
        return result
    result["search_backend"] = backend
    global_connection = result.get("search_connection")
    profiles = result["profiles"]
    routed = dict.fromkeys(
        result["routes"][task]
        for task in ("chat_agent", "plugin_agent_session")
        if task in result["routes"]
    )
    for profile_id in routed:
        profile = profiles.get(profile_id)
        if profile is None:
            continue  # The catalog reports unknown routes with their original identity.
        protocol = profile.get("protocol", "chat_completions")
        mode = profile.get("search_mode")
        if backend in SEARCH_TARGETS.values():
            # Explicit REST selection must not become an inline Messages tool of
            # the same name. Preserve pre-existing Tavily deployment semantics.
            if mode is None and backend != "tavily":
                profile["search_mode"] = (
                    "bridge" if profile.get("search_connection") else "external"
                )
            continue
        if mode in {"native", "both"} or profile.get("search_backend"):
            continue
        if profile.get("search_connection") or global_connection:
            if mode is None:
                profile["search_mode"] = "bridge"
            continue
        vendor = profile.get("provider", "").casefold()
        endpoint = _endpoint(profile, environment)
        found = search_endpoint(vendor, protocol, endpoint)
        if found is None:
            continue
        search_id = profile_id
        if found[0] != protocol:
            search_id = f"{profile_id}_search"
            index = 2
            while search_id in profiles:
                search_id = f"{profile_id}_search_{index}"
                index += 1
            profiles[search_id] = _search_profile(profile, endpoint, found)
        # Search is its own request: what a vendor finds inside the chat request is gone in
        # the next one, it takes page reading away, and an address that cannot search would
        # refuse the chat itself.
        profile["search_connection"] = search_id
        if mode is None:
            profile["search_mode"] = "bridge"
    return result
