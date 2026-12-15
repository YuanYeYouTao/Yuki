"""Real Bot + real Connector: the Bot accepts a range of device protocols (#825).

Failure cases, written before the change:
R1  a newer Bot whose range still covers this connector's protocol refuses it at the
    handshake, so every device stops until Desktop ships a new connector;
R2  such a connector is accepted but cannot do real work (a shell run never completes);
R3  ``GET /agents/v1/devices`` publishes only one protocol, so Desktop cannot tell an
    older-but-accepted connector from one that needs an update;
R4  a connector below the lower bound is accepted, or refused with anything other than
    1008 ``unsupported_connector_protocol``, so it reconnects in a loop instead of
    parking at ``protocol_unsupported`` (what Desktop shows as "update the connector");
R5  a connector above the Bot's highest protocol is accepted although the Bot cannot
    speak it;
R6  a hello whose protocol is a string or missing is accepted.

Artifact: ``test-results/connector-protocol-range/<case>.json``.
No model and no paid call.
"""

import asyncio
import json
from pathlib import Path

import pytest
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_local_device_transport import actual_connector, python_command
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed
from yuki_agent_connector import PROTOCOL_VERSION
from yuki_agent_connector import connector as connector_module
from yuki_agent_connector.config import Config
from yuki_agent_connector.connector import Connector
from yuki_agent_connector.journal import Journal

from yuki.external_agents import http as http_module
from yuki.external_agents import service as service_module
from yuki.sandbox.client import SandboxClient

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "connector-protocol-range"


def record(case: str, **facts) -> None:
    ARTIFACT.mkdir(parents=True, exist_ok=True)
    (ARTIFACT / f"{case}.json").write_text(
        json.dumps({"case": case, **facts}, indent=2, sort_keys=True) + "\n"
    )


def bot_range(monkeypatch, low: int, high: int) -> None:
    """Run this Bot as a release that speaks ``[low, high]``."""
    for module in (service_module, http_module):
        monkeypatch.setattr(module, "MIN_CONNECTOR_PROTOCOL", low, raising=False)
        monkeypatch.setattr(module, "CONNECTOR_PROTOCOL", high)


async def published(bridge) -> dict:
    response = await bridge.http.get("/agents/v1/devices", headers=bridge.headers)
    assert response.status_code == 200, response.text
    body = response.json()
    return {
        "min_connector_protocol": body.get("min_connector_protocol"),
        "connector_protocol": body["connector_protocol"],
        "device_online": next(
            item["online"] for item in body["devices"] if item["id"] == bridge.device["device_id"]
        ),
    }


async def test_older_connector_inside_the_range_works_on_a_newer_bot(bridge, tmp_path, monkeypatch):
    # R1, R2, R3: the Bot speaks one protocol beyond this connector and still accepts it.
    bot_range(monkeypatch, PROTOCOL_VERSION, PROTOCOL_VERSION + 1)
    async with actual_connector(bridge, tmp_path, monkeypatch) as connector:
        assert connector.state == "connected"
        client = SandboxClient(tmp_path / "unused-sandbox", tasks=bridge.service.tasks)
        client.local_devices = bridge.service.local_devices
        script = tmp_path / "range.py"
        script.write_text("print('inside-range-雪', flush=True)\n", encoding="utf-8")
        result = await client.execute(
            "terminal_exec",
            {
                "device_id": bridge.device["device_id"],
                "command": python_command(script),
                "cwd": str(tmp_path),
            },
            request_id="protocol-range-shell",
            source={
                **bridge.source,
                "conversation_id": bridge.env.context.conversation_id,
                "parent_execution_id": "protocol-range",
            },
        )
        output, cursor = "", 0
        async with asyncio.timeout(12):
            while True:
                response = await bridge.http.get(
                    f"/agents/v1/terminals/{result['run_id']}",
                    params={"cursor": cursor},
                    headers=bridge.headers,
                )
                assert response.status_code == 200, response.text
                page = response.json()
                output += page["output"]
                cursor = page["next_cursor"]
                if page["pending"] is False:
                    break
                await asyncio.sleep(0.01)
        assert page["status"] == "succeeded" and "inside-range-雪" in output
        directory = await published(bridge)
        assert directory == {
            "min_connector_protocol": PROTOCOL_VERSION,
            "connector_protocol": PROTOCOL_VERSION + 1,
            "device_online": True,
        }
        record(
            "inside-range",
            bot_range=[PROTOCOL_VERSION, PROTOCOL_VERSION + 1],
            connector_protocol=PROTOCOL_VERSION,
            connector_state=connector.state,
            shell_status=page["status"],
            shell_output=output,
            directory=directory,
        )


def parked_connector(bridge, tmp_path, monkeypatch) -> Connector:
    monkeypatch.setattr(
        connector_module,
        "connect",
        lambda url, **kwargs: connect(url, ssl=bridge.ssl, proxy=None, **kwargs),
    )
    return Connector(
        Config(
            bridge.websocket_url,
            bridge.device["device_id"],
            bridge.device["token"],
            instances=[],
            full_access=True,
        ),
        Journal(tmp_path / "parked" / "journal.sqlite3", namespace=bridge.device["device_id"]),
    )


@pytest.mark.parametrize(
    ("case", "low", "high", "speaks"),
    [
        # R4: the Bot dropped this connector's protocol.
        ("below-range", PROTOCOL_VERSION + 1, PROTOCOL_VERSION + 1, PROTOCOL_VERSION),
        # R5: the connector is newer than every protocol the Bot speaks.
        ("above-range", PROTOCOL_VERSION, PROTOCOL_VERSION, PROTOCOL_VERSION + 1),
    ],
)
async def test_connector_outside_the_range_is_refused_and_parks(
    bridge, tmp_path, monkeypatch, caplog, case, low, high, speaks
):
    bot_range(monkeypatch, low, high)
    monkeypatch.setattr(connector_module, "PROTOCOL_VERSION", speaks)
    connector = parked_connector(bridge, tmp_path, monkeypatch)
    running = asyncio.create_task(connector.run())
    try:
        async with asyncio.timeout(8):
            while connector.state != "protocol_unsupported":
                if running.done():
                    await running
                await asyncio.sleep(0.02)
        # Parked, not reconnecting: still parked and still offline a moment later.
        await asyncio.sleep(1)
        assert connector.state == "protocol_unsupported" and not running.done()
        assert not bridge.service.connections.online(bridge.device["device_id"])
        directory = await published(bridge)
        assert directory == {
            "min_connector_protocol": low,
            "connector_protocol": high,
            "device_online": False,
        }
        assert "unsupported_connector_protocol" in caplog.text
        record(
            case,
            bot_range=[low, high],
            connector_protocol=speaks,
            connector_state=connector.state,
            directory=directory,
            desktop_update_needed=speaks < directory["min_connector_protocol"],
        )
    finally:
        connector.stopped.set()
        await asyncio.wait_for(running, 10)
        connector.journal.close()


@pytest.mark.parametrize(
    "hello",
    [
        {"protocol_version": str(PROTOCOL_VERSION)},
        {},
    ],
    ids=["string", "missing"],
)
async def test_non_integer_protocol_is_refused(bridge, monkeypatch, hello):
    # R6
    bot_range(monkeypatch, PROTOCOL_VERSION - 1, PROTOCOL_VERSION + 1)
    async with connect(
        bridge.websocket_url,
        ssl=bridge.ssl,
        proxy=None,
        additional_headers={"Authorization": f"Bearer {bridge.device['token']}"},
    ) as socket:
        await socket.send(json.dumps({"type": "hello", "instances": [], **hello}))
        with pytest.raises(ConnectionClosed) as closed:
            async with asyncio.timeout(5):
                await socket.recv()
    assert closed.value.rcvd is not None
    assert (closed.value.rcvd.code, closed.value.rcvd.reason) == (
        1008,
        "unsupported_connector_protocol",
    )
    assert not bridge.service.connections.online(bridge.device["device_id"])
