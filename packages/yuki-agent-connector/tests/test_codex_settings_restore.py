"""#781: Codex thread settings Yuki changes are journaled first and always put back.

A full scope widens the Codex thread to no sandbox and no approvals (``never`` +
``dangerFullAccess``); a narrower scope narrows it. Either change stays on the thread in
the owner (codex-cli 0.172.0 keeps it across an app-server restart) and applies to the
user's own turns there, so the thread's original settings must come back on every path,
including a connector that stops part-way.

Failure cases written before the fix, each through the real Connector and Journal
against the app-server double (the user's thread starts at on-request + workspaceWrite):
- R1: the connector stops right after Codex applied the widening (its answer never
  arrives); a restart leaves the thread widened because the original settings were not
  journaled yet;
- R2: the connector stops after widening and before the receipt is written (Yuki's input
  never reached Codex), for a new and an existing thread, with the owner still holding
  the thread loaded or restarted meanwhile (then Codex answers "thread not found" until
  the thread is resumed); a restart leaves the thread widened;
- R3: the restore after Yuki's turn is refused; a restart forgets the original settings
  and the thread stays widened;
- R4: the restore loses the owner connection; the thread stays widened after the driver
  reconnects, until some later scoped operation on that thread ends;
- R5: the widening is uncertain (the connection drops before Codex answers, after it
  applied it); the original settings are dropped and nothing restores the thread;
- R6: a restart restores a thread whose Yuki turn still runs (ending its scope early),
  or does not restore it when that turn ends;
- R7: a thread already restored is restored again by a restart, overwriting settings
  the user chose afterwards; a refused widening (nothing changed) is restored anyway.
R6 and R7 hold before the fix; they keep the restart path from overreaching.

Artifact: test-results/codex-settings-restore/<test>.json, every thread/settings/update
the owner received (with the methods around them) and the thread's final settings.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from test_codex_phase2 import AppServer
from test_review_fixes import agent_command, eventually, journal_events, shutdown
from websockets.asyncio.server import serve

from yuki_agent_connector.config import Config, Instance
from yuki_agent_connector.connector import Connector, instance_source
from yuki_agent_connector.journal import Journal

KILLED = Path(__file__).parent / "fakes" / "codex_scope_connector.py"
ARTIFACT = Path(__file__).resolve().parents[1] / "test-results" / "codex-settings-restore"
FULL: dict[str, Any] = {"write_paths": ["/"], "network": True, "commands": ["*"]}
# The user's own thread: Codex asks before leaving the workspace sandbox.
USER: dict[str, Any] = {
    "approvalPolicy": "on-request",
    "approvalsReviewer": "user",
    "sandbox": {"type": "workspaceWrite", "writableRoots": [], "networkAccess": False},
}
WIDENED = {**USER, "approvalPolicy": "never", "sandbox": {"type": "dangerFullAccess"}}


@asynccontextmanager
async def owner(**options: Any) -> AsyncIterator[tuple[AppServer, str]]:
    server = AppServer(original=USER, **options)
    try:
        async with serve(server.handler, "127.0.0.1", 0) as listener:
            yield server, f"ws://127.0.0.1:{listener.sockets[0].getsockname()[1]}"
    finally:
        test = os.environ["PYTEST_CURRENT_TEST"].split("::")[-1].split(" ")[0]
        ARTIFACT.mkdir(parents=True, exist_ok=True)
        (ARTIFACT / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', test)}.json").write_text(
            json.dumps(
                {
                    "user_settings": USER,
                    "owner_calls": [
                        {
                            "method": call["method"],
                            **(
                                {"params": call["params"]}
                                if call["method"] == "thread/settings/update"
                                else {}
                            ),
                        }
                        for call in server.calls
                        if "method" in call and "id" in call
                    ],
                    "final_settings": server.current,
                },
                indent=2,
            )
            + "\n"
        )


async def started(tmp_path: Path, endpoint: str) -> Connector:
    """A connector process over the journal kept in tmp_path, after its startup."""
    spec = Instance("codex", "codex", "Codex", "unused", cwd=str(tmp_path), endpoint=endpoint)
    journal = Journal(tmp_path / "journal.db", namespace="server/device")
    connector = Connector(Config("ws://localhost/", "device", "token", [spec]), journal)
    await connector.start_drivers()
    await asyncio.gather(*list(connector._startup))
    assert "codex" in connector.drivers and "codex" not in connector.errors
    return connector


def full_prompt() -> dict[str, Any]:
    return agent_command(
        "full",
        "prompt",
        instance="codex",
        session_id="thread",
        arguments={"prompt": "fix", "scope": FULL},
    )


async def killed_while_waiting(
    tmp_path: Path, endpoint: str, session: str | None, reached: Callable[[], bool]
) -> None:
    """A connector process dispatches the full prompt and is killed (SIGKILL) once the
    owner reached this point: nothing of it runs afterwards."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(KILLED),
        str(tmp_path / "journal.db"),
        endpoint,
        str(tmp_path),
        session or "-",
    )
    try:
        async with asyncio.timeout(15):
            while not reached():
                assert process.returncode is None
                await asyncio.sleep(0.01)
    finally:
        process.kill()
        await process.wait()


async def restored(connector: Connector, server: AppServer) -> None:
    """Codex has the user's settings back and the connector has its answer: the journal
    no longer lists the thread. A connector stopped before the answer arrives restores
    again on its next start (the outcome was not confirmed); waiting only for Codex's side
    loses that race on a slow runner (Windows CI)."""
    source = instance_source(connector.drivers["codex"].spec)
    await eventually(
        lambda: server.current == USER and not connector.journal.changed_thread_settings(source)
    )


async def put_back_for_good(server: AppServer, tmp_path: Path, endpoint: str) -> None:
    """After a confirmed restore, a later restart leaves the thread alone."""
    assert server.current == USER
    updates = server.methods().count("thread/settings/update")
    again = await started(tmp_path, endpoint)
    await asyncio.sleep(0.1)
    await shutdown(again)
    assert server.methods().count("thread/settings/update") == updates
    assert server.current == USER


async def yuki_turn_runs(connector: Connector) -> None:
    await eventually(lambda: connector.journal.operation("full").get("execution_id") == "turn-1")


@pytest.mark.asyncio
async def test_r1_restart_right_after_codex_applied_the_widening(tmp_path: Path) -> None:
    async with owner() as (server, endpoint):
        server.silent = {"thread/settings/update"}
        await killed_while_waiting(tmp_path, endpoint, "thread", lambda: server.current == WIDENED)
        server.silent = set()
        restarted = await started(tmp_path, endpoint)
        await restored(restarted, server)
        await shutdown(restarted)
        await put_back_for_good(server, tmp_path, endpoint)


@pytest.mark.asyncio
@pytest.mark.parametrize("session", ["thread", None], ids=["existing-thread", "new-thread"])
@pytest.mark.parametrize("owner_restarted", [False, True], ids=["owner-kept", "owner-restarted"])
async def test_r2_restart_after_widening_before_the_receipt(
    tmp_path: Path, session: str | None, owner_restarted: bool
) -> None:
    async with owner() as (server, endpoint):
        server.silent = {"thread/queue/add"}
        await killed_while_waiting(
            tmp_path, endpoint, session, lambda: "thread/queue/add" in server.methods()
        )
        assert server.current == WIDENED
        server.silent = set()
        server.loaded = not owner_restarted
        restarted = await started(tmp_path, endpoint)
        await restored(restarted, server)
        await shutdown(restarted)
        await put_back_for_good(server, tmp_path, endpoint)


@pytest.mark.asyncio
async def test_r3_refused_restore_is_retried_after_a_restart(tmp_path: Path) -> None:
    async with owner() as (server, endpoint):
        server.settings_failures = {2}
        first = await started(tmp_path, endpoint)
        assert await first.dispatch(full_prompt()) is None
        await yuki_turn_runs(first)
        await server.complete("turn-1")
        await eventually(
            lambda: any(
                event.get("payload", {}).get("scope_restore_failed")
                for event in journal_events(first.journal)
            )
        )
        assert server.current == WIDENED
        await shutdown(first)
        restarted = await started(tmp_path, endpoint)
        await restored(restarted, server)
        await shutdown(restarted)
        await put_back_for_good(server, tmp_path, endpoint)


@pytest.mark.asyncio
async def test_r4_restore_that_lost_the_owner_is_retried_on_reconnect(tmp_path: Path) -> None:
    async with owner() as (server, endpoint):
        server.disconnects = {2: False}
        connector = await started(tmp_path, endpoint)
        try:
            assert await connector.dispatch(full_prompt()) is None
            await yuki_turn_runs(connector)
            await server.complete("turn-1")
            await eventually(lambda: server.methods().count("thread/settings/update") >= 2)
            assert server.current == WIDENED
            # The driver reconnects after a second; no other scoped operation follows.
            await restored(connector, server)
        finally:
            await shutdown(connector)
        await put_back_for_good(server, tmp_path, endpoint)


@pytest.mark.asyncio
async def test_r5_uncertain_widening_that_took_effect_is_restored(tmp_path: Path) -> None:
    async with owner() as (server, endpoint):
        server.disconnects = {1: True}
        connector = await started(tmp_path, endpoint)
        try:
            assert await connector.dispatch(full_prompt()) is None
            assert connector.journal.operation("full")["status"] == "unknown"
            assert "thread/queue/add" not in server.methods()
            await restored(connector, server)
        finally:
            await shutdown(connector)
        await put_back_for_good(server, tmp_path, endpoint)


@pytest.mark.asyncio
async def test_r6_restart_keeps_the_scope_of_a_running_yuki_turn(tmp_path: Path) -> None:
    async with owner() as (server, endpoint):
        first = await started(tmp_path, endpoint)
        assert await first.dispatch(full_prompt()) is None
        await yuki_turn_runs(first)
        await shutdown(first)
        updates = server.methods().count("thread/settings/update")
        restarted = await started(tmp_path, endpoint)
        try:
            await eventually(lambda: "full" in restarted.operations)
            await asyncio.sleep(0.1)
            assert server.current == WIDENED
            assert server.methods().count("thread/settings/update") == updates
            await server.complete("turn-1")
            await restored(restarted, server)
        finally:
            await shutdown(restarted)
        await put_back_for_good(server, tmp_path, endpoint)


@pytest.mark.asyncio
async def test_r7_restored_or_never_changed_threads_are_left_alone(tmp_path: Path) -> None:
    async with owner() as (server, endpoint):
        first = await started(tmp_path, endpoint)
        assert await first.dispatch(full_prompt()) is None
        await yuki_turn_runs(first)
        await server.complete("turn-1")
        await restored(first, server)
        await shutdown(first)
        # The user changes the thread's settings afterwards in their own client.
        chosen = {**USER, "approvalPolicy": "untrusted"}
        server.current = dict(chosen)
        updates = server.methods().count("thread/settings/update")
        restarted = await started(tmp_path, endpoint)
        await asyncio.sleep(0.1)
        await shutdown(restarted)
        assert server.methods().count("thread/settings/update") == updates
        assert server.current == chosen


@pytest.mark.asyncio
async def test_r7_refused_widening_leaves_nothing_to_restore(tmp_path: Path) -> None:
    async with owner(settings_supported=False) as (server, endpoint):
        first = await started(tmp_path, endpoint)
        assert await first.dispatch(full_prompt()) is None
        assert first.journal.operation("full")["error"]["code"] == "scope_unsupported"
        await shutdown(first)
        restarted = await started(tmp_path, endpoint)
        await asyncio.sleep(0.1)
        await shutdown(restarted)
        assert server.methods().count("thread/settings/update") == 1
        assert server.current == USER
