"""Connection-owned RPCs. A missing reply never authorizes another dispatch."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from typing import Any, Protocol
from uuid import uuid4


class DeviceOffline(ConnectionError):
    pass


class JsonSocket(Protocol):
    async def send_json(self, data: Any) -> None: ...

    async def close(self, code: int = 1000, reason: str | None = None) -> None: ...


class DeviceConnection:
    def __init__(self, device_id: str, socket: JsonSocket) -> None:
        self.device_id = device_id
        self.id = str(uuid4())
        self.socket = socket
        self.pending: dict[str, tuple[dict[str, Any], asyncio.Future[dict[str, Any]]]] = {}
        self.instances: set[str] = set()
        # Native actions each available instance declared on this very connection.
        self.declared: dict[str, frozenset[str]] = {}
        self.models: dict[str, list[str]] = {}
        # Operations whose native owner the connected process holds now, per available
        # instance declaring `followup` (#844). Memory only, gone with the connection.
        self.owners: dict[str, frozenset[str]] = {}
        # Original operations this connection answered without a record (for example
        # not_found). Diagnostic only, never a receipt, and gone with the connection.
        self.reconciliation: dict[str, str] = {}
        self.device_capabilities: dict[str, Any] = {}
        self._send_lock = asyncio.Lock()

    async def send(self, value: dict[str, Any]) -> None:
        async with self._send_lock:
            await self.socket.send_json(value)

    async def request(self, command: dict[str, Any]) -> dict[str, Any]:
        identity = command["id"]
        existing = self.pending.get(identity)
        if existing is not None:
            original, original_future = existing
            if original != command:
                raise ValueError("connector_request_idempotency_conflict")
            return await asyncio.shield(original_future)
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.pending[identity] = (deepcopy(command), future)
        try:
            await self.send(command)
            return await asyncio.shield(future)
        finally:
            entry = self.pending.get(identity)
            if entry is not None and entry[1] is future:
                self.pending.pop(identity, None)
            if not future.done():
                future.cancel()

    def respond(self, message: dict[str, Any]) -> None:
        entry = self.pending.get(message.get("id", ""))
        if entry is not None and not entry[1].done():
            future = entry[1]
            result = message.get("result")
            if isinstance(result, dict):
                future.set_result(result)
            else:
                error = message.get("error")
                future.set_result({"error": error, "executed": False, "pending": False})

    def disconnected(self) -> None:
        for _, future in self.pending.values():
            if not future.done():
                future.set_exception(DeviceOffline("device_disconnected"))


class DeviceConnections:
    def __init__(self) -> None:
        self._devices: dict[str, DeviceConnection] = {}

    def get(self, device_id: str) -> DeviceConnection:
        connection = self._devices.get(device_id)
        if connection is None:
            raise DeviceOffline("device_offline")
        return connection

    def online(self, device_id: str) -> bool:
        return device_id in self._devices

    def availability(self, device_id: str, local_id: str) -> dict[str, Any]:
        """Current instance facts common to the owner and an active grantee."""
        connection = self._devices.get(device_id)
        if connection is None or local_id not in connection.instances:
            return {"online": False}
        models = connection.models.get(local_id)
        return {"online": True, **({"models": models} if models else {})}

    def current(self, connection: DeviceConnection) -> bool:
        return self._devices.get(connection.device_id) is connection

    async def attach(self, connection: DeviceConnection) -> None:
        previous = self._devices.get(connection.device_id)
        self._devices[connection.device_id] = connection
        if previous is not None:
            previous.disconnected()
            await previous.socket.close(code=1000, reason="connection_replaced")

    def detach(self, connection: DeviceConnection) -> bool:
        current = self._devices.get(connection.device_id) is connection
        if current:
            self._devices.pop(connection.device_id)
        connection.disconnected()
        return current

    def active(self) -> tuple[DeviceConnection, ...]:
        return tuple(self._devices.values())

    async def close(self) -> None:
        connections = tuple(self._devices.values())
        self._devices.clear()
        for connection in connections:
            connection.disconnected()
        results = await asyncio.gather(
            *(connection.socket.close(code=1001) for connection in connections),
            return_exceptions=True,
        )
        errors = [result for result in results if isinstance(result, BaseException)]
        if errors:
            raise BaseExceptionGroup("connector transport shutdown failed", errors)
