"""OneBot / SnowLuma live connection telemetry, stale-socket reaping, and health projection."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import logging
import os
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, Header
from fastapi.responses import JSONResponse

from yuki.client_api import snowluma_display
from yuki.gateway.registry import GatewayConnectionRegistry

logger = logging.getLogger(__name__)

DEFAULT_HEARTBEAT_INTERVAL_MS = 30_000
DEFAULT_STALE_MIN_SECONDS = 75.0
DEFAULT_STALE_MULTIPLIER = 2.5
DEFAULT_CHECK_INTERVAL_SECONDS = 15.0
DEFAULT_PROBE_TIMEOUT_SECONDS = 5.0


@dataclass
class _TrackedHandle:
    bot: object
    self_id: str
    websocket: Any | None
    connected_at: datetime
    connected_mono: float
    last_activity_mono: float
    last_heartbeat_mono: float | None = None
    heartbeat_interval_ms: int = DEFAULT_HEARTBEAT_INTERVAL_MS
    online: bool = True
    good: bool = True
    stale: bool = False
    last_success_at: datetime | None = None


class OneBotConnectionMonitor:
    """Tracks live OneBot handles, heartbeat/status health, and quiet state for safe restarts."""

    def __init__(
        self,
        registry: GatewayConnectionRegistry,
        *,
        onebot_access_token: str = "",
        check_interval_seconds: float = DEFAULT_CHECK_INTERVAL_SECONDS,
        stale_min_seconds: float = DEFAULT_STALE_MIN_SECONDS,
        stale_multiplier: float = DEFAULT_STALE_MULTIPLIER,
        probe_timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
    ) -> None:
        self._registry = registry
        self._onebot_access_token = onebot_access_token.strip()
        self._check_interval_seconds = max(0.05, check_interval_seconds)
        self._stale_min_seconds = max(0.1, stale_min_seconds)
        self._stale_multiplier = max(1.0, stale_multiplier)
        self._probe_timeout_seconds = max(0.1, probe_timeout_seconds)
        self._lock = threading.RLock()
        self._handles: dict[int, _TrackedHandle] = {}
        self._pending_sockets: dict[str, Any] = {}
        self._disconnected_at: dict[str, datetime] = {}
        self._had_disconnect = False
        self._last_success_at: datetime | None = None
        self._in_flight_count = 0
        self._display_active_count = 0
        self._last_message_activity_mono: float | None = None
        self._task: asyncio.Task[None] | None = None

    @property
    def configured_token(self) -> str:
        return self._onebot_access_token

    def snowluma_configured(self) -> bool:
        profiles = {
            token.strip().casefold()
            for token in os.environ.get("COMPOSE_PROFILES", "").split(",")
            if token.strip()
        }
        return "snowluma" in profiles or snowluma_display.configured()

    def register_socket(self, self_id: str, websocket: Any) -> None:
        with self._lock:
            self._pending_sockets[str(self_id).strip()] = websocket

    def clear_socket(self, self_id: str, websocket: Any) -> None:
        key = str(self_id).strip()
        with self._lock:
            if self._pending_sockets.get(key) is websocket:
                self._pending_sockets.pop(key, None)

    def on_connect(self, bot: object, *, websocket: Any | None = None) -> None:
        self_id = str(getattr(bot, "self_id", "")).strip()
        now = datetime.now(UTC)
        now_mono = time.monotonic()
        with self._lock:
            bound_ws = (
                websocket
                if websocket is not None
                else self._pending_sockets.pop(self_id, None)
            )
            self._handles[id(bot)] = _TrackedHandle(
                bot=bot,
                self_id=self_id,
                websocket=bound_ws,
                connected_at=now,
                connected_mono=now_mono,
                last_activity_mono=now_mono,
                online=True,
                good=True,
                stale=False,
                last_success_at=now,
            )
            self._last_success_at = now

    def on_disconnect(self, bot: object) -> None:
        self_id = str(getattr(bot, "self_id", "")).strip()
        now = datetime.now(UTC)
        with self._lock:
            removed = self._handles.pop(id(bot), None)
            if removed is not None and removed.self_id:
                self_id = removed.self_id
            if self_id:
                self._disconnected_at[self_id] = now
                self._had_disconnect = True

    def disconnected_at(self, self_id: str) -> datetime | None:
        with self._lock:
            return self._disconnected_at.get(str(self_id).strip())

    def record_activity(self, bot: object | None = None) -> None:
        now_mono = time.monotonic()
        with self._lock:
            self._last_message_activity_mono = now_mono
            if bot is not None:
                tracked = self._handles.get(id(bot))
                if tracked is not None:
                    tracked.last_activity_mono = now_mono

    def record_lifecycle(self, bot: object, status: dict[str, Any] | None = None) -> None:
        self._apply_status(bot, status=status, interval_ms=None, is_heartbeat=True)

    def record_heartbeat(
        self,
        bot: object,
        *,
        status: dict[str, Any] | None = None,
        interval_ms: int | None = None,
    ) -> None:
        self._apply_status(bot, status=status, interval_ms=interval_ms, is_heartbeat=True)

    def record_bot_status(self, bot: object, *, online: bool) -> None:
        now = datetime.now(UTC)
        now_mono = time.monotonic()
        with self._lock:
            tracked = self._ensure_handle_locked(bot, now, now_mono)
            tracked.online = bool(online)
            tracked.last_activity_mono = now_mono
            tracked.last_heartbeat_mono = now_mono
            tracked.stale = False
            if tracked.online and tracked.good:
                tracked.last_success_at = now
                self._last_success_at = now

    def _ensure_handle_locked(self, bot: object, now: datetime, now_mono: float) -> _TrackedHandle:
        tracked = self._handles.get(id(bot))
        if tracked is None:
            tracked = _TrackedHandle(
                bot=bot,
                self_id=str(getattr(bot, "self_id", "")).strip(),
                websocket=None,
                connected_at=now,
                connected_mono=now_mono,
                last_activity_mono=now_mono,
            )
            self._handles[id(bot)] = tracked
        return tracked

    def _apply_status(
        self,
        bot: object,
        *,
        status: dict[str, Any] | None,
        interval_ms: int | None,
        is_heartbeat: bool,
    ) -> None:
        now = datetime.now(UTC)
        now_mono = time.monotonic()
        with self._lock:
            tracked = self._ensure_handle_locked(bot, now, now_mono)
            tracked.last_activity_mono = now_mono
            if is_heartbeat:
                tracked.last_heartbeat_mono = now_mono
                tracked.stale = False
            if (
                isinstance(interval_ms, int)
                and not isinstance(interval_ms, bool)
                and interval_ms > 0
            ):
                tracked.heartbeat_interval_ms = interval_ms
            if isinstance(status, dict):
                if isinstance(status.get("online"), bool):
                    tracked.online = status["online"]
                if isinstance(status.get("good"), bool):
                    tracked.good = status["good"]
            if tracked.online and tracked.good:
                tracked.last_success_at = now
                self._last_success_at = now

    @contextlib.contextmanager
    def track_in_flight(self, bot: object | None = None) -> Iterator[None]:
        with self._lock:
            self._in_flight_count += 1
            self._last_message_activity_mono = time.monotonic()
            if bot is not None:
                tracked = self._handles.get(id(bot))
                if tracked is not None:
                    tracked.last_activity_mono = self._last_message_activity_mono
        try:
            yield
        finally:
            with self._lock:
                self._in_flight_count = max(0, self._in_flight_count - 1)
                self._last_message_activity_mono = time.monotonic()

    @contextlib.contextmanager
    def track_display(self) -> Iterator[None]:
        with self._lock:
            self._display_active_count += 1
        try:
            yield
        finally:
            with self._lock:
                self._display_active_count = max(0, self._display_active_count - 1)

    def _is_handle_stale_locked(self, tracked: _TrackedHandle, now_mono: float) -> bool:
        if tracked.stale:
            return True
        anchor = (
            tracked.last_heartbeat_mono
            if tracked.last_heartbeat_mono is not None
            else tracked.connected_mono
        )
        deadline = max(
            self._stale_min_seconds,
            (tracked.heartbeat_interval_ms / 1000.0) * self._stale_multiplier,
        )
        return (now_mono - anchor) > deadline

    async def _probe_single_handle(
        self, handle_id: int, bot: object, self_id: str, websocket: Any
    ) -> bool:
        if await self._probe_status_api(bot, self_id):
            return False
        with self._lock:
            current = self._handles.get(handle_id)
            if current is None or current.bot is not bot:
                return False
            current.stale = True
        target_ws = self._resolve_exact_socket(bot, self_id, websocket)
        if target_ws is None or getattr(target_ws, "closed", False):
            return False
        logger.warning("onebot_closing_stale_socket self_id=%s", self_id)
        with contextlib.suppress(Exception):
            await target_ws.close(1001, "heartbeat_timeout")
            return True
        return False

    async def _probe_status_api(self, bot: object, self_id: str) -> bool:
        call_api = getattr(bot, "call_api", None)
        if not callable(call_api):
            return False
        try:
            result = await asyncio.wait_for(
                call_api("get_status"),
                timeout=self._probe_timeout_seconds,
            )
            self._apply_status(
                bot,
                status=result if isinstance(result, dict) else None,
                interval_ms=None,
                is_heartbeat=True,
            )
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "onebot_heartbeat_probe_failed self_id=%s category=%s",
                self_id,
                type(exc).__name__,
            )
            return False

    @staticmethod
    def _resolve_exact_socket(bot: object, self_id: str, websocket: Any) -> Any:
        adapter = getattr(bot, "adapter", None)
        adapter_bots = getattr(adapter, "bots", None)
        if isinstance(adapter_bots, dict) and adapter_bots.get(self_id) is not bot:
            return None
        if websocket is not None:
            return websocket
        connections = getattr(adapter, "connections", None)
        if (
            isinstance(connections, dict)
            and isinstance(adapter_bots, dict)
            and adapter_bots.get(self_id) is bot
        ):
            return connections.get(self_id)
        return None

    async def probe_stale_connections(self) -> int:
        """Probe silent handles via get_status and close confirmed-dead exact sockets."""
        now_mono = time.monotonic()
        with self._lock:
            candidates = [
                (handle_id, tracked.bot, tracked.self_id, tracked.websocket)
                for handle_id, tracked in list(self._handles.items())
                if self._is_handle_stale_locked(tracked, now_mono)
            ]
        closed_count = 0
        for handle_id, bot, self_id, websocket in candidates:
            if await self._probe_single_handle(handle_id, bot, self_id, websocket):
                closed_count += 1
        return closed_count

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return

        async def _loop() -> None:
            while True:
                await asyncio.sleep(self._check_interval_seconds)
                try:
                    await self.probe_stale_connections()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception("onebot_heartbeat_monitor_tick_failed")

        self._task = asyncio.create_task(_loop(), name="onebot-heartbeat-monitor")

    async def close(self) -> None:
        task = self._task
        self._task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def health(self) -> dict[str, object] | None:
        """Project truthful QQ/OneBot health from Registry + heartbeat telemetry."""
        now_mono = time.monotonic()
        active_in_registry = self._registry.has_any_active(platform="qq")
        with self._lock:
            last_success = self._last_success_at.isoformat() if self._last_success_at else None
            if active_in_registry:
                live_states: list[_TrackedHandle] = []
                for tracked in self._handles.values():
                    try:
                        self._registry.resolve_by_handle(tracked.bot)
                    except Exception:  # noqa: BLE001
                        continue
                    live_states.append(tracked)
                error_category: str | None = None
                healthy = True
                if any(not item.online for item in live_states):
                    healthy = False
                    error_category = "qq_offline"
                elif any(not item.good for item in live_states):
                    healthy = False
                    error_category = "snowluma_receive_stalled"
                elif any(self._is_handle_stale_locked(item, now_mono) for item in live_states):
                    healthy = False
                    error_category = "heartbeat_stale"
                success_times = [
                    item.last_success_at for item in live_states if item.last_success_at
                ]
                if success_times:
                    last_success = max(success_times).isoformat()
                return {
                    "enabled": True,
                    "running": True,
                    "healthy": healthy,
                    "last_error_category": error_category,
                    "last_success_at": last_success,
                }
            if self._had_disconnect:
                return {
                    "enabled": True,
                    "running": False,
                    "healthy": False,
                    "last_error_category": "disconnected",
                    "last_success_at": last_success,
                }
            if self.snowluma_configured():
                return {
                    "enabled": True,
                    "running": False,
                    "healthy": None,
                    "last_error_category": None,
                    "last_success_at": last_success,
                }
            # No bundled SnowLuma and no observed OneBot session yet: defer to DB Presence state
            # so external/standalone OneBot cold-start disconnects remain visible.
            return None

    def lifecycle_state(self) -> dict[str, object]:
        """Credential-free quiet/online snapshot for the SnowLuma in-container watchdog."""
        now_mono = time.monotonic()
        active_in_registry = self._registry.has_any_active(platform="qq")
        with self._lock:
            live_states: list[_TrackedHandle] = []
            if active_in_registry:
                for tracked in self._handles.values():
                    try:
                        self._registry.resolve_by_handle(tracked.bot)
                    except Exception:  # noqa: BLE001
                        continue
                    live_states.append(tracked)
            online = bool(active_in_registry and all(item.online for item in live_states))
            good = bool(
                online
                and all(
                    item.good and not self._is_handle_stale_locked(item, now_mono)
                    for item in live_states
                )
            )
            quiet_seconds = (
                max(0.0, now_mono - self._last_message_activity_mono)
                if self._last_message_activity_mono is not None
                else 86400.0
            )
            return {
                "connected": active_in_registry,
                "online": online,
                "good": good,
                "in_flight_count": self._in_flight_count,
                "quiet_seconds": round(quiet_seconds, 2),
                "display_active": self._display_active_count > 0,
            }


def attach_snowluma_lifecycle_route(
    app: FastAPI,
    monitor_provider: Any,
    token_provider: Any,
) -> None:
    """Expose GET /onebot/v11/snowluma/lifecycle-state authenticated by ONEBOT_ACCESS_TOKEN."""

    async def lifecycle_state(
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        expected = str(token_provider() or "").strip()
        if not expected:
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
        provided = ""
        if authorization and authorization.lower().startswith("bearer "):
            provided = authorization[7:].strip()
        if not provided or not hmac.compare_digest(provided, expected):
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
        monitor: OneBotConnectionMonitor | None = monitor_provider()
        if monitor is None:
            return JSONResponse({"detail": "unavailable"}, status_code=503)
        return JSONResponse(monitor.lifecycle_state(), status_code=200)

    app.add_api_route(
        "/onebot/v11/snowluma/lifecycle-state",
        lifecycle_state,
        methods=["GET"],
    )


_PROCESS_ONEBOT_MONITOR: OneBotConnectionMonitor | None = None


def configure_process_onebot_monitor(monitor: OneBotConnectionMonitor | None) -> None:
    global _PROCESS_ONEBOT_MONITOR
    _PROCESS_ONEBOT_MONITOR = monitor


def process_onebot_monitor() -> OneBotConnectionMonitor | None:
    return _PROCESS_ONEBOT_MONITOR
