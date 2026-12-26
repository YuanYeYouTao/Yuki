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
T6  the same occurrence delivered again repeats a change that was undone meanwhile.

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
