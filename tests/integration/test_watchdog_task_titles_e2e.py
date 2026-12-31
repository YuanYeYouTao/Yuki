"""#1011: compose names at delivery, never turn the incident log into a chat archive.

A batch may contain two paused tasks, a child, a vanished Work and someone
else's failure. A missing goal must not expose the original message. A failed
schedule must not be named by a later revision. The fake model uses only
the actual notification input; its send still goes through Main and Social.
"""

import json
import time
from pathlib import Path
from uuid import uuid4

from sqlalchemy import delete, select, update
from tests.integration.test_watchdog_capacity_incident_e2e import (
    WINDOW,
    _call,
    _delegation,
    _plain,
    _runtime_context,
    _secret_free,
    _tool_results,
)
from tests.integration.test_watchdog_own_task_e2e import People, _failed
from tests.support.automation_unified_delivery_helpers import setup_run

from yuki.application.watchdog import CONTENT
from yuki.conversation.canonical_db_models import PersonActiveRouteModel
from yuki.persistence.models import AutomationModel, AutomationRunModel, AutomationVersionModel
from yuki.runtime.proactive_schema import watchdog_issues
from yuki.runtime.subagent_schema import children
from yuki.runtime.work_schema_v1 import work


def _artifact(name, data):
    path = Path("test-results/watchdog-titles") / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


async def _pause(scene, goal, *, source=None, capacity_parent=None):
    identity = str(uuid4())
    conversation = await scene.conversation()
    now = time.time()
    async with scene.database.immediate_session() as writer:
        await writer.execute(
            work.insert().values(
                id=identity,
                conversation_id=conversation,
                generation=1,
                source_key=identity,
                source_json=json.dumps(
                    source or {"origin": "user_message", "actor_person_id": scene.env.person}
                ),
                goal=goal,
                state="suspended",
                parent_work_id=capacity_parent,
                reason="work_protocol_storage_capacity" if capacity_parent else "operator_paused",
                created=now,
                updated=now,
            )
        )
        if capacity_parent:
            await writer.execute(
                children.insert().values(
                    work_id=identity,
                    source_key=identity,
                    brief_json='{"instructions":"SECRET-BRIEF"}',
                )
            )
    return identity


async def test_titles_follow_the_recipient_and_current_work_at_delivery(database, tmp_path):
    scene = await People(database, tmp_path).build()
    first = await _pause(scene, "旧标题")
    second = await _pause(scene, "核对安装包")
    capacity = await _pause(scene, "复审", capacity_parent=second)
    gone = await _pause(scene, "已删除任务")
    instruction = "SECRET-CMD 私有运行指令"
    automatic = await _pause(
        scene, instruction, source={"origin": "self_initiative", "instruction": instruction}
    )
    child = await _delegation(
        scene,
        state="waiting_external",
        reason="native_executor",
        parent=first,
        receipt=None,
        age=WINDOW + 60,
    )
    with_title = await _failed(scene, "SECRET-OWNER", goal="整理报表")
    unnamed = await _failed(scene, "SECRET-OWNER 未命名")
    async with scene.speaking():
        private = await _failed(scene, "个人笔记", goal="整理他人的私人笔记")
    # No route yet. An observation must not persist names for a future recipient.
    route = update(PersonActiveRouteModel).where(
        PersonActiveRouteModel.person_id == scene.env.person
    )
    async with database.immediate_session() as writer:
        await writer.execute(route.values(paused=True))
    await scene.tick()
    assert not scene.notice_requests
    before = await scene.rows(watchdog_issues)
    assert any(row["issue_key"] == f"work_suspended:{first}" for row in before)
    async with database.immediate_session() as writer:
        await writer.execute(update(work).where(work.c.id == first).values(goal="整理项目文档"))
        await writer.execute(delete(work).where(work.c.id == gone))
        await writer.execute(route.values(paused=False))

    captured = {}

    def respond(request):
        context = _runtime_context(request)
        if context is None or "watchdog" not in context or _tool_results(request):
            return scene.respond(request)
        captured.update(context["watchdog"])
        assert CONTENT in _plain(request)
        tasks = captured.get("tasks", {})
        text = "、".join(tasks.get(i, {}).get("goal", "?") for i in (first, second))
        activity = tasks.get(unnamed, {}).get("last_tool")
        return _call(
            "send",
            {
                "text": f"{text}已手动暂停。另有一项任务中断，最近的操作是 {activity}。"
                f"还有一项暂停的任务无法取得名称。排查编号 {first}、{second}、{unnamed}、{gone}"
            },
            "notice",
        )

    scene.provider._responder = respond
    # Between detection and the next claim, the old issue can still be pending.
    await scene.turns.attempt(
        next(row["turn_id"] for row in before if row["person_id"] == scene.env.person)
    )
    tasks = captured["tasks"]
    assert tasks[first]["goal"] == "整理项目文档"
    assert tasks[second]["goal"] == "核对安装包"
    assert tasks[capacity]["parent_work_id"] == second
    assert tasks[with_title]["goal"] == "整理报表"
    assert tasks[unnamed]["started_at"] and not tasks[unnamed].get("goal")
    assert tasks[unnamed]["last_tool"] == "read_chat"
    assert tasks[unnamed]["last_tool_at"]
    assert tasks[automatic]["started_at"] and not tasks[automatic].get("goal")
    assert gone not in tasks and private not in tasks
    assert "整理他人的私人笔记" not in json.dumps(captured["tasks"], ensure_ascii=False)
    assert scene.told()[0][0]["task"] == "整理他人的私人笔记"
    assert tasks[child["record"]]["parent_work_id"] == first
    assert "修复构建" in tasks[child["record"]]["goal"]
    keys = [issue["key"] for issue in captured["issues"]]
    assert any(key.startswith("delegation_silent:") for key in keys)
    assert f"operation_unconfirmed:{child['operation']}" in keys
    assert f"work_suspended:{gone}" in keys
    _secret_free(captured)
    stored = " ".join(row["facts_json"] for row in await scene.rows(watchdog_issues))
    _secret_free(stored)
    assert not any(title in stored for title in ("旧标题", "核对安装包", "整理报表", "修复构建"))
    sent = scene.sent_to("10001")[-1]
    assert sent.startswith("整理项目文档、核对安装包已手动暂停")
    _artifact("private-batch", {"request": captured, "instruction": CONTENT, "sent": sent})


async def test_schedule_notice_names_the_failed_version(database, tmp_path, monkeypatch):
    case = await setup_run(database, tmp_path, mode="silent", goal="SECRET-CMD")
    case.clock.advance(2)
    run = await case.dispatch()
    pending = await case.service.create_task(
        {"name": "月末提醒", "goal": "SECRET-CMD", "trigger": {"type": "after", "seconds": 1}},
        actor=case.actor,
        conversation_key="group:80001:20001",
        creation_source_key="call:pending",
    )
    async with database.immediate_session() as writer:
        await writer.execute(
            update(AutomationModel)
            .where(AutomationModel.id.in_([case.row.id, pending.id]))
            .values(status="failed")
        )
        await writer.execute(
            update(AutomationRunModel)
            .where(AutomationRunModel.id == run.id)
            .values(status="failed")
        )
        original = await writer.get(AutomationVersionModel, run.version_id)
        writer.add(
            AutomationVersionModel(
                automation_id=case.row.id,
                version=original.version + 1,
                script_json=json.dumps({"name": "改版后的安排"}),
                script_hash="new",
                created_at=original.created_at,
            )
        )

    async def existing_env(database, tmp_path):
        return case.env

    monkeypatch.setattr(
        "tests.integration.test_watchdog_capacity_incident_e2e.social_env", existing_env
    )
    scene = await People(database, tmp_path).build()
    await scene.tick()
    context = _runtime_context(scene.notice_requests[0])["watchdog"]
    notice = next(i for i in context["issues"] if i["key"] == f"automation:{case.row.id}")
    assert notice["schedule_name"] == "delivery regression"
    definition = next(i for i in context["issues"] if i["key"] == f"automation:{pending.id}")
    assert definition["schedule_name"] == "月末提醒"
    _secret_free(context)
    async with database.read_session() as reader:
        assert all(
            "delivery regression" not in data
            for data in await reader.scalars(select(watchdog_issues.c.facts_json))
        )
    _artifact("schedule", context)
