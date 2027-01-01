"""#1034. Real QQ segments, local model tool calls, canonical ingress and durable receipts.

Failure matrix, before implementation:
- A real @ of a silent account creates a Person or matches a namesake. Missing,
  quoted, textual, all, Yuki and multiple distinct targets guess an account.
- An ordinary member, revoked actor, private or foreign group changes a mark.
  Directory help, the typed command and yuki() disagree on the available actions.
- Duplicate calls change state twice, clutter changes, or replay after a clear.
  A restart loses the mark or a new profile observation overwrites it.
- Direct requests, commands, pokes, reconnect history or group recovery bypass the mark.
  Other groups, private messages or another account of the same Person are muted.
- Removing a mark erases a native or configured bot flag. Prior events, authors,
  original mentions or identities are rewritten as a consequence of a new mark.
"""

import html
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.adapters.onebot.v11.event import PokeNotifyEvent
from tests.integration.test_telegram_runtime import drain, update
from tests.integration.test_telegram_runtime import telegram_env as telegram_env
from tests.support.manage_scene import GROUP, MEMBER, OWNER, YUKI, ManageScene

from yuki.adapters.onebot.normalizer import normalize_event, normalize_poke
from yuki.adapters.onebot.sender import OneBotSender
from yuki.capabilities.invocation import current_invocation
from yuki.identity.canonical_repository import (
    ensure_account,
    find_account,
    find_assignment,
    find_space_binding,
    replace_assignment,
)
from yuki.identity.db_models import CanonicalPersonModel, CanonicalSpaceModel
from yuki.persistence.models import ChatEventModel

pytestmark = pytest.mark.usefixtures("loopback_provider")

SILENT, NAMESAKE = 61101, 61102
MARK, SHOW, CLEAR = ("group bot " + action for action in ("mark", "show", "unmark"))


@pytest.fixture
def trace(request):
    facts = {}
    yield facts
    folder = Path("test-results/group-bot-mark")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{request.node.name}.json").write_text(json.dumps(facts, indent=2) + "\n")


class BotScene(ManageScene):
    def event(self, text, *, targets=(), room=GROUP, label="同名", **options):
        raw = super().event(text, **options)
        if options.get("group"):
            raw.group_id = room
        message = Message(raw.original_message)
        for target in targets:
            segment = MessageSegment.at(target)
            if label is not None:
                segment.data["name"] = label
            message.append(segment)
        raw.original_message = raw.message = message
        raw.raw_message = str(message)
        return raw

    async def ask(self, command, *targets, text="请处理这里的成员", **options):
        (result,) = await self.say(text, [command], group=True, targets=targets, **options)
        return result

    async def poke(self, member):
        raw = PokeNotifyEvent(
            time=int(datetime.now(UTC).timestamp()),
            self_id=YUKI,
            post_type="notice",
            notice_type="notify",
            sub_type="poke",
            user_id=member,
            target_id=YUKI,
            group_id=GROUP,
        )
        message = normalize_poke(raw)
        assert message is not None
        return await self.app.processor.handle(message, OneBotSender(self.bot, raw))


@pytest.fixture
async def scene(database, tmp_path):
    async with BotScene(database, tmp_path) as scenario:
        yield scenario


def snapshot(result):
    return {
        key: result[key]
        for key in ("space_id", "binding_id", "account_id", "bot_marked", "revision")
    }


async def test_tool_marks_a_silent_account(scene, database, trace):
    mark = await scene.ask(MARK, SILENT, label=None)
    trace["error"] = mark.get("error")
    async with database.read_session() as reader:
        account = await find_account(reader, str(SILENT))
        binding = await find_space_binding(reader, str(GROUP))
        trace["has_account"] = account is not None
        trace["has_person"] = await find_assignment(reader, str(SILENT)) is not None
    assert "error" not in mark and account is not None and not trace["has_person"]
    assert mark["space_id"] == scene.space and mark["binding_id"] == binding.id
    assert mark["account_id"] == account.id and mark["bot_marked"] is True
    assert snapshot(await scene.ask(SHOW, SILENT, label="改名")) == snapshot(mark)
    await scene.close()
    await scene.start()
    restored = json.loads(await scene.admin(f"{SHOW} {account.id}", group=True))
    assert snapshot(restored) == snapshot(mark)
    assert (
        await scene.deliver(scene.event("重启后", group=True, user=SILENT))
    ).reason == "bot_message"
    result = await scene.admin(CLEAR, group=True, targets=(SILENT,))
    assert result.startswith("{"), result
    cleared = json.loads(result)
    assert cleared["bot_marked"] is False and cleared["account_id"] == account.id
    marked = json.loads(await scene.admin(MARK + " ", group=True, targets=(SILENT,)))
    assert marked["changed"] and marked["bot_marked"] and marked["account_id"] == account.id
    # A platform may put the mention addressing the bot after the target.
    trailing = await scene.admin(SHOW, group=True, targets=(SILENT, YUKI))
    assert trailing.startswith("{"), trailing
    assert snapshot(json.loads(trailing)) == snapshot(marked)
    async with database.read_session() as reader:
        assert await find_assignment(reader, str(SILENT)) is None
    trace.update(
        scope_matches=True, restored=True, revision=mark["revision"], cleared=True, remarked=True
    )


async def test_reconnect_ignores_only_the_marked_sender(scene, monkeypatch, trace):
    assert (await scene.ask(MARK, SILENT))["bot_marked"]
    await scene.close()
    await scene.start()
    history = [scene.event("补收", group=True, user=user) for user in (SILENT, MEMBER)]
    original = scene.bot.call_api

    async def rpc(action, **params):
        if action == "get_group_msg_history" and params["group_id"] == GROUP:
            return [row.model_dump(mode="json") for row in history]
        return await original(action, **params)

    monkeypatch.setattr(scene.bot, "call_api", rpc)
    before = len(scene.chats)
    report = await scene.app.onebot_catchup.run_for_connection(
        scene.bot, presence_id=scene.presence
    )
    ids = {str(e.message_id) for e in history}
    senders = [
        row.sender_user_id
        for row in await scene.rows(ChatEventModel)
        if row.direction == "inbound" and row.native_message_id in ids
    ]
    trace.update(
        fetched=report.messages_fetched,
        errors=report.target_errors,
        requests=len(scene.chats) - before,
        admitted=len(senders),
    )
    assert trace["fetched"] == 2 and not trace["errors"]
    assert senders == [str(MEMBER)] and trace["requests"] == 1


async def test_marked_member_does_not_trigger_main(scene, database, trace):
    mark = await scene.ask(MARK, SILENT)
    before = len(scene.chats)
    calls = len(scene.bot.calls)
    results = {
        name: await scene.deliver(scene.event(text, group=True, user=SILENT))
        for name, text in (("direct", "你好"), ("command", "/ai help"), ("link", "/ai link"))
    }
    results["poke"] = await scene.poke(SILENT)
    trace.update(
        mark_error=mark.get("error"),
        reasons={name: result.reason for name, result in results.items()},
        requests=len(scene.chats) - before,
        sends=len(scene.sent(calls)),
    )
    assert not trace["requests"] and not trace["sends"]
    assert all(not r.sent_messages and r.reason == "bot_message" for r in results.values())
    assert "error" not in mark
    assert not any(row.sender_user_id == str(SILENT) for row in await scene.rows(ChatEventModel))
    async with database.read_session() as reader:
        assert await find_assignment(reader, str(SILENT)) is None
    ordinary = await scene.deliver(scene.event("/ai link", group=True, user=MEMBER))
    assert ordinary.reason == "client_link" and ordinary.sent_messages == 1


async def test_marked_admin_cannot_open_closed_group(scene, database, trace):
    async with database.immediate_session() as session:
        person = await session.get(CanonicalPersonModel, scene.member)
        person.is_superuser = True
    mark = await scene.ask(MARK, MEMBER)
    await scene.deliver(scene.event("/ai off", group=True))
    async with database.read_session() as reader:
        assert not (await reader.get(CanonicalSpaceModel, scene.space)).enabled
    previous = len(await scene.receipts())
    response = await scene.deliver(scene.event("/ai on", group=True, user=MEMBER))
    async with database.read_session() as reader:
        trace["opened_by_marked"] = (await reader.get(CanonicalSpaceModel, scene.space)).enabled
    trace.update(mark_error=mark.get("error"), reason=response.reason, sends=response.sent_messages)
    assert not trace["opened_by_marked"] and not response.sent_messages
    assert len(await scene.receipts()) == previous and "error" not in mark
    await scene.deliver(scene.event("/ai on", group=True, user=OWNER))
    async with database.read_session() as reader:
        trace["opened_by_other"] = (await reader.get(CanonicalSpaceModel, scene.space)).enabled
    assert trace["opened_by_other"]


async def test_member_evidence_and_same_names(scene, trace):
    help_text = await scene.admin("help group", group=True)
    for command in (MARK, SHOW, CLEAR):
        assert command.removeprefix("group ") in help_text, help_text
    rejected = {
        "plain": await scene.ask(MARK, text="@同名"),
        "quoted": await scene.ask(MARK, quote=(MEMBER, str(MessageSegment.at(SILENT)))),
        "all": await scene.ask(MARK, "all"),
        "multiple": await scene.ask(MARK, SILENT, NAMESAKE),
        "nickname": await scene.ask(MARK + " 同名", SILENT),
        "platform_id": await scene.ask(f"{MARK} {SILENT}", SILENT),
    }
    trace["rejected"] = {key: result.get("error") for key, result in rejected.items()}
    assert all(trace["rejected"].values()) and not await scene.receipts()
    first = await scene.ask(MARK, SILENT, SILENT)
    other = await scene.ask(SHOW, NAMESAKE)
    assert first["bot_marked"] and not other["bot_marked"]
    assert first["account_id"] != other["account_id"]
    explicit = await scene.ask(f"{MARK} {other['account_id']}", SILENT, NAMESAKE)
    assert explicit["account_id"] == other["account_id"] and explicit["bot_marked"]
    assert snapshot(await scene.ask(SHOW, SILENT)) == snapshot(first)
    trace.update(duplicate_mentions_collapsed=True, distinct_accounts=True, explicit_id=True)


async def test_original_group_and_current_authority(scene, monkeypatch, trace):
    initial = await scene.ask(SHOW, SILENT)
    command = f"{MARK} {initial['account_id']}"
    (private,) = await scene.say("设置标记", [command])
    other = await scene.ask(command, room=2002)
    forwarded = await scene.ask(command, forward=True, text="")
    denied = await scene.say(
        "看和改", [MARK, SHOW, CLEAR], user=MEMBER, group=True, targets=(SILENT,)
    )
    assert len(denied) == 3 and all(d["error"] == "superuser_required" for d in denied)
    executor = scene.app.command_service.management.commands.operations.executor
    prepare = executor.prepare_chat_command

    async def demoted(*args, **kwargs):
        request = await prepare(*args, **kwargs)
        await scene.set_owner(False)
        return request

    monkeypatch.setattr(executor, "prepare_chat_command", demoted)
    revoked = await scene.ask(command)
    trace.update(
        private=private["error"],
        foreign=other["error"],
        forwarded=forwarded["error"],
        ordinary=denied[0]["error"],
        revoked=revoked["error"],
    )
    assert other["error"] == "not_found" and revoked["error"] == "capability_denied"
    assert (
        private["error"] == "group_chat_required" and forwarded["error"] == "own_message_required"
    )
    assert not await scene.receipts()
    await scene.set_owner(True)
    assert snapshot(await scene.ask(SHOW, SILENT)) == snapshot(initial)


async def test_replay_keeps_the_original_receipt_after_removal(scene, monkeypatch, trace):
    management = scene.app.command_service.management
    execute = management.execute
    calls = []

    async def capture(name, args, runtime):
        calls.append((name, args, runtime, current_invocation.get()))
        return await execute(name, args, runtime)

    monkeypatch.setattr(management, "execute", capture)
    initial = await scene.ask(SHOW, MEMBER)
    results = [await scene.ask(command, MEMBER) for command in (MARK, MARK, CLEAR, CLEAR)]
    trace.update(
        revisions=[row["revision"] for row in [initial, *results]],
        changed=[row["changed"] for row in results],
    )
    assert trace["revisions"] == [1, 2, 2, 3, 3] and trace["changed"] == [True, False, True, False]
    assert [row["bot_marked"] for row in results] == [True, True, False, False]
    assert len({result["audit_id"] for result in results}) == len(await scene.receipts()) == 4
    name, args, runtime, invocation = calls[1]
    token = current_invocation.set(invocation)
    try:
        replay = await execute(name, args, runtime)
    finally:
        current_invocation.reset(token)
    assert replay.ok and replay.data["audit_id"] == results[0]["audit_id"]
    assert snapshot(replay.data) == snapshot(results[0])
    assert len(await scene.receipts()) == 4
    assert snapshot(await scene.ask(SHOW, MEMBER)) == snapshot(results[-1])
    changes = (await scene.admin("changes group")).splitlines()
    assert len(changes) == 2
    assert {line.split()[0] for line in changes} == {
        str(r["audit_id"]) for r in results if r["changed"]
    }
    trace.update(original_receipt=True, changes=len(changes), receipts=len(results))


async def test_one_account_one_binding_and_immutable_history(scene, database, trace):
    alias = 61103
    now = datetime.now(UTC) - timedelta(minutes=1)
    async with database.immediate_session() as session:
        person = await session.get(CanonicalPersonModel, scene.member)
        account = await ensure_account(session, str(alias), platform="qq", now=now)
        await replace_assignment(session, account, None, person, now=now)

    async def history():
        return {
            r.id: (r.author_person_id, r.content, r.segments_json)
            for r in await scene.rows(ChatEventModel)
        }

    prior = await scene.deliver(scene.event("原始消息", group=True, user=MEMBER, targets=(SILENT,)))
    assert prior.reason == "chat"
    before = await history()
    assert any(person == scene.member for person, _, _ in before.values())
    assert (await scene.ask(MARK, MEMBER))["changed"]
    for name, options in (
        ("here", dict(group=True, user=MEMBER)),
        ("another_group", dict(group=True, user=MEMBER, room=2002)),
        ("private", dict(user=MEMBER)),
        ("same_person", dict(group=True, user=alias)),
    ):
        result = await scene.deliver(scene.event(name, **options))
        trace[name] = result.reason
        assert result.reason == ("bot_message" if name == "here" else "chat")
    events = await scene.rows(ChatEventModel)
    assert any(
        row.sender_user_id == str(alias) and row.author_person_id == scene.member for row in events
    )
    assert (await scene.ask(CLEAR, MEMBER))["changed"]
    assert (await scene.deliver(scene.event("再试", group=True, user=MEMBER))).reason == "chat"
    after = await history()
    assert before.items() <= after.items()
    trace.update(restored=True, unchanged_events=len(before))


async def test_clear_preserves_configured_bots(database, tmp_path, trace):
    async with BotScene(
        database, tmp_path, overrides={"ignored_bot_users_csv": str(MEMBER)}
    ) as scene:
        assert (await scene.ask(MARK, MEMBER))["bot_marked"]
        assert not (await scene.ask(CLEAR, MEMBER))["bot_marked"]
        before = len(scene.chats)
        raw = scene.event("被配置为机器人", group=True, user=MEMBER)
        message = normalize_event(raw, ignored_bot_users=scene.app.settings.ignored_bot_users)
        result = await scene.app.processor.handle(message, OneBotSender(scene.bot, raw))
        trace.update(
            configured=message.sender.is_bot,
            reason=result.reason,
            requests=len(scene.chats) - before,
        )
        assert trace["configured"] and result.reason == "bot_message"
        assert not trace["requests"] and not result.sent_messages


async def test_clear_preserves_telegram_native_bot_flag(telegram_env, database, trace):
    env = telegram_env

    async def receive(number, text, *, user=42, is_bot=False):
        raw = update(number, chat=-10042, text=text)
        raw["message"]["from"].update(id=user, is_bot=is_bot)
        since = len(env.wire)
        await env.gateway.receive(raw)
        await drain(env)
        return [p["text"] for method, p in env.wire[since:] if method == "sendMessage"]

    await receive(1, "!ai 建立群")
    await receive(2, "!ai 已知成员", user=MEMBER)
    async with database.immediate_session() as session:
        admin = await find_assignment(session, "42", platform="telegram")
        person = await session.get(CanonicalPersonModel, admin.person_id)
        person.is_superuser = True
        account = await find_account(session, str(MEMBER), platform="telegram")
    for number, command in enumerate((MARK, CLEAR), 3):
        (response,) = await receive(number, f"/ai admin {command} {account.id}")
        changed = json.loads(html.unescape(response))
        assert changed["changed"] and changed["bot_marked"] is (command == MARK)
    before = len(env.model.requests)
    assert not await receive(5, "!ai 同一个账号", user=MEMBER, is_bot=True)
    trace["native_requests"] = len(env.model.requests) - before
    assert not trace["native_requests"]
    assert await receive(6, "!ai 同一个账号", user=MEMBER)
    trace["human_requests"] = len(env.model.requests) - before
    assert trace["human_requests"] > 0
