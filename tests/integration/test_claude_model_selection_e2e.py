"""#859. Real Bot, connector, journal and Claude SDK with a controlled stream-json peer.

Two concurrent owners in one Work. Lose the connection and replay a command while
both are busy. The alias is not the reported model. A second assistant snapshot
and a child notification after the result must not charge or wake the parent twice.
An aggregate without attribution must not turn into main-session usage.
"""

import asyncio
import json
from pathlib import Path
from uuid import uuid4

import pytest

pytest.importorskip("claude_agent_sdk")
from tests.integration.test_claude_connector_cross_version_e2e import _connector, until
from tests.integration.test_claude_observability_e2e import (
    events_of,
    frame,
    notified,
    online_instance,
    reasons,
    result,
    started,
    stop,
)
from tests.integration.test_external_agent_bridge import accepted_work
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_delegation import _inputs, _row

OUTPUT = Path(__file__).resolve().parents[2] / "test-results" / "delegation-models"


def assistant(session, model, request, parent=None):
    return {
        "type": "assistant",
        "session_id": session,
        "parent_tool_use_id": parent,
        "message": {
            "role": "assistant",
            "id": request,
            "model": model,
            "usage": {"input_tokens": 7, "output_tokens": 3},
            "content": [{"type": "text", "text": "same text"}],
        },
    }


@pytest.mark.parametrize("order", ["normal", "child-first", "late-replay", "idle", "split-ids"])
async def test_two_selections_survive_reconnect_without_rebuying(
    bridge, tmp_path, monkeypatch, order
):
    wires = []
    connector = _connector(bridge, tmp_path, monkeypatch, wires)
    running = asyncio.create_task(connector.run())
    try:
        instance = await online_instance(bridge, running)
        async with accepted_work(bridge) as control:
            parent = control.current["id"]
            records = {}
            for choice in ("opus", "sonnet"):
                launch = await control.tool_outcome(
                    "start_subtask",
                    {"goal": "investigate", "executor": {"agent": instance["id"], "model": choice}},
                    f"launch-{choice}",
                )
                assert launch.ok, launch
                records[choice] = launch.data["id"]

            async def written():
                return len(wires) == 2 and all(w.queued for w in wires)

            await until(written)
            by_model = {wire.options.model: wire for wire in wires}
            assert set(by_model) == set(records)
            sessions = {key: wire.queued[0]["session_id"] for key, wire in by_model.items()}
            for wire in wires:
                await wire.take_up()
            first = records["opus"]
            sid = sessions["opus"]
            wire = by_model["opus"]
            child = assistant(sid, "haiku-actual", "child-msg", "toolu-child")
            if order == "child-first":
                await wire.incoming.put(child)
            if order == "split-ids":
                tool = assistant(sid, "opus-actual", "main-msg")
                tool["message"]["content"] = [
                    {"type": "tool_use", "id": "toolu-child", "name": "Agent", "input": {}}
                ]
                await wire.incoming.put(tool)
                await wire.incoming.put(
                    frame(sid, "task_updated", "child", patch={"status": "pending"})
                )
            launch_child = started(sid, "child", "local_agent", "research")
            if order != "idle":
                await wire.incoming.put(launch_child)

            async def active():
                return any(
                    item["payload"].get("disposition") == "started_new_turn"
                    for item in await events_of(bridge, first)
                )

            await until(active)
            operation = (await events_of(bridge, first))[0]["operation_id"]
            original, _ = connector.journal.original(operation)
            before = connector.journal.operation(operation)
            old = connector.stream
            await old.close()

            async def reconnected():
                return connector.stream is not None and connector.stream is not old

            await until(reconnected)
            await connector.dispatch(original)
            main = assistant(sid, "opus-actual", "main-msg")
            early = assistant(sid, "opus-actual", "main-msg")
            early["uuid"] = str(uuid4())
            early["message"]["usage"]["output_tokens"] = 1
            main["uuid"] = str(uuid4())
            for item in (
                early,
                main,
                *([] if order in {"idle", "child-first"} else [child]),
                {
                    **result(sid, "done"),
                    "usage": {"input_tokens": 14, "output_tokens": 6},
                    "modelUsage": {"haiku-actual": {"inputTokens": 7}},
                },
            ):
                await wire.incoming.put(item)
            await by_model["sonnet"].incoming.put(
                {**result(sessions["sonnet"], "done"), "usage": {"input_tokens": 12}}
            )

            async def completed():
                return all(
                    [(await _row(bridge, r))["state"] == "completed" for r in records.values()]
                )

            await until(completed)
            if order == "idle":
                await wire.incoming.put(launch_child)
                await wire.incoming.put(child)
            if order == "late-replay":
                await wire.incoming.put(early)
            await wire.incoming.put(notified(sid, "child"))

            async def settled():
                return any(
                    item["payload"].get("native_task", {}).get("ended")
                    for item in await events_of(bridge, first)
                )

            await until(settled)
            assert await completed()
            cards = {}
            for key, record in records.items():
                view = await control.tool_outcome("get_tasks", {"id": record}, f"read-{key}")
                assert view.ok, view
                cards[key] = view.data["card"]
                assert cards[key]["models"]["requested"] == key
                assert cards[key]["models"]["accepted"] == [key]
            assert cards["opus"]["models"]["main"] == ["opus-actual"]
            assert cards["opus"]["models"]["children"] == ["haiku-actual"]
            assert cards["opus"]["request_usage"]["known"]["input_tokens"] == 14
            assert cards["opus"]["request_usage"]["known"]["output_tokens"] == 6
            assert cards["sonnet"]["models"]["main"] == "unknown"
            assert cards["sonnet"]["request_usage"]["known"] == "unknown"
            after = connector.journal.operation(operation)
            assert before["execution_id"] == after["execution_id"]
            assert after["model_usage"]["haiku-actual"]["inputTokens"] == 7
            returns = reasons(await _inputs(bridge, parent))
            # Each record reports the real device interruption, then its one result.
            assert returns == ["delegation", "delegation", "worker-result", "worker-result"]
            writes = [sum(m["type"] == "user" for m in w.writes) for w in wires]
            assert writes == [1, 1]
            child_messages = [
                item["payload"]["assistant"]
                for item in await events_of(bridge, first)
                if item["payload"].get("assistant", {}).get("parent_tool_use_id")
            ]
            assert [item.get("task_id") for item in child_messages] == ["child"]
            OUTPUT.mkdir(parents=True, exist_ok=True)
            facts = {
                "record_ids": records,
                "operation": operation,
                "before": before,
                "after": after,
                "cards": cards,
                "prompts": writes,
                "returns": returns,
                "events": await events_of(bridge, first),
            }
            name = "claude-sdk" if order == "normal" else f"claude-sdk-{order}"
            (OUTPUT / f"{name}.json").write_text(json.dumps(facts, indent=2), encoding="utf-8")
    finally:
        await stop(connector, running)
