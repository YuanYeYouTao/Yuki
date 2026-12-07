"""The plugin approval a durable plugin Work still depends on."""

from __future__ import annotations

from typing import TYPE_CHECKING

from yuki_plugin_sdk.permissions import PluginPermission

if TYPE_CHECKING:
    from yuki.plugin_host.facades import HostPluginContext
    from yuki.runtime.work_source import PluginInvocationWorkSource


def authorize_plugin_work(
    host: HostPluginContext | None, source: PluginInvocationWorkSource
) -> None:
    """The plugin still holds the approved revision and permission its Work was admitted under."""
    if host is None or source.approval_revision != host._services.approval_revision:
        raise ValueError("plugin_work_owner_changed")
    host._require(PluginPermission(source.permission), require_invocation=False)
