"""Real Bot + real Connector + Claude driver (real SDK parser, controlled CLI wire): #843.

The CLI side is a deterministic stream-json peer (``CliWire``); frames go through the
SDK 0.2.172 parser into the real driver, journal, device socket, Bot settlement and
``get_tasks``. No model, no paid call. Run with
``uv run --with claude-agent-sdk==<connector pin> pytest <this file>`` (CI job
``claude-cross-version``). Failure cases written before the implementation:

- O1: an async subagent starts before the turn's result (``task_started``,
  ``local_agent``), progresses after it (``task_progress``) and ends after it
  (``task_notification``), then the CLI starts a turn by itself: the frames are lost or
  reach another record, or the parent cannot read both layers from the card and
  ``get_tasks(id)``, namely this turn's result and the activity after it;
- O2: a background Bash that never ends is shown as running, ended or failed, or
  disappears; it stays "started, no end receipt";
- O3: a task started and ended before the result is listed as open;
- O7: a task started inside the self-started turn is not filed under that follow-up,
  or its frame after the follow-up's result moves elsewhere or registers the ended
  follow-up in the connector again (its driver could then never stop);
- O10: a repeated task frame counts the task twice or wakes the parent;
- O12: the SDK exits with a task still open: the task is closed or judged, or the
  record is failed or dispatched again, instead of "executor lost" with the task open;
- O15/O16: the first ``get_tasks(id, view="timeline")`` page omits the newest event or
  paging with ``next_cursor`` skips or repeats an event;
- O17: ``get_tasks(id)`` of the delegation has no ``result`` (this turn's card);
- O18: a task frame becomes a parent input or wake; a result is delivered more than
  once. The artifact records wire writes (RPC to the CLI), parent inputs and their
  reasons, and how many ``get_tasks`` reads reach the newest fact;
- O19: ``output_file``, the summary text or anything read from the process list, private
  logs, directory names or natural language reaches the Bot.
- O24: a task frame after the follow-up's result (late ``task_updated``) registers the
  follow-up in ``Connector.operations`` again; nothing releases it, so its driver counts
  as in use for good. Neither may the late frame be dropped from the record's timeline,
  reopen the follow-up's journal state or wake the parent. Control: releasing on every
  event is wrong too: while the follow-up runs, a request whose answer comes after a
  later task frame of the same follow-up must still reach the CLI.

Artifacts: ``test-results/external-agent-observability/claude-<case>.json``.
"""

import asyncio
import json
from collections import Counter
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

pytest.importorskip("claude_agent_sdk")
from sqlalchemy import select
from tests.integration.test_claude_connector_cross_version_e2e import CliWire, _connector, until
from tests.integration.test_external_agent_bridge import accepted_work
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_delegation import _inputs, _row

from yuki.external_agents.db_models import AgentEventModel, AgentOperationModel

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "external-agent-observability"
USAGE = {"total_tokens": 120, "tool_uses": 3, "duration_ms": 4000}


def write(case: str, facts: dict[str, Any]) -> None:
    ARTIFACT.mkdir(parents=True, exist_ok=True)
    (ARTIFACT / f"claude-{case}.json").write_text(
        json.dumps(facts, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    )


def frame(session_id: str, subtype: str, task_id: str, **fields: Any) -> dict[str, Any]:
    return {
        "type": "system",
        "subtype": subtype,
        "task_id": task_id,
        "uuid": str(uuid4()),
        "session_id": session_id,
        **fields,
    }


def started(session_id: str, task_id: str, task_type: str, description: str) -> dict[str, Any]:
    return frame(
        session_id,
        "task_started",
        task_id,
        description=description,
        tool_use_id=f"toolu-{task_id}",
        task_type=task_type,
    )


def notified(session_id: str, task_id: str) -> dict[str, Any]:
    return frame(
        session_id,
        "task_notification",
        task_id,
        status="completed",
        output_file=f"/Users/someone/private/{task_id}.output",
        summary=f"secret summary of {task_id}",
        tool_use_id=f"toolu-{task_id}",
        usage=USAGE,
    )


def result(session_id: str, text: str) -> dict[str, Any]:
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


async def events_of(bridge, record: str) -> list[dict[str, Any]]:
    async with bridge.database.read_session() as reader:
        rows = await reader.execute(
            select(AgentEventModel.id, AgentEventModel.kind, AgentEventModel.payload_json)
            .add_columns(AgentEventModel.operation_id)
            .join(AgentOperationModel, AgentOperationModel.id == AgentEventModel.operation_id)
            .where(AgentOperationModel.work_id == record)
            .order_by(AgentEventModel.id)
        )
        return [
            {
                "id": identity,
                "kind": kind,
                "operation_id": operation,
                "payload": json.loads(payload).get("payload"),
            }
            for identity, kind, payload, operation in rows
        ]


def has(count: int, bridge, record: str):
    async def check():
        return len(await events_of(bridge, record)) >= count

    return check


async def reads(control, record: str, newest: int, key: str) -> dict[str, Any]:
    """Count timeline reads to the newest event and to the end with ``next_cursor``."""
    pages, seen, cursor, to_newest = 0, [], None, None
    while True:
        view = await control.tool_outcome(
            "get_tasks",
            {"view": "timeline", "id": record, **({"cursor": str(cursor)} if cursor else {})},
            key + str(pages),
        )
        assert view.ok, view
        pages += 1
        seen.extend(item["cursor"] for item in view.data["timeline"]["events"])
        if to_newest is None and newest in seen:
            to_newest = pages
        cursor = view.data["timeline"]["next_cursor"]
        if cursor is None:
            return {"to_newest": to_newest, "to_end": pages, "cursors": seen}


def reasons(rows: list[Any]) -> list[str]:
    return [row["source_key"].split(":")[0] for row in rows]


def shape(card: dict[str, Any]) -> dict[str, Any]:
    background = card.get("background")
    return {
        "state": card["state"],
        "status_line": card["status_line"],
        "after_result_events": (card.get("after_result") or {}).get("events"),
        "background": background
        if not isinstance(background, dict)
        else {
            "open": [
                [item["task_id"], item["task_type"], item["description"]]
                for item in background["open"]
            ],
            "ended": background["ended"],
        },
    }


async def online_instance(bridge, running):
    async def online():
        if running.done():
            await running
        catalog = await bridge.service.catalog(bridge.env.person)
        return any(item["online"] for item in catalog["instances"])

    await until(online)
    catalog = await bridge.service.catalog(bridge.env.person)
    return next(item for item in catalog["instances"] if item["online"])


async def delegate(bridge, control, instance, wires, key):
    outcome = await control.tool_outcome(
        "start_subtask", {"goal": "fix it", "executor": {"agent": instance["id"]}}, key
    )
    assert outcome.ok, outcome
    record = outcome.data["id"]

    async def written():
        return bool(wires) and bool(wires[0].queued)

    await until(written)
    wire = wires[0]
    native = wire.queued[0]["session_id"]
    await wire.take_up()
    await until(has(1, bridge, record))
    return record, wire, native


async def stop(connector, running):
    running.cancel()
    if connector.stream is not None:
        await connector.stream.close()
    await asyncio.gather(running, return_exceptions=True)
    connector.journal.close()


async def test_claude_background_tasks_stay_on_the_record_that_started_them(
    bridge, tmp_path, monkeypatch
):
    """O1, O2, O3, O7, O10, O15–O19."""
    wires: list[CliWire] = []
    connector = _connector(bridge, tmp_path, monkeypatch, wires)
    running = asyncio.create_task(connector.run())
    try:
        instance = await online_instance(bridge, running)
        async with accepted_work(bridge) as control:
            parent = control.current["id"]
            record, wire, native = await delegate(bridge, control, instance, wires, "observe")
            agent = started(native, "agent-1", "local_agent", "Explore the repository")
            for item in (
                agent,
                {**agent, "uuid": str(uuid4())},  # O10: the same start, replayed
                started(native, "quick-1", "local_bash", "Lint"),
                notified(native, "quick-1"),  # O3: ends before the result
                started(native, "bash-1", "local_bash", "Watch the build"),  # O2: never ends
                result(native, "first turn done"),
            ):
                await wire.incoming.put(item)

            async def completed():
                return (await _row(bridge, record))["state"] == "completed"

            await until(completed)
            assert reasons(await _inputs(bridge, parent)) == ["worker-result"]
            # O1: after the result the subagent keeps reporting, then ends.
            await wire.incoming.put(
                frame(
                    native,
                    "task_progress",
                    "agent-1",
                    description="Explore the repository",
                    usage=USAGE,
                    tool_use_id="toolu-agent-1",
                    last_tool_name="Grep",
                )
            )
            await wire.incoming.put(notified(native, "agent-1"))
            await until(has(9, bridge, record))
            after = await events_of(bridge, record)
            [prompt] = {item["operation_id"] for item in after}
            view = await control.tool_outcome(
                "get_tasks", {"view": "timeline", "id": record}, "read-after"
            )
            assert view.ok, view
            paging = await reads(control, record, after[-1]["id"], "page-after")
            first_card = view.data["card"]
            first_page = view.data["timeline"]
            # O18: progress asked the parent nothing.
            parent_after = reasons(await _inputs(bridge, parent))
            write(
                "background",
                {
                    "card_after_result": shape(first_card),
                    "first_page_kinds": [
                        (item["payload"].get("native_task") or {}).get("frame", item["kind"])
                        for item in first_page["events"]
                    ],
                    "order": first_page.get("order"),
                    "result_present": "result" in view.data,
                    "get_tasks_reads_to_newest": paging["to_newest"],
                    "get_tasks_reads_to_end": paging["to_end"],
                    "events": len(after),
                    "parent_inputs_after_result": parent_after,
                },
            )
            assert parent_after == ["worker-result"]
            assert first_card["state"] == "completed"
            assert first_card["after_result"]["events"] == 2
            # The result card that woke the parent names the tasks still open then.
            [woke] = await _inputs(bridge, parent)
            notice = json.loads(json.loads(woke["payload_json"])["text"])
            assert json.loads(notice["text"])["background_tasks"] == [
                {
                    "task_id": "agent-1",
                    "task_type": "local_agent",
                    "description": "Explore the repository",
                },
                {"task_id": "bash-1", "task_type": "local_bash", "description": "Watch the build"},
            ]
            assert first_card["background"] == {
                "open": [
                    {
                        "task_id": "bash-1",
                        "task_type": "local_bash",
                        "description": "Watch the build",
                    }
                ],
                "ended": 2,
            }
            assert first_card["status_line"] == (
                "Claude 本轮已完成，之后收到 2 条进展；1 个后台任务未见结束回执"
                '；已读这份结果后 wait(for=[{"run": id}]) 等它自己交回的下一份结果'
            )
            # O15: the newest fact is on the first page; O16: every event exactly once.
            assert first_page["order"] == "newest_first"
            assert first_page["events"][0]["cursor"] == after[-1]["id"]
            assert first_page["events"][0]["payload"]["native_task"] == {
                "frame": "notification",
                "task_id": "agent-1",
                "status": "completed",
                "ended": True,
                "tool_use_id": "toolu-agent-1",
                "usage": USAGE,
            }
            assert paging["to_newest"] == 1
            assert sorted(paging["cursors"]) == [item["id"] for item in after]
            assert len(set(paging["cursors"])) == len(paging["cursors"])
            # O17: this turn's result is readable without paging: its native result is
            # on the first page, marked, so the result card is not repeated beside it.
            [settled_by] = [item for item in first_page["events"] if item.get("result")]
            assert settled_by["kind"] == "completed"
            assert "first turn done" in json.dumps(settled_by["payload"])
            assert "result" not in view.data
            # O19
            assert "secret summary" not in json.dumps(view.data)
            assert "/Users/someone" not in json.dumps(after)

            # O7: the CLI starts a turn by itself; its task belongs to that follow-up.
            await wire.incoming.put(
                {
                    "type": "system",
                    "subtype": "session_state_changed",
                    "state": "running",
                    "uuid": "self-turn",
                    "session_id": native,
                }
            )
            await wire.incoming.put(started(native, "follow-1", "local_bash", "Re-run"))
            await wire.incoming.put(result(native, "follow-up done"))

            async def followed():
                rows = await _inputs(bridge, parent)
                return len(rows) == 2 and (await _row(bridge, record))["state"] == "completed"

            await until(followed)
            await wire.incoming.put(
                frame(native, "task_updated", "follow-1", patch={"status": "killed"})
            )
            await until(has(13, bridge, record))
            final_events = await events_of(bridge, record)
            followup = next(
                item["operation_id"] for item in final_events if item["operation_id"] != prompt
            )
            # O7: a task frame arriving after the follow-up's result does not hold the
            # follow-up open in the connector (it would keep the old driver from stopping).
            assert followup not in connector.operations, sorted(connector.operations)
            owners = {
                (item["payload"].get("native_task") or {}).get("task_id"): item["operation_id"]
                for item in final_events
                if "native_task" in item["payload"]
            }
            final = await control.tool_outcome("get_tasks", {"id": record}, "read-final")
            assert final.ok, final
            parent_final = reasons(await _inputs(bridge, parent))
        writes = Counter(
            item["type"] + ":" + item.get("request", {}).get("subtype", "")
            if item["type"] == "control_request"
            else item["type"]
            for item in wire.writes
        )
        write(
            "followup",
            {
                "card": shape(final.data["card"]),
                "task_owner": {
                    task: "followup" if owner == followup else "prompt"
                    for task, owner in sorted(owners.items())
                },
                "parent_inputs": parent_final,
                "wire_writes": dict(sorted(writes.items())),
            },
        )
        assert followup.startswith("followup:")
        assert owners == {
            "agent-1": prompt,
            "quick-1": prompt,
            "bash-1": prompt,
            "follow-1": followup,
        }
        assert final.data["card"]["after_result"]["events"] == 1
        assert final.data["card"]["background"] == {
            "open": [
                {"task_id": "bash-1", "task_type": "local_bash", "description": "Watch the build"}
            ],
            "ended": 3,
        }
        # One result card per native result; no task frame became an input.
        assert parent_final == ["worker-result", "worker-result"]
        assert writes["user"] == 1
    finally:
        await stop(connector, running)


async def test_claude_sdk_exit_keeps_an_open_task_without_a_verdict(bridge, tmp_path, monkeypatch):
    """O12."""
    wires: list[CliWire] = []
    connector = _connector(bridge, tmp_path, monkeypatch, wires)
    running = asyncio.create_task(connector.run())
    try:
        instance = await online_instance(bridge, running)
        async with accepted_work(bridge) as control:
            parent = control.current["id"]
            record, wire, native = await delegate(bridge, control, instance, wires, "exit")
            await wire.incoming.put(started(native, "forever", "local_bash", "Serve the docs"))
            await until(has(2, bridge, record))
            await wire.close()

            async def lost():
                return (await _row(bridge, record))["reason"] == "native_sdk_connection_lost"

            await until(lost)
            view = await control.tool_outcome("get_tasks", {"id": record}, "read-exit")
            assert view.ok, view
            row = await _row(bridge, record)
            parent_inputs = reasons(await _inputs(bridge, parent))
        write(
            "sdk-exit",
            {
                "card": shape(view.data["card"]),
                "record_state": row["state"],
                "parent_inputs": parent_inputs,
                "sdk_owners_opened": len(wires),
                "user_writes": sum(item["type"] == "user" for item in wire.writes),
            },
        )
        assert view.data["card"]["state"] == "unknown"
        assert view.data["card"]["background"] == {
            "open": [
                {"task_id": "forever", "task_type": "local_bash", "description": "Serve the docs"}
            ],
            "ended": 0,
        }
        assert view.data["card"]["status_line"] == (
            "Claude 状态未知（native_sdk_connection_lost）；1 个后台任务未见结束回执"
        )
        # Told once as a lost executor; never failed, never dispatched again.
        assert row["state"] == "waiting_external"
        assert parent_inputs == ["delegation"]
        assert len(wires) == 1
        assert sum(item["type"] == "user" for item in wire.writes) == 1
    finally:
        await stop(connector, running)


def task_frame(item: dict[str, Any]) -> tuple[Any, Any]:
    task = (item["payload"] or {}).get("native_task") or {}
    return task.get("task_id"), task.get("frame")


async def cards(bridge, parent: str, record: str) -> list[dict[str, Any]]:
    return [
        json.loads(json.loads(item["payload_json"])["text"])
        for item in await _inputs(bridge, parent)
        if item["source_key"].startswith(f"delegation:{record}:")
    ]


def cli_answer(wire: CliWire, request_id: str) -> dict[str, Any] | None:
    return next(
        (
            item["response"]["response"]
            for item in wire.writes
            if item["type"] == "control_response"
            and item["response"].get("request_id") == request_id
        ),
        None,
    )


async def test_claude_late_task_frame_after_a_followup_result_keeps_no_registration(
    bridge, tmp_path, monkeypatch
):
    """O24, with the control that a running follow-up still answers after a task frame."""
    wires: list[CliWire] = []
    connector = _connector(bridge, tmp_path, monkeypatch, wires)
    running = asyncio.create_task(connector.run())
    facts: dict[str, Any] = {}

    def registered() -> int:
        return sum(key.startswith("followup:") for key in connector.operations)

    try:
        instance = await online_instance(bridge, running)
        async with accepted_work(bridge) as control:
            parent = control.current["id"]
            record, wire, native = await delegate(bridge, control, instance, wires, "late")
            await wire.incoming.put(result(native, "first turn done"))

            async def completed():
                return (await _row(bridge, record))["state"] == "completed"

            await until(completed)
            await wire.incoming.put(
                {
                    "type": "system",
                    "subtype": "session_state_changed",
                    "state": "running",
                    "uuid": "self-turn",
                    "session_id": native,
                }
            )
            await wire.incoming.put(started(native, "follow-1", "local_bash", "Re-run"))
            # SendMessage is reported even under the full scope (never auto-approved).
            await wire.incoming.put(
                {
                    "type": "control_request",
                    "request_id": "ask-1",
                    "request": {
                        "subtype": "can_use_tool",
                        "tool_name": "SendMessage",
                        "tool_use_id": "follow-ask",
                        "input": {"to": "peer", "message": "status"},
                    },
                }
            )

            async def carded():
                return bool(await cards(bridge, parent, record))

            await until(carded)
            # A task frame of the running follow-up after its request, before the answer.
            await wire.incoming.put(
                frame(
                    native,
                    "task_progress",
                    "follow-1",
                    description="Re-run",
                    usage=USAGE,
                    tool_use_id="toolu-follow-1",
                    last_tool_name="Bash",
                )
            )

            async def progressed():
                return ("follow-1", "progress") in map(task_frame, await events_of(bridge, record))

            await until(progressed)
            facts["registered_while_running"] = registered()
            [card] = await cards(bridge, parent, record)
            answered = await control.tool_outcome(
                "message_task",
                {"id": record, "reply_to": card["permission_id"], "answer": "deny"},
                "answer-ask",
            )
            facts["answer_accepted"] = answered.ok

            async def reached_cli():
                return cli_answer(wire, "ask-1") is not None

            await until(reached_cli)
            facts["cli_answer"] = cli_answer(wire, "ask-1")["behavior"]
            await wire.incoming.put(result(native, "follow-up done"))

            async def followup_done():
                return any(
                    item["kind"] == "completed" and item["operation_id"].startswith("followup:")
                    for item in await events_of(bridge, record)
                )

            await until(followup_done)
            facts["registered_after_result"] = registered()
            facts["parent_inputs_before_late"] = reasons(await _inputs(bridge, parent))
            await wire.incoming.put(
                frame(native, "task_updated", "follow-1", patch={"status": "killed"})
            )

            async def late():
                return ("follow-1", "updated") in map(task_frame, await events_of(bridge, record))

            # The connector registers before the event leaves it, so this is ordered.
            await until(late)
            facts["registered_after_late_frame"] = registered()
            timeline = await events_of(bridge, record)
            followup = next(
                item["operation_id"]
                for item in timeline
                if item["operation_id"].startswith("followup:")
            )
            facts["late_frame_owner"] = [
                "followup" if item["operation_id"] == followup else "prompt"
                for item in timeline
                if task_frame(item) == ("follow-1", "updated")
            ]
            facts["journal_followup_status"] = connector.journal.operation(followup)["status"]
            view = await control.tool_outcome(
                "get_tasks", {"view": "timeline", "id": record}, "read-late"
            )
            assert view.ok, view
            facts["card_state"] = view.data["card"]["state"]
            facts["newest_timeline_frame"] = view.data["timeline"]["events"][0]["payload"].get(
                "native_task"
            )
            facts["parent_inputs_after_late"] = reasons(await _inputs(bridge, parent))
    finally:
        write("followup-registration", facts)
        await stop(connector, running)
    # Control: registered while running, so the answer after a task frame reaches the CLI.
    assert facts["registered_while_running"] == 1
    assert facts["answer_accepted"] is True
    assert facts["cli_answer"] == "deny"
    assert facts["registered_after_result"] == 0
    # The late frame stays on the original timeline; nothing reopens or wakes.
    assert facts["late_frame_owner"] == ["followup"]
    assert facts["newest_timeline_frame"] == {
        "frame": "updated",
        "task_id": "follow-1",
        "status": "killed",
        "ended": True,
    }
    assert facts["journal_followup_status"] == "completed"
    assert facts["card_state"] == "completed"
    assert facts["parent_inputs_after_late"] == facts["parent_inputs_before_late"]
    # O24: the ended follow-up is not registered again.
    assert facts["registered_after_late_frame"] == 0
