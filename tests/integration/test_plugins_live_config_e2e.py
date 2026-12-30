"""A running plugin and HTTP client observe administrator changes between operations.

Failure modes established before implementation: a hook waits for a later inbound message
to see the default or loses its own timeout, a running scheduler keeps its initial ceiling,
shrinking that ceiling kills existing tasks or raises the manifest ceiling, activation
ignores declared slots, lifecycle timeouts and failure accounting still use startup values,
HTTP changes interrupt an old request or skip DNS, redirects, timeout or body enforcement.
"""

import asyncio
import json
from functools import partial
from pathlib import Path

import httpx
import pytest
from tests.support.manage_scene import ManageScene

from yuki.plugin_host.http_client import SafeHttpClient
from yuki_plugin_sdk.api import PLUGIN_API_VERSION
from yuki_plugin_sdk.errors import PluginPermissionError
from yuki_plugin_sdk.events import EventEnvelope, EventName

PLUGIN = "live-limits"


def _evidence(scenario, **data):
    path = Path("test-results/plugins-live") / f"{scenario}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def _install(tmp_path, *, service=False):
    root = tmp_path / "plugins" / PLUGIN
    root.mkdir(parents=True)
    (root / "plugin.toml").write_text(
        f'''id = "{PLUGIN}"
name = "Live limits"
description = "Plugin lifecycle and event fixture"
version = "1.0.0"
entrypoint = "plugin:Fixture"
plugin_api = "{PLUGIN_API_VERSION}"
yuki_requires = ">=3"
permissions = ["background.worker", "event.subscribe"]
[limits]
background_tasks = 2
''',
        encoding="utf-8",
    )
    (root / "plugin.py").write_text(
        f"""import asyncio
from yuki_plugin_sdk.events import EventName
from yuki_plugin_sdk.registrar import (
    BackgroundServiceMetadata, BackgroundServiceRegistration,
    EventHookMetadata, EventHookRegistration,
)

class Fixture:
    async def register(self, registrar):
        if {service!r}:
            metadata = BackgroundServiceMetadata(name="poll", max_concurrency=2)
            registrar.register_background_service(
                BackgroundServiceRegistration(metadata, asyncio.Event().wait)
            )
        for key, limit in [("default", None), ("explicit", 5.0)]:
            meta = EventHookMetadata(
                id=key, event=EventName.APPLICATION_STARTED, timeout_seconds=limit
            )
            registrar.register_event_hook(EventHookRegistration(meta, self.observe))

    async def start(self, context):
        await asyncio.sleep(0.06)
        self.tasks = []
        self.scheduler = context.scheduler

    async def observe(self, event):
        action = event.payload.get("action")
        if action == "add":
            self.tasks.append(self.scheduler.create_task("task", asyncio.Event().wait))
        elif action == "cancel":
            if not await self.scheduler.cancel(self.tasks.pop()):
                raise RuntimeError("task already stopped")
        else:
            await asyncio.sleep(0.06)

    async def stop(self):
        await asyncio.sleep(0.06)
""",
        encoding="utf-8",
    )


async def _set(scene, key, value):
    key = f"plugins.{key}"
    reply = await scene.admin(f"config set {key} {value}")
    assert (await scene.app.runtime_config.get_effective(key)).value == value, reply
    assert await scene.app.runtime_config.pending_restart_count() == 0


async def test_default_hook_and_running_plugin_scheduler(database, tmp_path, loopback_provider):
    _install(tmp_path)
    async with ManageScene(database, tmp_path, overrides={"plugin_system_enabled": True}) as scene:
        manager = scene.app.plugins.manager
        await manager.start()
        try:
            await manager.approve(PLUGIN, actor_user_id=scene.owner)
            assert (await manager.enable(PLUGIN, actor_user_id=scene.owner)).status == "running"

            async def publish(action):
                event = EventEnvelope(
                    name=EventName.APPLICATION_STARTED, payload={"action": action}
                )
                results = await scene.app.plugins.events.publish(event)
                return {row.hook_id: row.error_category for row in results}

            (receipt,) = await scene.say(
                "帮我改插件的默认事件超时", ["config set plugins.hook_timeout_seconds 0.01"]
            )
            assert "需要重启" not in receipt["output"]
            hooks = await publish("slow")
            assert hooks == {"default": "hook_timeout", "explicit": None}
            await scene.admin("config unset plugins.hook_timeout_seconds")
            success = {"default": None, "explicit": None}
            assert await publish("slow") == success
            await _set(scene, "background_task_limit", 1)
            first = await publish("add")
            assert list(first.values()).count("PluginPermissionError") == 1
            await _set(scene, "background_task_limit", 4)
            second = await publish("add")
            assert list(second.values()).count("PluginPermissionError") == 1
            await _set(scene, "background_task_limit", 1)
            assert await publish("cancel") == success
            _evidence("events", hook_timeout=hooks, reduced=first, manifest=second)
        finally:
            await manager.stop()


async def test_lifecycle_limits_preserve_failure_records(database, tmp_path, loopback_provider):
    _install(tmp_path, service=True)
    async with ManageScene(database, tmp_path, overrides={"plugin_system_enabled": True}) as scene:
        manager = scene.app.plugins.manager
        await manager.start()
        try:
            await manager.approve(PLUGIN, actor_user_id=scene.owner)
            await _set(scene, "background_task_limit", 1)
            slots = await manager.enable(PLUGIN, actor_user_id=scene.owner)
            assert slots.last_error_category == "PluginLifecycleError" and slots.failure_count == 1
            await _set(scene, "background_task_limit", 2)
            await _set(scene, "failure_disable_threshold", 2)
            await _set(scene, "start_timeout_seconds", 0.01)
            slow = await manager.enable(PLUGIN, actor_user_id=scene.owner)
            assert slow.last_error_category == "start_timeout" and slow.failure_count == 2
            assert not slow.enabled
            await scene.admin("config unset plugins.start_timeout_seconds")
            assert (await manager.enable(PLUGIN, actor_user_id=scene.owner)).status == "running"
            await _set(scene, "stop_timeout_seconds", 0.01)
        finally:
            await manager.stop()
        stopped = await scene.app.plugins.installations.get(PLUGIN)
        assert stopped.last_error_category == "stop_timeout" and stopped.failure_count == 1
        _evidence("lifecycle", failures=[row.last_error_category for row in (slots, slow, stopped)])


async def test_existing_plugin_http_client_uses_request_snapshot(
    database, tmp_path, loopback_provider, monkeypatch
):
    entered, released = asyncio.Event(), asyncio.Event()
    observed = []

    async def resolve(host, port):
        if host == "slow.example":
            await asyncio.sleep(0.06)
        return ("1.1.1.1",)

    async def answer(request):
        observed.append(request.extensions["timeout"]["read"])
        if request.url.path == "/wait":
            entered.set()
            await released.wait()
            return httpx.Response(302, headers={"Location": "/body"})
        return httpx.Response(200, content=b"12345")

    async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
        monkeypatch.setattr(
            "yuki.application.modules.plugins.SafeHttpClient",
            partial(SafeHttpClient, client=client, resolver=resolve),
        )
        async with ManageScene(database, tmp_path) as scene:
            http = scene.app.plugins.http

            async def get(url):
                return await http.request(
                    "GET", url, allowed_hosts=frozenset({"api.example", "slow.example"})
                )

            previous = asyncio.create_task(get("https://api.example/wait"))
            try:
                await asyncio.wait_for(entered.wait(), 3)
                await _set(scene, "http_timeout_seconds", 0.01)
                await _set(scene, "http_max_response_bytes", 4)
            finally:
                released.set()
                original = await previous
            assert original.ok
            limited = await get("https://api.example/body")
            assert limited.error_code == "http.response_too_large"
            assert observed[0] == observed[1] and observed[2] == 0.01
            slow = await get("https://slow.example/body")
            assert slow.error_code == "http.request_failed"
            with pytest.raises(PluginPermissionError):
                await get("https://other.example/body")
            await scene.admin("config unset plugins.http_max_response_bytes")
            assert (await get("https://api.example/body")).ok
            _evidence("http", timeouts=observed, dns=slow.error_code, body=limited.error_code)
