"""Provider-aware OneBot v11 reverse WebSocket adapters."""

from __future__ import annotations

import logging
import threading
from collections.abc import Collection
from typing import ClassVar, Final, cast, override

from nonebot.adapters import Bot as BaseBot
from nonebot.adapters.onebot.v11 import Adapter as OneBotV11Adapter
from nonebot.drivers import ASGIMixin, WebSocket, WebSocketServerSetup
from yarl import URL

from yuki.adapters.onebot.lifecycle import process_onebot_monitor
from yuki.gateway.providers.snowluma import SNOWLUMA_PROVIDER_ID
from yuki.gateway.registry import process_registry

PROVIDER_CONFLICT_CATEGORY: Final[str] = "provider_conflict"
SNOWLUMA_REVERSE_WS_PATH: Final[str] = "/onebot/v11/snowluma/ws"

logger = logging.getLogger(__name__)


class ProviderConnectionGuard:
    """Reserve one process-wide active OneBot connection per external account."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._claims: dict[str, str] = {}

    def claim(
        self,
        *,
        external_account_id: str,
        provider_id: str,
        connected_account_ids: Collection[str],
    ) -> bool:
        """Claim an account before accepting a socket, or fail without replacing it."""

        account_id = str(external_account_id).strip()
        if not account_id:
            return False
        with self._lock:
            if account_id in connected_account_ids or account_id in self._claims:
                return False
            self._claims[account_id] = provider_id
            return True

    def release(self, *, external_account_id: str, provider_id: str) -> None:
        """Release only the claim owned by the disconnecting Provider."""

        account_id = str(external_account_id).strip()
        with self._lock:
            if self._claims.get(account_id) == provider_id:
                self._claims.pop(account_id, None)


_PROCESS_CONNECTION_GUARD = ProviderConnectionGuard()


class ProviderOneBotAdapter(OneBotV11Adapter):
    """OneBot adapter that rejects duplicate QQ connections before socket acceptance."""

    provider_id: ClassVar[str]

    @override
    def bot_connect(self, bot: BaseBot) -> None:
        # NoneBot dispatches connection hooks asynchronously. Register the exact
        # handle before it can dispatch an event or accept a replacement socket.
        registry = process_registry()
        if registry is None:
            raise RuntimeError("gateway_registry_unavailable")
        registry.connect(bot, provider_id=self.provider_id)
        monitor = process_onebot_monitor()
        try:
            super().bot_connect(bot)
        except BaseException:
            registry.disconnect(bot)
            raise
        if monitor is not None:
            monitor.on_connect(bot)

    @override
    def bot_disconnect(self, bot: BaseBot) -> None:
        # The disconnect hook may run after the next connection hook. Retire the
        # old handle here, in the socket lifecycle, before releasing its claim.
        monitor = process_onebot_monitor()
        if monitor is not None:
            monitor.on_disconnect(bot)
        registry = process_registry()
        if registry is not None:
            registry.disconnect(bot)
        super().bot_disconnect(bot)

    @override
    async def _handle_ws(self, websocket: WebSocket) -> None:
        # Refuse a socket without the access token before it can reserve the account,
        # hold that reservation while closing, or learn whether the account is online.
        refused = self._check_access_token(websocket.request)
        if refused is not None:
            await websocket.close(1008, cast(str, refused.content))
            return
        self_id = websocket.request.headers.get("x-self-id")
        if not self_id:
            await super()._handle_ws(websocket)
            return
        claimed = _PROCESS_CONNECTION_GUARD.claim(
            external_account_id=self_id,
            provider_id=self.provider_id,
            connected_account_ids=self.driver.bots,
        )
        if not claimed:
            logger.warning(
                "onebot_connection_rejected provider=%s category=%s",
                self.provider_id,
                PROVIDER_CONFLICT_CATEGORY,
            )
            await websocket.close(1008, PROVIDER_CONFLICT_CATEGORY)
            return
        monitor = process_onebot_monitor()
        if monitor is not None:
            monitor.register_socket(self_id, websocket)
        try:
            await super()._handle_ws(websocket)
        finally:
            if monitor is not None:
                monitor.clear_socket(self_id, websocket)
            _PROCESS_CONNECTION_GUARD.release(
                external_account_id=self_id,
                provider_id=self.provider_id,
            )


class SnowLumaOneBotAdapter(ProviderOneBotAdapter):
    """SnowLuma adapter exposing a dedicated reverse WebSocket endpoint."""

    provider_id = SNOWLUMA_PROVIDER_ID
    reverse_ws_paths: ClassVar[tuple[str, ...]] = (
        SNOWLUMA_REVERSE_WS_PATH,
        f"{SNOWLUMA_REVERSE_WS_PATH}/",
    )

    @classmethod
    @override
    def get_name(cls) -> str:
        return "OneBot V11 / SnowLuma"

    @override
    def _setup(self) -> None:
        if isinstance(self.driver, ASGIMixin):
            for index, path in enumerate(self.reverse_ws_paths):
                suffix = "" if index == 0 else " Slash"
                self.setup_websocket_server(
                    WebSocketServerSetup(
                        URL(path),
                        f"{self.get_name()} WS{suffix}",
                        self._handle_ws,
                    )
                )
        self.driver.on_shutdown(self._stop)


__all__ = [
    "PROVIDER_CONFLICT_CATEGORY",
    "SNOWLUMA_REVERSE_WS_PATH",
    "ProviderConnectionGuard",
    "ProviderOneBotAdapter",
    "SnowLumaOneBotAdapter",
]
