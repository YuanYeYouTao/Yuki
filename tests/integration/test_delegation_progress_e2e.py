"""Read progress through WorkControl and a protocol-5 TLS peer, without a model.

Failure cases before implementation:
* Commands push the latest three reports to positions 14, 32 and 47. A plan, a
  nested Claude message or a partial ACP chunk displaces a real report. A message
  page drops or repeats a report after a new event arrives. Old timeline cursors
  change meaning. A summary cannot continue past its last report. A read sends
  an RPC or wakes the parent.
* A completion arriving during a read produces a completed status alongside a
  running card and no result.
* A parent list mixes records, expands the log, loses result references, or
  reveals text to a directory-only reader. A second delegation on the same
  native session pollutes its predecessor. Revocation leaks a later event.
* A queued operation takes credit for its predecessor's report. A resumed record
  repeats its previous result or labels older reports as its own before speaking.
  A final receipt becomes a progress message. A permission event spills an ACP
  tool object into the activity kind. Dispatch gives no executable wait arguments.

Run this file to regenerate test-results/delegation-progress/*.json.
"""

import json
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from tests.integration.test_external_agent_bridge import (
    NativeComputer,
    accepted_work,
    directory,
    settled,
)
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_delegation import _delegate, _inputs, _start
from tests.integration.test_shared_local_agent_e2e import _conversation, _person, _work

from yuki.external_agents.delegation import Delegations
from yuki.external_agents.repository import execution_key
from yuki.external_agents.sharing import AgentShares

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "delegation-progress"


def write(name, facts):
    ARTIFACT.mkdir(parents=True, exist_ok=True)
    (ARTIFACT / f"{name}.json").write_text(
        json.dumps(facts, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8"
    )


async def tasks(control, **args):
    reply = await control.tool_outcome("get_tasks", args, str(uuid4()))
    assert reply.ok, reply
    return reply.model_payload()


def report(text):
    return {"item": {"type": "agentMessage", "text": text}, "text": text}


def byte_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


async def test_default_progress_recovers_reports_buried_by_commands(bridge):
    device = await NativeComputer(bridge).start()
    try:
        instance, session = await directory(bridge)
        async with accepted_work(bridge) as control:
            child, operation = await _delegate(bridge, control, instance, session)
            reports = {14: "正在核对扩展数据", 32: "两组数据有差异", 47: "训练已结束", 48: "已开工"}
            for rank in range(48, 0, -1):
                if rank in reports:
                    event = report(reports[rank])
                elif rank == 13:
                    event = {"item": {"type": "plan", "text": "计划"}, "text": "计划"}
                elif rank == 8:
                    event = {"item": {"type": "subAgentActivity"}}
                else:
                    event = {"item": {"type": "commandExecution", "command": f"echo {rank}"}}
                await device.event(operation.id, "progress", event)

            before = len(device.commands)
            summary = await tasks(control, id=child)
            first = (await tasks(control, id=child, view="timeline"))["timeline"]
            older = await tasks(control, id=child, cursor=first["next_cursor"], limit=50)
            events = first["events"] + older["timeline"]["events"]
            assert len(first["events"]) == 8 and len(events) == 48
            ranks = {e["cursor"]: n for n, e in enumerate(events, 1)}
            assert len(ranks) == 48
            assert "timeline" not in summary and "result" not in summary
            assert summary["latest_activity"]["kind"] == "commandExecution"
            assert summary["latest_activity"]["at"] == first["events"][0]["received_at"]
            recent = summary["recent_messages"]
            assert [m["text"] for m in recent] == list(reports.values())[:3]
            for message, rank in zip(recent, [14, 32, 47], strict=True):
                source = events[rank - 1]
                assert message["operation_id"] == source["operation_id"] == operation.id
                assert int(message["cursor"]) == source["cursor"]
                assert datetime.fromisoformat(message["at"]) == datetime.fromisoformat(
                    source["received_at"]
                )
                assert message["execution_id"] == execution_key(session, device.native_execution)
                assert message["text"] == source["payload"]["item"]["text"]

            assert summary["more_messages"] == {
                "id": child,
                "view": "messages",
                "cursor": recent[-1]["cursor"],
            }
            continued = await tasks(control, **summary["more_messages"])
            assert [m["text"] for m in continued["recent_messages"]] == [reports[48]]
            assert not continued.get("next_cursor")
            page = await tasks(control, id=child, view="messages", limit=2)
            assert isinstance(page["next_cursor"], str)
            await device.event(operation.id, "progress", report("新发言"))
            tail = await tasks(
                control, id=child, view="messages", limit=2, cursor=page["next_cursor"]
            )
            assert not tail.get("next_cursor")
            messages = page["recent_messages"] + tail["recent_messages"]
            assert [m["text"] for m in messages] == list(reports.values())
            assert not await _inputs(bridge, control.current["id"])
            assert len(device.commands) == before
            write(
                "replay",
                {
                    "source_event_ranks": [ranks[int(m["cursor"])] for m in recent],
                    "messages": [m["text"] for m in messages],
                    "last_activity": summary["latest_activity"]["kind"],
                    "continuation": [m["text"] for m in continued["recent_messages"]],
                    "raw_event_count": len(events),
                    "recent_messages_utf8_bytes": byte_size(recent),
                    "first_eight_events_utf8_bytes": byte_size(first["events"]),
                },
            )
            assert byte_size(recent) < byte_size(first["events"])
    finally:
        await device.close()


async def test_result_arriving_during_read_changes_only_the_next_snapshot(bridge, monkeypatch):
    device = await NativeComputer(bridge).start()
    try:
        instance, session = await directory(bridge)
        async with accepted_work(bridge) as control:
            child, operation = await _delegate(bridge, control, instance, session)
            read_card = Delegations.card

            async def finish_during_read(*args, **kwargs):
                card = await read_card(*args, **kwargs)
                await device.event(
                    operation.id, "completed", {"status": "completed", "text": "finished"}
                )
                return card

            with monkeypatch.context() as patch:
                patch.setattr(Delegations, "card", finish_during_read)
                during = await tasks(control, id=child)
            after = await tasks(control, id=child)
            snapshots = [
                [page["status"], page["card"]["state"], "result" in page]
                for page in (during, after)
            ]
            write("snapshot", {"during_then_after": snapshots})
            assert snapshots == [
                ["waiting_external", "running", False],
                ["completed", "completed", True],
            ]
            assert "finished" in after["result"]["text"]
    finally:
        await device.close()


async def test_parent_reads_only_each_delegates_public_speech(bridge):
    device = await NativeComputer(bridge).start()
    try:
        instance, _ = await directory(bridge)
        async with accepted_work(bridge) as control:
            root = control.current["id"]
            a, op = await _delegate(bridge, control, instance, key="first")
            await device.event(op.id, "progress", {"assistant": {"model": "test"}, "text": "A1"})
            await device.event(op.id, "progress", {"assistant": {"model": "test"}, "text": "A2"})
            await device.event(
                op.id,
                "progress",
                {
                    "assistant": {"parent_tool_use_id": "review", "model": "test"},
                    "text": "nested",
                },
            )
            await device.event(op.id, "progress", {"assistant": {"model": "test"}, "tool": "Read"})
            device.native_session = "second-session"
            b, second = await _delegate(bridge, control, instance, key="second")
            await device.event(
                second.id,
                "progress",
                {
                    "native": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "chunk"},
                    }
                },
            )
            assert (await tasks(control, id=b))["recent_messages"] == []
            await device.event(second.id, "completed", {"status": "completed", "text": "B done"})
            done = await tasks(control, id=b)
            assert "B done" in done["result"]["text"]
            assert done["recent_messages"] == []
            assert [r["id"] for r in (await tasks(control, parent=root))["tasks"]] == [a]
            page = await tasks(control, parent=root, status="all")
            rows = {r["id"]: r for r in page["tasks"]}
            assert set(rows) == {a, b}
            assert [m["text"] for m in rows[a]["recent_messages"]] == ["A2"]
            assert rows[b]["recent_messages"] == [] and "result_ref" in rows[b]
            for row in rows.values():
                assert row["latest_activity"]["at"]
                assert "timeline" not in row and "result" not in row
            detail = await tasks(control, id=a)
            assert [m["text"] for m in detail["recent_messages"]] == ["A2", "A1"]
            assert not any("recent_messages" in r for r in (await tasks(control))["tasks"])
            device.native_execution = "next-delegation"
            c, third = await _delegate(bridge, control, instance, second.session_id, key="third")
            await device.event(third.id, "progress", report("C"))
            assert (await tasks(control, id=b))["recent_messages"] == []
            assert [m["text"] for m in (await tasks(control, id=c))["recent_messages"]] == ["C"]
            write(
                "parent",
                {
                    "per_child_reports": [
                        [m["text"] for m in rows[x]["recent_messages"]] for x in (a, b)
                    ],
                    "result_reference": "result_ref" in rows[b],
                },
            )
    finally:
        await device.close()


async def test_operation_ownership_survives_queue_and_resume(bridge):
    device = await NativeComputer(bridge).start()
    try:
        instance, session = await directory(bridge)
        async with accepted_work(bridge) as control:
            started = await _start(control, executor={"agent": instance}, session=session)
            assert started.ok
            receipt = started.model_payload()
            child = receipt["id"]
            assert receipt["wait_for_result"] == {"for": [{"run": child}]}
            await settled(bridge)
            original = receipt["dispatch"]["operation_id"]
            first_turn = device.native_execution
            device.native_execution = "second-turn"
            queued = await control.tool_outcome("message_task", {"id": child, "text": "B"}, "B")
            assert queued.ok
            await settled(bridge)
            [second] = [cmd["id"] for cmd in device.commands if cmd["action"] == "queue"]
            device.native_execution = first_turn
            await device.event(original, "progress", report("A"))
            await device.event(original, "completed", {"status": "completed", "text": "A done"})
            device.native_execution = "second-turn"
            await device.event(second, "progress", report("B"))
            running = await tasks(control, id=child)
            assert "result" not in running
            messages = running["recent_messages"]
            assert [(m["text"], m["operation_id"]) for m in messages] == [
                ("B", second),
                ("A", original),
            ]
            assert len({m["execution_id"] for m in messages}) == 2
            await device.event(second, "completed", {"status": "completed", "text": "B done"})
            assert "B done" in (await tasks(control, id=child))["result"]["text"]
            log = await tasks(control, id=child, view="timeline")
            assert "result" not in log
            assert [e["payload"]["text"] for e in log["timeline"]["events"] if e.get("result")] == [
                "B done"
            ]
            device.native_execution = "third-turn"
            resumed = await control.tool_outcome(
                "manage_task", {"action": "resume", "id": child, "text": "C"}, "C"
            )
            assert resumed.ok, resumed
            await settled(bridge)
            resuming = await tasks(control, id=child)
            assert "result" not in resuming
            assert resuming["recent_messages"] == messages
            third = [cmd["id"] for cmd in device.commands if cmd["action"] in {"queue", "prompt"}][
                -1
            ]
            await device.event(
                third,
                "permission",
                {
                    "native_request_id": "approve",
                    "tool": {"kind": "execute", "rawInput": {"command": "make example"}},
                    "options": [{"optionId": "allow"}],
                },
            )
            waiting = await tasks(control, id=child)
            [row] = (await tasks(control, parent=control.current["id"], status="all"))["tasks"]
            assert waiting["recent_messages"] == messages
            assert row["recent_messages"] == messages[:1]
            for view in (waiting, row):
                activity = view["latest_activity"]
                assert activity["operation_id"] == third
                assert activity["execution_id"] == execution_key(session, "third-turn")
                assert activity["kind"] == "permission"
            write(
                "rounds",
                {
                    "messages": [m["text"] for m in messages],
                    "old_result_on_resume": "result" in resuming,
                    "history_unchanged": waiting["recent_messages"] == messages,
                    "latest_activity": waiting["latest_activity"]["kind"],
                    "waits_for_child": receipt["wait_for_result"] == {"for": [{"run": child}]},
                },
            )
    finally:
        await device.close()


async def test_grant_revocation_filters_both_details_and_directory(bridge):
    device = await NativeComputer(bridge).start()
    try:
        instance, _ = await directory(bridge)
        borrower = await _person(bridge, "10002", private=True)
        entry = await _conversation(bridge, "inbound-10002-private")
        shares = AgentShares(bridge.service)
        grant = await shares.publish(
            bridge.actor, str(uuid4()), instance_id=instance, grantee=borrower, label="Review"
        )
        async with _work(bridge, borrower, entry) as control:
            parent = control.current["id"]
            child, op = await _delegate(bridge, control, grant["id"])
            await device.event(op.id, "progress", report("shared"))
            await device.event(op.id, "progress", {"acp_preview": {"text": "visible preview"}})
            previous = await tasks(control, id=child)
            assert previous["latest_preview"]["text"] == "visible preview"
            await shares.revoke(bridge.actor, grant["id"], str(uuid4()), stop=False)
            await device.event(op.id, "progress", report("withheld"))
            await device.event(op.id, "progress", {"acp_preview": {"text": "withheld preview"}})
            await device.event(
                op.id, "progress", {"acp_message": {"message_id": "later", "text": "withheld"}}
            )
            current = await tasks(control, id=child)
            [listed] = (await tasks(control, parent=parent, status="all"))["tasks"]
            history = await tasks(control, id=child, view="messages")
            for view in (current, listed, history):
                assert [m["text"] for m in view["recent_messages"]] == ["shared"]
                assert "withheld" not in json.dumps(view)
            assert (
                current["latest_activity"]
                == listed["latest_activity"]
                == previous["latest_activity"]
            )
        async with accepted_work(bridge) as owner:
            directory_only = await tasks(owner, parent=parent, status="all")
            [row] = directory_only["tasks"]
            assert row["id"] == child and "recent_messages" not in row
            detail = await tasks(owner, id=child, view="messages")
            assert "recent_messages" not in detail
            assert "latest_preview" not in detail and "latest_preview" not in row
            write(
                "share",
                {
                    "visible_after_revoke": [m["text"] for m in current["recent_messages"]],
                    "owner_reads_progress": "recent_messages" in row,
                },
            )
    finally:
        await device.close()
