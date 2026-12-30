"""E2E: a person's own schedule runs ``yuki`` commands with their current authority (#955).

“今晚别主动说话，明早恢复” is a change now and a one-shot automation that changes it back.
The owner's message creates the automation through the ordinary tool, the real worker claims
it, and the loopback model calls ``yuki`` inside that run. Facts go to
``test-results/yuki-manage-schedule-e2e.json`` without IDs or timings.

Failure cases written before the implementation:

T1  the restoring run is refused, or its receipt and audit do not name the automation;
T2  the creator lost the superuser role before the run and the change is still made;
T3  a member's automation makes a global change;
T4  an automation of SELF, or a subtask of a person's automation, changes something;
T5  an irreversible command runs, or asks for confirmation, from an automation;
T6  the same occurrence delivered again repeats a change that was undone meanwhile;
T7  scheduling a cancellation, an agent stop or a device revocation actually applies it;
T8  running those commands on a real message now needs an extra confirmation;
T9  an automatic one-shot effect, a write needing message evidence, or a skill change gets
    through to the handler or asks for confirmation; a scheduled read is blocked;
T10 an undo reaches a message-only inverse, or a reversible configuration undo stops working.

Reproduce: ``uv run pytest -q tests/integration/test_yuki_manage_schedule_e2e.py``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from tests.support.manage_scene import MEMBER, ManageScene

from yuki.capabilities.invocation import ToolInvocationContext, current_invocation
from yuki.persistence.models import AutomationRunModel

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "yuki-manage-schedule-e2e.json"
RESULTS: dict[str, Any] = {}
KEY = "reply.hard_max_messages"


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "suite": "tests/integration/test_yuki_manage_schedule_e2e.py",
        "suite_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "scenarios": RESULTS,
    }
    ARTIFACT.write_text(
        json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


@pytest.fixture
async def scene(database, tmp_path):
    overrides = {"automation_enabled": True, "automation_poll_seconds": 1}
    async with ManageScene(database, tmp_path, overrides=overrides) as current:
        yield current


async def _value(scene: ManageScene) -> Any:
    return (await scene.app.runtime_config.get_effective(KEY)).value


async def _scheduled(scene: ManageScene, goal: str, *now: str, **event: Any) -> dict[str, Any]:
    create = {"action": "create", "goal": goal, "trigger": {"type": "after", "seconds": 1}}
    *_, created = await scene.say(goal, [*now, ("manage_schedule", create)], **event)
    assert created["confirmation"] == "persisted", created
    return created


async def _run(scene: ManageScene, *commands: str) -> list[dict[str, Any]]:
    """Let the real worker claim the due occurrence; the model then calls ``commands``."""
    scene.batches, since = [list(commands)], len(scene.chats)
    await scene.app.automation_worker.start()
    try:
        async with asyncio.timeout(20):
            while not any(  # noqa: ASYNC110
                row.finished_at for row in await scene.rows(AutomationRunModel)
            ):
                await asyncio.sleep(0.05)
    finally:
        await scene.app.automation_worker.close()
    return scene.results(since)


@pytest.fixture
def recorded(scene, monkeypatch):
    calls: list[tuple[str, Any, ToolInvocationContext]] = []
    management = scene.app.command_service.management
    execute = management.execute

    async def record(name, arguments, runtime):
        calls.append((arguments, runtime, current_invocation.get()))
        return await execute(name, arguments, runtime)

    monkeypatch.setattr(management, "execute", record)

    async def again(command, runtime, key):
        token = current_invocation.set(ToolInvocationContext(runtime, key))
        try:
            return await execute("yuki", json.dumps({"command": command}), runtime)
        finally:
            current_invocation.reset(token)

    return calls, again


async def test_a_temporary_setting_is_restored_by_the_owners_own_schedule(scene, recorded):
    calls, again = recorded
    before = await _value(scene)
    await _scheduled(scene, f"把 {KEY} 恢复成 {before}", f"config set {KEY} 7")
    assert await _value(scene) == 7
    command = f"config set {KEY} {before}"
    (restored,) = await _run(scene, command)
    assert f"7 → {before}" in restored["output"] and await _value(scene) == before
    (run,) = await scene.rows(AutomationRunModel)
    audit = next(row for row in reversed(await scene.audits()) if row.target_id == KEY)
    assert audit.trigger_message_id == f"automation:{run.automation_id}:{run.id}"
    assert run.status == "succeeded"

    # T6: the same occurrence again, after the owner chose another value by hand.
    await scene.admin(f"config set {KEY} 6")
    _arguments, runtime, _context = calls[-1]
    replayed = await again(command, runtime, "another-model-call")
    assert replayed.ok and await _value(scene) == 6

    # T4 T5 on the same real run: its subtask, SELF's schedule, an irreversible command.
    source = runtime.sandbox_source
    self_actor = replace(
        runtime.actor_context,
        principal_kind="self",
        user_id="",
        person_id=None,
        automation_run_id=run.id,
    )
    refused = {
        "subtask": await again(
            command, replace(runtime, sandbox_source=source.for_worker("child", "parent")), "a"
        ),
        "self": await again(
            command,
            replace(
                runtime,
                sandbox_source=source.model_copy(update={"principal_kind": "self"}),
                actor_context=self_actor,
                actor_is_superuser=False,
                person_id=None,
            ),
            "b",
        ),
        "irreversible": await again(f"person grant {scene.member}", runtime, "c"),
    }
    for name, result in refused.items():
        assert result.error_code == "own_message_required", name
    assert await _value(scene) == 6
    RESULTS["T1_T4_T5_T6"] = {
        "restored": True,
        "source": "automation:<id>:<run>",
        "refused": {name: result.public_message for name, result in refused.items()},
    }


async def test_the_creators_authority_is_the_current_one(scene):
    before = await _value(scene)
    await _scheduled(scene, "一会儿把每次最多发几条改成 7")
    await scene.set_owner(False)
    refused, opened = await _run(scene, f"config set {KEY} 7", "model show")
    assert refused["error"] == "superuser_required" and "main" in json.dumps(opened)
    assert await _value(scene) == before
    RESULTS["T2_role_lost"] = {"error": refused["error"]}


async def test_a_members_schedule_changes_nothing_global(scene):
    before = await _value(scene)
    await _scheduled(scene, "一会儿把每次最多发几条改成 7", user=MEMBER)
    refused, opened = await _run(scene, f"config set {KEY} 7", f"config get {KEY}")
    assert refused["error"] == "superuser_required" and str(before) in opened["output"]
    assert await _value(scene) == before
    RESULTS["T3_member"] = {"error": refused["error"]}


async def test_automatic_cancellation_stop_and_revocation_require_the_person(scene):
    from datetime import UTC, datetime
    from uuid import uuid4

    from sqlalchemy import select

    from yuki.client_api.db_models import ClientDeviceModel
    from yuki.external_agents.db_models import AgentInstanceModel
    from yuki.persistence.models import ChatEventModel
    from yuki.runtime.work_schema_v1 import work
    from yuki.runtime.work_source import MessageWorkSource

    device, instance, identity = (str(uuid4()) for _ in range(3))
    now = datetime.now(UTC)
    async with scene.database.immediate_session() as writer:
        writer.add(
            ClientDeviceModel(
                id=device,
                person_id=scene.owner,
                token_hash="x" * 64,
                purpose="connector",
                label="配对电脑",
                created_at=now,
            )
        )
        await writer.flush()
        writer.add(
            AgentInstanceModel(
                id=instance,
                device_id=device,
                local_id="local",
                catalog_json=json.dumps(
                    {"label": "本地助手", "driver": "codex", "status": "ready"}
                ),
            )
        )
    (share,) = await scene.say("分享", [f"share grant {instance} {scene.member} 编程"])
    event = (await scene.rows(ChatEventModel))[0]
    source = MessageWorkSource.of(event, generation=1, is_superuser=True)
    async with scene.database.immediate_session() as writer:
        await writer.execute(
            work.insert().values(
                id=identity,
                conversation_id=event.canonical_conversation_id,
                generation=1,
                source_key=f"fixture:{identity}",
                source_json=source.with_work(identity).encode(),
                goal="整理文档",
                state="suspended",
                created=now.timestamp(),
                updated=now.timestamp(),
            )
        )

    async def state():
        async with scene.database.read_session() as reader:
            task = await reader.scalar(select(work.c.state).where(work.c.id == identity))
            return task, (await reader.get(ClientDeviceModel, device)).revoked_at is not None

    commands = [f"work cancel {identity}", f"share stop {share['id']}", f"device revoke {device}"]
    await _scheduled(scene, "稍后停止工作和撤销配对")
    refused = await _run(scene, *commands)
    assert len(refused) == 3 and all(
        item.get("error") == "own_message_required" for item in refused
    ), refused
    assert await state() == ("suspended", False)
    assert not [row for row in await scene.audits() if row.capability == "confirmation"]
    cancelled, stopped = await scene.say("现在停止", commands[:2])
    assert cancelled["success"] and stopped["stopped"] == []
    assert "revoked" in await scene.admin(commands[-1])
    assert await state() == ("cancelled", True)
    RESULTS["T7_T8"] = {
        "worker": [item["error"] for item in refused],
        "person": {"work": "cancelled", "device": "revoked", "stop": stopped["stopped"]},
    }


async def test_automatic_effects_use_the_same_source_rule_across_domains(scene, recorded):
    calls, again = recorded
    await _scheduled(scene, "一会儿看看状态")
    (opened,) = await _run(scene, "status")
    assert "版本" in opened["output"]
    runtime = calls[-1][1]
    commands = [
        "work resume unknown",
        "plugin retry 7",
        "person create 示例",
        "operation retry dream:unknown",
        "operation cancel dream:unknown",
        "memory add 记住一条",
        "preference set language english",
        "memory merge 1 2",
        "memory embedding purge-old",
        "memory self-reflection run",
        "memory dream cancel unknown",
        "secret delete TEST_TOKEN",
        "skill edit 周报 1\n内容",
        "skill delete 周报",
        "session new",
        "session compact",
        "session stop",
        "automation cancel 2",
        "automation run 2",
        "delegation stop unknown",
        "environment snapshot",
        "environment restore unknown",
    ]
    results = {}
    for index, command in enumerate(commands):
        result = await again(command, runtime, str(index))
        assert result.error_code == "own_message_required", (command, result.error_code)
        results[command.splitlines()[0].split(" unknown")[0]] = result.error_code
    assert not [row for row in await scene.audits() if row.capability == "confirmation"]
    detail = await scene.admin("help work cancel")
    assert "本人" in detail and "定时" in detail and "确认后" not in detail
    RESULTS["T9"] = {"forbidden": results, "read": True, "help": detail}


async def test_scheduled_undo_checks_the_origin_of_the_inverse(scene):
    before = await _value(scene)
    await scene.say("改下阈值并记住我喜欢喝茶", [f"config set {KEY} 7", "memory add 我喜欢喝茶"])
    (items,) = await scene.say("改过什么", ["changes"])
    rows = items["output"].splitlines()
    config = next(line.split()[0] for line in rows if KEY in line)
    memory = next(line.split()[0] for line in rows if "喜欢喝茶" in line)
    await _scheduled(scene, "把刚才的修改撤回")
    blocked, undone = await _run(scene, f"undo {memory}", f"undo {config}")
    assert blocked.get("error") == "own_message_required"
    assert KEY in undone["output"] and await _value(scene) == before
    assert "喜欢喝茶" in await scene.admin("memory list")
    RESULTS["T10"] = {"memory": blocked["error"], "config": "restored"}


async def test_poll_change_does_not_abandon_a_claimed_page(scene, monkeypatch):
    """Reload between commit and dispatch must not strand leases in the committed batch."""
    from yuki.persistence.models import AutomationModel

    await _scheduled(scene, "第一项定时查看")
    await _scheduled(scene, "第二项定时查看")
    await scene.admin("config set automation.poll_seconds 3600")
    worker = scene.app.automation_worker
    repository = scene.app.automation_repository
    original = repository.claim_due
    handed_off = []
    first = asyncio.Event()
    resume = asyncio.Event()
    waiting_again = asyncio.Event()

    async def pause_after_commit(**options):
        async for row in original(**options):
            if not handed_off:
                first.set()
                await resume.wait()
            handed_off.append(row.id)
            yield row
        if handed_off:
            waiting_again.set()

    monkeypatch.setattr(repository, "claim_due", pause_after_commit)
    await scene.admin("config set automation.enabled false")
    await worker.start()
    try:
        await asyncio.sleep(1.1)
        assert not first.is_set()
        await scene.admin("config set automation.enabled true")
        await asyncio.wait_for(first.wait(), 5)
        claimed = {task.id for task in await scene.rows(AutomationModel) if task.claimed_by}
        assert len(claimed) == 2
        await scene.admin("config set automation.poll_seconds 900")
        resume.set()
        await asyncio.wait_for(waiting_again.wait(), 5)
        assert set(handed_off) == claimed
        RESULTS["live_claims"] = {"claimed": len(claimed), "scheduled": len(handed_off)}
    finally:
        resume.set()
        await worker.close()
