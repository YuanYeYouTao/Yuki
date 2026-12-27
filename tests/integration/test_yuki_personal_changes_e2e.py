"""M9/M18/M23. Run pytest -q tests/integration/test_yuki_personal_changes_e2e.py.

Failures to rule out before changing the commands:
* Group confirmations disclose accounts or hide who takes the account, or move it immediately.
* The generic Person target or file store hides changes under an unrelated domain.
* Undo acts on someone else's receipt, changes the wrong profile, or replaces a later edit.
* An unchanged or missing old value is treated as an instruction to change state.
* A binding attached for the first time cannot be undone or an existing one is detached.
* An irreversible change bypasses the original second confirmation or is silently ignored.
"""

import json
from pathlib import Path
from uuid import uuid4

import pytest
from tests.support.manage_scene import MEMBER, ManageScene

from yuki.admin.platform_files import load_platforms, write_platforms
from yuki.client_api.routes import ClientProactiveRoute, route_view
from yuki.identity.canonical_repository import find_identity_binding
from yuki.memory.profiles import ProfileStore

RESULTS = {}


@pytest.fixture(scope="module", autouse=True)
def artifact():
    yield
    path = Path("test-results/yuki-personal-changes-e2e.json")
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2), encoding="utf-8")


@pytest.fixture
async def scene(database, tmp_path):
    async with ManageScene(database, tmp_path, names=("main", "spare")) as chat:
        yield chat


async def _latest(scene, operation):
    return max(row.id for row in await scene.audits() if row.operation == operation and row.success)


async def test_account_transfer_confirmation_respects_the_chat(scene):
    binding, presence = await scene.say(
        "登记这两个账号",
        [f"binding attach {scene.member} telegram 7000721", "presence register telegram 7000722"],
    )
    lines = [
        f"binding transfer {binding['resource_id']} {scene.owner}",
        f"presence transfer {presence['resource_id']} {scene.member}",
    ]
    public = await scene.say("分别转给这两个人", lines, group=True)
    private = await scene.say("私聊里核对一下", lines)
    assert len(public) == len(private) == 2
    for index, account in enumerate(("7000721", "7000722")):
        assert public[index]["status"] == private[index]["status"] == "confirmation_required"
        assert account not in str(public[index])
        assert account in private[index]["affects"]
        assert scene.member in public[index]["affects"]
        assert public[index]["confirm"]
    assert not any(row.operation.endswith(".transfer") for row in await scene.audits())
    since = len(scene.bot.calls)
    await scene.say(f"确认 {public[0]['confirm']}", group=True)
    shown = "\n".join(scene.sent(since))
    assert "7000721" not in shown and "不能撤回" in shown
    number = await _latest(scene, "identity.binding.transfer")
    history = await scene.admin("changes binding")
    assert f"{number} " in history and f"{binding['resource_id']} → " in history, history
    (refused,) = await scene.say("撤回转移", [f"undo {number}"])
    assert refused["error"] == "not_reversible" and "确认" in refused["message"]
    RESULTS["transfer"] = {"confirmed": 1, "group_accounts": 0, "private_accounts": 2}


async def test_changes_project_the_command_domain(scene):
    await scene.say("改名和整理模型", ["character name 小雪", "model route memory_dream spare"])
    await scene.say(
        "登记两个账号",
        [f"binding attach {scene.member} telegram 7000721", "presence register telegram 7000722"],
    )
    settings = scene.tmp_path / "platforms.toml"
    initial = load_platforms(settings)
    write_platforms(
        settings,
        initial,
        initial.changed(
            "feishu",
            enabled=False,
            settings={"app_id": "original"},
            secrets={"app_secret": "fixture-only"},
        ),
    )
    await scene.say("更改飞书参数", ["platform set feishu app_id sample_app"])
    domains = ["character", "model", "binding", "presence", "platform"]
    rows = [await scene.admin(f"changes {domain}") for domain in domains]
    assert all(row.split()[0].isdecimal() for row in rows), rows
    assert "fixture-only" not in str(rows)
    (unsupported,) = await scene.say("撤回平台参数", [f"undo {rows[-1].split()[0]}"])
    assert unsupported["error"] == "not_reversible"
    assert "原值" in unsupported["message"]
    assert "没有找到" in await scene.admin("changes person")
    assert "没有找到" in await scene.admin("changes config")
    assert "没有找到" in await scene.admin("changes character", user=MEMBER)
    RESULTS["domains"] = domains


async def test_profile_undo_uses_the_original_person_and_audience(scene):
    store = ProfileStore(scene.database)
    await scene.say("锁定私密画像", ["memory profile lock private"], user=MEMBER)
    number = await _latest(scene, "memory.profile")
    await scene.say("也锁定公开画像", ["memory profile lock public"], user=MEMBER)
    listing = await scene.admin("changes memory", user=MEMBER)
    assert f"{number} " in listing and "private" in listing and "解锁" in listing, listing
    await scene.say("撤回私密画像的锁", [f"undo {number}"], user=MEMBER)
    assert not (await store.load(scene.member, "private")).locked
    assert (await store.load(scene.member, "public")).locked
    (stale,) = await scene.say("再撤回", [f"undo {number}"], user=MEMBER)
    assert stale["error"] == "version_conflict"
    (unchanged,) = await scene.say("公开画像保持锁定", ["memory profile lock public"], user=MEMBER)
    assert "锁定" in str(unchanged)
    (refused,) = await scene.say("撤回", ["undo"], user=MEMBER)
    assert refused["error"] == "not_reversible"
    assert (await store.load(scene.member, "public")).locked
    RESULTS["profiles"] = {"private_locked": False, "public_locked": True, "stale": stale["error"]}


async def test_route_undo_restores_the_previous_binding_of_the_same_person(scene):
    await scene.say("我有哪条路线", ["route show"], user=MEMBER)
    async with scene.database.read_session() as reader:
        original = (await find_identity_binding(reader, str(MEMBER))).id
    (added,) = await scene.say("给他绑定另一个账号", [f"binding attach {scene.member} qq 1005"])
    second = added["resource_id"]
    # Platform timestamps have second precision. The new assignment must precede the message.
    message = scene.event("/ai admin route show", user=1005)
    message.time += 1
    await scene.deliver(message)
    initial, chosen = await scene.say(
        "切换主动联系账号",
        [f"route set {original} {scene.member}", f"route set {second} {scene.member}"],
    )
    assert initial["binding_id"] == original and chosen["binding_id"] == second
    number = await _latest(scene, "client.proactive_route")
    history = await scene.admin("changes route")
    assert f"{number} " in history and f"{original} → {second}" in history, history
    (denied,) = await scene.say("撤回他改的", [f"undo {number}"], user=MEMBER)
    assert denied["error"] == "superuser_required"
    async with scene.database.read_session() as reader:
        assert (await route_view(reader, scene.member))["binding_id"] == second
    await scene.say("撤回上次切换", [f"undo {number}"])
    async with scene.database.read_session() as reader:
        assert (await route_view(reader, scene.member))["binding_id"] == original
    (stale,) = await scene.say("再撤回一次", [f"undo {number}"])
    assert stale["error"] == "version_conflict"
    RESULTS["route"] = {"restored": True, "denied": denied["error"], "stale": stale["error"]}


async def test_route_receipt_without_a_previous_binding_does_not_guess(scene):
    (current,) = await scene.say("查看主动联系", ["route show"], user=MEMBER)
    identity = scene.app.client_identity
    issued = await identity.issue_for_operator(scene.member, scene.owner, str(uuid4()))
    device = await identity.pair(issued["code"], "offline member")
    principal = await identity.authenticate(device["token"])
    selected = await ClientProactiveRoute(identity).set(
        principal, str(uuid4()), current["revision"], current["binding_id"]
    )
    number = await _latest(scene, "client.proactive_route")
    history = await scene.admin("changes route", user=MEMBER)
    assert f"{number} " in history and "test-1001" in history, history
    (refused,) = await scene.say("撤回客户端的改动", [f"undo {number}"], user=MEMBER)
    assert refused["error"] == "not_reversible"
    async with scene.database.read_session() as reader:
        assert (await route_view(reader, scene.member))["revision"] == selected["revision"]
    RESULTS["route_without_history"] = refused["error"]


async def test_person_and_binding_undo_require_a_real_change(scene):
    await scene.say("停用这个人", [f"person disable {scene.member}"])
    disabled = await _latest(scene, "identity.person.disable")
    assert "启用 → 停用" in await scene.admin("changes person")
    await scene.say("撤回停用", [f"undo {disabled}"])
    (shown,) = await scene.say("检查人物", [f"person show {scene.member}"])
    assert shown["enabled"]
    line = f"binding attach {scene.member} telegram 7000721"
    (added,) = await scene.say("绑定这个账号", [line])
    binding = added["resource_id"]
    await scene.say("撤回绑定", ["undo"])
    (shown,) = await scene.say("检查绑定", [f"binding show {binding}"])
    assert shown["status"] == "ended", shown
    added, existing = await scene.say("再绑定两次", [line, line])
    assert existing["resource_id"] == added["resource_id"]
    (unchanged,) = await scene.say("撤回第二次", ["undo"])
    assert unchanged["error"] == "not_reversible"
    (shown,) = await scene.say("检查绑定", [f"binding show {added['resource_id']}"])
    assert shown["status"] == "active"
    RESULTS["identity"] = {"person_restored": True, "new": "ended", "existing": "active"}
