"""Receive Manager events with commit-before-ack semantics."""

import asyncio
import logging
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from yuki.sandbox.client import SandboxClient
from yuki.sandbox.task_repository import SandboxTaskRepository

if TYPE_CHECKING:
    from yuki.external_agents.service import ExternalAgentService


class CompletionReceiver:
    def __init__(
        self,
        client: SandboxClient,
        tasks: SandboxTaskRepository,
        *,
        external_agents: "ExternalAgentService",
        poll_seconds: float = 2,
    ) -> None:
        if poll_seconds <= 0:
            raise ValueError("invalid_completion_poll_interval")
        self.client = client
        self.tasks = tasks
        self.external_agents = external_agents
        self._poll_seconds = poll_seconds
        self._worker: asyncio.Task[None] | None = None
        self._last_error: str | None = None
        self._received = 0
        self._cursor = 0

    async def start(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._loop(), name="sandbox-completion-receiver")

    async def close(self) -> None:
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker

    async def health(self) -> dict[str, Any]:
        return {
            "running": self._worker is not None and not self._worker.done(),
            "last_error_category": self._last_error,
            "acknowledged_this_process": self._received,
        }

    async def _loop(self) -> None:
        delay = self._poll_seconds
        while True:
            try:
                await self.drain_once()
                self._last_error = None
                delay = self._poll_seconds
            except Exception as exc:  # noqa: BLE001
                category = type(exc).__name__
                if category != self._last_error:
                    logging.getLogger(__name__).warning(
                        "sandbox_completion_receive_failed category=%s", category
                    )
                self._last_error = category
                delay = min(30, delay * 2)
            await asyncio.sleep(delay)

    async def drain_once(self) -> int:
        await self.external_agents.reconcile()
        failure: Exception | None = None
        try:
            await self.drain_peer_events()
        except Exception as exc:  # noqa: BLE001
            failure = exc
        page = await self.client.execute(
            "list_code_completions", {"after": self._cursor}, request_id="completion-read"
        )
        if page.get("error"):
            raise RuntimeError("sandbox_completion_read_failed")
        events = page.get("events")
        if not isinstance(events, list):
            raise ValueError("invalid_completion_page")
        cursor = page.get("next_cursor", 0)
        if (
            type(cursor) is not int
            or cursor < 0
            or (page.get("has_more") and cursor <= self._cursor)
        ):
            raise ValueError("invalid_completion_cursor")
        received = 0
        for event in events:
            try:
                await self.tasks.receive(event)
            except Exception as exc:  # noqa: BLE001
                # A rejected event remains in Manager. Allow other events in this
                # bounded page to commit; never acknowledge the rejected record.
                failure = exc
                continue
            ack = await self.client.execute(
                "ack_code_completion",
                {"run_id": event["run_id"]},
                request_id="completion-ack",
            )
            if ack.get("acknowledged") is not True or ack.get("run_id") != event["run_id"]:
                raise RuntimeError("sandbox_completion_ack_failed")
            received += 1
            self._received += 1
        # Do not acknowledge rejected records. Move past this bounded page and
        # revisit them after reaching the end, so a poison prefix cannot starve
        # every later completion. A restart safely begins another scan at zero.
        self._cursor = cursor if page.get("has_more") else 0
        if failure is not None:
            raise failure
        return received

    async def drain_peer_events(self) -> None:
        # Only original, still-active server peers use the historical reader.
        # New native agents deliver important progress directly over device WSS.
        failure: Exception | None = None
        for peer_id in await self.tasks.peers():
            try:
                await self._drain_peer(peer_id)
            except Exception as exc:  # noqa: BLE001
                failure = exc
        if failure is not None:
            raise failure

    async def _drain_peer(self, peer_id: str) -> None:
        cursor = None
        while True:
            page = await self.client.execute(
                "acp_peer_events",
                {"peer_id": peer_id, **({"after_cursor": cursor} if cursor is not None else {})},
                request_id="acp-event-read",
            )
            if page.get("error"):
                raise RuntimeError("external_agent_event_read_failed")
            for event in page["events"]:
                if event["type"] == "permission_request":
                    await self.tasks.receive_permission({"peer_id": peer_id, **event})
                cursor = event["cursor"]
                acknowledged = await self.client.execute(
                    "acp_peer_events",
                    {"peer_id": peer_id, "after_cursor": cursor, "ack_cursor": cursor},
                    request_id="acp-event-ack",
                )
                if acknowledged.get("error"):
                    raise RuntimeError("external_agent_event_ack_failed")
            if not page["has_more"]:
                break
