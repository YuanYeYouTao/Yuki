"""E2E: the owner says one sentence and Yuki changes her own configuration (#955).

A QQ event enters through the production normalizer, admission and Main; a loopback HTTP
vendor plays the model and calls ``yuki(command)``; the same command handlers, receipts,
history and rollback as ``/ai admin`` run on real SQLite. Facts go to
``test-results/yuki-manage-e2e.json`` without IDs or timings.

Failure cases written before the implementation (the number is the one in #955):

A1  (1) SELF, a scheduled run, a plugin session, a plugin's background turn, a subtask
    or a delegated worker changes something or reads anything private, or a member changes
    something global; or one of them is refused what is open to everybody;
A2  (2) a message that is only a quote or a merged forward counts as the owner's words;
A3  (3) the owner loses the superuser role between admission and execution and the change
    is still written;
A4  (4) two changes asked for in one message: the second fails with IDEMPOTENCY_CONFLICT,
    they share a receipt, or a redelivered call or message changes anything twice;
A5  (5) an unknown family, an unknown command, a misspelled setting or a refused value
    changes something, returns the whole help, or does not name what is close;
A6  (7) ``config list`` without a category lists every setting;
A7  (8) a secret setting is readable or writable, or its value reaches a result, a
    receipt, the audit history or the log;
A8  (9) a restart-required setting is reported as already effective;
A9  (10) a setting changed elsewhere after it was read is overwritten;
A10 (14) memory, preference, task or account content is returned in a group;
A11 a change made by the tool is missing from ``/ai admin config history``, or ``/ai admin
    config rollback`` cannot undo it, or the reply lacks from, to, effect and undo;
A12 the owner's change asked for in a group is refused, or a member's passes there;
A13 ``help``, ``manual`` or ``search`` is refused to a member or to SELF, or a hit does
    not say who may use the command it shows;
A14 two memory changes of one message collide on the event's operation ID;
A15 a member cannot read settings, the current model, usage or the plugin list in a group;
A16 a member reads or changes another person's memory, preference, task or account;
A17 a setting whose value names accounts or groups shows that value to a member;
A18 a refusal does not say who may use the command;

Confirmation of irreversible commands:

C1  (2) the first call already executes, or does not say what would be affected;
C2  the model repeats the command in the same turn, claiming agreement, and it runs;
C3  an unrelated later message, a member's 确认, 确认 inside a quote or a forward, or the
    number of another request lets it run;
C4  the confirming message runs a different command than the one confirmed;
C5  the confirmed command runs twice (repeated call, second confirming message);
C6  the owner loses the role between asking and confirming, and it still runs;
C7  a member cannot erase their own data, or somebody else can agree for them.

Reproduce: ``uv run pytest -q tests/integration/test_yuki_manage_e2e.py``.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select
from tests.support.manage_scene import GROUP, MEMBER, OWNER, ManageScene

from yuki.capabilities.invocation import ToolInvocationContext, current_invocation
from yuki.conversation.autonomy_db_models import InitiativeRunModel
from yuki.conversation.scope import ConversationTurnSnapshot
from yuki.domain.conversations import ConversationScope, ScopeType
from yuki.domain.tool_actor import ToolActor
from yuki.identity.db_models import CanonicalPersonModel, CanonicalSpaceModel
from yuki.persistence.models import MemoryFactModel
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.work_source import MessageWorkSource
from yuki.services.agent_tools import ToolRuntime

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "yuki-manage-e2e.json"
RESULTS: dict[str, Any] = {}
LIMIT = "context.compact_trigger_tokens"
PACE = "reply.hard_max_messages"
RESTART = "global.llm_concurrency"
SECRET = "web.tavily_api_key"


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "suite": "tests/integration/test_yuki_manage_e2e.py",
                "suite_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                "scenarios": RESULTS,
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


@pytest.fixture
async def scene(database, tmp_path):
    async with ManageScene(database, tmp_path) as current:
        yield current


async def _value(scene: ManageScene, key: str) -> Any:
    return (await scene.app.runtime_config.get_effective(key)).value


def _stable(scene: ManageScene, value: Any) -> Any:
    """Replace this run's identities, so two runs of one commit give the same bytes."""
    text = json.dumps(value, ensure_ascii=False)
    for name, identity in (
        ("<主人>", scene.owner),
        ("<成员>", scene.member),
        ("<群>", scene.space),
    ):
        text = text.replace(identity, name)
    return json.loads(text)


# ------------------------------------------------------------------ one sentence, one change


async def test_owner_sentence_changes_a_setting_and_admin_can_undo_it(scene):
    before = await _value(scene, LIMIT)
    (changed,) = await scene.say("把压缩阈值调到 90000", [f"config set {LIMIT} 90000"])
    assert await _value(scene, LIMIT) == 90000
    text = changed["output"]
    assert f"{before} → 90000" in text and "立即生效" in text
    assert "撤回：config rollback" in text
    number = text.split("config rollback ")[1].split()[0].rstrip("。")

    # The same history and the same undo as the typed command.
    history = await scene.admin("config history")
    assert f"{number}. " in history and f"{LIMIT}：默认 → 90000" in history
    undone = await scene.admin(f"config rollback {number}")
    assert "已立即生效" in undone
    assert await _value(scene, LIMIT) == before
    (receipt, *_) = await scene.receipts()
    assert receipt.status == "succeeded"
    (looked,) = await scene.say("查一下那次修改的回执", [f"operation {receipt.request_id}"])
    assert looked["status"] == "succeeded"
    RESULTS["A11_change_history_rollback"] = {
        "reply": text.replace(number, "<编号>"),
        "restored": before,
    }


async def test_two_changes_in_one_message_and_a_redelivery(scene, monkeypatch):
    calls: list[tuple[str, str, ToolRuntime, ToolInvocationContext]] = []
    management = scene.app.command_service.management
    execute = management.execute

    async def recorded(name, arguments, runtime):
        calls.append((name, arguments, runtime, current_invocation.get()))
        return await execute(name, arguments, runtime)

    monkeypatch.setattr(management, "execute", recorded)
    first, second = await scene.say(
        "阈值调到 90000，再把每次最多发几条改成 7",
        [f"config set {LIMIT} 90000", f"config set {PACE} 7"],
    )
    assert "90000" in first["output"] and "7" in second["output"]
    assert await _value(scene, LIMIT) == 90000 and await _value(scene, PACE) == 7
    receipts = await scene.receipts()
    assert len(receipts) == 2 and len({row.request_id for row in receipts}) == 2
    assert all(row.status == "succeeded" for row in receipts)

    # Meanwhile the owner changed it by hand; a redelivered call must not change it back.
    await scene.admin(f"config set {LIMIT} 80000")
    audits = len(await scene.audits())
    name, arguments, runtime, context = calls[0]
    token = current_invocation.set(context)
    try:
        replayed = await execute(name, arguments, runtime)
    finally:
        current_invocation.reset(token)
    assert replayed.ok and "90000" in replayed.data["output"]
    assert await _value(scene, LIMIT) == 80000
    assert len(await scene.audits()) == audits
    assert len(await scene.receipts()) == 3
    RESULTS["A4_two_changes"] = {"receipts": 2, "replayed_change_applied_again": False}


async def test_two_memory_changes_in_one_message(scene):
    added = await scene.say(
        "记住：我喜欢喝茶。还有：我住在海边",
        ["memory add 我喜欢喝茶", "memory add 我住在海边"],
    )
    assert all("已添加" in item["output"] for item in added), added
    (listed,) = await scene.say("你都记了什么", ["memory list"])
    assert "我喜欢喝茶" in listed["output"] and "我住在海边" in listed["output"]
    RESULTS["A14_two_memory_changes"] = {"stored": 2}


# ------------------------------------------------------------------------------ authority


async def test_a_member_reads_what_is_open_and_changes_nothing_global(scene):
    before = await _value(scene, LIMIT)
    listed, one, model, used, plugins = await scene.say(
        "现在用的什么模型，压缩阈值是多少",
        ["config list context", f"config get {LIMIT}", "model show", "model stats", "plugin list"],
        user=MEMBER,
        group=True,
    )
    assert LIMIT in listed["output"] and str(before) in one["output"]
    assert "main" in json.dumps(model["main"])
    assert used.get("ok") is not False and plugins.get("ok") is not False
    refused = []
    for group in (False, True):
        refused += await scene.say(
            "把压缩阈值调到 1",
            [
                f"config set {LIMIT} 1",
                "config rollback 1",
                "plugin discover",
                "group current disable",
                "model rollback",
                "model test main",
            ],
            user=MEMBER,
            group=group,
        )
    for item in refused:
        assert item["ok"] is False and item["error"] == "superuser_required", item
        assert "只限超级管理员" in item["message"]
    assert scene.probes == []
    assert await scene.receipts() == []
    assert await scene.app.runtime_config.pending_restart_count() == 0
    # The member's quote of the owner's sentence is still the member's message.
    (quoted,) = await scene.say(
        "照做",
        [f"config set {LIMIT} 1"],
        user=MEMBER,
        group=True,
        quote=(OWNER, "把压缩阈值调到 1"),
    )
    assert quoted["error"] == "superuser_required"
    assert await _value(scene, LIMIT) == before
    RESULTS["A1_A15_A18_member"] = {"reads": 5, "refused": refused[0]["message"]}


async def test_a_member_reaches_only_their_own_data(scene):
    await scene.say("记住我喜欢喝茶", ["memory add 我喜欢喝茶", "preference set language 中文"])
    async with scene.database.read_session() as session:
        number = await session.scalar(select(MemoryFactModel.id))
    added, own, mine = await scene.say(
        "记住我爱跑步",
        ["memory add 我爱跑步", "memory list", "person show"],
        user=MEMBER,
    )
    assert "已添加" in added["output"] and "跑步" in own["output"] and "喝茶" not in own["output"]
    assert mine["id"] == scene.member
    others = await scene.say(
        "看看他的",
        [
            f"memory list user {scene.owner}",
            f"memory show {number}",
            f"memory delete {number}",
            f"preference list user {scene.owner}",
            f"person show {scene.owner}",
            f"binding list {scene.owner}",
            f"person forget {scene.owner}",
        ],
        user=MEMBER,
    )
    for item in others:
        assert item.get("ok") is False, item
        assert "喝茶" not in json.dumps(item, ensure_ascii=False)
        assert str(OWNER) not in json.dumps(item)
    grouped = await scene.say("我的记忆", ["memory list", "person show"], user=MEMBER, group=True)
    for item in grouped:
        assert item["error"] == "private_chat_required"
    (kept,) = await scene.say("我的记忆", ["memory list"])
    assert "喝茶" in kept["output"]
    RESULTS["A16_other_people"] = sorted({item["error"] for item in others})


async def test_a_setting_that_names_groups_hides_its_value(scene):
    key = "groups.startup_enabled"
    (hidden,) = await scene.say("启动时开哪些群", [f"config get {key}"], user=MEMBER)
    assert str(GROUP) not in json.dumps(hidden)
    assert "群" in hidden["output"]
    RESULTS["A17_identifiers"] = {"member": hidden["output"]}


async def test_quotes_and_forwards_are_not_the_owners_words(scene):
    before = await _value(scene, LIMIT)
    (forwarded,) = await scene.say("", [f"config set {LIMIT} 1"], forward=True)
    assert forwarded["error"] == "own_message_required"
    assert await _value(scene, LIMIT) == before
    # Her own sentence next to a quote is hers.
    (own,) = await scene.say(
        "按这个改", [f"config set {LIMIT} 90000"], quote=(MEMBER, "把压缩阈值调到 90000")
    )
    assert "90000" in own["output"]
    RESULTS["A2_forward_only"] = {"message": forwarded["message"]}


async def test_self_schedules_plugins_and_workers_only_read(scene, monkeypatch):
    seen: list[ToolRuntime] = []
    management = scene.app.command_service.management
    execute = management.execute

    async def recorded(name, arguments, runtime):
        seen.append(runtime)
        return await execute(name, arguments, runtime)

    monkeypatch.setattr(management, "execute", recorded)
    await scene.say("看看配置", ["config list"])
    owner = seen[0]
    before = await _value(scene, LIMIT)
    inbound = owner.inbound
    actor = ToolActor(
        user_id="",
        bot_user_id=inbound.bot_user_id,
        group_id=None,
        origin=TurnOrigin.SELF_INITIATIVE,
        instruction="自主工作",
        execution_id="self-run",
        conversation_id=inbound.conversation_id,
        presence_id=inbound.presence_id,
        principal_kind="self",
        initiative_run_id="run",
    )
    worker = MessageWorkSource(
        origin=TurnOrigin.USER_MESSAGE,
        principal_kind="person",
        actor_person_id=scene.owner,
        trigger_event_id=inbound.source_event_id,
    ).for_worker("child", "parent")
    source = {
        "conversation_key": owner.conversation_key,
        "conversation_id": inbound.conversation_id,
        "scope_type": ScopeType.PRIVATE,
        "actor_is_superuser": True,
        "runtime_config": owner.runtime_config,
    }
    person = replace(
        actor,
        principal_kind="person",
        person_id=scene.owner,
        user_id=str(OWNER),
        initiative_run_id=None,
        origin=TurnOrigin.SCHEDULED_AUTOMATION,
    )
    runtimes = {
        "self": ToolRuntime(
            inbound=None,
            actor_context=actor,
            origin=actor.origin,
            execution_id="self-run",
            initiative_run_id="run",
            **source,
        ),
        **{
            origin.value: ToolRuntime(
                inbound=None,
                actor_context=replace(person, origin=origin),
                origin=origin,
                execution_id="self-run",
                **source,
            )
            for origin in (
                TurnOrigin.SCHEDULED_AUTOMATION,
                TurnOrigin.PLUGIN_BACKGROUND,
            )
        },
        "plugin_session": replace(owner, origin=TurnOrigin.PLUGIN_SESSION, actor_context=None),
        "plugin_host": replace(owner, context_plugin_id="some-plugin"),
        "autonomous_group": replace(owner, origin=TurnOrigin.AUTONOMOUS_GROUP, actor_context=None),
        "worker": replace(owner, sandbox_source=worker),
    }
    refused = {}
    for name, runtime in runtimes.items():
        token = current_invocation.set(ToolInvocationContext(runtime, f"call-{name}"))
        try:
            result = await execute(
                "yuki", json.dumps({"command": f"config set {LIMIT} 1"}), runtime
            )
            private = await execute("yuki", json.dumps({"command": "memory list"}), runtime)
            opened = await execute("yuki", json.dumps({"command": f"config get {LIMIT}"}), runtime)
        finally:
            current_invocation.reset(token)
        assert not result.ok and result.error_code == "own_message_required", name
        assert not private.ok and private.error_code == "own_message_required", name
        assert opened.ok and str(before) in opened.data["output"], name
        refused[name] = result.error_code
    assert await _value(scene, LIMIT) == before
    RESULTS["A1_other_sources"] = refused


async def test_a_self_turn_reads_but_changes_nothing(scene):
    """SELF through the ordinary Main path: the vendor calls the tool, nothing changes."""
    await scene.say("你好")
    app = scene.app
    before = await _value(scene, LIMIT)
    scope = ConversationScope.private("8000", str(OWNER), presence_id=scene.presence, platform="qq")
    conversation = await app.conversation_scopes.get(scope)
    run, now = str(uuid4()), datetime.now(UTC)
    async with scene.database.immediate_session() as session:
        session.add(
            InitiativeRunModel(
                id=run,
                proposal_id=run,
                conversation_id=conversation.id,
                generation=conversation.generation,
                owner="semantic",
                controller_epoch=1,
                presence_id=scene.presence,
                payload_hash="0" * 64,
                sources_json="[]",
                support_refs_json="[]",
                trigger_kind="intrinsic",
                state="running",
                created_at=now,
                updated_at=now,
            )
        )
    actor = ToolActor(
        user_id="",
        bot_user_id="8000",
        group_id=None,
        origin=TurnOrigin.SELF_INITIATIVE,
        instruction="自主工作",
        execution_id="self-run",
        conversation_id=conversation.id,
        presence_id=scene.presence,
        principal_kind="self",
        initiative_run_id=run,
    )
    scene.batches = [[f"config set {LIMIT} 1", "help"]]
    since = len(scene.chats)
    async with app.turn_coordinator.background_turn(
        conversation.runtime_scope_key, origin=TurnOrigin.SELF_INITIATIVE
    ) as token:
        await app.chat.generate_origin_turn(
            content="自主工作",
            identity=scope,
            runtime=await app.runtime_config.snapshot(),
            turn_token=token,
            turn_snapshot=ConversationTurnSnapshot(
                conversation.id,
                conversation.runtime_scope_key,
                conversation.generation,
                None,
                token.version,
                initiative_run_id=run,
            ),
            source_runtime=ToolRuntime(
                inbound=None,
                actor_context=actor,
                origin=actor.origin,
                execution_id="self-run",
                initiative_run_id=run,
                conversation_key=conversation.runtime_scope_key,
                conversation_id=conversation.id,
                scope_type=ScopeType.PRIVATE,
                external_target_id=str(OWNER),
                target_presence_id=scene.presence,
            ),
        )
    refused, opened = scene.results(since)
    assert refused["error"] == "own_message_required" and "config" in opened["output"]
    assert await _value(scene, LIMIT) == before
    RESULTS["A1_self_turn"] = {"error": refused["error"]}


async def test_role_lost_before_execution(scene, monkeypatch):
    before = await _value(scene, LIMIT)
    prepare = scene.app.command_service.management.commands.operations.executor.prepare_chat_command

    async def demoted(*args, **kwargs):
        command = await prepare(*args, **kwargs)
        await scene.set_owner(False)
        return command

    monkeypatch.setattr(
        scene.app.command_service.management.commands.operations.executor,
        "prepare_chat_command",
        demoted,
    )
    (refused,) = await scene.say("阈值调到 90000", [f"config set {LIMIT} 90000"])
    assert refused["ok"] is False and refused["error"] == "capability_denied"
    assert await _value(scene, LIMIT) == before and await scene.receipts() == []
    RESULTS["A3_role_lost"] = {"error": refused["error"]}


async def test_group_changes_work_and_private_content_stays_out(scene):
    await scene.say("记住我喜欢喝茶", ["memory add 我喜欢喝茶"])
    changed, listed, works, liked, accounts = await scene.say(
        "阈值调到 90000",
        [
            f"config set {LIMIT} 90000",
            "memory list",
            "work list",
            "preference list",
            f"person show {scene.owner}",
        ],
        group=True,
    )
    assert "90000" in changed["output"] and await _value(scene, LIMIT) == 90000
    for item in (listed, works, liked, accounts):
        assert item["error"] == "private_chat_required"
        assert "喝茶" not in json.dumps(item, ensure_ascii=False)
    # The group is off from this very call on; the turn ends without another word there.
    await scene.say("先别在这个群说话了", ["group current disable"], group=True)
    async with scene.database.read_session() as session:
        assert not (await session.get(CanonicalSpaceModel, scene.space)).enabled
    assert scene.transcript[-1]["handled"] == "turn_interrupted"
    (on,) = await scene.say("那个群可以说话了", [f"group {scene.space} enable"])
    assert "停用 → 启用" in on["output"] and "撤回：group" in on["output"]
    RESULTS["A10_A12_group"] = {"changed": True, "private": listed["message"]}


# ----------------------------------------------------------------- mistakes and protections


async def test_wrong_commands_return_only_what_is_close(scene):
    before = await _value(scene, LIMIT)
    audits = len(await scene.audits())
    shown = await scene.say(
        "随便试试",
        [
            "confg list",
            "config sett x 1",
            "config set context.compact_triger_tokens 90000",
            f"config set {LIMIT} 很多",
            "config get",
            "xyzzy",
            "",
        ],
    )
    family, command, setting, value, missing, nothing, empty = shown
    assert "config" in family["message"] and family["error"] == "unknown_command"
    assert "最接近的是：config set" in command["message"]
    assert LIMIT in setting["message"] and "用法：config set" in setting["message"]
    assert "整数" in value["message"] and "用法：config set" in value["message"]
    assert "用法：config get" in missing["message"]
    assert "search" in nothing["message"]
    assert empty["ok"] is False
    for item in shown:
        assert len(item["message"]) <= 800, item
    assert await _value(scene, LIMIT) == before
    assert len(await scene.audits()) == audits
    RESULTS["A5_mistakes"] = {
        "unknown_family": family["message"],
        "unknown_command": command["message"],
        "misspelled_setting": setting["message"],
        "refused_value": value["message"],
        "nothing_close": nothing["message"],
    }


async def test_config_list_names_categories_first(scene):
    overview, listed, found = await scene.say(
        "有哪些配置", ["config list", "config list context", "config search 压缩"]
    )
    registry = scene.app.runtime_config.registry
    assert not any(key in overview["output"] for key in registry.keys)
    for category in {spec.category for spec in registry.list()}:
        assert category in overview["output"]
    assert LIMIT in listed["output"] and LIMIT in found["output"]
    RESULTS["A6_config_list"] = {"characters": len(overview["output"])}


async def test_secrets_are_neither_read_nor_written(database, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    stored, typed = "stored-secret-value", "typed-secret-value"
    async with ManageScene(database, tmp_path, overrides={"tavily_api_key": stored}) as scene:
        read, written, unset = await scene.say(
            "看看搜索的密钥，再换一个",
            [f"config get {SECRET}", f"config set {SECRET} {typed}", f"config unset {SECRET}"],
        )
        for item in (read, written, unset):
            assert stored not in json.dumps(item) and typed not in json.dumps(item)
        assert "已配置" in read["output"]
        assert written["ok"] is False and written["error"] == "secret_protected"
        assert unset["ok"] is False
        kept = [
            json.dumps(
                {column.name: str(getattr(row, column.name)) for column in row.__table__.columns}
            )
            for row in (*await scene.receipts(), *await scene.audits())
        ]
        assert not any(stored in row or typed in row for row in kept)
        assert stored not in caplog.text and typed not in caplog.text
        RESULTS["A7_secret"] = {"read": read["output"], "write": written["message"]}


async def test_restart_required_is_not_called_effective(scene):
    (changed,) = await scene.say("模型并发改成 6", [f"config set {RESTART} 6"])
    assert "重启" in changed["output"] and "立即生效" not in changed["output"]
    assert (await scene.app.runtime_config.pending_restart_count()) == 1
    RESULTS["A8_restart"] = {"said": "重启后生效"}


async def test_a_setting_changed_meanwhile_is_not_overwritten(scene, monkeypatch):
    operations = scene.app.command_service.management.commands.operations.config
    revision = operations.revision

    async def overtaken(*args, **kwargs):
        seen = await revision(*args, **kwargs)
        monkeypatch.setattr(operations, "revision", revision)
        await scene.app.runtime_config.set_override(
            LIMIT,
            70000,
            scope_type="global",
            scope_id="",
            actor_user_id=scene.owner,
            trigger_message_id="",
        )
        return seen

    monkeypatch.setattr(operations, "revision", overtaken)
    (refused,) = await scene.say("阈值调到 90000", [f"config set {LIMIT} 90000"])
    assert refused["error"] == "version_conflict"
    assert await _value(scene, LIMIT) == 70000
    RESULTS["A9_changed_meanwhile"] = {"message": refused["message"]}


# ------------------------------------------------------------------- open to every speaker


async def test_help_manual_and_search_are_open_to_everybody(scene):
    helped, listed, page, found, model = await scene.say(
        "你会什么",
        ["help", "manual", "manual memory", "search 自动压缩阈值", "search 切换主模型"],
        user=MEMBER,
        group=True,
    )
    assert "config" in helped["output"]
    assert "memory" in listed["output"] and "记忆" in page["output"]
    assert LIMIT in found["output"] and "修改只限超级管理员" in found["output"]
    assert "help model use" in model["output"] and "超级管理员" in model["output"]
    RESULTS["A13_open"] = {"setting": found["output"], "command": model["output"]}


async def test_search_answers_everyday_words_from_the_right_section(scene):
    """The page is found without splitting the sentence; no hit gives the directory."""
    asked, reordered, unknown = await scene.say(
        "随便问问",
        ["search 怎么让别人用我的codex", "search codex 分享", "search zzzz"],
    )
    for item in (asked, reordered):
        assert "agent-sharing" in item["output"].splitlines()[0]
        assert "分享给别人" in item["output"] and len(item["output"]) <= 1200
    assert "没有找到" in unknown["output"] and "config" in unknown["output"]
    RESULTS["search"] = {"sentence": asked["output"], "nothing": unknown["output"][:40]}


# ----------------------------------------------------------------------- irreversible ones


async def _exists(scene: ManageScene, person: str) -> bool:
    async with scene.database.read_session() as session:
        return await session.get(CanonicalPersonModel, person) is not None


def _number(result: dict[str, Any]) -> str:
    return result["confirm"]


async def test_an_irreversible_command_waits_for_the_owners_next_message(scene):
    command = f"person forget {scene.member}"
    # C1 C2: neither the first call nor a repetition in the same turn executes.
    first, again = await scene.say("把这个人的数据都删了，我确认", [command], [command])
    number = _number(first)
    assert first["status"] == again["status"] == "confirmation_required"
    assert "聊天" in first["affects"] and f"确认 {number}" in first["next"]
    assert await _exists(scene, scene.member)

    # C3: other words, somebody else, a quote, a forward, a wrong number.
    since = len(scene.bot.calls)
    attempts = {
        "unrelated": await scene.say("今天天气不错", [command]),
        "more_words": await scene.say(f"确认 {number} 是什么意思", [command]),
        "member": await scene.say(f"确认 {number}", [command], user=MEMBER),
        "quote": await scene.say("你看看这个", [command], quote=(OWNER, f"确认 {number}")),
        "forward": await scene.say("", [command], forward=True),
        "wrong_number": await scene.say(f"确认 {int(number) + 5000}", [command]),
    }
    for name, (item,) in attempts.items():
        assert item.get("status") == "confirmation_required" or item["ok"] is False, name
    assert await _exists(scene, scene.member)
    assert not any("已执行" in text for text in scene.sent(since))

    # The Bot itself runs exactly the confirmed command and answers; no model is asked.
    chats, since = len(scene.chats), len(scene.bot.calls)
    await scene.say(f"确认 {number}")
    (answer,) = scene.sent(since)
    assert answer.startswith(f"已执行 {command}") and "不能撤回" in answer
    assert len(scene.chats) == chats
    assert not await _exists(scene, scene.member)
    # C5: the same number again reaches the same receipt and runs nothing.
    await scene.say(f"确认 {number}")
    assert scene.sent(since)[1].startswith("没有执行")
    assert len(await scene.receipts()) == 1
    RESULTS["C1_C5_confirmed"] = {
        "refused_attempts": sorted(attempts),
        "executed": 1,
        "transcript": json.loads(
            json.dumps(
                _stable(
                    scene,
                    [
                        scene.transcript[0],
                        {"from": "主人", "text": f"确认 {number}", "yuki": answer},
                    ],
                ),
                ensure_ascii=False,
            )
            .replace(f"确认 {number}", "确认 <编号>")
            .replace(f'"{number}"', '"<编号>"')
        ),
    }


async def test_a_confirmation_in_a_group_needs_no_mention_and_shows_no_accounts(scene):
    command = f"person grant {scene.member}"
    (first,) = await scene.say("让他也当管理员", [command], group=True)
    assert f"qq {MEMBER}" not in first["affects"] and "1 个账号" in first["affects"]
    since = len(scene.bot.calls)
    raw = scene.event(f"确认 {_number(first)}", group=True)
    raw.message = raw.original_message = raw.message[1:]
    raw.raw_message, raw.to_me = str(raw.message), False
    await scene.deliver(raw)
    assert "管理员资格：无 → 有" in scene.sent(since)[0]
    async with scene.database.read_session() as session:
        assert (await session.get(CanonicalPersonModel, scene.member)).is_superuser


async def test_role_lost_between_asking_and_confirming(scene):
    command = f"person grant {scene.member}"
    (first,) = await scene.say("让他也当管理员", [command])
    await scene.set_owner(False)
    since = len(scene.bot.calls)
    await scene.say(f"确认 {_number(first)}")
    (refused,) = scene.sent(since)
    assert refused.startswith("没有执行") and "只限超级管理员" in refused
    async with scene.database.read_session() as session:
        assert not (await session.get(CanonicalPersonModel, scene.member)).is_superuser
    await scene.set_owner(True)
    await scene.say(f"确认{_number(first)}。")
    async with scene.database.read_session() as session:
        assert (await session.get(CanonicalPersonModel, scene.member)).is_superuser
    RESULTS["C6_role_lost"] = {"after_regaining": True}


async def test_a_member_erases_only_their_own_data_after_confirming(scene):
    await scene.say("记住我爱跑步", ["memory add 我爱跑步"], user=MEMBER)
    (first,) = await scene.say("把我的数据都删了", ["person forget"], user=MEMBER)
    assert "记忆 1 条" in first["affects"]
    await scene.say(f"确认 {_number(first)}")  # The owner cannot agree for them.
    assert await _exists(scene, scene.member)
    since = len(scene.bot.calls)
    await scene.say(f"确认 {_number(first)}", user=MEMBER)
    assert "已彻底删除" in scene.sent(since)[0]
    assert not await _exists(scene, scene.member) and await _exists(scene, scene.owner)
    RESULTS["C7_own_erasure"] = {"affects": first["affects"], "answer": scene.sent(since)[0]}
