from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from http import HTTPStatus
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient
from claude_agent_sdk._internal.transport import Transport
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
from websockets.asyncio.server import serve

from yuki_agent_connector.config import Config, Instance
from yuki_agent_connector.connector import Connector
from yuki_agent_connector.drivers import DriverError
from yuki_agent_connector.drivers import claude as module
from yuki_agent_connector.journal import Journal


class NativeTransport(Transport):
    """Real SDK parsing/control, deterministic native wire, no paid model."""

    def __init__(self, *, server_info: dict[str, Any] | None = None) -> None:
        self.server_info = server_info or {}
        self.incoming: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.writes: list[dict[str, Any]] = []
        self.prompt = asyncio.Event()
        self.response = asyncio.Event()
        self.closed = False
        # False: written inputs stay queued in the "CLI" until take_up() replays them.
        self.echo = True
        self.queued: list[dict[str, Any]] = []

    async def take_up(self) -> None:
        await self.incoming.put(self.queued.pop(0))

    async def connect(self) -> None:
        pass

    async def write(self, data: str) -> None:
        message = json.loads(data)
        self.writes.append(message)
        if message["type"] == "control_request":
            initializing = message["request"]["subtype"] == "initialize"
            await self.incoming.put(
                {
                    "type": "control_response",
                    "response": {
                        "subtype": "success",
                        "request_id": message["request_id"],
                        "response": self.server_info if initializing else {},
                    },
                }
            )
        elif message["type"] == "user":
            self.prompt.set()
            if self.echo:
                # The CLI's replay of an input it takes up (replay-user-messages).
                await self.incoming.put(message)
            else:
                self.queued.append(message)
        elif message["type"] == "control_response":
            self.response.set()

    async def read_messages(self) -> AsyncIterator[dict[str, Any]]:
        while (message := await self.incoming.get()) is not None:
            yield message

    async def close(self) -> None:
        self.closed = True
        await self.incoming.put(None)

    def is_ready(self) -> bool:
        return not self.closed

    async def end_input(self) -> None:
        pass


@pytest.mark.asyncio
async def test_real_sdk_native_preset_permissions_completion_and_no_arbitrary_attach(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transports: list[NativeTransport] = []
    configurations: list[ClaudeAgentOptions] = []

    def factory(*, options: ClaudeAgentOptions) -> ClaudeSDKClient:
        transport = NativeTransport()
        transports.append(transport)
        configurations.append(options)
        return ClaudeSDKClient(options=options, transport=transport)

    monkeypatch.setattr(module, "ClaudeSDKClient", factory)
    monkeypatch.setenv("CLAUDECODE", "inherited-parent")
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "inherited-entrypoint")
    events: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.put_nowait((kind, payload))

    driver = module.ClaudeDriver(
        Instance(
            "claude",
            "claude",
            "Claude",
            sys.executable,
            cwd=str(tmp_path),
            env={"CLAUDE_CONFIG_DIR": "native-profile"},
        ),
        emit,
    )
    await driver.start()
    try:
        with pytest.raises(DriverError, match="explicitly authorize resume"):
            await driver.execute(
                {
                    "id": "stored",
                    "action": "prompt",
                    "session_id": "external",
                    "arguments": {"prompt": "do not start"},
                }
            )
        started = await asyncio.wait_for(
            driver.execute(
                {
                    "id": "original",
                    "action": "prompt",
                    "arguments": {
                        "prompt": "native work",
                        "cwd": str(tmp_path / "selected-project"),
                    },
                }
            ),
            3,
        )
        session_id, execution_id = started["session_id"], started["execution_id"]
        # Writing is not admission: the CLI replaying this input's UUID is.
        assert started["admitted"] is False and started["status"] == "submitted"
        kind, taken = await asyncio.wait_for(events.get(), 3)
        assert kind == "progress" and taken["operation_id"] == "original"
        assert taken["execution_id"] == execution_id
        assert taken["payload"]["disposition"] == "started_new_turn"
        assert taken["payload"]["admitted"] is True
        options = configurations[0]
        assert options.extra_args == {"replay-user-messages": None}
        assert options.system_prompt == {"type": "preset", "preset": "claude_code"}
        assert options.tools == {"type": "preset", "preset": "claude_code"}
        assert options.setting_sources == ["user", "project", "local"]
        assert options.cli_path == sys.executable
        assert options.cwd == str(tmp_path / "selected-project")
        assert options.env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "native-profile")
        assert "CLAUDECODE" not in options.env
        assert "CLAUDE_CODE_ENTRYPOINT" not in options.env
        assert options.fork_session is False and options.max_turns is None
        built = SubprocessCLITransport(prompt="", options=options)._build_command()
        assert built[0] == sys.executable
        assert "--setting-sources=user,project,local" in built
        assert "--dangerously-skip-permissions" not in built
        assert "--replay-user-messages" in built
        with pytest.raises(DriverError, match="busy"):
            await driver.execute(
                {
                    "id": "duplicate",
                    "action": "prompt",
                    "session_id": session_id,
                    "arguments": {"prompt": "duplicate"},
                }
            )
        transport = transports[0]
        await transport.incoming.put(
            {
                "type": "control_request",
                "request_id": "native-ask",
                "request": {
                    "subtype": "can_use_tool",
                    "tool_name": "AskUserQuestion",
                    "tool_use_id": "original-question",
                    "input": {"questions": [{"question": "Proceed?"}]},
                },
            }
        )
        kind, question = await asyncio.wait_for(events.get(), 3)
        assert kind == "question" and question["operation_id"] == "original"
        assert question["payload"]["native_request_id"] == "original-question"
        await driver.execute(
            {
                "id": "reply",
                "action": "respond",
                "session_id": session_id,
                "execution_id": execution_id,
                "arguments": {
                    "connection_id": question["payload"]["connection_id"],
                    "permission_id": "original-question",
                    "response": {"behavior": "allow", "answers": {"Proceed?": "yes"}},
                },
            }
        )
        await asyncio.wait_for(transport.response.wait(), 3)
        response = next(w for w in transport.writes if w["type"] == "control_response")
        assert response["response"]["response"]["updatedInput"]["answers"] == {"Proceed?": "yes"}
        await transport.incoming.put(
            {
                "type": "result",
                "subtype": "success",
                "duration_ms": 1,
                "duration_api_ms": 1,
                "is_error": False,
                "num_turns": 1,
                "session_id": session_id,
                "result": "done",
                "usage": {"input_tokens": 10, "cache_read_input_tokens": 8},
            }
        )
        kind, completed = await asyncio.wait_for(events.get(), 3)
        assert kind == "completed" and completed["execution_id"] == execution_id
        assert completed["payload"]["usage"]["cache_read_input_tokens"] == 8
        kind, finished = await asyncio.wait_for(events.get(), 3)
        assert kind == "work_finished" and finished["operation_id"] == "original"
        second = await asyncio.wait_for(
            driver.execute(
                {
                    "id": "detached-work",
                    "action": "prompt",
                    "session_id": session_id,
                    "arguments": {"prompt": "continue"},
                }
            ),
            3,
        )
        kind, taken = await asyncio.wait_for(events.get(), 3)
        assert kind == "progress" and taken["operation_id"] == "detached-work"
        await driver.execute(
            {
                "id": "detach-work",
                "action": "detach",
                "session_id": session_id,
                "execution_id": second["execution_id"],
                "arguments": {"operation_id": "detached-work"},
            }
        )
        await transport.incoming.put(
            {
                "type": "result",
                "subtype": "success",
                "duration_ms": 1,
                "duration_api_ms": 1,
                "is_error": False,
                "num_turns": 1,
                "session_id": session_id,
                "result": "done",
            }
        )
        kind, finished = await asyncio.wait_for(events.get(), 3)
        assert kind == "work_finished" and finished["operation_id"] == "detached-work"
        await driver.execute(
            {"id": "watch", "action": "watch", "session_id": session_id, "arguments": {}}
        )
        await driver.execute(
            {
                "id": "detach",
                "action": "detach",
                "session_id": session_id,
                "arguments": {"operation_id": "watch"},
            }
        )
        assert not transport.closed
        with pytest.raises(DriverError, match="queue appends instead"):
            await driver.execute({"id": "steer", "action": "steer", "arguments": {}})
    finally:
        await asyncio.wait_for(driver.stop(), 3)
    assert transports[0].closed


@pytest.mark.asyncio
async def test_profiles_readonly_discovery_are_process_isolated(tmp_path: Path) -> None:
    async def emit(kind: str, payload: dict[str, Any]) -> None:
        pass

    identities = ["00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"]
    for index, identity in enumerate(identities):
        projects = tmp_path / f"profile-{index}" / "projects" / "fixture-project"
        projects.mkdir(parents=True)
        (projects / f"{identity}.jsonl").write_text(
            json.dumps({"customTitle": f"profile-{index}", "cwd": str(tmp_path)}) + "\n",
            encoding="utf-8",
        )

    drivers = [
        module.ClaudeDriver(
            Instance(
                str(index),
                "claude",
                "Claude",
                sys.executable,
                cwd=str(tmp_path),
                env={"CLAUDE_CONFIG_DIR": f"profile-{index}"},
            ),
            emit,
        )
        for index in range(2)
    ]
    results = await asyncio.gather(
        *(driver.execute({"id": "query", "action": "list", "arguments": {}}) for driver in drivers)
    )
    assert [[item["id"] for item in result["sessions"]] for result in results] == [
        [identity] for identity in identities
    ]
    assert all(result["next_cursor"] is None for result in results)
    assert all(result["source_scope"] == "configured_profile" for result in results)
    assert all(not driver.sessions for driver in drivers)


@pytest.mark.asyncio
async def test_server_revocation_does_not_exit_sdk_or_kill_its_original_native_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = NativeTransport()
    monkeypatch.setattr(
        module,
        "ClaudeSDKClient",
        lambda *, options: ClaudeSDKClient(
            options=options,
            transport=transport,
        ),
    )
    journal = Journal(tmp_path / "private" / "journal.db", namespace="server/device")
    connector = Connector(Config("ws://localhost/", "device", "token"), journal)

    async def emit(kind: str, value: dict[str, Any]) -> None:
        journal.append(
            {"type": "event", "event_id": kind, "kind": kind, "instance_id": "claude", **value}
        )

    driver = module.ClaudeDriver(
        Instance("claude", "claude", "Claude", sys.executable, cwd=str(tmp_path)), emit
    )
    await driver.start()
    started = await driver.execute(
        {"id": "original", "action": "prompt", "arguments": {"prompt": "native work"}}
    )
    connector.drivers["claude"] = driver
    held = asyncio.Event()

    async def no_restart() -> None:
        pass

    original_hold = connector.authorization_lost

    async def hold() -> None:
        held.set()
        await original_hold()

    monkeypatch.setattr(connector, "start_drivers", no_restart)
    monkeypatch.setattr(connector, "authorization_lost", hold)

    async def server(socket: Any) -> None:
        raise AssertionError("A revoked credential never completes the handshake")

    def revoked(connection: Any, request: Any) -> Any:
        # The server refuses a revoked credential before accept(): handshake HTTP 403.
        return connection.respond(HTTPStatus.FORBIDDEN, "revoked")

    async with serve(server, "127.0.0.1", 0, process_request=revoked) as listener:
        connector.config = Config(
            f"ws://127.0.0.1:{listener.sockets[0].getsockname()[1]}", "device", "token"
        )
        task = asyncio.create_task(connector.run())
        await asyncio.wait_for(held.wait(), 3)
        assert not transport.closed and not task.done()
        assert driver.sessions[started["session_id"]].active
        await transport.incoming.put(
            {
                "type": "result",
                "subtype": "success",
                "duration_ms": 1,
                "duration_api_ms": 1,
                "is_error": False,
                "num_turns": 1,
                "session_id": started["session_id"],
                "result": "completed locally",
            }
        )
        # Querying the native control transport gives the stream reader a real
        # barrier; the native result remains locally durable after revocation.
        await driver.sessions[started["session_id"]].client.interrupt()
        assert not transport.closed
        connector.stopped.set()
        await asyncio.wait_for(task, 3)
    assert transport.closed
    recorded = []
    after = 0
    while (row := journal.next_event(after)) is not None:
        after = row[0]
        recorded.append(json.loads(row[2]))
    assert [event["kind"] for event in recorded][:2] == ["progress", "completed"]
    assert recorded[1]["payload"]["text"] == "completed locally"
    journal.close()


def _result(session_id: str, text: str) -> dict[str, Any]:
    return {
        "type": "result",
        "subtype": "success",
        "duration_ms": 1,
        "duration_api_ms": 1,
        "is_error": False,
        "num_turns": 1,
        "session_id": session_id,
        "result": text,
    }


@pytest.mark.asyncio
async def test_turn_started_by_the_cli_itself_makes_a_new_prompt_conflict_not_queue(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """L4: a background-task notification turn has no Yuki owner but the session is busy.

    The original incident wrote a new prompt into the CLI queue behind such a turn and
    then waited forever for admission. The truthful answer is an immediate conflict.
    """
    transports: list[NativeTransport] = []

    def factory(*, options: ClaudeAgentOptions) -> ClaudeSDKClient:
        transport = NativeTransport()
        transports.append(transport)
        return ClaudeSDKClient(options=options, transport=transport)

    monkeypatch.setattr(module, "ClaudeSDKClient", factory)
    events: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.put_nowait((kind, payload))

    driver = module.ClaudeDriver(
        Instance("claude", "claude", "Claude", sys.executable, cwd=str(tmp_path)), emit
    )
    await driver.start()
    try:
        started = await asyncio.wait_for(
            driver.execute({"id": "first", "action": "prompt", "arguments": {"prompt": "go"}}),
            3,
        )
        session_id = started["session_id"]
        transport = transports[0]
        await transport.incoming.put(_result(session_id, "first done"))
        while (await asyncio.wait_for(events.get(), 3))[0] != "work_finished":
            pass
        # The CLI wakes itself for a finished background task: no Yuki operation owns it.
        await transport.incoming.put(
            {
                "type": "user",
                "message": {"role": "user", "content": "<task-notification>done"},
                "origin": {"kind": "task-notification"},
                "session_id": session_id,
            }
        )
        await transport.incoming.put(
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "model": "native",
                    "content": [{"type": "text", "text": "checking the finished task"}],
                },
                "session_id": session_id,
            }
        )

        async def busy() -> bool:
            return driver.sessions[session_id].active

        async with asyncio.timeout(3):
            while not await busy():  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        writes = len(transport.writes)
        with pytest.raises(DriverError, match="busy"):
            await asyncio.wait_for(
                driver.execute(
                    {
                        "id": "second",
                        "action": "prompt",
                        "session_id": session_id,
                        "arguments": {"prompt": "continue"},
                    }
                ),
                3,
            )
        # Nothing was written into the native queue behind the self-started turn.
        assert not any(w["type"] == "user" for w in transport.writes[writes:])
        listed = await driver.execute(
            {"id": "read", "action": "get", "session_id": session_id, "arguments": {}}
        )
        assert listed["pending"] is True and listed["status"] == "running"
        await transport.incoming.put(_result(session_id, "self-started turn done"))

        async def idle() -> bool:
            return not driver.sessions[session_id].active

        async with asyncio.timeout(3):
            while not await idle():  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        third = await asyncio.wait_for(
            driver.execute(
                {
                    "id": "third",
                    "action": "prompt",
                    "session_id": session_id,
                    "arguments": {"prompt": "now continue"},
                }
            ),
            3,
        )
        assert third["status"] == "submitted" and third["session_id"] == session_id
        # The self-started turn belonged to the operation this owner is held for (§4.8).
        followup = []
        while (item := await asyncio.wait_for(events.get(), 3))[1]["operation_id"] != "third":
            followup.append(item)
        assert {value["owner_operation_id"] for _, value in followup} == {"first"}
        assert followup[-1][0] == "completed"
        kind, taken = item
        assert kind == "progress" and taken["operation_id"] == "third"
        assert taken["payload"]["disposition"] == "started_new_turn"
    finally:
        await asyncio.wait_for(driver.stop(), 3)


async def _driver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, list[NativeTransport], asyncio.Queue[tuple[str, dict[str, Any]]]]:
    transports: list[NativeTransport] = []

    def factory(*, options: ClaudeAgentOptions) -> ClaudeSDKClient:
        transport = NativeTransport()
        transports.append(transport)
        return ClaudeSDKClient(options=options, transport=transport)

    monkeypatch.setattr(module, "ClaudeSDKClient", factory)
    events: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        events.put_nowait((kind, payload))

    driver = module.ClaudeDriver(
        Instance("claude", "claude", "Claude", sys.executable, cwd=str(tmp_path)), emit
    )
    await driver.start()
    return driver, transports, events


@pytest.mark.asyncio
async def test_input_appended_to_a_running_turn_gets_only_its_own_disposition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real CLI 2.1.311 absorbs a mid-turn input at the next tool boundary (X1/X6).

    The appending operation learns it was merged; the turn, its results and its
    questions stay with the operation that started the turn.
    """
    driver, transports, events = await _driver(tmp_path, monkeypatch)
    try:
        started = await driver.execute(
            {"id": "owner", "action": "prompt", "arguments": {"prompt": "long work"}}
        )
        session_id, turn = started["session_id"], started["execution_id"]
        assert (await asyncio.wait_for(events.get(), 3))[1]["operation_id"] == "owner"
        appended = await driver.execute(
            {
                "id": "appender",
                "action": "queue",
                "session_id": session_id,
                "arguments": {"prompt": "also do this"},
            }
        )
        assert appended["status"] == "submitted" and appended["landing"] == "native_decides"
        kind, merged = await asyncio.wait_for(events.get(), 3)
        assert kind == "completed" and merged["operation_id"] == "appender"
        assert merged["payload"]["disposition"] == "merged_into_running_turn"
        assert merged["payload"]["merged_into_execution"] == turn
        kind, finished = await asyncio.wait_for(events.get(), 3)
        assert kind == "work_finished" and finished["operation_id"] == "appender"
        transport = transports[0]
        await transport.incoming.put(
            {
                "type": "control_request",
                "request_id": "turn-question",
                "request": {
                    "subtype": "can_use_tool",
                    "tool_name": "Bash",
                    "tool_use_id": "turn-permission",
                    "input": {"command": "rm -rf build"},
                },
            }
        )
        kind, question = await asyncio.wait_for(events.get(), 3)
        # The question belongs to the turn's owner, never to the merged appender.
        assert kind == "permission" and question["operation_id"] == "owner"
        await transport.incoming.put(_result(session_id, "owner done"))
        kind, completed = await asyncio.wait_for(events.get(), 3)
        assert kind == "completed" and completed["operation_id"] == "owner"
        assert completed["execution_id"] == turn
    finally:
        await asyncio.wait_for(driver.stop(), 3)


@pytest.mark.asyncio
async def test_a_still_queued_input_is_never_withdrawn_by_interrupting_another_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real CLI: interrupt cancels the running turn; queued input runs afterwards (X5)."""
    driver, transports, events = await _driver(tmp_path, monkeypatch)
    try:
        started = await driver.execute(
            {"id": "owner", "action": "prompt", "arguments": {"prompt": "long work"}}
        )
        session_id = started["session_id"]
        await asyncio.wait_for(events.get(), 3)
        transport = transports[0]
        transport.echo = False
        appended = await driver.execute(
            {
                "id": "appender",
                "action": "queue",
                "session_id": session_id,
                "arguments": {"prompt": "later"},
            }
        )
        with pytest.raises(DriverError, match="still queued"):
            await driver.execute(
                {
                    "id": "withdraw",
                    "action": "cancel",
                    "session_id": session_id,
                    "execution_id": appended["execution_id"],
                    "arguments": {"operation_id": "appender"},
                }
            )
        assert not any(w.get("request", {}).get("subtype") == "interrupt" for w in transport.writes)
        with pytest.raises(DriverError, match="busy"):
            await driver.execute(
                {
                    "id": "new-task",
                    "action": "prompt",
                    "session_id": session_id,
                    "arguments": {"prompt": "x"},
                }
            )
        # The owner's turn ends first, so the queued input starts its own turn (X3/X4).
        await transport.incoming.put(_result(session_id, "owner done"))
        assert (await asyncio.wait_for(events.get(), 3))[0] == "completed"
        assert (await asyncio.wait_for(events.get(), 3))[0] == "work_finished"
        await transport.take_up()
        kind, taken = await asyncio.wait_for(events.get(), 3)
        assert kind == "progress" and taken["operation_id"] == "appender"
        assert taken["payload"]["disposition"] == "started_new_turn"
        assert taken["execution_id"] == appended["execution_id"]
    finally:
        await asyncio.wait_for(driver.stop(), 3)


@pytest.mark.asyncio
async def test_unowned_permission_leaves_only_metadata_and_accepts_only_deny(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The incident: a self-started turn's Bash permission had no receiver at all.

    Since 0.9.0 such a turn belongs to the operation holding the SDK owner (§4.8);
    once that operation is detached it has no receiver again.
    """
    driver, transports, events = await _driver(tmp_path, monkeypatch)
    try:
        started = await driver.execute(
            {"id": "owner", "action": "prompt", "arguments": {"prompt": "work"}}
        )
        session_id = started["session_id"]
        transport = transports[0]
        await asyncio.wait_for(events.get(), 3)
        await transport.incoming.put(_result(session_id, "done"))
        while (await asyncio.wait_for(events.get(), 3))[0] != "work_finished":
            pass
        await driver.execute(
            {
                "id": "detach-owner",
                "action": "detach",
                "session_id": session_id,
                "arguments": {"operation_id": "owner"},
            }
        )
        await transport.incoming.put(
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "model": "native",
                    "content": [{"type": "text", "text": "background task finished"}],
                },
                "session_id": session_id,
            }
        )
        secret = "gh run view 123 --repo private/thing > /Users/someone/secret.txt"
        await transport.incoming.put(
            {
                "type": "control_request",
                "request_id": "unowned-request",
                "request": {
                    "subtype": "can_use_tool",
                    "tool_name": "Bash",
                    "tool_use_id": "unowned-permission",
                    "input": {"command": secret},
                },
            }
        )
        kind, unowned = await asyncio.wait_for(events.get(), 3)
        assert kind == "permission" and unowned["operation_id"] is None
        assert unowned["session_id"] == session_id
        payload = unowned["payload"]
        assert payload["unowned"] is True and payload["options"] == ["deny"]
        assert payload["tool"] == "Bash" and "native_request" not in payload
        # Privacy: nothing of the command, path or text leaves the computer.
        assert "secret" not in json.dumps(unowned) and "gh run" not in json.dumps(unowned)
        answer = {
            "session_id": session_id,
            "execution_id": "any-turn",
            "arguments": {
                "connection_id": payload["connection_id"],
                "permission_id": "unowned-permission",
            },
        }
        with pytest.raises(DriverError, match="allow it in Claude itself"):
            await driver.execute(
                {
                    **answer,
                    "id": "allow",
                    "action": "respond",
                    "arguments": {**answer["arguments"], "option_id": "allow"},
                }
            )
        await driver.execute(
            {
                **answer,
                "id": "deny",
                "action": "respond",
                "arguments": {**answer["arguments"], "option_id": "deny"},
            }
        )
        await asyncio.wait_for(transport.response.wait(), 3)
        response = next(w for w in transport.writes if w["type"] == "control_response")
        assert response["response"]["response"]["behavior"] == "deny"
        kind, resolved = await asyncio.wait_for(events.get(), 3)
        assert kind == "progress" and resolved["operation_id"] is None
        assert resolved["payload"]["permission_resolved"] == "unowned-permission"
        assert resolved["payload"]["outcome"] == "answered"
    finally:
        await asyncio.wait_for(driver.stop(), 3)


async def _until_finished(events: asyncio.Queue[tuple[str, dict[str, Any]]]) -> None:
    while (await asyncio.wait_for(events.get(), 3))[0] != "work_finished":
        pass


def _permission(tool_use_id: str, command: str) -> dict[str, Any]:
    return {
        "type": "control_request",
        "request_id": f"request-{tool_use_id}",
        "request": {
            "subtype": "can_use_tool",
            "tool_name": "Bash",
            "tool_use_id": tool_use_id,
            "input": {"command": command},
        },
    }


@pytest.mark.asyncio
async def test_detached_queued_input_starts_an_unowned_turn_whose_wait_stays_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R1: detaching an input still queued in the CLI must not leave its turn to nobody.

    The detached operation's events are dropped by the journal, so a turn it owned
    would hide its permission request forever and keep the session busy.
    """
    driver, transports, events = await _driver(tmp_path, monkeypatch)
    try:
        started = await driver.execute(
            {"id": "owner", "action": "prompt", "arguments": {"prompt": "long work"}}
        )
        session_id = started["session_id"]
        await asyncio.wait_for(events.get(), 3)
        transport = transports[0]
        transport.echo = False
        await driver.execute(
            {
                "id": "appender",
                "action": "queue",
                "session_id": session_id,
                "arguments": {"prompt": "later"},
            }
        )
        await driver.execute(
            {
                "id": "release",
                "action": "detach",
                "session_id": session_id,
                "arguments": {"operation_id": "appender"},
            }
        )
        await transport.incoming.put(_result(session_id, "owner done"))
        await _until_finished(events)
        # Idle, yet an input is still queued in the CLI: a new prompt conflicts.
        with pytest.raises(DriverError, match="busy"):
            await driver.execute(
                {
                    "id": "new-task",
                    "action": "prompt",
                    "session_id": session_id,
                    "arguments": {"prompt": "x"},
                }
            )
        await transport.take_up()
        await transport.incoming.put(_permission("after-detach", "rm -rf build"))
        kind, waiting = await asyncio.wait_for(events.get(), 3)
        assert kind == "permission" and waiting["operation_id"] is None
        assert waiting["payload"]["unowned"] is True
        assert "rm -rf" not in json.dumps(waiting)
    finally:
        await asyncio.wait_for(driver.stop(), 3)


@pytest.mark.asyncio
async def test_detaching_the_turn_owner_turns_its_pending_wait_into_metadata_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R8: the owner's events stop at detach; its open wait must stay answerable."""
    driver, transports, events = await _driver(tmp_path, monkeypatch)
    try:
        started = await driver.execute(
            {"id": "owner", "action": "prompt", "arguments": {"prompt": "work"}}
        )
        session_id = started["session_id"]
        await asyncio.wait_for(events.get(), 3)
        transport = transports[0]
        await transport.incoming.put(_permission("owned-wait", "rm -rf build"))
        kind, owned = await asyncio.wait_for(events.get(), 3)
        assert kind == "permission" and owned["operation_id"] == "owner"
        await driver.execute(
            {
                "id": "release",
                "action": "detach",
                "session_id": session_id,
                "arguments": {"operation_id": "owner"},
            }
        )
        kind, unowned = await asyncio.wait_for(events.get(), 3)
        assert kind == "permission" and unowned["operation_id"] is None
        payload = unowned["payload"]
        assert payload["unowned"] is True and payload["native_request_id"] == "owned-wait"
        assert "rm -rf" not in json.dumps(unowned)
        answer = {
            "session_id": session_id,
            "arguments": {
                "connection_id": payload["connection_id"],
                "permission_id": "owned-wait",
            },
        }
        with pytest.raises(DriverError, match="allow it in Claude itself"):
            await driver.execute(
                {
                    **answer,
                    "id": "allow",
                    "action": "respond",
                    "arguments": {**answer["arguments"], "option_id": "allow"},
                }
            )
        with pytest.raises(DriverError, match="no longer current"):
            await driver.execute(
                {
                    **answer,
                    "id": "stale-owner",
                    "action": "respond",
                    "arguments": {
                        **answer["arguments"],
                        "connection_id": "another-owner",
                        "option_id": "deny",
                    },
                }
            )
        deny = {
            **answer,
            "action": "respond",
            "arguments": {**answer["arguments"], "option_id": "deny"},
        }
        await driver.execute({**deny, "id": "deny"})
        # One native decision: a second answer finds nothing pending.
        with pytest.raises(DriverError, match="no longer pending"):
            await driver.execute({**deny, "id": "deny-again"})
    finally:
        await asyncio.wait_for(driver.stop(), 3)


@pytest.mark.asyncio
async def test_subagent_frames_after_the_turn_never_make_the_session_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R2: frames of a background subagent carry parent_tool_use_id; no new turn starts."""
    driver, transports, events = await _driver(tmp_path, monkeypatch)
    try:
        started = await driver.execute(
            {"id": "owner", "action": "prompt", "arguments": {"prompt": "work"}}
        )
        session_id = started["session_id"]
        await asyncio.wait_for(events.get(), 3)
        transport = transports[0]
        await transport.incoming.put(_result(session_id, "done"))
        await _until_finished(events)
        await transport.incoming.put(
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "model": "native",
                    "content": [{"type": "text", "text": "subagent still reporting"}],
                },
                "parent_tool_use_id": "toolu-background-agent",
                "session_id": session_id,
            }
        )
        # Let the driver consume the frame before asking (no event marks it).
        while not transport.incoming.empty():  # noqa: ASYNC110
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)
        followed = await asyncio.wait_for(
            driver.execute(
                {
                    "id": "next",
                    "action": "prompt",
                    "session_id": session_id,
                    "arguments": {"prompt": "next task"},
                }
            ),
            3,
        )
        assert followed["status"] == "submitted"
    finally:
        await asyncio.wait_for(driver.stop(), 3)


@pytest.mark.asyncio
async def test_input_merged_into_a_self_started_turn_owns_the_rest_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R7: the CLI started a turn by itself just before taking up a written prompt."""
    driver, transports, events = await _driver(tmp_path, monkeypatch)
    try:
        started = await driver.execute(
            {"id": "owner", "action": "prompt", "arguments": {"prompt": "work"}}
        )
        session_id = started["session_id"]
        await asyncio.wait_for(events.get(), 3)
        transport = transports[0]
        await transport.incoming.put(_result(session_id, "done"))
        await _until_finished(events)
        transport.echo = False
        written = await driver.execute(
            {
                "id": "late",
                "action": "prompt",
                "session_id": session_id,
                "arguments": {"prompt": "next task"},
            }
        )
        await transport.incoming.put(
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "model": "native",
                    "content": [{"type": "text", "text": "background task finished"}],
                },
                "session_id": session_id,
            }
        )
        await transport.take_up()
        kind, taken = await asyncio.wait_for(events.get(), 3)
        assert kind == "progress" and taken["operation_id"] == "late"
        assert taken["payload"]["disposition"] == "merged_into_unowned_turn"
        assert taken["execution_id"] == written["execution_id"]
        await transport.incoming.put(_result(session_id, "answered the prompt too"))
        kind, completed = await asyncio.wait_for(events.get(), 3)
        assert kind == "completed" and completed["operation_id"] == "late"
        assert completed["payload"]["text"] == "answered the prompt too"
    finally:
        await asyncio.wait_for(driver.stop(), 3)


@pytest.mark.asyncio
async def test_input_written_while_the_session_is_still_opening_waits_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R5: a second command for a session still connecting must not write too early."""
    gate = asyncio.Event()
    transports: list[NativeTransport] = []

    class SlowTransport(NativeTransport):
        async def connect(self) -> None:
            await gate.wait()

    def factory(*, options: ClaudeAgentOptions) -> ClaudeSDKClient:
        transport = SlowTransport()
        transports.append(transport)
        return ClaudeSDKClient(options=options, transport=transport)

    monkeypatch.setattr(module, "ClaudeSDKClient", factory)

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        pass

    driver = module.ClaudeDriver(
        Instance("claude", "claude", "Claude", sys.executable, cwd=str(tmp_path)), emit
    )
    await driver.start()
    try:
        first = asyncio.create_task(
            driver.execute({"id": "first", "action": "prompt", "arguments": {"prompt": "a"}})
        )
        while not driver.sessions:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
        [session_id] = driver.sessions
        second = asyncio.create_task(
            driver.execute(
                {
                    "id": "second",
                    "action": "queue",
                    "session_id": session_id,
                    "arguments": {"prompt": "b"},
                }
            )
        )
        await asyncio.sleep(0.05)
        gate.set()
        assert (await asyncio.wait_for(first, 3))["status"] == "submitted"
        assert (await asyncio.wait_for(second, 3))["status"] == "submitted"
        assert not driver._opening
    finally:
        await asyncio.wait_for(driver.stop(), 3)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in CLI is a POSIX shell script")
@pytest.mark.parametrize(
    ("reported", "inputs"),
    [("2.0.5 (Claude Code)", False), ("2.1.311 (Claude Code)", True), ("garbled", True)],
)
async def test_input_actions_need_a_cli_that_replays_input_uuids(
    tmp_path: Path, reported: str, inputs: bool
) -> None:
    """R3: admission is the CLI replaying an input's UUID, verified on Claude Code 2.1.311.

    An older CLI keeps the read and control actions; prompt/queue are not declared
    and refuse with the reason. An unreadable version keeps the declared actions.
    """
    cli = tmp_path / "claude"
    cli.write_text(f'#!/bin/sh\necho "{reported}"\n')
    cli.chmod(0o755)

    async def emit(kind: str, payload: dict[str, Any]) -> None:
        pass

    driver = module.ClaudeDriver(
        Instance("claude", "claude", "Claude", str(cli), cwd=str(tmp_path)), emit
    )
    await driver.start()
    assert ("prompt" in driver.capabilities) is inputs
    assert ("queue" in driver.capabilities) is inputs
    assert {"list", "get", "watch", "respond", "cancel", "detach"} <= set(driver.capabilities)
    if not inputs:
        with pytest.raises(DriverError, match=r"2\.1\.311"):
            await driver.execute({"id": "p", "action": "prompt", "arguments": {"prompt": "x"}})
