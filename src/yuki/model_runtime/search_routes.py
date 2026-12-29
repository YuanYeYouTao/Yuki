"""Resolve local web tools for the invoking profile and for direct plugin calls."""

from __future__ import annotations

from typing import TYPE_CHECKING

from yuki.model_runtime.connections import SEARCH_TARGETS
from yuki.model_runtime.models import ModelProfile, ModelSearchMode, ModelTask
from yuki.web.models import WebMode

if TYPE_CHECKING:
    from yuki.model_runtime.profiles import ModelProfileCatalog
    from yuki.settings_domains import WebSettings

SEARCH_TASKS = (ModelTask.CHAT_AGENT, ModelTask.PLUGIN_AGENT_SESSION)


def local_backend(catalog: ModelProfileCatalog, backend: str, profile: ModelProfile) -> str | None:
    """Return the selected local provider. No provider still permits direct page reading."""
    if profile.search_mode is ModelSearchMode.NATIVE:
        return None
    if profile.search_mode is ModelSearchMode.BRIDGE or profile.search_connection:
        return "model"
    if profile.search_backend:
        return profile.search_backend
    if backend in SEARCH_TARGETS.values():
        return backend
    return "model" if catalog.search_connection else None


def read_backend(profile: ModelProfile | None, search: str | None) -> str:
    """An unset reader follows the local search service, including Bridge's direct reader."""
    if profile and profile.read_backend and profile.search_mode is not ModelSearchMode.NATIVE:
        return profile.read_backend
    return search if search and search in SEARCH_TARGETS.values() else "direct"


def sdk_backend(catalog: ModelProfileCatalog, backend: str) -> str | None:
    """Only an inherited local route activates a shared default for context-free SDK calls."""
    for task in SEARCH_TASKS:
        profile = catalog.profiles[catalog.routes[task].profile_id]
        if not (profile.search_connection or profile.search_backend) and profile.search_mode in (
            None,
            ModelSearchMode.EXTERNAL,
            ModelSearchMode.BOTH,
        ):
            return local_backend(catalog, backend, profile)
    return None


def search_consumers(
    catalog: ModelProfileCatalog, settings: WebSettings
) -> dict[str, dict[str, str | None]]:
    """Project effective destinations without consulting or disclosing credential values."""
    mode = (catalog.search.mode if catalog.search else None) or settings.mode
    backend = catalog.search_backend or settings.web_search_backend

    def destination(profile: ModelProfile | None) -> dict[str, str | None]:
        selected = (
            local_backend(catalog, backend, profile) if profile else sdk_backend(catalog, backend)
        )
        search = selected
        read: str | None = read_backend(profile, selected)
        connection = None
        if mode is WebMode.DISABLED:
            search = read = "disabled"
        elif profile and profile.search_mode is ModelSearchMode.NATIVE:
            search, read = "native", None
        elif selected == "model":
            # A local model override or explicit Bridge always wins over global REST.
            connection = (
                profile.search_connection if profile else None
            ) or catalog.search_connection
            if not connection and profile:
                connection = profile.id
        return {
            "profile": profile.id if profile else None,
            "mode": profile.search_mode if profile else None,
            "search": search,
            "read": read,
            "connection": connection,
        }

    return {
        **{
            task.value: destination(catalog.profiles[catalog.routes[task].profile_id])
            for task in SEARCH_TASKS
        },
        "sdk": destination(None),
    }
