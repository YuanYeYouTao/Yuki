"""#844 owner review: the connector states which native owners its process holds now.

Failure cases written before the implementation:

- C1: a Bot cannot tell a connector that still holds a delegation's Claude SDK owner
  (socket reconnect, Bot restart) from a new process of the same ``local_id`` that
  holds none (restart, upgrade): the hello/catalog entry of a ``followup`` instance
  carries no owners, so a parent waits for a next result no process can send.
  Required: ``owners`` lists exactly the operations whose input this process's live
  SDK owner took up and still holds; an input refused while the session was busy is
  never listed; an owner lost while idle or detached is gone; a new driver (a
  restarted connector) lists none.
- C2: the catalog naming a new owner reaches the Bot after that owner's admission
  and terminal facts, so a parent registering a wait in between is told no owner
  exists. Required: on the wire, a catalog listing the owner precedes the event
  that reports its input was taken up.
- M20: a cold or disconnected instance advertises models, a CLI without a catalog
  advertises the requested or previously used model, or an active instance omits
  model IDs. Reading a catalog must never send another request or disclose account,
  project, description or other initialization fields.

Real SDK and the deterministic native transport of ``test_claude_driver``; C2 also
runs the real ``Connector`` against a local WebSocket peer. No paid model.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
from test_claude_driver import NativeTransport, _result
from test_claude_native_tasks import assistant
from test_claude_phase2 import started, until
from websockets.asyncio.server import serve

from yuki_agent_connector.config import Config, Instance
from yuki_agent_connector.connector import Connector
from yuki_agent_connector.drivers import DriverError
from yuki_agent_connector.drivers import claude as module
from yuki_agent_connector.journal import Journal

ARTIFACT = Path(__file__).resolve().parents[1] / "test-results" / "claude-model-catalog.json"


def _owners(connector: Connector) -> Any:
    (entry,) = connector.hello()["instances"]
    # This CLI never returned a model catalog, even when a launch model was selected.
    assert "models" not in entry
    return entry.get("owners")


@pytest.mark.asyncio
@pytest.mark.parametrize("end", ["lost", "detached"])
async def test_hello_lists_only_the_owners_this_process_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, end: str
) -> None:
    driver, transports, _, events = await started(tmp_path, monkeypatch)
    journal = Journal(tmp_path / "journal.sqlite3", namespace="server/device")
    connector = Connector(
        Config("ws://127.0.0.1:9", "device", "fixture", instances=[driver.spec]), journal
    )
    connector.drivers[driver.spec.id] = driver
    # What each hello would carry at every step; compared once the flow ran.
    seen: dict[str, Any] = {}
    try:
        assert "followup" in connector.hello()["instances"][0]["capabilities"]
        seen["before_input"] = _owners(connector)
        prompt = await driver.execute(
            {"id": "owner", "action": "prompt", "arguments": {"prompt": "work", "model": "opus"}}
        )
        session_id = prompt["session_id"]
        await until(
            events,
            lambda kind, value: (
                value.get("operation_id") == "owner"
                and value["payload"].get("disposition") == "started_new_turn"
            ),
        )
        seen["taken_up"] = _owners(connector)
        # The session is busy: this input is refused and never takes the owner.
        with pytest.raises(DriverError) as refused:
            await driver.execute(
                {
                    "id": "refused",
                    "action": "prompt",
                    "session_id": session_id,
                    "arguments": {"prompt": "more", "resume": True},
                }
            )
        assert refused.value.code == "conflict"
        seen["busy_input_refused"] = _owners(connector)
        await transports[0].incoming.put(assistant(session_id, "hello"))
        await transports[0].incoming.put(_result(session_id, "done"))
        await until(events, lambda kind, value: kind == "work_finished")
        # Idle, still held for later turns the CLI starts by itself.
        seen["idle"] = _owners(connector)
        if end == "detached":
            await driver.execute(
                {
                    "id": "detach",
                    "action": "detach",
                    "session_id": session_id,
                    "arguments": {"operation_id": "owner"},
                }
            )
        else:
            await transports[0].incoming.put(None)
            await asyncio.wait_for(driver.sessions[session_id].stopped.wait(), 3)
        seen[end] = _owners(connector)
        # A restarted connector: a new driver of the same instance holds nothing.
        restarted, _, _, _ = await started(tmp_path / "restarted", monkeypatch)
        connector.drivers[driver.spec.id] = restarted
        seen["restarted"] = _owners(connector)
        await restarted.stop()
        assert seen == {
            "before_input": [],
            "taken_up": ["owner"],
            "busy_input_refused": ["owner"],
            "idle": ["owner"],
            end: [],
            "restarted": [],
        }
    finally:
        await driver.stop()
        journal.close()


@pytest.mark.asyncio
async def test_catalog_naming_a_new_owner_precedes_its_admission_on_the_wire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire = NativeTransport(
        server_info={
            "models": [
                {"value": "sonnet", "displayName": "private-label"},
                {"value": "opus", "description": "private-description"},
                {"value": "sonnet"},
                {"displayName": "private-label-only"},
                {"value": None},
            ],
            "account": {"email": "private-account"},
            "cwd": "private-project",
        }
    )

    def factory(*, options: ClaudeAgentOptions) -> ClaudeSDKClient:
        return ClaudeSDKClient(options=options, transport=wire)

    monkeypatch.setattr(module, "ClaudeSDKClient", factory)
    profile = tmp_path / "profile"
    (profile / "sessions").mkdir(parents=True)
    spec = Instance(
        "claude",
        "claude",
        "Claude",
        sys.executable,
        cwd=str(tmp_path),
        env={"CLAUDE_CONFIG_DIR": str(profile)},
    )
    journal = Journal(tmp_path / "journal.sqlite3", namespace="server/device")
    frames: list[dict[str, Any]] = []
    admitted = asyncio.Event()
    lost = asyncio.Event()

    def available(message: dict[str, Any]) -> bool:
        return message["type"] in {"hello", "catalog"} and any(
            item["status"] == "available" for item in message["instances"]
        )

    async def peer(socket: Any) -> None:
        sent = False
        async for raw in socket:
            message = json.loads(raw)
            frames.append(message)
            if message["type"] == "event":
                await socket.send(json.dumps({"type": "ack", "event_id": message["event_id"]}))
                if message.get("operation_id") == "owner" and (
                    message["payload"].get("disposition") == "started_new_turn"
                ):
                    admitted.set()
            if admitted.is_set() and available(message) and not message["instances"][0]["owners"]:
                lost.set()
            if not sent and available(message):
                sent = True
                await socket.send(
                    json.dumps(
                        {
                            "type": "command",
                            "id": "owner",
                            "instance_id": "claude",
                            "action": "prompt",
                            "arguments": {"prompt": "work"},
                        }
                    )
                )

    async with serve(peer, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        connector = Connector(
            Config(f"ws://127.0.0.1:{port}", "device", "fixture", instances=[spec]), journal
        )
        running = asyncio.create_task(connector.run())
        try:
            await asyncio.wait_for(admitted.wait(), 10)
            live = connector.hello()["instances"][0]
            await wire.incoming.put(None)
            await asyncio.wait_for(lost.wait(), 10)
        finally:
            running.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await running
    journal.close()
    order = [
        "owner_listed"
        if message["type"] in {"hello", "catalog"}
        and "owner" in (message["instances"][0].get("owners") or [])
        else "admitted"
        if message["type"] == "event"
        and message.get("operation_id") == "owner"
        and message["payload"].get("disposition") == "started_new_turn"
        else None
        for message in frames
    ]
    order = [item for item in order if item is not None]
    assert order[:2] == ["owner_listed", "admitted"], order
    entries = [frame["instances"][0] for frame in frames if available(frame)]
    assert "models" not in entries[0] and "models" not in entries[-1]
    assert live["models"] == ["sonnet", "opus"]
    assert live in entries and "private-" not in json.dumps(frames)
    assert all('"models"' not in json.dumps(frame) for frame in frames if frame["type"] == "event")
    requests = [
        item["request"]["subtype"] if item["type"] == "control_request" else item["type"]
        for item in wire.writes
    ]
    assert requests == ["initialize", "user"]
    ARTIFACT.parent.mkdir(exist_ok=True)
    ARTIFACT.write_text(json.dumps({"catalog": entries, "requests": requests}, indent=2))
