"""NoneBot2 application entrypoint and lifespan wiring."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from socket import socket
from typing import Any

import nonebot
import uvicorn
from fastapi import FastAPI
from nonebot.adapters.onebot.v11 import Bot
from nonebot.drivers.fastapi import Driver as FastAPIDriver
from sqlalchemy import select

from yuki.adapters.onebot.lifecycle import attach_snowluma_lifecycle_route
from yuki.adapters.onebot.provider_adapter import (
    SnowLumaOneBotAdapter,
)
from yuki.admin_api.http import attach_admin_api
from yuki.client_api.http import attach_client_api
from yuki.config import Settings
from yuki.container import ApplicationContainer, get_container, set_container
from yuki.external_agents.http import attach_external_agent_api
from yuki.gateway.registry import RegistryClosed
from yuki.health import HealthPayload, build_health_payload
from yuki.http_environment import load_http_environment
from yuki.identity.canonical_repository import IDENTITY_PLATFORM
from yuki.identity.db_models import PresenceModel
from yuki.logging import configure_logging
from yuki.persistence.instance_lock import SQLiteApplicationLock
from yuki.persistence.schema_guard import require_canonical_schema


def register_health_routes(app: FastAPI) -> None:
    """Keep process liveness separate from the database-backed diagnostic snapshot."""

    async def livez() -> dict[str, str]:
        # Docker only needs to know that the ASGI event loop can serve requests.
        # Dependency and worker diagnostics remain available at /healthz.
        return {"status": "alive"}

    async def healthz() -> HealthPayload:
        return await build_health_payload(get_container())

    app.add_api_route("/livez", livez, methods=["GET"])
    app.add_api_route("/healthz", healthz, methods=["GET"])


def bootstrap(settings: Settings | None = None) -> None:  # noqa: C901
    """Configure NoneBot, routes, adapters, plugins, and resource lifecycle."""

    load_http_environment()
    app_settings = settings or Settings()
    # Before nonebot.init: its own startup lines already pass Yuki's filter.
    configure_logging(app_settings.log_level)
    nonebot.init(
        driver="~fastapi",
        host=app_settings.app_host,
        port=app_settings.app_port,
        log_level=app_settings.log_level,
        onebot_access_token=app_settings.onebot_access_token or None,
    )
    driver = nonebot.get_driver()
    if app_settings.onebot_access_token:
        driver.register_adapter(SnowLumaOneBotAdapter)
    application_lock = SQLiteApplicationLock(app_settings.sqlite_path)
    container: ApplicationContainer | None = None

    @driver.on_bot_connect
    async def _on_bot_connect(bot: Bot) -> None:
        container = get_container()
        presence_id = None
        async with container.database.read_session() as session:
            presence = await session.scalar(
                select(PresenceModel).where(
                    PresenceModel.platform == IDENTITY_PLATFORM,
                    PresenceModel.external_account_id == str(bot.self_id),
                )
            )
            if presence is not None:
                presence_id = presence.id
        # Database resolution is asynchronous; the socket may already have
        # closed while it was pending. Bind only this still-live exact handle.
        try:
            container.gateway_registry.resolve_by_handle(bot)
        except RegistryClosed:
            return
        routes_settled = asyncio.Event()
        if presence_id is not None:
            container.gateway_registry.bind_presence(
                platform="qq",
                external_account_id=str(bot.self_id),
                presence_id=presence_id,
            )
            # Private history is scoped to this bound handle. Only group
            # recovery needs the ingest routes selected by reconciliation.
            container.onebot_catchup.schedule(
                bot, presence_id=presence_id, routes_settled=routes_settled
            )
        try:
            await container.route_monitor.on_connection_change()
        finally:
            # Failed probes do not invalidate existing pins.
            routes_settled.set()

    @driver.on_bot_disconnect
    async def _on_bot_disconnect(bot: Bot) -> None:
        container = get_container()
        async with container.database.read_session() as session:
            presence = await session.scalar(
                select(PresenceModel).where(
                    PresenceModel.platform == IDENTITY_PLATFORM,
                    PresenceModel.external_account_id == str(bot.self_id),
                )
            )
        if presence is not None:
            container.onebot_catchup.cancel_for_presence(presence.id, bot=bot)
        await container.route_monitor.on_connection_change()

    @driver.on_startup
    async def startup() -> None:
        nonlocal container
        application_lock.acquire()
        await require_canonical_schema(app_settings.database_url)
        container = await ApplicationContainer.create(app_settings)
        set_container(container)
        await container.start()

    if not isinstance(driver, FastAPIDriver):
        raise RuntimeError("FastAPI driver is required")
    framework_lifespan = driver.server_app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[Any]:
        failure: BaseException | None = None
        try:
            async with framework_lifespan(app) as state:
                yield state
        except BaseException as original:  # noqa: BLE001
            failure = original
        finally:
            # NoneBot joins its shielded connection hooks after adapter shutdown.
            # Their route reconciliation still owns the live application database.
            try:
                try:
                    if container is not None:
                        await container.close()
                finally:
                    application_lock.release()
            except BaseException as cleanup:  # noqa: BLE001
                if failure is None:
                    failure = cleanup
                else:
                    failure.__cause__ = cleanup
        if failure is not None:
            raise failure

    driver.server_app.router.lifespan_context = lifespan
    register_health_routes(driver.server_app)
    attach_snowluma_lifecycle_route(
        driver.server_app,
        lambda: container.onebot_monitor if container is not None else None,
        lambda: app_settings.onebot_access_token,
    )

    attach_admin_api(driver.server_app, lambda: get_container().admin_api)

    attach_client_api(driver.server_app, lambda: get_container().client_api)

    attach_external_agent_api(driver.server_app, lambda: get_container().external_agents)
    if app_settings.onebot_access_token:
        nonebot.load_plugin("yuki.plugins.ai_chat")


class YukiServer(uvicorn.Server):
    async def shutdown(self, sockets: list[socket] | None = None) -> None:
        # Uvicorn drains HTTP before lifespan shutdown. A Desktop SSE stream
        # needs its end marker now, while ordinary requests can still use SQLite.
        container = get_container()
        container.database.commit_hints.close()
        # Uvicorn also disconnects WebSockets before the service close hook.
        container.external_agents.begin_shutdown()
        await super().shutdown(sockets=sockets)


def run() -> None:
    """Serve NoneBot's ASGI app until SIGINT or SIGTERM."""

    bootstrap()
    driver = nonebot.get_driver()
    config = uvicorn.Config(
        nonebot.get_asgi(),
        host=str(driver.config.host),
        port=driver.config.port,
        log_config=None,  # Keep Yuki's structured logging.
        log_level="info",  # Avoid WebSocket frame logging even with application DEBUG.
        # Detect half-open reverse-WS sockets promptly after network drops.
        ws_ping_interval=10.0,
        ws_ping_timeout=10.0,
    )
    # Uvicorn replays captured signals after closing the application.
    with suppress(KeyboardInterrupt):
        YukiServer(config).run()


if __name__ == "__main__":
    run()
