"""SIGTERM and Ctrl+C with a Desktop stream and an ordinary request in flight.

Failure cases, written before the fix:
- No authenticated initial sync or no live subscriber at signal delivery.
- HTTP draining waits for the never-ending SSE, preventing lifespan shutdown.
- Cancelling HTTP work truncates the stream or loses a concurrent response.
- Application debug logging exposes WebSocket frame content.
- Ctrl+C re-raises KeyboardInterrupt after draining instead of exiting cleanly.
- The process exits without unsubscribing or closing its SQLite owner.

Use main.run, NoneBot, Uvicorn and the Client API on a private loopback socket.
Only identity, sync data and unrelated services are replaced. No live account.
"""

import asyncio
import json
import os
import signal
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import anyio
import httpx
import pytest
import uvicorn
from fastapi import WebSocket
from sqlalchemy import text
from websockets.asyncio.client import connect

from yuki import main
from yuki.application.lifecycle import LifecycleRegistry
from yuki.client_api.identity import ClientPrincipal
from yuki.client_api.views import ClientViews
from yuki.container import ApplicationContainer
from yuki.external_agents.service import ExternalAgentService
from yuki.persistence.database import Database
from yuki.sandbox.task_repository import SandboxTaskRepository


def _serve():
    # Record the ephemeral port only after the real server starts listening.
    startup = uvicorn.Server.startup
    shutdown = uvicorn.Server.shutdown
    draining = asyncio.Event()

    async def listen(server, *args, **kwargs):
        server.config.port = 0
        await startup(server, *args, **kwargs)
        port = server.servers[0].sockets[0].getsockname()[1]
        await anyio.Path("port").write_text(str(port))

    async def stop(server, *args, **kwargs):
        draining.set()
        await shutdown(server, *args, **kwargs)

    async def create(settings):
        db = Database(settings.database_url)
        principal = ClientPrincipal("test-device", *("test",) * 6)
        identity = SimpleNamespace(database=db, authenticate=AsyncMock(return_value=principal))
        views = ClientViews(identity, None)
        views.sync = AsyncMock(
            return_value={
                "person_id": principal.person_id,
                "conversations": [],
                "works": [],
                "activity": [],
            }
        )
        app = ApplicationContainer.__new__(ApplicationContainer)
        app.database = db
        app.external_agents = ExternalAgentService(db, SandboxTaskRepository(db))
        app.client_api = SimpleNamespace(identity=identity, views=views)
        app.plugin_events = None
        app.lifecycle = LifecycleRegistry()

        async def close():
            await db.close()
            await anyio.Path("closed.json").write_text(
                json.dumps(
                    {
                        "subscriptions": len(db.commit_hints.subscribers),
                        "writer_closed": not db.writer_available,
                    }
                )
            )

        app.lifecycle.register("database", close=close)
        app.lifecycle.register("external_agents", close=app.external_agents.close)

        @main.nonebot.get_driver().server_app.get("/ordinary")
        async def ordinary():
            await anyio.Path("pending").write_text(str(len(db.commit_hints.subscribers)))
            await draining.wait()
            async with db.read_session() as session:
                return {"result": await session.scalar(text("SELECT 42"))}

        @main.nonebot.get_driver().server_app.websocket("/probe")
        async def echo(socket: WebSocket):
            await socket.accept()
            await socket.send_text(await socket.receive_text())
            await socket.close()

        return app

    main.require_canonical_schema = AsyncMock()
    ApplicationContainer.create = create
    uvicorn.Server.startup = listen
    uvicorn.Server.shutdown = stop
    signal.signal(signal.SIGINT, signal.default_int_handler)
    main.run()


async def _wait_for(path, process):
    async with asyncio.timeout(30):
        while process.returncode is None:
            if path.exists() and (value := path.read_text()):
                return int(value)
            await asyncio.sleep(0.02)
        pytest.fail(f"server exited early with {process.returncode}")


@pytest.mark.skipif(os.name != "posix", reason="Unix process signals")
@pytest.mark.parametrize("stop_signal", [signal.SIGTERM, signal.SIGINT], ids=["sigterm", "sigint"])
async def test_shutdown_finishes_live_sse_and_inflight_http(tmp_path, request, stop_signal):
    artifact = request.config.rootpath / "test-results" / f"sse-shutdown-{stop_signal.name}.json"
    artifact.parent.mkdir(exist_ok=True)
    log = tmp_path / "server.log"
    facts = {"eof": False, "shutdown": None}
    with log.open("wb") as output:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            __file__,
            cwd=tmp_path,
            stdout=output,
            stderr=output,
            env={
                "APP_HOST": "127.0.0.1",
                "LOG_LEVEL": "DEBUG",
                "SOUL_FILE": str(request.config.rootpath / "config/SOUL.md"),
                "HOME": str(tmp_path),
                "PYTHONPATH": os.pathsep.join(sys.path),
                "PYTHONUNBUFFERED": "1",
            },
        )
    try:
        port = await _wait_for(tmp_path / "port", process)
        marker = "synthetic-frame-must-stay-private"
        async with connect(f"ws://127.0.0.1:{port}/probe", proxy=None) as ws:
            await ws.send(marker)
            assert await ws.recv() == marker
        async with (
            httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=10
            ) as client,
            client.stream(
                "GET",
                "/client/v1/stream?works=active",
                headers={"Authorization": "Bearer synthetic"},
            ) as stream,
        ):
            stream.raise_for_status()
            lines = stream.aiter_lines()
            facts["initial"] = [await anext(lines) for _ in range(4)]
            assert "event: sync" in facts["initial"]
            task = asyncio.create_task(client.get("/ordinary"))
            try:
                facts["subscribed"] = await _wait_for(tmp_path / "pending", process)
                assert facts["subscribed"] == 1
                process.send_signal(stop_signal)
                result = await task
                result.raise_for_status()
                facts["concurrent_http"] = result.json()
                assert facts["concurrent_http"] == {"result": 42}
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

            # Keep the client connected through shutdown. Closing it first masks the deadlock.
            async with asyncio.timeout(5):
                facts["exit"] = await process.wait()
                if stop_signal == signal.SIGINT:
                    assert facts["exit"] == 0
                else:
                    assert facts["exit"] in (0, -signal.SIGTERM)
                async for _ in lines:
                    pass
                facts["eof"] = True
            assert marker not in log.read_text()
            facts["shutdown"] = json.loads((tmp_path / "closed.json").read_text())
            assert facts["shutdown"] == {"subscriptions": 0, "writer_closed": True}
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        print(log.read_text()[-2400:])
        artifact.write_text(json.dumps(facts, indent=2) + "\n")


if __name__ == "__main__":
    _serve()
