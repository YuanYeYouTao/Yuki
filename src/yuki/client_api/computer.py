"""Paired-client computer reads, tickets, Manager observations and RFB proxy."""

from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import WebSocket, WebSocketDisconnect
from sqlalchemy import func, literal, select
from sqlalchemy.orm import aliased
from starlette.websockets import WebSocketState

from yuki.client_api import snowluma_display
from yuki.client_api.computer_commands import (
    ComputerCommands,
    public_control,
    public_restore,
    public_snapshot,
    release_key,
)
from yuki.client_api.db_models import ClientDeviceModel
from yuki.client_api.errors import ClientError
from yuki.client_api.identity import ClientIdentityService, ClientPrincipal
from yuki.client_api.rfb import RfbInputFilter
from yuki.identity.authority import person_is_superuser
from yuki.identity.db_models import CanonicalPersonModel
from yuki.runtime.work_schema_v1 import work
from yuki.sandbox.client import SandboxClient
from yuki.sandbox.protocol import read_protocol_line


class _Display:
    """The ASGI request owns the transport. Other tasks only signal changes."""

    def __init__(self, qq: bool) -> None:
        self.qq = qq
        self.changed = asyncio.Event()
        self.closed: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    async def run(self, *tasks: asyncio.Task[None]) -> int:
        try:
            done, _ = await asyncio.wait([*tasks, self.closed], return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
            return 1012 if self.closed.done() else 1000
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


class ClientComputer:
    def __init__(self, identity: ClientIdentityService, sandbox: SandboxClient) -> None:
        self.identity, self.sandbox = identity, sandbox
        self.commands = ComputerCommands(identity, sandbox)
        self.snapshot: dict[str, Any] | None = None
        self.connected = False
        self.revision = self._public_revision = 0
        self._tickets: dict[str, tuple[float, ClientPrincipal, bool, bool]] = {}
        self._qq_controller: WebSocket | None = None
        self._online: dict[str, int] = {}
        self._streams: dict[WebSocket, _Display] = {}
        self._tasks: list[asyncio.Task[None]] = []
        self._lease_lock = asyncio.Lock()
        self._revoked_lease: tuple[str, str] | None = None
        self._lifecycle_lock = asyncio.Lock()

    def visible_revision(self, privileged: bool) -> int:
        return self.revision if privileged else self._public_revision

    def device_connection(
        self, device_id: str, delta: int, *, exclude: asyncio.Queue[bool] | None = None
    ) -> None:
        previous = self._online.get(device_id, 0)
        current = previous + delta
        if current:
            self._online[device_id] = current
        else:
            self._online.pop(device_id, None)
        # Only a human controller's online flag appears in control_view.
        control = (self.snapshot or {}).get("control", {})
        if (
            bool(previous) != bool(current)
            and control.get("holder") == "human"
            and control["device_id"] == device_id
        ):
            self.revision += 1
            self.identity.database.commit_hints.computer_changed(holders_only=True, exclude=exclude)

    def control_view(self, control: dict[str, Any]) -> dict[str, Any]:
        result = public_control(control)
        if control.get("holder") == "human":
            result["device_online"] = bool(self._online.get(control["device_id"]))
        return result

    async def authenticate(self, principal: ClientPrincipal) -> ClientPrincipal:
        async with self.identity.database.read_session() as reader:
            return await self.identity.require_superuser(reader, principal)

    async def rpc(self, method: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self.sandbox.execute(method, args or {}, request_id=str(uuid4()))

    def help_for(self, work_id: str) -> bool:
        return any(
            item["kind"] == "help" and item.get("work_id") == work_id
            for item in (self.snapshot or {}).get("help_requests", [])
        )

    def run_kind(self, run_id: str, work_id: str) -> str | None:
        return next(
            (
                "help_request" if item["kind"] == "help" else "wait_control"
                for item in (self.snapshot or {}).get("help_requests", [])
                if item["run_id"] == run_id and item.get("work_id") == work_id
            ),
            None,
        )

    async def environment(self, principal: ClientPrincipal) -> dict[str, Any]:
        status, display, snapshot = await asyncio.gather(
            self.rpc("environment_status"), self.rpc("display_status"), self.rpc("control_get")
        )
        async with self.identity.database.read_session() as reader:
            principal = await self.identity.require_principal(reader, principal)
            privileged = await person_is_superuser(reader, principal.source_person_id)
        available = "error" not in status and type(status.get("ready")) is bool
        known_control = snapshot.get("control") if "error" not in snapshot else None
        return {
            "state": ("running" if status["ready"] else "stopped") if available else "unavailable",
            "display": display.get("display", "unavailable"),
            "generation": status.get("generation"),
            "control": self.control_view(known_control)
            if privileged and isinstance(known_control, dict)
            else None,
            "help_requested": any(
                item["kind"] == "help" for item in snapshot.get("help_requests", [])
            )
            if privileged and "error" not in snapshot
            else None,
        }

    async def get(self, principal: ClientPrincipal) -> dict[str, Any]:
        principal = await self.authenticate(principal)
        await self.start()
        status, display, snapshot, browser = await asyncio.gather(
            self.rpc("environment_status"),
            self.rpc("display_status"),
            self.rpc("control_get"),
            self.rpc("tabs_list"),
        )
        tabs = browser.get("tabs", [])
        work_ids = {tab["work_id"] for tab in tabs if tab.get("work_id")}
        async with self.identity.database.read_session() as reader:
            states: dict[str, str] = (
                {
                    row.id: row.state
                    for row in (
                        await reader.execute(
                            select(work.c.id, work.c.state).where(work.c.id.in_(work_ids))
                        )
                    ).all()
                }
                if work_ids
                else {}
            )
        await self.authenticate(principal)
        return {
            "environment": ("running" if status["ready"] else "stopped")
            if "error" not in status
            else "unavailable",
            "display": display.get("display", "unavailable"),
            "control": self.control_view(snapshot["control"]) if "error" not in snapshot else None,
            "help_requests": [
                {key: item[key] for key in ("wait_id", "kind", "work_id", "note", "since")}
                for item in snapshot.get("help_requests", [])
            ],
            "snowluma_display": snowluma_display.configured(),
            "tabs": [
                {
                    "target_id": tab["target_id"],
                    "title": tab.get("title", ""),
                    "url_host": urlsplit(tab.get("url", "")).hostname or "",
                    "work_id": tab.get("work_id") if tab.get("work_id") in states else None,
                    "work_state": states.get(tab.get("work_id")),
                    "ownership": "work" if tab.get("work_id") in states else "unknown",
                }
                for tab in tabs
            ],
            "tabs_available": browser.get("available", "error" not in browser),
            "resources": {key: status["limits"][key] for key in ("memory_mib", "cpus")}
            if status.get("limits")
            else None,
            "snapshots": [public_snapshot(item) for item in status["snapshots"]]
            if "snapshots" in status
            else None,
            "snapshot_keep": status.get("snapshot_keep"),
            "last_restore": public_restore(status["last_restore"])
            if status.get("last_restore")
            else None,
            "idle_sleep_minutes": status.get("idle_sleep_minutes"),
            "session": status.get("session"),
            "revision": self.revision,
        }

    async def command(
        self, principal: ClientPrincipal, request_id: str, action: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
        principal = await self.authenticate(principal)
        await self.start()

        async def confirm_sleep() -> None:
            current = await self.get(principal)
            active = [
                tab
                for tab in current["tabs"]
                if tab["ownership"] == "work"
                and tab["work_state"] not in {"completed", "failed", "cancelled"}
            ]
            if active or (current["control"] or {}).get("holder") == "agent":
                raise ClientError(
                    "precondition_failed",
                    details={
                        "tabs": active,
                        "unknown_tabs": sum(
                            tab["ownership"] == "unknown" for tab in current["tabs"]
                        ),
                        "control": current["control"],
                    },
                )

        async def confirm_restore() -> None:
            # Restoring ends every run in the environment: name what would be interrupted.
            current = await self.get(principal)
            status = await self.rpc("environment_status")
            active = [
                tab
                for tab in current["tabs"]
                if tab["ownership"] == "work"
                and tab["work_state"] not in {"completed", "failed", "cancelled"}
            ]
            runs = [
                {"run_id": run["run_id"], "status": run["status"]}
                for run in status.get("active_runs", [])
            ]
            if active or runs or (current["control"] or {}).get("holder") == "agent":
                raise ClientError(
                    "precondition_failed",
                    details={"tabs": active, "runs": runs, "control": current["control"]},
                )

        before_effect = (
            confirm_sleep
            if action == "sleep" and not payload.get("confirm_active_work_tabs")
            else confirm_restore
            if action == "restore" and not payload.get("confirm_active_work")
            else None
        )
        return await self.commands.execute(
            principal, request_id, action, payload, before_effect=before_effect
        )

    async def ticket(
        self,
        principal: ClientPrincipal,
        root_path: str = "",
        *,
        qq: bool = False,
        control: bool = False,
    ) -> dict[str, Any]:
        principal = await self.authenticate(principal)
        await self.start()
        if qq and not snowluma_display.configured():
            raise ClientError("not_found")
        if qq and control and self._qq_controller is not None:
            raise ClientError("precondition_failed", details={"reason": "qq_display_in_use"})
        now = time.monotonic()
        self._tickets = {key: value for key, value in self._tickets.items() if value[0] > now}
        ticket = secrets.token_urlsafe(32)
        self._tickets[ticket] = (now + 60, principal, qq, control)
        return {
            "ticket": ticket,
            "expires_at": (datetime.now(UTC) + timedelta(seconds=60)).isoformat(),
            "ws_path": root_path.rstrip("/") + "/client/v1/computer/display",
        }

    async def files(
        self, principal: ClientPrincipal, path: str, after: str | None, limit: int
    ) -> dict[str, Any]:
        await self.authenticate(principal)
        result = await self.rpc("files_list", {"path": path, "after": after or "", "limit": limit})
        if result.get("error"):
            raise ClientError("not_found")
        await self.authenticate(principal)
        return result

    async def content(
        self, principal: ClientPrincipal, path: str
    ) -> tuple[dict[str, Any], AsyncIterator[bytes], Callable[[], Awaitable[None]]]:
        await self.authenticate(principal)
        stack = AsyncExitStack()
        try:
            metadata, reader, _ = await stack.enter_async_context(
                self.sandbox.stream("files_read", {"path": path})
            )
        except (OSError, ValueError):
            raise ClientError("not_found") from None
        try:
            await self.authenticate(principal)
        except BaseException:
            await stack.aclose()
            raise

        async def body() -> AsyncIterator[bytes]:
            try:
                while data := await reader.read(65536):
                    await self.authenticate(principal)
                    yield data
            finally:
                await stack.aclose()

        return metadata, body(), stack.aclose

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if any(task.done() for task in self._tasks):
                for task in self._tasks:
                    if task.done():
                        task.result()
                await self._close_locked()
            if not self._tasks and not self.identity.database.commit_hints.closed:
                self._tasks = [
                    asyncio.create_task(self._watch()),
                    asyncio.create_task(self._authority_watch()),
                ]

    async def close(self) -> None:
        async with self._lifecycle_lock:
            await self._close_locked()

    async def _close_locked(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self.connected = False
        self._close_streams()
        # A cancelled observer may have issued the return without seeing its receipt.
        if self._revoked_lease:
            await self._return_lease(*self._revoked_lease)

    def _close_streams(self, *, sandbox_only: bool = False) -> None:
        for screen in self._streams.values():
            if sandbox_only and screen.qq:
                continue
            if not screen.closed.done():
                screen.closed.set_result(None)

    def _environment_changed(self) -> None:
        self.revision += 1
        self._public_revision = self.revision
        self.identity.database.commit_hints.computer_changed()

    async def _watch(self) -> None:
        while not self.identity.database.commit_hints.closed:
            try:
                async with self.sandbox.stream("control_watch", {}) as (snapshot, reader, _):
                    while True:
                        if not isinstance(snapshot, dict) or not isinstance(
                            snapshot.get("control"), dict
                        ):
                            raise ValueError("invalid_control_snapshot")
                        self.snapshot, self.connected = snapshot, True
                        self._environment_changed()
                        await self._authority_changed()
                        snapshot = json.loads(await read_protocol_line(reader))
            except NotImplementedError:
                return
            except (OSError, ValueError, TimeoutError) as exc:
                if self.connected:
                    self.connected, self.snapshot = False, None
                    self._close_streams(sandbox_only=True)
                    self._environment_changed()
                if isinstance(exc, ValueError) and str(exc) == "unknown_method":
                    return
                await asyncio.sleep(1)

    async def _authority_watch(self) -> None:
        hints = self.identity.database.commit_hints
        queue = hints.subscribe_authority()
        try:
            await self._authority_changed()
            while await queue.get():
                await self._authority_changed()
            self._close_streams()
            await self._authority_changed()
        finally:
            hints.unsubscribe(queue)

    async def _release_reason(self, control: dict[str, Any]) -> str | None:
        # The device may have been deleted. Retain the original person in that
        # case, and read the current root and qualification in the same snapshot.
        device, person = ClientDeviceModel, CanonicalPersonModel
        root = aliased(person)
        holder = select(literal(control["device_id"]).label("device_id")).subquery()
        async with self.identity.database.read_session() as reader:
            found, revoked, source, enabled, active, privileged = (
                await reader.execute(
                    select(
                        device.id,
                        device.revoked_at,
                        person.id,
                        person.enabled,
                        root.enabled,
                        root.is_superuser,
                    )
                    .select_from(holder)
                    .outerjoin(device, device.id == holder.c.device_id)
                    .outerjoin(
                        person, person.id == func.coalesce(device.person_id, control["person_id"])
                    )
                    .outerjoin(
                        root, root.id == func.coalesce(person.merged_into_person_id, person.id)
                    )
                )
            ).one()
        if source is None:
            return "person_forgotten"
        if not enabled or not active:
            return "person_disabled"
        if found is None or revoked is not None:
            return "device_revoked"
        return None if privileged else "superuser_revoked"

    async def _authority_changed(self) -> None:
        for screen in self._streams.values():
            screen.changed.set()
        # Serialize only the original Manager lease and its return receipt.
        async with self._lease_lock:
            if self.snapshot is None:
                return
            control = self.snapshot["control"]
            lease = control.get("lease_id")
            # A lost connection says nothing about the original lease. Only
            # a different Manager snapshot supersedes its observed revocation.
            if self._revoked_lease and self._revoked_lease[0] != lease:
                self._revoked_lease = None
            if control.get("holder") != "human":
                return
            if not self._revoked_lease:
                reason = await self._release_reason(control)
                if reason:
                    self._revoked_lease = (control["lease_id"], reason)
            if self._revoked_lease:
                await self._return_lease(*self._revoked_lease)

    async def _return_lease(self, lease: str, reason: str) -> None:
        key = release_key(lease)
        saved = await self.sandbox.execute("control_request_get", {"key": key}, request_id=key)
        if saved.get("error") == "unknown_request":
            await self.sandbox.execute(
                "control_set",
                {
                    "action": "return",
                    "lease_id": lease,
                    "actor": {"system": True},
                    "reason": reason,
                },
                request_id=key,
            )

    async def display(self, socket: WebSocket, ticket: str) -> None:  # noqa: C901
        if "binary" not in socket.headers.get("sec-websocket-protocol", "").replace(" ", "").split(
            ","
        ):
            await socket.close(code=1008)
            return
        saved = self._tickets.pop(ticket, None)
        if saved is None or saved[0] <= time.monotonic() or (not saved[2] and not self.connected):
            await socket.close(code=1008)
            return
        try:
            principal = await self.authenticate(saved[1])
        except ClientError:
            await socket.close(code=1008)
            return
        qq, control_requested = saved[2:]
        if qq and control_requested:
            if self._qq_controller is not None:
                await socket.close(code=1008)
                return
            self._qq_controller = socket
        try:
            await socket.accept(subprotocol="binary")
        except BaseException:
            if self._qq_controller is socket:
                self._qq_controller = None
            raise
        screen = self._streams[socket] = _Display(qq)
        self.device_connection(principal.device_id, 1)
        code = 1000
        try:
            source = (
                snowluma_display.screen(socket) if qq else self.sandbox.stream("display_stream", {})
            )
            async with source as (_, reader, writer):
                code = await self._relay(socket, principal, screen, reader, writer)
        except ClientError:
            code = 1008
        except (OSError, EOFError, ValueError, WebSocketDisconnect):
            pass
        finally:
            if self._qq_controller is socket:
                self._qq_controller = None
            self._streams.pop(socket)
            self.device_connection(principal.device_id, -1)
            if socket.application_state != WebSocketState.DISCONNECTED:
                await socket.close(code=code)

    def _holds_input(self, socket: WebSocket, screen: _Display, device: str) -> bool:
        if screen.qq:
            return self._qq_controller is socket
        control = (self.snapshot or {}).get("control", {})
        return (
            self.connected
            and control.get("holder") == "human"
            and control.get("device_id") == device
            and (not self._revoked_lease or self._revoked_lease[0] != control.get("lease_id"))
        )

    async def _relay(
        self,
        socket: WebSocket,
        principal: ClientPrincipal,
        screen: _Display,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> int:
        parser = RfbInputFilter(authenticated=screen.qq)

        def update_holder() -> None:
            # Parser transitions and writes are synchronous on this event loop.
            # Only the input producer waits for backpressure. An outstanding
            # drain must never prevent a revocation from ending this connection.
            if released := parser.set_holder(
                self._holds_input(socket, screen, principal.device_id)
            ):
                writer.write(released)

        async def policy() -> None:
            while True:
                # Clear before the read. A change during authorization gets another pass.
                screen.changed.clear()
                await self.authenticate(principal)
                update_holder()
                await screen.changed.wait()

        async def send() -> None:
            while True:
                data = await socket.receive_bytes()
                await self.authenticate(principal)
                update_holder()
                writer.write(parser.feed(data))
                await writer.drain()

        async def receive() -> None:
            while data := await reader.read(65536):
                await self.authenticate(principal)
                await socket.send_bytes(data)

        try:
            return await screen.run(
                asyncio.create_task(policy()),
                asyncio.create_task(send()),
                asyncio.create_task(receive()),
            )
        finally:
            if released := parser.close():
                writer.write(released)
