"""A failed start still reports the plugin's own stop() failure during rollback.

Failure cases, listed before the code change:
- start() raises and stop() raises -> warning with the exception type.
- start() raises and stop() outlives the stop timeout -> warning ``stop_timeout``.
- start() raises and stop() raises CancelledError -> warning ``CancelledError``.
- start() raises and stop() succeeds -> no stop warning.
In every case the rollback still finishes: the plugin is not running and the
start failure is recorded.
"""

import logging

import pytest
from tests.support.plugin_services import plugin_context

from yuki import __version__
from yuki.plugin_host.discovery import PluginDiscovery
from yuki.plugin_host.event_bus import PluginEventBus
from yuki.plugin_host.extension_registry import ExtensionRegistry
from yuki.plugin_host.loader import PluginLoader
from yuki.plugin_host.manager import PluginManager
from yuki.plugin_host.repository import PluginInstallationRepository
from yuki_plugin_sdk.api import PLUGIN_API_VERSION

PLUGIN = "test.start-rollback-stop"

STOPS = {
    "raise": 'raise RuntimeError("stop failed")',
    "hang": "await asyncio.Event().wait()",
    "cancel": "raise asyncio.CancelledError()",
    "ok": "pass",
}


@pytest.mark.parametrize(
    ("stop", "category"),
    [
        ("raise", "RuntimeError"),
        ("hang", "stop_timeout"),
        ("cancel", "CancelledError"),
        ("ok", None),
    ],
)
async def test_start_rollback_reports_stop_failure(database, tmp_path, caplog, stop, category):
    directory = tmp_path / "plugins" / PLUGIN
    directory.mkdir(parents=True)
    (directory / "plugin.toml").write_text(
        f'''id = "{PLUGIN}"
name = "Start rollback"
description = "start fails, then stop behaves as parametrized"
version = "1.0.0"
entrypoint = "plugin:Fixture"
plugin_api = "{PLUGIN_API_VERSION}"
yuki_requires = ">=3"
permissions = []
''',
        encoding="utf-8",
    )
    (directory / "plugin.py").write_text(
        f"""import asyncio

class Fixture:
    async def register(self, r):
        pass
    async def start(self, context):
        raise RuntimeError("start failed")
    async def stop(self):
        {STOPS[stop]}
""",
        encoding="utf-8",
    )
    installations = PluginInstallationRepository(database)
    manager = PluginManager(
        enabled=True,
        discovery=PluginDiscovery(tmp_path / "plugins", yuki_version=__version__),
        installations=installations,
        loader=PluginLoader(),
        extensions=ExtensionRegistry(),
        event_bus=PluginEventBus(),
        context_factory=lambda manifest, permissions: plugin_context(
            database, plugin_id=manifest.id, approved_permissions=permissions
        ),
        stop_timeout_seconds=0.05,
    )
    await manager.start()
    try:
        await manager.approve(PLUGIN, actor_user_id="9000")
        with caplog.at_level(logging.WARNING, logger="yuki.plugin_host.manager"):
            await manager.enable(PLUGIN, actor_user_id="9000")
        assert manager.running_plugin_ids == ()
        record = await installations.get(PLUGIN)
        assert record.last_error_category == "RuntimeError"
        reported = [
            message
            for message in caplog.messages
            if message.startswith("plugin_start_rollback_stop_failed")
        ]
        assert reported == (
            [f"plugin_start_rollback_stop_failed plugin_id={PLUGIN} error_category={category}"]
            if category is not None
            else []
        )
    finally:
        await manager.stop()
