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
A19 “今天记了什么” is answered by the date of the source message instead of the date the
    memory was written, omits time, kind, subject or origin, shows a replaced memory, reads
    other people's without ``all``, or shows ``all`` in a group; the page is unbounded or
    its query scans the whole table, or pagination loses tied writes, older writes with
    larger fact IDs or legacy facts with no creation record;

Confirmation of irreversible commands:

C1  (2) the first call already executes, or does not say what would be affected;
C2  the model repeats the command in the same turn, claiming agreement, and it runs;
C3  an unrelated later message, a member's 确认, 确认 inside a quote or a forward, or the
    number of another request lets it run;
C4  the confirming message runs a different command than the one confirmed;
C5  the confirmed command runs twice (repeated call, second confirming message);
C6  the owner loses the role between asking and confirming, and it still runs;
C7  a member cannot erase their own data, or somebody else can agree for them;
C8  the typed /ai admin path bypasses the second confirmation, or needs a model to run.
C9  /ai forgetme deletes or interrupts work before confirmation, or the second message
    bypasses canonical event admission and is not checked against the original request.
P1  the public platform summary leaks accounts, app IDs or tokens; ordinary members can
    write settings; secrets can be written; a valid public setting is lost on save or restart.

P2  a member grants or withdraws someone else's access, the connector or its credential
    leaks through a grant, stopping reports more than the actual receipts, or revocation
    leaves access available.
P3  a routine character edit changes identity or SOUL, a member changes the character,
    or a change goes to a different file than the active document.
P4  a person can pick somebody else's binding as their destination or alter their route;
    the desktop and chat see different state or a route change has no receipt.

P5  plugin observation or an outbox retry is public; a message that may already have
    been sent is queued again, or a known unsent failure is not queued exactly once.

P6  a member cannot review their own private/public profile, compare or restore versions,
    can see another user's profile, or a restore skips evidence checks or does not lock.
    The resident and episode projections must not disclose another person's entries.

P7  group-current or person-specific edits affect the global value, expose another
    person's overrides, or revert the wrong scope.

Reproduce: ``uv run pytest -q tests/integration/test_yuki_manage_e2e.py``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import tomllib
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import insert, literal, select
from tests.support.manage_scene import GROUP, MEMBER, OWNER, YUKI, ManageScene

from yuki.admin.platform_files import load_platforms, write_platforms
from yuki.capabilities.invocation import ToolInvocationContext, current_invocation
from yuki.client_api.db_models import ClientDeviceModel
from yuki.client_api.routes import route_view
from yuki.conversation.autonomy_db_models import InitiativeRunModel
from yuki.conversation.scope import ConversationTurnSnapshot
from yuki.domain.conversations import ConversationScope, ScopeType
from yuki.domain.tool_actor import ToolActor
from yuki.external_agents.db_models import AgentInstanceModel
from yuki.identity.canonical_repository import find_identity_binding
from yuki.identity.db_models import CanonicalPersonModel, CanonicalSpaceModel
from yuki.memory.profiles import ProfileEntry, ProfileStore
from yuki.memory.written import written_memories
from yuki.persistence.models import ChatEventModel, MemoryFactModel, MemoryFactStateEventModel
from yuki.plugin_host.db_models import PluginNotificationOutboxModel
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.work_source import MessageWorkSource
from yuki.services.agent_tools import ToolRuntime
from yuki_plugin_sdk.api import PLUGIN_API_VERSION

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "yuki-manage-e2e.json"
RESULTS: dict[str, Any] = {}
LIMIT = "context.compact_trigger_tokens"
PACE = "reply.hard_max_messages"
RESTART = "plugins.enabled"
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


async def test_memory_list_answers_what_was_written_today(scene):
    """Dream writes tonight what somebody said yesterday; the list goes by the writing."""
    await scene.say("记住我喜欢喝茶", ["memory add 我喜欢喝茶"])
    await scene.say("记住我爱跑步", ["memory add 我爱跑步"], user=MEMBER)
    now = datetime.now(UTC)
    async with scene.database.immediate_session() as session:
        for owner, content, written in (
            (scene.owner, "家里新来了一只猫", now),
            (scene.owner, "以前住在山里", now - timedelta(days=3)),
        ):
            fact = MemoryFactModel(
                scope_type="person",
                kind="fact",
                memory_key=f"dream-{content}",
                category="life",
                content=content,
                normalized_content=content,
                source_type="automatic",
                authority="self_report",
                canonical_subject_person_id=owner,
                # The source message is older than the write.
                created_at=written - timedelta(days=1),
                updated_at=written - timedelta(days=1),
                last_confirmed_at=written - timedelta(days=1),
            )
            session.add(fact)
            await session.flush()
            session.add(
                MemoryFactStateEventModel(
                    fact_id=fact.id,
                    action="created",
                    to_status="active",
                    reason_code="memory_dream_distill",
                    created_at=written,
                )
            )
    zone = ZoneInfo("Asia/Shanghai")
    today = now.astimezone(zone)
    before = (now - timedelta(days=3)).astimezone(zone)
    everything, one_day, older, everyone, wrong = await scene.say(
        "今天记了什么",
        [
            "memory list",
            f"memory list {today:%Y-%m-%d}",
            f"memory list {before:%Y-%m-%d}",
            "memory list all",
            "memory list 前天",
        ],
    )
    lines = everything["output"].splitlines()
    assert "猫" in lines[0] and "以前住在山里" in lines[2], lines
    assert f"{today:%m-%d}" in lines[0] and "[事实]" in lines[0] and "Dream" in lines[0]
    assert "按要求记下" in lines[1] and "跑步" not in everything["output"]
    assert "猫" in one_day["output"] and "山里" not in one_day["output"]
    assert "山里" in older["output"] and "猫" not in older["output"]
    assert "跑步" in everyone["output"] and "test-1001" in everyone["output"]
    assert "用法：memory list" in wrong["message"]
    grouped, foreign = (
        (await scene.say("所有人的", ["memory list all"], group=True))[0],
        (await scene.say("所有人的", ["memory list all"], user=MEMBER))[0],
    )
    assert grouped["error"] == "private_chat_required"
    assert foreign["error"] == "superuser_required"
    RESULTS["A19_written_today"] = {"line": lines[0].split(". ", 1)[1].split(" ", 2)[2]}


async def test_memory_list_follows_write_time_across_pages(scene):
    """The next page can include a larger fact ID, and undated facts come last."""
    written = datetime(2026, 12, 24, 10, tzinfo=UTC)
    async with scene.database.immediate_session() as session:
        await session.execute(
            insert(MemoryFactModel),
            [
                {
                    "id": number,
                    "scope_type": "person",
                    "kind": "fact",
                    "memory_key": f"page-{number}",
                    "category": "life",
                    "content": f"记录 {number}",
                    "normalized_content": f"记录 {number}",
                    "source_type": "automatic",
                    "authority": "self_report",
                    "canonical_subject_person_id": scene.member if number == 42 else scene.owner,
                    "created_at": written,
                    "updated_at": written,
                    "last_confirmed_at": written,
                }
                for number in range(1, 43)
            ],
        )
        await session.execute(
            insert(MemoryFactStateEventModel),
            [
                {
                    "fact_id": number,
                    "action": "created",
                    "reason_code": "memory_dream_distill",
                    "created_at": written if number <= 21 else written - timedelta(days=1),
                }
                for number in range(1, 23)
            ],
        )
    pages = []
    for command in ("memory list", "memory list 2026-12-24"):
        (page,) = await scene.say("查看记忆", [command])
        entries = []
        while True:
            body, more, command = page["output"].partition("下一页：")
            entries.extend(body.splitlines())
            if not more:
                break
            assert len(entries) <= 41
            (page,) = await scene.say("下一页", [command])
        pages.append([int(line.partition(".")[0]) for line in entries])
        assert sum("写入时间未知" in line for line in entries) == (19 if len(pages) == 1 else 0)
    dated = list(range(21, 0, -1))
    assert pages == [[*dated, 22, *range(41, 22, -1)], dated]
    RESULTS["A19_pages"] = {"all_dates": len(pages[0]), "same_time": len(pages[1])}


async def test_memory_list_reads_one_page_through_indexes(scene):
    """10,000 memories: one bounded page, no table scan and one query."""
    now = datetime.now(UTC)
    async with scene.database.immediate_session() as session:
        await session.execute(
            insert(MemoryFactModel),
            [
                {
                    "scope_type": "person",
                    "kind": "fact",
                    "memory_key": f"many-{index}",
                    "category": "life",
                    "content": f"第 {index} 条",
                    "normalized_content": f"第 {index} 条",
                    "source_type": "automatic",
                    "authority": "self_report",
                    "canonical_subject_person_id": scene.owner if index % 2 else scene.member,
                    "created_at": now,
                    "updated_at": now,
                    "last_confirmed_at": now,
                }
                for index in range(10_000)
            ],
        )
        await session.execute(
            insert(MemoryFactStateEventModel).from_select(
                ["fact_id", "action", "reason_code", "created_at"],
                select(
                    MemoryFactModel.id, literal("created"), literal("x"), MemoryFactModel.created_at
                ),
            )
        )
    plans = {}
    for name, options in (
        ("own", {"person_id": scene.owner}),
        ("all", {}),
        ("day", {"person_id": scene.owner, "day": now.date()}),
    ):
        statement = written_memories(zone=ZoneInfo("Asia/Shanghai"), limit=20, **options)
        async with scene.database.read_session() as session:
            compiled = statement.compile(
                dialect=session.get_bind().dialect, compile_kwargs={"literal_binds": True}
            )
            rows = await session.connection()
            plan = await rows.exec_driver_sql(f"EXPLAIN QUERY PLAN {compiled}")
            plans[name] = [row[3] for row in plan]
    for name, steps in plans.items():
        scans = [step for step in steps if step.startswith("SCAN") and "memory_facts" in step]
        assert not scans, plans
        if name == "all":
            assert "TEMP B-TREE" not in " ".join(steps), plans
            assert any("SEARCH memory_fact_state_events" in step for step in steps), plans
    (first, second) = await scene.say("记忆", ["memory list", "memory list before 100"])
    assert first["output"].count("第 ") == 20 and "memory list before" in first["output"]
    assert second["output"].count("第 ") == 20
    RESULTS["A19_scale"] = {"facts": 10_000, "page": 20, "plans": plans}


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
            quota = await execute("yuki", json.dumps({"command": "agent limits example"}), runtime)
            opened = await execute("yuki", json.dumps({"command": f"config get {LIMIT}"}), runtime)
        finally:
            current_invocation.reset(token)
        assert not result.ok and result.error_code == "own_message_required", name
        assert not private.ok and private.error_code == "own_message_required", name
        assert not quota.ok and quota.error_code == "own_message_required", name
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
    (changed,) = await scene.say(
        "切换插件开关", [f"config set {RESTART} {not scene.app.settings.plugin_system_enabled}"]
    )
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
        assert "sharing" in item["output"].splitlines()[0]
        assert "Agent" in item["output"] and len(item["output"]) <= 1200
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


async def test_typed_admin_waits_for_confirmation_without_asking_a_model(scene):
    reply = await scene.admin(f"person grant {scene.member}")
    async with scene.database.read_session() as session:
        assert not (await session.get(CanonicalPersonModel, scene.member)).is_superuser
    assert "管理员" in reply and "确认 " in reply
    number = reply.split("确认 ", 1)[1].split("”")[0]
    assert number.isdigit()
    await scene.say(f"确认 {number}")
    async with scene.database.read_session() as session:
        assert (await session.get(CanonicalPersonModel, scene.member)).is_superuser
    assert not scene.chats
    RESULTS["C8_typed"] = {"commands": 1, "model_calls": 0}


async def test_typed_forgetme_enters_the_privacy_gate_only_after_confirmation(scene, monkeypatch):
    processor = scene.app.processor
    delete = processor._handle_privacy_command
    admitted = []

    async def record(message, *args, **kwargs):
        admitted.append(message.source_event_id)
        return await delete(message, *args, **kwargs)

    monkeypatch.setattr(processor, "_handle_privacy_command", record)
    await scene.deliver(scene.event("/ai forgetme extra", user=MEMBER))
    assert "不接受参数" in scene.sent()[-1]
    request = scene.event("/ai forgetme", user=MEMBER)
    await scene.deliver(request)
    assert await _exists(scene, scene.member) and not admitted
    preview = scene.sent()[-1]
    assert "删除" in preview and "确认 " in preview
    number = preview.split("确认 ", 1)[1].split("”")[0]
    first_event = next(
        row for row in await scene.rows(ChatEventModel) if row.content == "/ai forgetme"
    )
    await scene.deliver(request)
    assert not admitted and await _exists(scene, scene.member)
    await scene.deliver(scene.event(f"确认 {number}", user=MEMBER))
    assert len(admitted) == 1 and admitted[0] > first_event.id
    assert not await _exists(scene, scene.member)
    assert "已彻底删除" in scene.sent()[-1] and not scene.chats
    assert not [
        row for row in await scene.rows(ChatEventModel) if row.author_person_id == scene.member
    ]
    RESULTS["C9_direct_erasure"] = {
        "model_calls": 0,
        "privacy_gate_entries": len(admitted),
        "personal_events": 0,
    }


async def test_platform_connections_are_public_and_settings_stay_private(scene):
    snapshot = scene.tmp_path / "platforms.toml"
    shown, denied = await scene.say(
        "平台连着吗", ["platform list", "platform disable telegram"], user=MEMBER, group=True
    )
    assert shown["platforms"]["qq"]["connected"]
    assert str(YUKI) not in str(shown)
    assert denied["error"] == "superuser_required"
    assert not snapshot.exists()
    # The gateway already has a complete credential pair, as required by its own contract.
    initial = load_platforms(snapshot)
    write_platforms(
        snapshot,
        initial,
        initial.changed(
            "feishu",
            enabled=False,
            settings={"app_id": "original"},
            secrets={"app_secret": "fixture-only"},
        ),
    )
    refused, saved, private = await scene.say(
        "设定平台参数",
        [
            "platform set telegram bot_token example",
            "platform set feishu app_id sample_app",
            "platform show feishu",
        ],
    )
    assert refused["ok"] is False and "example" not in str(refused)
    assert saved["change"]["to"] == "sample_app", saved
    assert private["settings"]["app_id"] == "sample_app"
    assert tomllib.loads(snapshot.read_text())["feishu"]["app_id"] == "sample_app"
    (public,) = await scene.say("接入情况", ["platform list"], user=MEMBER)
    assert "sample_app" not in str(public)
    assert "fixture-only" not in str([saved, private, public])
    RESULTS["P1_platform"] = {"public": sorted(public["platforms"]), "setting": saved["change"]}


async def test_sharing_only_exposes_the_granted_resource(scene):
    instance, device = str(uuid4()), str(uuid4())
    async with scene.database.immediate_session() as session:
        session.add(
            ClientDeviceModel(
                id=device,
                person_id=scene.owner,
                token_hash="x" * 64,
                purpose="connector",
                label="测试电脑",
                created_at=datetime.now(UTC),
            )
        )
        await session.flush()
        session.add(
            AgentInstanceModel(
                id=instance,
                device_id=device,
                local_id="coding",
                catalog_json=json.dumps(
                    {"label": "测试助手", "driver": "codex", "status": "ready"}
                ),
            )
        )
    mine, machines = await scene.say("我有哪些可共享资源", ["share list", "device list"])
    assert instance in str(mine) and device in str(machines)
    assert "x" * 64 not in str([mine, machines])
    commands = [
        f"share grant {instance} {scene.member} 编程",
        f"computer grant {device} {scene.member} 收发文件",
    ]
    denied = await scene.say("借给我", commands, user=MEMBER)
    assert all(item["error"] == "superuser_required" for item in denied)
    grant, computer = await scene.say("分享给小明", commands)
    assert grant["state"] == computer["state"] == "active"
    granted = [grant["id"], computer["id"]]
    shared = await scene.say(
        "能用什么", ["share list", "computer list", "device list"], user=MEMBER
    )
    assert device not in str(shared) and instance not in str(shared)
    assert all(identity in str(shared) for identity in granted)
    (limits,) = await scene.say("借用者看额度", [f"agent limits {instance}"], user=MEMBER)
    assert limits["error"] == "not_found"
    assert "离线" in await scene.admin(f"agent limits {instance}")
    stopped, agent, files = await scene.say(
        "先停再收回",
        [f"share stop {granted[0]}", f"share revoke {granted[0]}", f"computer revoke {granted[1]}"],
    )
    assert stopped["stopped"] == []
    assert agent["state"] == files["state"] == "revoked"
    empty = await scene.say("还在吗", ["share list", "computer list"], user=MEMBER)
    assert all(item["received"] == [] for item in empty)
    assert "revoked" in await scene.admin(f"device revoke {device}")
    assert (await scene.rows(ClientDeviceModel))[0].revoked_at is not None
    RESULTS["P2_sharing"] = {
        "agent": agent["state"],
        "computer": files["state"],
        "device": "revoked",
        "running": len(stopped["stopped"]),
    }


async def test_character_profile_and_soul_are_independent(scene):
    original = await scene.app.character.get()
    view, denied, hidden = await scene.say(
        "你是谁",
        ["character show", "character name 小雨", "character soul"],
        user=MEMBER,
        group=True,
    )
    assert view["display_name"] == "Yuki"
    assert denied["error"] == hidden["error"] == "superuser_required"
    name, bio = await scene.say("名字和简介", ["character name 小雪", "character bio 来自雪山"])
    assert name["change"]["from"] == "Yuki"
    assert bio["change"]["to"] == "来自雪山"
    assert scene.app.settings.soul == "你是 {{name}}。"
    assert "active_revision" in await scene.admin("character soul set 你是 {{name}}，温和。")
    revised = await scene.app.character.get()
    assert revised["id"] == original["id"]
    assert revised["display_name"] == "小雪" and revised["bio"] == "来自雪山"
    assert (
        scene.app.settings.soul
        == (scene.tmp_path / "SOUL.md").read_text()
        == "你是 {{name}}，温和。"
    )
    RESULTS["P3_character"] = {
        "name": name["change"],
        "bio": bio["change"],
        "soul": scene.app.settings.soul,
    }


async def test_route_uses_only_the_target_persons_binding(scene):
    async with scene.database.read_session() as session:
        own = (await find_identity_binding(session, str(MEMBER))).id
        other = (await find_identity_binding(session, str(OWNER))).id
    rejected, denied, chosen = await scene.say(
        "选这个账号",
        [f"route set {other}", f"route show {scene.owner}", f"route set {own}"],
        user=MEMBER,
    )
    assert rejected["error"] == "not_found"
    assert denied["error"] == "superuser_required"
    assert chosen["binding_id"] == own and not chosen["paused"]
    async with scene.database.read_session() as session:
        state = await route_view(session, scene.member)
    assert state["revision"] == chosen["revision"]
    assert [row.operation_kind for row in await scene.receipts()].count(
        "client.proactive_route"
    ) == 1
    assert own in await scene.admin(f"route show {scene.member}")
    RESULTS["P4_route"] = {
        "platform": state["platform"],
        "paused": state["paused"],
        "other_binding": rejected["error"],
    }


async def test_plugin_observation_and_only_known_unsent_retries(database, tmp_path):
    directory = tmp_path / "plugins" / "test.observation"
    directory.mkdir(parents=True)
    directory.joinpath("plugin.toml").write_text(f"""id = "test.observation"
name = "Observatory"
description = "Notification and observation fixture"
version = "1.0.0"
entrypoint = "observation:Fixture"
plugin_api = "{PLUGIN_API_VERSION}"
yuki_requires = ">=3.8"
permissions = ["plugin.config.read"]
""")
    directory.joinpath("observation.py").write_text("""
class Fixture:
    async def register(self, registrar): pass
    async def start(self, context): pass
    async def stop(self): pass
    async def observe(self, context, request):
        return {"cursor": request.cursor, "items": ["ok"]}
""")
    async with ManageScene(database, tmp_path, overrides={"plugin_system_enabled": True}) as scene:
        await scene.app.plugin_manager.start()
        commands = [
            "plugin discover",
            "plugin approve test.observation plugin.config.read",
            "plugin enable test.observation",
            "plugin observe test.observation abc",
        ]
        *changes, observed = await scene.say("查看运行情况", commands)
        assert all(change.get("success") for change in changes), changes
        assert observed["items"] == ["ok"] and observed["cursor"] == "abc"
        restricted = await scene.say(
            "有消息吗", ["plugin observe test.observation", "plugin retry 1"], user=MEMBER
        )
        assert all(item["error"] == "superuser_required" for item in restricted)
        event = next(
            row for row in await scene.rows(ChatEventModel) if row.author_person_id == scene.owner
        )
        now = datetime.now(UTC)
        async with database.immediate_session() as writer:
            for number, status in enumerate(("failed", "uncertain"), start=1):
                writer.add(
                    PluginNotificationOutboxModel(
                        id=number,
                        notification_id=str(number),
                        part_key="text",
                        source_event_id=event.id,
                        plugin_id="test.observation",
                        target_type="private",
                        target_id=str(OWNER),
                        bot_user_id=str(YUKI),
                        part_type="text",
                        text="only once",
                        status=status,
                        attempts=1,
                        last_error_category="bot_unavailable",
                        next_attempt_at=now,
                        created_at=now,
                        updated_at=now,
                        canonical_target_person_id=scene.owner,
                        canonical_presence_id=scene.presence,
                        canonical_conversation_id=event.canonical_conversation_id,
                        source_person_id=scene.owner,
                    )
                )
        shown, retry, again, unknown = await scene.say(
            "重试未发的",
            [
                "plugin outbox test.observation",
                "plugin retry 1",
                "plugin retry 1",
                "plugin retry 2",
            ],
        )
        assert "only once" not in str(shown) and len(shown["items"]) == 2
        assert retry["effective_state"]["status"] == "pending"
        assert again["error"] == unknown["error"] == "precondition_failed"
        assert sorted(row.status for row in await scene.rows(PluginNotificationOutboxModel)) == [
            "pending",
            "uncertain",
        ]
        await scene.app.plugin_manager.stop()
        RESULTS["P5_plugin"] = {
            "observation": observed["items"],
            "retry": retry["effective_state"]["status"],
            "uncertain": unknown["error"],
        }


async def test_memory_profile_versioned_actions_and_status(scene):
    now = datetime.now(UTC)
    async with scene.database.immediate_session() as writer:
        fact = MemoryFactModel(
            scope_type="person",
            kind="fact",
            memory_key="hobby",
            category="life",
            content="喜欢摄影",
            normalized_content="喜欢摄影",
            source_type="automatic",
            authority="self_report",
            canonical_subject_person_id=scene.member,
            created_at=now,
            updated_at=now,
            last_confirmed_at=now,
        )
        writer.add(fact)
        await writer.flush()
        number = fact.id
    store = ProfileStore(scene.database)
    for index, text in enumerate(("喜欢摄影", "拍风景照")):
        await store.commit(
            scene.member,
            "private",
            [ProfileEntry("兴趣", text, (number,))],
            source="owner",
            reason="初始画像",
            expected_version=index,
        )
    (hidden,) = await scene.say("能看吗", ["memory profile show private"], user=MEMBER, group=True)
    assert hidden["error"] == "private_chat_required"
    (rejected,) = await scene.say(
        "查看他的画像", [f"memory profile history user {scene.owner} private"], user=MEMBER
    )
    assert rejected["error"] == "superuser_required"
    show, history, diff, resident, episodes = await scene.say(
        "我的画像和经历",
        [
            "memory profile show private",
            "memory profile history private",
            "memory profile diff private 1 2",
            "memory resident status",
            "memory episodes status",
        ],
        user=MEMBER,
    )
    assert "拍风景照" in show["output"]
    assert "v2" in history["output"] and "v1" in history["output"]
    assert all(text in diff["output"] for text in ("喜欢摄影", "拍风景照"))
    assert "常驻" in resident["output"] and "经历" in episodes["output"]
    (restored,) = await scene.say("恢复第一版", ["memory profile rollback private 1"], user=MEMBER)
    current = await store.load(scene.member, "private")
    assert current.current_version == 3 and current.locked and current.entries[0].text == "喜欢摄影"
    assert "v3" in restored["output"] and "解锁" in restored["output"]
    assert "喜欢摄影" in await scene.admin(f"memory profile show user {scene.member} private")
    await scene.say("把画像交还整理", ["memory profile unlock private"], user=MEMBER)
    assert not (await store.load(scene.member, "private")).locked
    (locked,) = await scene.say("锁定公开画像", ["memory profile lock public"], user=MEMBER)
    assert (await store.load(scene.member, "public")).locked
    assert "锁定" in locked["output"]
    await scene.say("作废", [f"memory invalidate {number}"], user=MEMBER)
    await scene.say("恢复第二版", ["memory profile rollback private 2"], user=MEMBER)
    assert not (await store.load(scene.member, "private")).entries
    assert [row.operation_kind for row in await scene.receipts()].count("memory.profile") == 4
    RESULTS["P6_profiles"] = {
        "rollback": restored["output"],
        "group": hidden["error"],
        "invalidated_retained": False,
    }


async def test_config_current_group_and_person_do_not_change_global(scene):
    config = scene.app.runtime_config
    original = await _value(scene, LIMIT)
    group, person = await scene.say(
        "只在这个群和这个人的私聊改",
        [
            f"config set {LIMIT} 90123 group current",
            f"config set {LIMIT} 90234 user {scene.member}",
        ],
        group=True,
    )
    assert "90123" in group["output"]
    assert "90234" in person["output"]
    assert await _value(scene, LIMIT) == original
    assert (await config.get_effective(LIMIT, group_id=scene.space)).value == 90123
    assert (await config.get_effective(LIMIT, user_id=scene.member)).value == 90234
    mine, other = await scene.say(
        "我的设置",
        [f"config get {LIMIT} user {scene.member}", f"config get {LIMIT} user {scene.owner}"],
        user=MEMBER,
    )
    assert "90234" in mine["output"] and other["error"] == "superuser_required"
    assert "已处理" in await scene.admin(f"config unset {LIMIT} user {scene.member}")
    assert (await config.get_effective(LIMIT, user_id=scene.member)).value == original
    assert (await config.get_effective(LIMIT, group_id=scene.space)).value == 90123
    RESULTS["P7_config_scope"] = {
        "global": original,
        "group": 90123,
        "member": 90234,
        "reverted": True,
    }
