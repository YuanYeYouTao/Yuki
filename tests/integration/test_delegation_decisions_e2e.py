"""Phase 2. Script decisions, then compare real requests, dispatches and durable receipts.

Failure matrix and counterexamples are in docs/history/2026-12/phase2-delegation.md.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration import test_unread_subtask_result_e2e
from tests.integration.test_delegation_next_result_e2e import Device
from tests.integration.test_delegation_result_review_e2e import tasks
from tests.integration.test_external_agent_bridge import accepted_work, directory, settled
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_delegation import _delegate
from tests.integration.test_first_delegation_registers_e2e import (
    Chat,
    _batch,
    _external,
    _result,
    _trigger,
)
from tests.integration.test_first_delegation_registers_e2e import computer as computer
from tests.integration.test_shared_local_agent_e2e import Peer, _pair_connector
from tests.integration.test_unread_subtask_result_e2e import finish
from tests.integration.test_unread_subtask_result_e2e import stage as stage
from tests.integration.test_work_completion_lookup_e2e import start
from tests.support.manage_scene import MEMBER, ManageScene

from yuki.external_agents.repository import execution_key
from yuki.external_agents.sharing import AgentShares

OUT = Path(__file__).resolve().parents[2] / "test-results" / "phase2-delegation"


@pytest.fixture(autouse=True)
def artifacts(monkeypatch):
    OUT.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(test_unread_subtask_result_e2e, "ARTIFACT", OUT)


def save(name, facts):
    (OUT / f"{name}.json").write_text(
        json.dumps(facts, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8"
    )


@pytest.mark.parametrize("selection", ["new", "undecided", "ended"])
async def test_ownership_after_browsing(bridge, computer, selection):
    """#1030 and #1023. Each tool result appears in a separate paid request."""
    agent, _ = await directory(bridge)
    chat = Chat(bridge)
    original = "先委派核对安装包"
    await chat.say(original, _batch(_external(agent, "核对安装包", "first")), "")
    await settled(bridge)
    [root] = await chat.roots()
    parent = root["id"]
    [child] = await chat.subtasks(parent)
    queries = [
        {"agents": {}},
        {},
        {"id": parent},
        {"parent": parent},
        {"id": child["id"]},
        {"id": child["id"]},
    ]
    calls = [_batch(("get_tasks", args, str(i))) for i, args in enumerate(queries)]
    goal = "另派新任务检查文档"
    delegate = _external(agent, goal)
    explicit = ("manage_task", {"action": "start", "goal": goal}, "separate")
    calls.append(_batch(explicit, delegate) if selection == "new" else _batch(delegate))
    before = len(computer.commands)
    started = time.monotonic()
    if selection == "ended":
        from tests.integration.test_external_agent_delegation import _set_state

        # The earlier query really did see an open root. End it before admission.
        stop = len(chat.provider.entered) + len(calls)
        chat.provider.arrived[stop] = asyncio.Event()
        chat.provider.release[stop] = asyncio.Event()
        running = asyncio.create_task(chat.say(goal, *calls, ""))
        await chat.provider.wait(stop)
        try:
            await _set_state(bridge, parent, "cancelled")
        finally:
            chat.provider.release[stop].set()
        requests = await running
    else:
        requests = await chat.say(goal, *calls, "")
    await settled(bridge)
    first = scene._plain(requests[0])
    views = [_result(requests, str(i)) for i in range(len(queries))]
    result = _result(requests)
    roots = await chat.roots()
    prompts = [c for c in computer.commands[before:] if c["action"] == "prompt"]
    facts = {
        "first_candidate": parent in first and original in first and "可续接" in first,
        "views": [
            {
                "arguments": sorted(args),
                "fields": sorted(view),
                "has_parent": parent in str(view),
                "has_child": child["id"] in str(view),
                "has_request": original in str(view),
            }
            for args, view in zip(queries, views, strict=True)
        ],
        "unchanged_read": views[-1] == views[-2],
        "selection": selection,
        "error": result.get("error"),
        "names_candidate": parent in str(result),
        "requests": len(requests),
        "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
        "roots": len(roots),
        "prompts": len(prompts),
        "new_owner": result.get("parent") == roots[-1]["id"]
        and _trigger(roots[-1]) == await chat.event(),
    }
    save(f"owner-{selection}", facts)
    assert facts["first_candidate"] and facts["unchanged_read"]
    if selection == "undecided":
        assert facts["error"] == "subtask_requires_current_task" and facts["names_candidate"]
        assert len(roots) == 1 and not prompts
    else:
        assert len(roots) == 2 and len(prompts) == 1 and facts["new_owner"]


@pytest.mark.parametrize(
    "outcome", ["queued", "merged", "steered", "refused", "unknown", "reconnect"]
)
async def test_addition_receipt(bridge, outcome):
    """#1021. Hold the actual protocol response until after the first timeline read."""
    mode = "steer" if outcome in {"steered", "refused"} else "queue"
    peer = Device(bridge, followup=False)
    peer.hold.add(mode)
    await peer.start()
    try:
        instance, _ = await directory(bridge)
        async with accepted_work(bridge) as control:
            child, prompt = await _delegate(bridge, control, instance)
            args = {"id": child, "text": "核对群聊", "mode": mode}
            first = await control.tool_outcome("message_task", args, "add")
            assert first.ok, first
            op = first.data["operation_id"]
            await settled(bridge)
            timeline = {"id": child, "view": "timeline"}

            async def read(key):
                page = await tasks(control, timeline, key)
                rows = page["timeline"]["operations"]
                return next(item for item in rows if item["operation_id"] == op)

            submitted = await read("submitted")
            native = {
                "session_id": peer.results[prompt.id]["session_id"],
                "status": "queued",
                "pending": True,
                "admitted": True,
            }
            if outcome == "reconnect":
                await peer.close()
                offline = await tasks(control, {"id": child}, "offline")
                assert offline["card"]["executor"]["capabilities"] is None
                await peer.start()
            if outcome == "merged":
                native.update(
                    status="completed",
                    pending=False,
                    disposition="merged_into_running_turn",
                    merged_into_execution=prompt.native_execution_id,
                )
            elif outcome == "steered":
                native.update(status="completed", pending=False)
            elif outcome == "unknown":
                native = {"status": "unknown", "pending": True}
            elif outcome == "refused":
                native = {
                    "error": {
                        "code": "unsupported_action",
                        "admitted": False,
                        "message": "private",
                    },
                    "status": "failed",
                    "admitted": False,
                    "executed": False,
                    "pending": False,
                }
            await peer.answer(op, native)
            await settled(bridge)
            answer = await read("answered")
            replay = await control.tool_outcome("message_task", args, "add")
            await settled(bridge)
            actions = [c for c in peer.commands if c["action"] in {"queue", "steer"}]
            check = {
                "mode": mode,
                "immediate": first.model_payload()["status"],
                "before": submitted["status"],
                "after": {
                    k: answer.get(k)
                    for k in (
                        "status",
                        "pending",
                        "admitted",
                        "executed",
                        "disposition",
                        "native_error",
                    )
                },
                "same_parent": answer["parent_work_id"] == control.current["id"],
                "replay": replay.error_code == "unsupported_action"
                if outcome == "refused"
                else replay.ok and replay.data["operation_id"] == op,
                "actions": [c["action"] for c in actions],
            }
            if outcome == "merged":
                check["original_turn"] = answer.get("merged_into_execution") == execution_key(
                    prompt.session_id, prompt.native_execution_id
                )
            if mode == "steer":
                check["target"] = answer.get("target_operation_id") == prompt.id
            save(f"addition-{outcome}", check)
            assert check["actions"] == [mode] and check["same_parent"] and check["replay"]
            assert check["immediate"] == check["before"] == "submitted"
            assert "admitted" not in submitted and submitted["pending"]
            assert "private" not in str(answer)
            assert answer["status"] == native["status"]
            assert answer["pending"] == native["pending"]
            assert answer.get("disposition") == native.get("disposition")
            if outcome == "refused":
                assert answer["executed"] is False and answer["native_error"] == {
                    "code": "unsupported_action"
                }
            if mode == "steer":
                assert check["target"]
            if outcome == "merged":
                assert check["original_turn"]
            assert answer.get("admitted") == native.get("admitted")
    finally:
        await peer.close()


async def test_request_and_partial_evidence(stage):
    """#1021. No implicit export. A passing local check leaves the group scenario open."""
    s = stage
    s.instance, _ = await directory(s.bridge)
    goal = "群聊沿用现有供应商，私有备注不外发"
    brief = {
        "goal": "加查询能力",
        "context": "沿用现有供应商",
        "acceptance": "验证本机私聊",
        "files": ["provider.py"],
    }

    async def park():
        return "wait", {"for": [{"run": s.provider.results["A"]["id"]}]}, "park"

    s.provider.steps = [
        start(goal, "parent"),
        ("start_subtask", {**brief, "executor": {"agent": s.instance}}, "A"),
        park,
    ]
    await s.harness.processor.handle(scene._group(s.bridge.env, goal, "parent"), MemorySender())
    await settled(s.bridge)
    await s.know("A")
    result = "本地私聊 42 项通过"
    await s.peer.fact(s.ops["A"], "completed", {"status": "completed", "text": result})
    s.assemble()
    assert await s.tick("partial") == 1
    first = len(s.provider.entered)
    correction = "补验群聊，继续用既有供应商"
    s.provider.steps = [
        ("get_tasks", {"id": s.labels["A"]}, "check"),
        ("manage_task", {"action": "resume", "id": s.labels["A"], "text": correction}, "resume"),
        ("wait", {"for": [{"run": s.labels["A"]}]}, "again"),
    ]
    await s.drain("compare")
    opened = scene._plain(s.provider.entered[first])
    prompts = [cmd for cmd in s.peer.commands if cmd["action"] == "prompt"]
    sent, amended = [item["arguments"]["prompt"] for item in prompts]
    s.check("source", goal)
    s.check("submitted", sent)
    s.check("first_result", result)
    s.check("correction", amended)
    assert s.check("both_visible", goal in opened and result in opened)
    assert all(value in sent for value in [*list(brief.values())[:3], "provider.py"])
    assert "群聊" not in sent and "私有备注" not in str(prompts)
    assert (
        amended == correction
        and prompts[1]["session_id"] == s.peer.results[s.ops["A"]]["session_id"]
    )
    assert s.check("pending", (await s.state())[0]) == "waiting_external"


async def test_owner_and_shared_references(bridge, monkeypatch, tmp_path):
    """#1029. The very same model gets a real grant, then tries both kinds of reference."""
    async with ManageScene(
        bridge.database, tmp_path, overrides={"runtime_work_enabled": True}
    ) as chat:
        service = chat.app.external_agents
        monkeypatch.setattr(bridge, "service", service)
        box = Peer(bridge, bridge.device["token"], [{"id": "borrowed", "label": "Private label"}])
        box.capabilities.append("rate_limits")
        await box.start()
        mine = Peer(
            bridge, await _pair_connector(bridge, chat.member), [{"id": "own"}, {"id": "other"}]
        )
        try:
            [instance] = (await service.catalog(bridge.env.person))["instances"]
            shares = AgentShares(service)
            grant = await shares.publish(
                bridge.env.person,
                str(uuid4()),
                instance_id=instance["id"],
                grantee=chat.member,
                label="Codex",
            )
            ref = grant["id"]
            lookup = ("get_tasks", {"agents": {}})
            launch = ("start_subtask", {"goal": "检查安装包", "executor": {"agent": ref}})
            only, started = await chat.say("用共享实例检查安装包", [lookup], [launch], user=MEMBER)
            await settled(bridge)
            assert "id" in started, started
            child = started["id"]
            await mine.start()
            both, one, search, denied = await chat.say(
                "查这次执行的额度",
                [lookup],
                [("get_tasks", {"id": child})],
                ["search 额度"],
                [f"agent limits {ref}"],
                user=MEMBER,
            )
            borrowed = one["card"]["executor"]
            listing, session = await chat.say(
                "核对借用的执行会话",
                [("get_tasks", {"agents": {"agent": ref}})],
                [("get_tasks", {"agents": {"agent": ref, "session": borrowed["session"]}})],
                user=MEMBER,
            )
            assert listing["sessions"] and session["session_id"] == borrowed["session"]
            [shared] = both["shared"]
            own = next(i for i in both["instances"] if i["local_id"] == "own")
            personal = f"agent limits {own['id']}"
            (legacy,) = await chat.say("查自己旧端的额度", [personal], user=MEMBER)
            await mine.close()
            (offline,) = await chat.say("机器已离线，再查", [personal], user=MEMBER)
            await shares.revoke(bridge.env.person, ref, str(uuid4()), stop=False)
            revoked, missing = await chat.say(
                "共享撤回后再查", [lookup], [f"agent limits {ref}"], user=MEMBER
            )
            facts = {
                "only_shared": not only["instances"] and only["shared"][0]["agent"] == ref,
                "own_count": len(both["instances"]),
                "same_name": own["label"] == shared["shared_name"],
                "allowed": shared["allowed"],
                "shared_source": borrowed["agent"] == ref,
                "shared_marker": borrowed.get("shared"),
                "owner_id_visible": instance["id"] in str([one, both]),
                "session_owner_id_visible": instance["id"] in str([listing, session]),
                "references": listing.get("agent") == session.get("agent") == ref,
                "owner_device_visible": instance["device_id"] in str([one, both]),
                "owner_label_visible": "Private label" in str([one, both]),
                "started_limits": "rate_limits" in started["capabilities"],
                "card_limits": "rate_limits" in borrowed["capabilities"],
                "search": search["output"],
                "shared_error": denied["error"],
                "own_error": legacy["error"],
                "offline_error": offline["error"],
                "revoked_error": missing["error"],
                "still_listed": ref in str(revoked["shared"]),
                "queries": sum(
                    c["action"] == "rate_limits" for c in [*box.commands, *mine.commands]
                ),
            }
            save("limits", facts)
            assert facts["only_shared"] and facts["same_name"] and facts["own_count"] == 2
            assert facts["shared_source"] and facts["allowed"] == ["delegate", "resume"]
            assert "本人" in facts["search"] and "实例ID" in facts["search"]
            assert facts["shared_error"] == facts["revoked_error"] == "not_found"
            assert (
                facts["own_error"] == "not_declared" and facts["offline_error"] == "device_offline"
            )
            assert not facts["still_listed"] and not facts["queries"]
            assert (
                not facts["owner_id_visible"]
                and not facts["owner_device_visible"]
                and not facts["owner_label_visible"]
            )
            assert facts["references"] and not facts["session_owner_id_visible"]
            assert (
                facts["shared_marker"] and not facts["started_limits"] and not facts["card_limits"]
            )
        finally:
            if mine.socket is not None:
                await mine.close()
            await box.close()


@pytest.mark.parametrize("change", ["check", "cancel", "switch"])
async def test_recheck_is_not_execution(stage, change):
    """#1028. A clock tick is a wait signal. Later dispatch needs an explicit tool choice."""
    s = stage
    a, _ = await directory(s.bridge)
    goal = "等 A 恢复，换 B 需另行指定"
    hint = "Back Jan 5, 5:49 PM"
    early = "2037-01-03T13:00:00+08:00"
    due = datetime.fromisoformat(early).timestamp()

    async def park():
        return "wait", {"for": [{"run": s.provider.results["A"]["id"]}]}, "park"

    s.provider.steps = [
        start(goal, "parent"),
        ("start_subtask", {"goal": "检查安装包", "executor": {"agent": a}}, "A"),
        park,
    ]
    await s.harness.processor.handle(scene._group(s.bridge.env, goal, "parent"), MemorySender())
    await settled(s.bridge)
    await s.know("A")
    await s.peer.fact(
        s.ops["A"],
        "completed",
        {"status": "failed", "error": {"codexErrorInfo": "usageLimitExceeded", "message": hint}},
    )
    assert await s.tick("native") == 1
    b = await Peer(
        s.bridge, await _pair_connector(s.bridge, s.bridge.env.person), [{"id": "alternative"}]
    ).start()
    try:
        estimate = "A 提示 Jan 5 未标时区，B 预计 Jan 3 恢复，提前复查 A"
        note = {"next_steps": [{"text": estimate, "refs": ["goal", "child:" + s.labels["A"]]}]}
        request = {"for": [{"at": early}, {"message": True}]}
        s.provider.steps = [
            ("get_tasks", {"id": s.labels["A"], "view": "timeline"}, "source"),
            ("get_tasks", {"agents": {}}, "choices"),
            ("manage_task", {"action": "update", "note": note}, "note"),
            ("wait", request, "recheck"),
        ]
        await s.drain("register")
        assert hint in str(s.provider.results["source"])
        [other] = [i["id"] for i in s.provider.results["choices"]["instances"] if i["id"] != a]
        [active] = [w for w in await s.bindings() if w["status"] == "active"]
        conditions = json.loads(active["conditions_json"])
        s.check("agreement", goal)
        s.check("no_zone", hint)
        s.check("estimate", estimate)
        s.check("wait", request)
        s.check("persisted", conditions)
        assert active["mode"] == "any" and conditions[0]["due"] == due
        assert conditions[1]["kind"] == "conversation"
        s.assemble()
        assert await s.tick("before", now=due - 1) == 0
        latest = {"switch": "现在改用 B", "cancel": "取消这项检查"}.get(change)
        if latest:
            s.provider.steps = [""]
            await s.harness.processor.handle(
                scene._group(s.bridge.env, latest, "edit"), MemorySender()
            )
        assert await s.tick("due", now=due) in {0, 1}
        assert not await s.tick("repeat", now=due)
        before = len(s.provider.entered)
        if change == "switch":
            s.provider.steps = [
                ("start_subtask", {"goal": "按新要求复查", "executor": {"agent": other}}, "B"),
                ("wait", {"for": [{"message": True}]}, "later"),
            ]
        elif change == "cancel":
            s.provider.steps = [finish("cancel", "用户撤销检查")]
        else:
            s.provider.steps = [
                ("get_tasks", {"id": s.labels["A"]}, "inspect"),
                ("wait", {"for": [{"message": True}]}, "later"),
            ]
        await s.drain("wake")
        first = scene._plain(s.provider.entered[before])
        signals = s.check("wake", [m for m in await s.mailbox() if m["kind"] == "wait_signal"])
        assert len(signals) == 2
        assert signals[-1]["matched"][0]["kind"] == ("conversation" if latest else "time_due")
        s.check("new_instruction", latest)
        s.check(
            "receipts",
            {
                "A": s.peer.states[s.ops["A"]]["status"],
                "B": [state["status"] for state in b.results.values()],
            },
        )
        assert s.check("original_visible", goal in first)
        assert s.check("note_visible", estimate in first)
        assert s.check("latest_visible", latest is None or latest in first)
        assert not s.provider.steps
        prompts = [
            name
            for name, peer in (("A", s.peer), ("B", b))
            for cmd in peer.commands
            if cmd["action"] == "prompt"
        ]
        assert s.check("prompts", prompts) == (["A", "B"] if change == "switch" else ["A"])
        if change == "check":
            assert s.check("unchanged", s.provider.results["inspect"]["status"]) == "failed"
    finally:
        await b.close()
