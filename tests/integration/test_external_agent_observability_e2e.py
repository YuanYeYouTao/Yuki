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
- after_result boundary: it is the result the parent was given, not the last
  ``completed`` event. A cancelled record whose native owner then starts a turn by
  itself (the record stays cancelled) hides that turn's events after its own
  completed; a resumed run cancelled without a native result counts its events from
  before the cancel card as after the result; a result no native event settled (a
  cancel right after a resume) marks the previous turn's completed as the result and
  drops the real result card from ``get_tasks``;
- O7 late frame: a task frame naming a self-started turn whose operation was never
  registered (its first events were refused) opens that follow-up, reopens and
  settles the record again and wakes the parent with a second result;
- O17 duplicate: right after a result the first page already holds the settling
  event (the result's full text) and ``result`` repeats it; the settling event is
  not marked, so a reader cannot tell which event the result came from;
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
from tests.integration.test_external_agent_bridge import (
    NativeComputer,
    accepted_work,
    directory,
    settled,
)
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_delegation import _delegate, _inputs, _row, _set_state
from tests.support.desktop_native_work_fixture import DesktopNativeWorkScenario

from yuki.domain.messages import FunctionCallOutput

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "external-agent-observability"

NO_NEXT = '；它不会自己交回下一份结果，wait(for=[{"run": id}]) 按现有终态满足'


def write(case: str, facts: dict[str, Any]) -> None:
    ARTIFACT.mkdir(parents=True, exist_ok=True)
    (ARTIFACT / f"backend-{case}.json").write_text(
        json.dumps(facts, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    )


def task(frame: str, task_id: str, **fields: Any) -> dict[str, Any]:
    return {"native_task": {"frame": frame, "task_id": task_id, **fields}}


async def read(control, record: str, key: str, **extra: Any) -> dict[str, Any]:
    view = await control.tool_outcome("get_tasks", {"view": "timeline", "id": record, **extra}, key)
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
                claude_op.id, "progress", task("updated", "late-1", status="failed", ended=True)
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
        # The executor here declares no follow-up: no next result comes by itself.
        assert "after_result" not in running
        assert running["background"] == "unknown"
        assert codex_card["background"] == "unknown"
        assert empty_card["background"] == {"open": [], "ended": 0}
        assert codex_card["after_result"]["events"] == 0
        assert codex_card["status_line"] == "Local Codex 已完成" + NO_NEXT
        assert late_codex["after_result"]["events"] == 1
        assert late_codex["status_line"] == "Local Codex 本轮已完成，之后收到 1 条进展" + NO_NEXT
        assert late_codex["background"] == "unknown"
        # The re-sent event is one row; the repeated start is one task; a nested
        # native status is an end receipt, never the record failing.
        assert late_claude["after_result"]["events"] == 3
        assert late_claude["background"] == {"open": [], "ended": 1}
        assert late_claude["state"] == "completed"
        assert records[claude]["state"] == "completed"
        assert late_claude["status_line"] == "Local Codex 本轮已完成，之后收到 3 条进展" + NO_NEXT
        # O6/O18: one card per result; nothing after the results woke the parent.
        assert parent_inputs == ["worker-result", "worker-result"]
        assert parent_row["state"] == "waiting_external"
    finally:
        await computer.close()


async def self_started(
    computer, owner: str, execution: str, kind: str, payload, *, ended: bool = False
) -> None:
    """A turn the native agent started inside the held owner (Claude's follow-up keys).

    ``ended``: the connector journal already holds that turn's result.
    """
    computer.sequence += 1
    key = f"followup:{owner}:{execution}"
    state = {
        **computer.results.get(key, {}),
        **payload,
        "session_id": computer.native_session,
        "execution_id": execution,
        "pending": kind != "completed" and not ended,
        "state_sequence": computer.sequence,
        **({"status": "completed"} if ended else {}),
    }
    computer.results[key] = state
    event = {
        "type": "event",
        "event_id": str(uuid4()),
        "instance_id": computer.local_id,
        "operation_id": None,
        "owner_operation_id": owner,
        "followup_execution": execution,
        "session_id": computer.native_session,
        "execution_id": execution,
        "kind": kind,
        "payload": payload,
        "sequence": computer.sequence,
        "operation_state": state,
    }
    await computer.socket.send(json.dumps(event))
    assert await computer.acknowledged.get() == event["event_id"]


async def test_after_result_starts_at_the_result_the_parent_was_given(bridge):
    """after_result boundary, O7 late frame, O17 duplicate."""
    computer = await NativeComputer(bridge).start()
    try:
        instance, session_id = await directory(bridge)
        async with accepted_work(bridge) as control:
            parent = control.current["id"]
            # (1) Settled by a native result: the settling event is marked and the
            # first page already holds it, so ``result`` is not repeated.
            done, done_op = await _delegate(bridge, control, instance, key="done", cwd="/d")
            await _set_state(bridge, parent, "waiting_external")
            await computer.event(done_op.id, "progress", {"text": "work"})
            settling = await computer.event(
                done_op.id, "completed", {"status": "completed", "text": "full result text"}
            )
            fresh = await read(control, done, "fresh")
            for index in range(8):
                await computer.event(done_op.id, "progress", {"text": f"late {index}"})
            paged = await read(control, done, "paged")
            # (4) A task frame for a follow-up turn never registered on this record.
            before = reasons(await _inputs(bridge, parent))
            await self_started(
                computer,
                done_op.id,
                "never-opened",
                "progress",
                task("updated", "x-1", status="completed", ended=True),
                ended=True,
            )
            await settled(bridge)
            late_frame = {
                "inputs_added": len(reasons(await _inputs(bridge, parent))) - len(before),
                "record_state": (await _row(bridge, done))["state"],
                "operations": len((await read(control, done, "late"))["timeline"]["operations"]),
            }
            # (2) Cancelled by the parent; its owner then starts a turn by itself.
            cancelled, op = await _delegate(
                bridge, control, instance, session_id, key="cancelled", cwd="/c"
            )
            await _set_state(bridge, parent, "waiting_external")
            await computer.event(op.id, "progress", {"text": "work"})
            stop = await control.tool_outcome(
                "manage_task", {"action": "cancel", "id": cancelled}, "cancel"
            )
            assert stop.ok, stop
            await settled(bridge)
            await computer.event(op.id, "completed", {"status": "cancelled", "text": "stopped"})
            await settled(bridge)
            for text in ("bg 1", "bg 2", "bg 3"):
                await self_started(computer, op.id, "f1", "progress", {"text": text})
            await self_started(computer, op.id, "f1", "completed", {"status": "completed"})
            await settled(bridge)
            followed = await read(control, cancelled, "followed")
            cancelled_state = (await _row(bridge, cancelled))["state"]
            # (3) A resumed run cancelled before any native result.
            resumed, resumed_op = await _delegate(bridge, control, instance, key="r", cwd="/r")
            await _set_state(bridge, parent, "waiting_external")
            await computer.event(resumed_op.id, "completed", {"status": "completed", "text": "A"})
            await settled(bridge)
            await _set_state(bridge, parent, "running")
            again = await control.tool_outcome(
                "manage_task", {"action": "resume", "id": resumed, "text": "also B"}, "resume"
            )
            assert again.ok, again
            await settled(bridge)
            second = [c for c in computer.commands if c["action"] in ("prompt", "queue")][-1]
            for text in ("b1", "b2", "b3"):
                await computer.event(second["id"], "progress", {"text": text})
            stop = await control.tool_outcome(
                "manage_task", {"action": "cancel", "id": resumed}, "cancel-resumed"
            )
            assert stop.ok, stop
            await settled(bridge)
            resumed_view = await read(control, resumed, "resumed")
            resumed_card = resumed_view["card"]
            # (5) Cancelled right after a resume, before any native event of that run.
            quick, quick_op = await _delegate(bridge, control, instance, key="q", cwd="/q")
            await _set_state(bridge, parent, "waiting_external")
            await computer.event(quick_op.id, "completed", {"status": "completed", "text": "old"})
            await settled(bridge)
            await _set_state(bridge, parent, "running")
            again = await control.tool_outcome(
                "manage_task", {"action": "resume", "id": quick, "text": "more"}, "resume-q"
            )
            assert again.ok, again
            await settled(bridge)
            stop = await control.tool_outcome(
                "manage_task", {"action": "cancel", "id": quick}, "cancel-q"
            )
            assert stop.ok, stop
            await settled(bridge)
            quick_view = await read(control, quick, "quick")
            parent_inputs = reasons(await _inputs(bridge, parent))
        first_page = fresh["timeline"]["events"]
        write(
            "result-boundary",
            {
                "fresh": {
                    "first_page": [[e["kind"], e.get("result", False)] for e in first_page],
                    "result_present": "result" in fresh,
                },
                "paged": {
                    "after_result_events": paged["card"]["after_result"]["events"],
                    "result_present": "result" in paged,
                },
                "cancelled_then_self_started": {
                    "state": cancelled_state,
                    "status_line": followed["card"]["status_line"],
                    "after_result_events": followed["card"]["after_result"]["events"],
                },
                "resumed_then_cancelled": {
                    "state": resumed_card["state"],
                    "status_line": resumed_card["status_line"],
                    "after_result_events": resumed_card["after_result"]["events"],
                },
                "parent_inputs": parent_inputs,
                "late_frame_for_unregistered_followup": late_frame,
                "cancelled_before_any_event": {
                    "marked": [
                        e["kind"] for e in quick_view["timeline"]["events"] if e.get("result")
                    ],
                    "result_state": (quick_view.get("result") or {}).get("state"),
                },
            },
        )
        assert late_frame == {"inputs_added": 0, "record_state": "completed", "operations": 1}
        marked = [e for e in first_page if e.get("result")]
        assert [e["kind"] for e in marked] == ["completed"]
        assert marked[0]["payload"]["text"] == "full result text"
        assert settling["payload"]["text"] == "full result text"
        assert "result" not in fresh
        assert fresh["card"]["after_result"] == {"events": 0}
        # Eight later events push the settling one off the first page: ``result``
        # is then the only place the result is readable without paging.
        assert paged["card"]["after_result"] == {"events": 8}
        assert not any(e.get("result") for e in paged["timeline"]["events"])
        assert paged["result"]["text"]
        # The owner's own turn after the cancel is activity after the result.
        assert cancelled_state == "cancelled"
        assert followed["card"]["after_result"] == {"events": 5}
        assert followed["card"]["status_line"] == "Local Codex 本轮已结束，之后收到 5 条进展"
        assert not any(e.get("result") for e in followed["timeline"]["events"])
        assert followed["result"]["state"] == "cancelled"
        # Events of the cancelled run came before its cancel card.
        assert resumed_card["state"] == "cancelled"
        assert resumed_card["after_result"] == {"events": 0}
        # The computer never reported this run over: a cancel is not that report.
        assert resumed_card["status_line"] == "Local Codex 已要求停止，那台电脑还没确认停下"
        assert not any(e.get("result") for e in resumed_view["timeline"]["events"])
        assert resumed_view["result"]["state"] == "cancelled"
        # No native event settled the cancel: the old turn's completed is not the result.
        assert not any(e.get("result") for e in quick_view["timeline"]["events"])
        assert quick_view["result"]["state"] == "cancelled"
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
        task("updated", "bash-1", status="failed", ended=True),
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
        task("notification", "agent-1", status="completed", ended=True),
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
