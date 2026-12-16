"""#859. A driver must not silently ignore a model or promise child selection.

Replay a real SDK with controlled I/O. Check defaults, resume, a conflicting
queue, unsupported scope, parent and child receipts, a late child during a
different turn, a repeated command and an instance without the capability.
"""

import json
from pathlib import Path

import pytest
from test_claude_driver import _driver, _result
from test_claude_native_tasks import assistant, next_event, started
from test_protocol5_receipts import Driver, command
from test_protocol5_receipts import journal as journal

from yuki_agent_connector.config import Config
from yuki_agent_connector.connector import Connector
from yuki_agent_connector.drivers import DriverError

OUTPUT = Path(__file__).resolve().parents[3] / "test-results/connector-stability"


async def test_instance_without_model_support_does_not_run_with_its_default(journal):
    connector = Connector(Config("ws://localhost/", "device", "token"), journal)
    driver = Driver()
    connector.drivers["local"] = driver
    await connector.dispatch(command(prompt="work", model="opus"))
    assert driver.calls == []
    assert journal.operation("original")["error"]["code"] == "model_unsupported"


async def test_selection_is_local_to_the_sdk_owner(tmp_path, monkeypatch):
    driver, transports, _ = await _driver(tmp_path, monkeypatch)
    try:
        with pytest.raises(DriverError) as error:
            await driver.execute(command("tree", prompt="work", model="opus", model_scope="all"))
        assert error.value.code == "model_scope_unsupported"
        assert not transports
        default = await driver.execute(command("default", prompt="work"))
        assert "accepted_model" not in default
        assert driver.sessions[default["session_id"]].client.options.model is None

        async def metadata(*args):
            return {"native": {"cwd": str(tmp_path)}}

        monkeypatch.setattr(driver, "_inspect", metadata)
        monkeypatch.setattr(driver, "_registry", lambda: tmp_path / "empty")
        receipt = await driver.execute(
            {**command("selected", prompt="work", model="opus", resume=True), "session_id": "old"}
        )
        options = driver.sessions["old"].client.options
        assert (options.resume, options.model) == ("old", "opus")
        assert receipt["accepted_model"] == "opus"
        with pytest.raises(DriverError) as error:
            await driver.execute(
                {**command("other", "queue", prompt="also", model="sonnet"), "session_id": "old"}
            )
        assert error.value.code == "model_conflict"
        queue = await driver.execute(
            {**command("extra", "queue", prompt="also"), "session_id": "old"}
        )
        assert queue["accepted_model"] == "opus"
        assert len([w for w in transports[1].writes if w["type"] == "user"]) == 2
    finally:
        await driver.stop()


async def test_late_child_keeps_its_execution_and_never_creates_a_turn(tmp_path, monkeypatch):
    driver, transports, events = await _driver(tmp_path, monkeypatch)
    try:
        first = await driver.execute(command("one", prompt="work", model="opus"))
        sid = first["session_id"]
        wire = transports[0]
        await next_event(events)
        tool = assistant(sid, "start")
        tool["message"]["content"] = [
            {"type": "tool_use", "name": "Agent", "input": {}, "id": "toolu-child"}
        ]
        await wire.incoming.put(tool)
        await wire.incoming.put(_result(sid, "done"))
        while (await next_event(events))[0] != "work_finished":
            pass
        second = await driver.execute({**command("two", prompt="more"), "session_id": sid})
        await next_event(events)
        # The first task frame for the original tool reaches the next turn.
        await wire.incoming.put(started(sid, "child", "local_agent", "research"))
        child = assistant(sid, "late")
        child["parent_tool_use_id"] = "toolu-child"
        child["message"].update(model="child-actual", id="req-1", usage={"output_tokens": 4})
        await wire.incoming.put(child)
        await wire.incoming.put(assistant(sid, "main"))
        seen = []
        while True:
            kind, event = await next_event(events)
            assert kind == "progress"
            seen.append(event)
            if event["payload"].get("text") == "main":
                break
        [task] = [event for event in seen if "native_task" in event["payload"]]
        assert (task["operation_id"], task["execution_id"]) == ("one", first["execution_id"])
        late, main = [event for event in seen if "assistant" in event["payload"]]
        assert (late["operation_id"], late["execution_id"]) == ("one", first["execution_id"])
        assert late["payload"]["assistant"] == {
            "model": "child-actual",
            "task_id": "child",
            "request_id": "req-1",
            "parent_tool_use_id": "toolu-child",
            "usage": {"output_tokens": 4},
        }
        assert (main["operation_id"], main["execution_id"]) == ("two", second["execution_id"])
        assert main["payload"]["assistant"] == {"model": "native"}
        OUTPUT.mkdir(parents=True, exist_ok=True)
        (OUTPUT / "model-selection.json").write_text(json.dumps([first, second, seen], indent=2))
    finally:
        await driver.stop()
