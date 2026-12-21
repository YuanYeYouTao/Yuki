"""A server restart during a real delegation must not masquerade as device loss.

A service.close-only test misses Uvicorn draining WebSockets *before* lifespan
shutdown. Exercise that order and a genuine device exit on the same transport.
The queued offline card would otherwise erase the accepted parent completion,
start another paid turn and expose it to cancellation during shutdown.
"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from tests.integration import test_external_agent_bridge as tls
from tests.integration.test_external_agent_bridge import (
    NativeComputer,
    accepted_work,
    directory,
    until,
)
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_delegation import _delegate, _inputs, _row

from yuki import main

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "connector-shutdown"


@pytest.fixture
def production_server(monkeypatch):
    # Keep the TLS fixture's ready signal; use the production shutdown path.
    class LiveServer(tls.BridgeServer, main.YukiServer):
        async def serve(self, sockets=None):
            site.server = self
            site.task = asyncio.current_task()
            await super().serve(sockets)

    site = SimpleNamespace()
    monkeypatch.setattr(tls, "BridgeServer", LiveServer)
    monkeypatch.setattr(main, "get_container", lambda: site)
    return site


@pytest.mark.parametrize("side", ["bot", "device"])
async def test_drain_preserves_real_source_of_disconnect(production_server, bridge, side):
    production_server.database = bridge.database
    production_server.external_agents = bridge.service
    peer = await NativeComputer(bridge).start()
    try:
        instance, session = await directory(bridge)
        async with accepted_work(bridge) as control:
            parent = control.current["id"]
            child, op = await _delegate(bridge, control, instance, session)
            repo = control.repository
            decision = {"action": "complete", "call_key": "final-answer:6"}
            await repo.accept_control(control.lease, parent, decision)
            current = await repo.get(parent)
            await repo.transition(control.lease, parent, current["revision"], "completed")
            assert (await _row(bridge, parent))["reason"] == "work_owned_execution_pending"

        if side == "bot":
            production_server.server.should_exit = True
            await asyncio.wait_for(production_server.task, 5)
        else:
            await peer.close()

            async def delivered():
                return bool(await _inputs(bridge, parent))

            await until(delivered)
        inputs = await _inputs(bridge, parent)
        root = await _row(bridge, parent)
        record = await _row(bridge, child)
        facts = {
            "parent": root["state"],
            "complete_kept": json.loads(root["checkpoint_json"]).get("accepted_control")
            == decision,
            "child": record["reason"],
            "cards": [
                json.loads(json.loads(row["payload_json"])["text"])["event"] for row in inputs
            ],
            "actions": [cmd["action"] for cmd in peer.commands if cmd["action"] in tls.MUTATIONS],
            "same_operation": any(cmd["id"] == op.id for cmd in peer.commands),
            "connected": bool(bridge.service.connections.active()),
        }
        ARTIFACT.mkdir(parents=True, exist_ok=True)
        (ARTIFACT / f"{side}.json").write_text(json.dumps(facts, indent=2) + "\n")
        assert facts == {
            "parent": "waiting_external" if side == "bot" else "queued",
            "complete_kept": side == "bot",
            "child": "native_executor" if side == "bot" else "device_offline",
            "cards": [] if side == "bot" else ["device_offline"],
            "actions": ["prompt"],
            "same_operation": True,
            "connected": False,
        }
    finally:
        await peer.close()
