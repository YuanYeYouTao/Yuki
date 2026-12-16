"""What a parent can read of an external delegation, and what never wakes it (#843).

Real Bot service, device socket and Work; the native side is an explicit protocol peer
(``NativeComputer``) shaped like a Codex/old connector (no task facts) or like the
Claude driver's events (``native_task`` progress, ``background_tasks`` on completed).
The second test runs the real App and Main with a scripted model and counts the
parent's actual model requests (``captured``, as in the prompt-prefix E2E). No paid
call. Failure cases written before the implementation:

- O5: a record whose executor publishes no task facts (Codex, ACP, an older connector)
  shows an empty background list, which would claim nothing is open; it must read
  ``unknown``, and a Claude record that reported none must read an empty list;
- O6: an ordinary synchronous delegation ends with more than one result card or wake,
  or the new card fields gate its completion;
- O10: the same task reported twice (two events) is counted twice, or a nested native
  ``status`` (``failed``) wakes the parent or is read as the record failing;
- O11: a fact re-sent with its original event ID after a reconnect is stored or
  counted again;
- after_result: counts events before the record's last result, or is shown for a
  record that is still running; the status line hides activity after the result;
- O18: progress (including ``native_task`` frames, before or after the result) makes
  the parent's model run; the result makes it run more than once (one activation).

Artifacts: ``test-results/external-agent-observability/backend-<case>.json``.
"""

import json
from pathlib import Path
from typing import Any
from uuid import uuid4

from tests.integration.test_desktop_native_work_fixture import eventually
from tests.integration.test_desktop_native_work_fixture import native_app as native_app
from tests.integration.test_external_agent_bridge import NativeComputer, accepted_work, directory
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_delegation import _delegate, _inputs, _row, _set_state
from tests.support.desktop_native_work_fixture import DesktopNativeWorkScenario

from yuki.domain.messages import FunctionCallOutput

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "external-agent-observability"


def write(case: str, facts: dict[str, Any]) -> None:
    ARTIFACT.mkdir(parents=True, exist_ok=True)
    (ARTIFACT / f"backend-{case}.json").write_text(
        json.dumps(facts, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    )


def task(frame: str, task_id: str, **fields: Any) -> dict[str, Any]:
    return {"native_task": {"frame": frame, "task_id": task_id, **fields}}


async def read(control, record: str, key: str) -> dict[str, Any]:
    view = await control.tool_outcome("get_tasks", {"id": record}, key)
    assert view.ok, view
    return view.data


def reasons(rows: list[Any]) -> list[str]:
    return [row["source_key"].split(":")[0] for row in rows]


async def test_unknown_and_empty_background_differ_and_late_facts_never_wake(bridge):
    """O5, O6, O10, O11, after_result."""
    computer = await NativeComputer(bridge).start()
    try:
        instance, _session = await directory(bridge)
        async with accepted_work(bridge) as control:
            parent = control.current["id"]
            codex, codex_op = await _delegate(bridge, control, instance, key="codex", cwd="/a")
            claude, claude_op = await _delegate(bridge, control, instance, key="claude", cwd="/b")
            running = (await read(control, claude, "running"))["card"]
            await _set_state(bridge, parent, "waiting_external")
            await computer.event(codex_op.id, "progress", {"text": "reading"})
            # An older connector, Codex or ACP: a result and no task facts at all.
            await computer.event(codex_op.id, "completed", {"status": "completed", "text": "A"})
            assert reasons(await _inputs(bridge, parent)) == ["worker-result"]
            assert (await _row(bridge, parent))["state"] == "queued"
            await _set_state(bridge, parent, "waiting_external")
            # The Claude driver: a turn without background tasks says so explicitly.
            await computer.event(
                claude_op.id,
                "completed",
                {"status": "completed", "text": "B", "background_tasks": []},
            )
            assert reasons(await _inputs(bridge, parent)) == ["worker-result"] * 2
            await _set_state(bridge, parent, "waiting_external")
            codex_card = (await read(control, codex, "codex"))["card"]
            empty_card = (await read(control, claude, "empty"))["card"]
            # After the result: a plain update on Codex; task frames on Claude.
            await computer.event(codex_op.id, "progress", {"text": "late"})
            started = task("started", "late-1", task_type="local_agent", description="Review")
            first = await computer.event(claude_op.id, "progress", started)
            # O11: the journal re-sends the same event after a reconnect.
            await computer.event(claude_op.id, "progress", started, event_id=first["event_id"])
            # O10: the native agent repeats the start (a new event, same task).
            await computer.event(claude_op.id, "progress", started)
            await computer.event(
                claude_op.id, "progress", task("updated", "late-1", status="failed")
            )
            late_codex = (await read(control, codex, "codex-late"))["card"]
            late_claude = (await read(control, claude, "claude-late"))["card"]
            parent_row = await _row(bridge, parent)
            parent_inputs = reasons(await _inputs(bridge, parent))
            records = {codex: await _row(bridge, codex), claude: await _row(bridge, claude)}
        cards = {
            "running": running,
            "codex": codex_card,
            "empty": empty_card,
            "codex_late": late_codex,
            "claude_late": late_claude,
        }
        write(
            "background",
            {
                name: {
                    "state": card["state"],
                    "status_line": card["status_line"],
                    "after_result_events": (card.get("after_result") or {}).get("events"),
                    "background": card.get("background"),
                }
                for name, card in cards.items()
            }
            | {"parent_inputs": parent_inputs, "parent_state": parent_row["state"]},
        )
        assert "after_result" not in running
        assert running["background"] == "unknown"
        assert codex_card["background"] == "unknown"
        assert empty_card["background"] == {"open": [], "ended": 0}
        assert codex_card["after_result"]["events"] == 0
        assert codex_card["status_line"] == "Local Codex 已完成"
        assert late_codex["after_result"]["events"] == 1
        assert late_codex["status_line"] == "Local Codex 本轮已完成，之后收到 1 条进展"
        assert late_codex["background"] == "unknown"
        # The re-sent event is one row; the repeated start is one task; a nested
        # native status is an end receipt, never the record failing.
        assert late_claude["after_result"]["events"] == 3
        assert late_claude["background"] == {"open": [], "ended": 1}
        assert late_claude["state"] == "completed"
        assert records[claude]["state"] == "completed"
        assert late_claude["status_line"] == "Local Codex 本轮已完成，之后收到 3 条进展"
        # O6/O18: one card per result; nothing after the results woke the parent.
        assert parent_inputs == ["worker-result", "worker-result"]
        assert parent_row["state"] == "waiting_external"
    finally:
        await computer.close()


def tool_output(request: Any) -> str:
    outputs = [
        item.output for item in request.continuation_items if isinstance(item, FunctionCallOutput)
    ]
    return outputs[-1] if outputs else str(request.messages[-1].content)


async def test_task_frames_never_run_the_parent_model_and_the_result_runs_it_once(
    native_app, monkeypatch
):
    """O6, O17, O18 with the real App, Main and scheduler (scripted model)."""
    f = native_app
    captured: list[tuple[Any, str | None]] = []
    original = DesktopNativeWorkScenario.respond

    async def record(scenario, request):
        response = await original(scenario, request)
        if response is not None:
            name = response.tool_calls[0].function.name if response.tool_calls else None
            captured.append((request, name))
        return response

    monkeypatch.setattr(DesktopNativeWorkScenario, "respond", record)
    marker = "native-observability-" + uuid4().hex
    assert (
        await f.client.post("__test/native-scenario", json={"marker": marker})
    ).status_code == 200
    catalog = (await f.client.get("agents/v1/devices", headers=f.headers)).json()
    sent = await f.client.post(
        "client/v1/messages",
        headers=f.headers,
        json={
            "request_id": str(uuid4()),
            "text": marker,
            "agent_target": {
                "intent": "prompt",
                "device_id": f.device["device_id"],
                "instance_id": catalog["instances"][0]["id"],
                "cwd": "/isolated/native-project",
            },
        },
    )
    assert sent.status_code == 200, sent.text

    async def facts():
        return (await f.client.get("__test/native-facts")).json()

    waiting = await eventually(
        facts, lambda v: v["work"] and v["work"]["state"] == "waiting_external"
    )
    [prompt] = [row for row in waiting["operations"] if row["action"] == "prompt"]
    dispatch = len(captured)
    frames = [
        task(
            "started",
            "agent-1",
            task_type="local_agent",
            tool_use_id="toolu-agent-1",
            description="Explore",
        ),
        task("progress", "agent-1", last_tool_name="Grep", usage={"tool_uses": 1}),
        # A nested native status: never a lost executor, never a wake.
        task("updated", "bash-1", status="failed"),
    ]
    for payload in frames:
        await f.peer.event(prompt["id"], "progress", payload)
    progressed = await eventually(facts, lambda v: len(v["events"]) >= len(frames))
    before_result = len(captured)
    await f.peer.event(
        prompt["id"],
        "completed",
        {
            "status": "completed",
            "text": marker,
            "background_tasks": [
                {"task_id": "agent-1", "task_type": "local_agent", "description": "Explore"}
            ],
        },
    )
    done = await eventually(facts, lambda v: v["work"]["state"] == "completed")
    names = [name for _, name in captured]
    after_result = names[before_result:]
    read_at = names.index("get_tasks", before_result)
    output = tool_output(captured[read_at + 1][0])
    for payload in (
        task("progress", "agent-1", last_tool_name="Edit"),
        task("notification", "agent-1", status="completed"),
    ):
        await f.peer.event(prompt["id"], "progress", payload)
    late = await eventually(facts, lambda v: len(v["events"]) >= len(progressed["events"]) + 3)
    write(
        "parent-requests",
        {
            "requests_before_dispatch_wait": dispatch,
            "requests_during_task_frames": before_result - dispatch,
            "requests_after_result": after_result,
            "requests_after_late_frames": len(captured) - len(names),
            "parent_inputs": [row["source_key"].split(":")[0] for row in late["inputs"]],
            "get_tasks_has_result": '"result"' in output,
            "get_tasks_has_background": '"background"' in output,
        },
    )
    assert progressed["work"]["state"] == "waiting_external"
    assert before_result == dispatch
    # One wake: the result's activation reads, reports and finishes.
    assert after_result[0] == "get_tasks" and "wait" not in after_result
    assert [row["source_key"].split(":")[0] for row in done["inputs"]].count("worker-result") == 1
    assert '"result"' in output and '"background"' in output and "agent-1" in output
    assert len(captured) == len(names)
    assert late["inputs"] == done["inputs"] and late["work"]["state"] == "completed"
