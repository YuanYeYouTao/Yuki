"""Shared notification installation for real wait, publication and Desktop cases."""

from yuki.plugin_host.notification_repository import PluginNotificationRepository
from yuki.plugin_host.repository import PluginInstallationRepository
from yuki_plugin_sdk import PLUGIN_API_VERSION

PLUGIN = "native-notification"
BRANCH = {"plugin_event": {"plugin_id": PLUGIN, "event_type": "done"}}


async def install(database):
    repository = PluginInstallationRepository(database)
    await repository.upsert_discovered(
        plugin_id=PLUGIN,
        name="Fixture",
        version="1.0",
        plugin_api=PLUGIN_API_VERSION,
        yuki_requires=">=3",
        entrypoint="fixture:Plugin",
        requested_permissions=(),
        manifest_hash="a" * 64,
    )
    await repository.approve(PLUGIN)
    await repository.set_enabled(PLUGIN, enabled=True)
    await repository.set_status(PLUGIN, status="running")
    return PluginNotificationRepository(database)
