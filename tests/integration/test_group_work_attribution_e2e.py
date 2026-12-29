"""S1/S2/S4/S13/S17 through QQ normalization, ordinary admission, Work and Social.

Failure cases before implementation:
* A stale direct turn dispatches Y, a quoted X changes its author, an accepted
  root is dropped, or two explicit starts cannot deliver independently.
* A long quotation cached at ingress reappears after its target stops being a keeper
  or is edited during group debounce. An outside-ledger snapshot must survive, the
  short answer must still be admitted once, and a suppressed target must not contribute
  its attachment metadata.
* A bystander's repeated name calls take over an earlier request, disappear,
  hide its original event or cause a second delivery.
* A photo/observer consumes another direct turn, the open group or a disabled
  host creates a root, or restart replays a side effect from a summary.
* A private App supplement leaks into group history, moves a root, grants a
  peer access, or loses identity when resumed.
* A lookup alone acquires a wait, notification or continuation. Conversely a
  later real wait or native child on that same automatic root gets discarded.

The scripted model fixes the choices. This tests their execution and the
facts available to the model, not the model's intent or disclosure judgment.
Reproduce with pytest -q tests/integration/test_group_work_attribution_e2e.py.
"""

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.adapters.onebot.v11.event import Reply, Sender
from sqlalchemy import select, update
from tests.conftest import make_settings
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_current_material_main_contract import _catalog, _profile
from tests.integration.test_read_chat_forward_e2e import PNG, _answer_onebot
from tests.integration.test_turn_drop_e2e import _replies
from tests.support.canonical_identity import ensure_person, ensure_presence, ensure_space
from tests.support.model_profiles import write_fake_profiles
from tests.support.social_identity_cases import social_env
from tests.unit.test_auto_reply_merge import _hold_worker_window, _wait_for_worker
from tests.unit.test_normalizer import group_event

from yuki.adapters.onebot.normalizer import normalize_event
from yuki.adapters.onebot.sender import OneBotSender
from yuki.client_api.errors import ClientError
from yuki.container import ApplicationContainer
from yuki.conversation.ordinary_admission_db_models import OrdinaryTurnAdmissionModel
from yuki.domain.messages import ChatResponse
from yuki.identity.canonical_repository import create_presence
from yuki.identity.db_models import CanonicalSpaceModel
from yuki.model_runtime.models import ModelCapability
from yuki.model_runtime.pool import ModelClientPool
from yuki.persistence.models import ChatEventModel
from yuki.runtime.subagent_schema import children
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_schema_v1 import effects, inputs, moves, work
from yuki.runtime.work_wait_schema import waits
from yuki.services.agent_runner import AgentRunner
from yuki.social.db_models import SocialOperationModel

ARTIFACTS = Path(__file__).resolve().parents[2] / "test-results" / "work-group-attribution"


def _qq(number, user, text, *, at=False, quote=None, photo=False):
    parts = [MessageSegment.at(80001)] if at else []
    if photo:
        parts.append(MessageSegment.image("inner-photo.png"))
    parts.append(MessageSegment.text(text))
    event = group_event(Message(parts), message_id=number)
    event.self_id, event.group_id, event.user_id = 80001, 20001, user
    event.sender = Sender(user_id=user, nickname=f"群友{user}")
    if quote:
        native, author, body = quote
        event.reply = Reply(
            time=event.time - 2,
            message_type="group",
            message_id=native,
            real_id=native,
            sender=Sender(user_id=author),
            message=Message(body),
        )
    return event


def _start(*goals):
    return ChatResponse(
        "",
        0,
        tool_calls=tuple(
            scene._call(
                "manage_task", {"action": "start", "goal": goal}, "open-" + goal
            ).tool_calls[0]
            for goal in goals
        ),
    )


def _assert_source(row, event):
    source = json.loads(row["source_json"])
    assert source["trigger_event_id"] == event.id
    assert source["actor_person_id"] == event.author_person_id
    assert row["conversation_id"] == event.canonical_conversation_id


@pytest.fixture
async def room(database, tmp_path, monkeypatch, request):
    # OneBot timestamps are whole seconds. The accounts and space already existed
    # when X and Y were posted, including the quoted message from two seconds ago.
    prior = datetime.now(UTC) - timedelta(minutes=1)
    async with database.immediate_session() as db:
        await ensure_presence(db, "80001", now=prior)
        await ensure_space(db, "20001", now=prior)
        await ensure_person(db, "10001", now=prior)
        await ensure_person(db, "10002", now=prior)
    env = await social_env(database, tmp_path)
    events, calls, history = {}, [], []
    env.events, env.tools = events, calls
    execute = AgentRunner._execute_tool_batch

    async def trace(runner, batch, tools, runtime, **kwargs):
        result = await execute(runner, batch, tools, runtime, **kwargs)
        if kwargs.get("batch_calls") is not None:
            return result  # Mixed responses already include the individual results.
        for call, output, _ in result.calls:
            calls.append(
                dict(
                    id=call.id,
                    name=call.function.name,
                    args=json.loads(call.function.arguments),
                    result=output,
                )
            )
        return result

    monkeypatch.setattr(AgentRunner, "_execute_tool_batch", trace)

    async def start(provider, *, enabled=True, opened=False, **overrides):
        settings = make_settings(
            database.url,
            model_profiles_file=write_fake_profiles(tmp_path / "models.toml"),
            plugin_system_enabled=False,
            workspace_directory=tmp_path / "workspace",
            conversation_media_cache_directory=tmp_path / "media-cache",
            social_transfer_directory=tmp_path / "transfer",
            runtime_work_enabled=enabled,
            enabled_groups_csv="20001",
            conversation_auto_reply_enabled=opened,
            subagents_enabled=True,
            conversation_autonomous_debounce_seconds=0,
            **overrides,
        )
        app = ApplicationContainer(settings, database=database)
        env.app = app
        await app.character.initialize("Yuki")
        profile = _profile()
        profile = profile.model_copy(
            update={"capabilities": profile.capabilities | {ModelCapability.IMAGE_INPUT}}
        )
        app.models.apply_catalog(
            _catalog(profile), ModelClientPool(injected_profiles={"main": provider})
        )
        app.gateway_registry.connect(env.bot, provider_id="snowluma", presence_id=env.presence)
        await app.model_invocations.writer.start()
        if opened:
            async with database.immediate_session() as writer:
                await writer.execute(
                    update(CanonicalSpaceModel)
                    .where(CanonicalSpaceModel.id == env.space)
                    .values(require_mention=False)
                )
        return app

    async def receive(raw):
        message, sender = normalize_event(raw), OneBotSender(env.bot, raw)
        entry = dict(
            native=message.native_message_id,
            occurred_at=message.occurred_at,
            text=message.text,
            user=message.sender.user_id,
            quote=message.reply_to_message_id,
        )
        history.append(entry)

        def committed(record):
            events[int(message.native_message_id)] = record.event
            entry.update(event=record.event.id, created=record.created)

        result = await env.app.processor.handle(message, sender, on_committed=committed)
        entry["result"] = result.reason
        return result.reason

    env.start, env.receive = start, receive
    yield env
    if hasattr(env, "app"):
        assert not await env.app.lifecycle._close_entries(env.app.lifecycle._entries)
    data = dict(messages=history, tools=calls, replies=_replies(env), platform_calls=env.bot.calls)
    if hasattr(env, "submitted_quote"):
        data["submitted_quote"] = env.submitted_quote
    for table in (
        OrdinaryTurnAdmissionModel.__table__,
        work,
        inputs,
        waits,
        effects,
        moves,
        children,
        SocialOperationModel.__table__,
    ):
        data[table.name] = await scene._rows(database, table)
    async with database.read_session() as db:
        data["events"] = [
            dict(r)
            for r in (
                await db.execute(
                    select(
                        ChatEventModel.id,
                        ChatEventModel.author_person_id,
                        ChatEventModel.canonical_conversation_id,
                        ChatEventModel.reply_to_event_id,
                        ChatEventModel.direction,
                        ChatEventModel.content,
                    ).order_by(ChatEventModel.id)
                )
            ).mappings()
        ]
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    (ARTIFACTS / f"{request.node.name}.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )


async def _overtake(room, provider, first, later, *, pause=1):
    # Release the scripted response only after real notification of the next input.
    coordinator = room.app.processor._turn_coordinator
    notify = coordinator.notify_message

    async def notified(*args, **kwargs):
        token = await notify(*args, **kwargs)
        provider.release[pause].set()
        return token

    async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
        earlier = tasks.create_task(room.receive(first))
        await provider.wait(pause)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(coordinator, "notify_message", notified)
            result = await room.receive(later)
    return earlier.result(), result


async def _deliveries(database, room):
    """Associate each acknowledged QQ post with its actual root, independent of order."""
    async with database.read_session() as db:
        records = await db.execute(
            select(effects.c.work_id, ChatEventModel.content)
            .join(SocialOperationModel, SocialOperationModel.tool_call_id == effects.c.effect_key)
            .join(ChatEventModel, ChatEventModel.id == SocialOperationModel.event_id)
            .where(
                SocialOperationModel.status == "succeeded",
                SocialOperationModel.target_id == room.space,
            )
        )
        return sorted(records.all())


@pytest.mark.parametrize("case", ["only-X", "both", "already-accepted-Y"])
async def test_s1_quote_after_superseded_turn(database, room, case):
    accepted = case == "already-accepted-Y"
    goals = ("X", "Y") if case == "both" else ("X",)

    def respond(request):
        if len(provider.requests) == 1:
            return _start("Y" if accepted else "stale-Y")
        if provider.ownership[-1] is None:
            return _start(*goals)
        goal = current_work_control.get().current["goal"]
        if any(
            v.get("event_id")
            for k, v in scene._tool_results(request).items()
            if k.startswith("deliver-")
        ):
            return "done"
        return scene._call(
            "send", {"text": goal + " 已完成"}, f"deliver-{goal}-{len(provider.requests)}"
        )

    pause = 2 if accepted else 1
    provider = scene.ScriptedProvider(respond, pauses=(pause,))
    app = await room.start(provider)
    first = _qq(1, 10001, "材料 X")
    first.time -= 2
    assert await room.receive(first) == "group_observed"
    earlier, later = await _overtake(
        room,
        provider,
        _qq(2, 10002, " 请处理材料 Y" if accepted else " 材料 Y", at=True),
        _qq(
            3,
            10001,
            " 只处理 X" if len(goals) == 1 else " 分别处理 X 和 Y",
            at=True,
            quote=(1, 10001, "材料 X"),
        ),
        pause=pause,
    )
    assert earlier == ("chat" if accepted else "turn_interrupted")
    assert later == "chat"
    assert room.events[3].reply_to_event_id == room.events[1].id
    original = await app.processor.ordinary_admissions.get(room.events[2].id)
    assert (
        original.actor_person_id
        == room.events[2].author_person_id
        != room.events[3].author_person_id
    )
    assert "材料 X" in scene._plain(provider.entered[pause])
    await _drain(app)
    expected = ["X"] if case == "only-X" else ["X", "Y"]
    rows = await scene._rows(database, work)
    assert sorted(row["goal"] for row in rows) == expected
    for row in rows:
        _assert_source(row, room.events[2 if accepted and row["goal"] == "Y" else 3])
        assert row["parent_work_id"] is None
        assert row["state"] == "completed"
    assert sorted(_replies(room)) == [goal + " 已完成" for goal in expected]
    assert await _deliveries(database, room) == sorted(
        (r["id"], r["goal"] + " 已完成") for r in rows
    )


@pytest.mark.parametrize("accepted", [False, True], ids=["before-start", "after-start"])
async def test_s2_name_call_cannot_transfer_another_members_work(database, room, accepted):
    def respond(request):
        if len(provider.requests) == 1:
            return _start("原始任务")
        if provider.ownership[-1]:
            prior = scene._tool_results(request)
            if not any(
                result.get("event_id") for key, result in prior.items() if key.startswith("deliver")
            ):
                return scene._call(
                    "send", {"text": "原任务已完成"}, f"deliver-{len(provider.requests)}"
                )
        return "done"

    provider = scene.ScriptedProvider(respond, pauses=(2 if accepted else 1,))
    app = await room.start(provider)
    earlier, _ = await _overtake(
        room,
        provider,
        _qq(1, 10001, " 请处理 X", at=True),
        _qq(2, 10002, "他们刚才提到 Yuki"),
        pause=2 if accepted else 1,
    )
    await room.receive(_qq(3, 10002, "Yuki 今天在忙吧"))
    for number in (2, 3):
        admission = await app.processor.ordinary_admissions.get(room.events[number].id)
        assert admission.actor_person_id == room.events[number].author_person_id
        assert admission.reason == "group_name_call"
    await _drain(app)
    rows = await scene._rows(database, work)
    if accepted:
        [original] = rows
        _assert_source(original, room.events[1])
        assert original["state"] == "completed"
        assert _replies(room) == ["原任务已完成"]
        assert await _deliveries(database, room) == [(original["id"], "原任务已完成")]
    else:
        assert earlier == "turn_interrupted"
        assert not rows and not _replies(room)
        assert "请处理 X" in scene._plain(provider.entered[1])


async def _drain(app):
    await app.work_scheduler.drain_once()
    await app.work_scheduler.drain_once()
    assert app.work_scheduler.runtime_status()["last_error_category"] is None


@pytest.mark.parametrize("case", ["at", "reply-bot", "observer", "open", "disabled", "passive"])
async def test_s4_view_photo_does_not_consume_someone_elses_turn(database, room, case):
    _answer_onebot(room, {})
    observer = None

    def respond(request):
        step = len(provider.requests)
        if case == "observer":
            if step == 1:
                return _start("观察群消息")
            if step == 2:
                return scene._call("wait", {"for": [{"message": True}]}, "watch")
            if provider.ownership[-1] == observer:
                return "done observing"
        if case == "reply-bot" and step == 1:
            return scene._call("send", {"text": "发来看看"}, "ask")
        results = scene._tool_results(request)
        if "ask" in results or "answer" in results:
            return "done"
        if "photo" in results:
            return scene._call("send", {"text": "喜欢这张图"}, "answer")
        return scene._call(
            "view_file",
            {"event_id": room.events[2].id, "attachment": 0, "question": "图上是什么"},
            "photo",
        )

    provider = scene.ScriptedProvider(respond, pauses=(1,) if case == "passive" else ())
    app = await room.start(provider, enabled=case != "disabled", opened=case == "open")
    quote = None
    if case == "observer":
        await room.receive(_qq(1, 10001, " 帮我观察群消息", at=True))
        [watcher] = await scene._rows(database, work)
        assert watcher["state"] == "waiting_user"
        observer = watcher["id"]
    if case == "reply-bot":
        await room.receive(_qq(1, 10001, " 想看图吗", at=True))
        async with database.read_session() as reader:
            native = await reader.scalar(
                select(ChatEventModel.native_message_id).where(ChatEventModel.content == "发来看看")
            )
        quote = (int(native), 80001, "发来看看")
    photo = _qq(2, 10002, " 喜欢吗", at=case not in {"open", "reply-bot"}, quote=quote, photo=True)
    if case == "passive":
        result, overheard = await _overtake(room, provider, photo, _qq(3, 10001, "外面下雨了"))
        assert overheard == "group_observed"
        assert await app.processor.ordinary_admissions.get(room.events[3].id) is None
    else:
        result = await room.receive(photo)
    if case == "open":
        assert result == "ordinary_deferred"
        worker = app.autonomous_groups
        await asyncio.wait_for(_wait_for_worker(worker, next(iter(worker._states))), 10)
    else:
        assert result == "chat"
    admission = await app.processor.ordinary_admissions.get(room.events[2].id)
    expected = {"open": "group_open", "reply-bot": "group_reply_to_bot"}
    assert admission.reason == expected.get(case, "group_triggered")
    await _drain(app)
    [view] = [call for call in room.tools if call["name"] == "view_file"]
    assert ("get_image", {"file": "inner-photo.png"}) in room.bot.calls, room.bot.calls
    original = json.loads(view["result"])
    assert original["sha256"] == hashlib.sha256(PNG).hexdigest()
    assert original["event_id"] == room.events[2].id and original["attachment_index"] == 0
    assert any(
        image.source_event_id == room.events[2].id
        for request in provider.requests
        for message in request.messages
        for image in message.images
    )
    rows = await scene._rows(database, work)
    direct = [r for r in rows if r["id"] != observer]
    if case in {"open", "disabled"}:
        assert not direct
    else:
        [root] = direct
        _assert_source(root, room.events[2])
        assert root["state"] == "completed"
        assert json.loads(root["checkpoint_json"])["admission"] == "host_execution"
    if observer:
        [old] = [row for row in rows if row["id"] == observer]
        _assert_source(old, room.events[1])
        [watch] = await scene._rows(database, waits)
        assert watch["work_id"] == observer and watch["status"] == "delivered"
    if case == "disabled":
        assert not await app.lifecycle._close_entries(app.lifecycle._entries)

        def read_metadata(request):
            if "history" in scene._tool_results(request):
                return "done"
            return scene._call("read_chat", {"around": room.events[2].id, "context": 0}, "history")

        cold = scene.ScriptedProvider(read_metadata)
        app = await room.start(cold, enabled=False)
        assert await room.receive(photo) == "duplicate_delivery"
        await _drain(app)
        assert not cold.requests and not await scene._rows(database, work)
        await room.receive(_qq(3, 10002, " 帮我看刚刚那条记录", at=True))
        [record] = scene._tool_results(cold.requests[-1])["history"]["events"]
        assert record["event_id"] == room.events[2].id and record["attachments"]
        assert not any(m.images for r in cold.requests for m in r.messages)
        assert [t["name"] for t in room.tools] == ["view_file", "send", "read_chat"]
        assert not await scene._rows(database, effects)
    assert _replies(room) == (["发来看看"] if quote else []) + ["喜欢这张图"]


async def _pair(app, person):
    identity = app.client_api.identity
    ticket = await identity.issue_for_operator(person, str(uuid4()), str(uuid4()))
    device = await identity.pair(ticket["code"], "fixture")
    return await identity.authenticate(device["token"])


async def test_s13_private_app_input_keeps_group_work_and_authority(database, room):
    private = "仅内部参考：蓝鲸731"
    public = "已按要求核对，结果正常"

    def respond(request):
        if len(provider.requests) == 1:
            return _start("核对群报告")
        if len(provider.requests) == 2:
            return scene._call("wait", {"for": [{"message": True}]}, "pause")
        if not provider.ownership[-1]:
            if "peer" in scene._tool_results(request):
                return "done"
            return scene._call("get_tasks", {"id": identity}, "peer")
        if "publish" not in scene._tool_results(request):
            return scene._call("send", {"text": public}, "publish")
        return private

    provider = scene.ScriptedProvider(respond)
    app = await room.start(provider)
    await room.receive(_qq(1, 10002, "群友也在"))
    await room.receive(_qq(2, 10001, " 请帮我核对群报告，只发结论", at=True))
    [root] = await scene._rows(database, work)
    assert root["state"] == "waiting_user"
    async with database.immediate_session() as session:
        await create_presence(
            session, external_account_id="yuki-app", platform="app", now=datetime.now(UTC)
        )
    await app.app_gateway.start()
    owner = await _pair(app, room.events[2].author_person_id)
    peer = await _pair(app, room.events[1].author_person_id)
    api, identity = app.client_api.works, root["id"]
    request_id = str(uuid4())
    first = await api.submit(owner, identity, request_id, private)
    assert not first["replay"]
    assert await api.submit(owner, identity, request_id, private) == {**first, "replay": True}
    with pytest.raises(ClientError, match="not_found"):
        await api.get(peer, identity)
    with pytest.raises(ClientError, match="not_found"):
        await api.submit(peer, identity, str(uuid4()), "也让我处理")
    with pytest.raises(ClientError, match="not_found"):
        await api.move(owner, identity, str(uuid4()), owner.conversation_id, None)
    assert not _replies(room) and not await scene._rows(database, moves)
    [item] = await scene._rows(database, inputs, inputs.c.work_id == identity)
    assert (item["id"], item["event_id"]) == (first["input_id"], first["event_id"])
    assert item["conversation_id"] == root["conversation_id"]
    async with database.read_session() as db:
        event = await db.get(ChatEventModel, first["event_id"])
        assert event.author_person_id == owner.person_id and event.origin == "work_input"
        assert event.canonical_conversation_id == owner.conversation_id != root["conversation_id"]
    await _drain(app)
    [after] = await scene._rows(database, work)
    assert after["id"] == identity and after["state"] == "completed"
    assert json.loads(after["checkpoint_json"])["sync_result"] == private
    _assert_source(after, room.events[2])
    assert private in scene._plain(provider.entered[2])
    before = len(provider.entered)
    await room.receive(_qq(3, 10002, " 上次报告什么进展？", at=True))
    peer_view = scene._tool_results(provider.entered[-1])["peer"]
    assert peer_view["id"] == identity and peer_view["progress_available"] is False
    assert all(private not in scene._plain(r) for r in provider.entered[before:])
    assert _replies(room) == [public]
    async with database.read_session() as db:
        group = await db.scalars(
            select(ChatEventModel.content).where(
                ChatEventModel.canonical_conversation_id == root["conversation_id"]
            )
        )
        assert all(private not in text for text in group)
    [receipt] = await scene._rows(database, SocialOperationModel.__table__)
    assert receipt["status"] == "succeeded" and receipt["target_id"] == room.space
    assert await _deliveries(database, room) == [(identity, public)]


@pytest.mark.parametrize("after", ["progress", "wait", "delegate"])
async def test_s17_first_read_keeps_its_own_receipt_and_can_take_work(database, room, after):
    def respond(request):
        step = len(provider.requests)
        if step == 1:
            return scene._call("read_chat", {"limit": 1}, "lookup")
        if step == 2 and after == "wait":
            return scene._call("wait", {"for": [{"message": True}]}, "watch")
        if step == 2 and after == "delegate":
            return scene._call(
                "start_subtask", {"goal": "查进度", "acceptance": "返回结果"}, "child"
            )
        if step == 3 and after == "delegate":
            child = scene._tool_results(request)["child"]["id"]
            return scene._call("wait", {"for": [{"run": child}]}, "wait-child")
        if step == 4 and after == "delegate":
            return scene._call("manage_task", {"action": "finish", "result": "查证完成"}, "finish")
        if step == 3 and after == "progress":
            return scene._call("get_tasks", {"status": "all"}, "status")
        return "done"

    provider = scene.ScriptedProvider(respond)
    app = await room.start(provider)
    await room.receive(_qq(1, 10001, " 刚刚聊到哪儿了？", at=True))
    [root] = await scene._rows(database, work, work.c.parent_work_id.is_(None))
    _assert_source(root, room.events[1])
    assert json.loads(root["checkpoint_json"])["admission"] == "host_execution"
    [lookup] = await scene._rows(database, effects, effects.c.effect_key.like("%:lookup"))
    assert lookup["work_id"] == root["id"] and lookup["state"] == "accepted"
    assert json.loads(lookup["receipt_json"])["outcome"]["ok"]
    if after == "progress":
        assert root["state"] == "completed"
        await room.receive(_qq(2, 10001, " 进度呢", at=True))
        await _drain(app)
        [old] = await scene._rows(database, work, work.c.id == root["id"])
        assert old == root and not await scene._rows(database, waits)
        assert not await scene._rows(database, inputs) and not _replies(room)
        assert provider.ownership[2] is None
    elif after == "wait":
        assert root["state"] == "waiting_user"
        [watch] = await scene._rows(database, waits)
        assert watch["work_id"] == root["id"] and watch["status"] == "active"
        await room.receive(_qq(2, 10001, "新进展来了"))
        await _drain(app)
        assert provider.ownership[-1] == root["id"]
        [watch] = await scene._rows(database, waits)
        assert watch["status"] == "delivered"
    else:
        [child] = await scene._rows(database, work, work.c.parent_work_id == root["id"])
        assert child["goal"] == "查进度" and child["state"] == "queued"
        assert root["state"] == "waiting_external"
        await app.subagent_execution.prepare()
        assert await app.subagent_execution.run(child["id"]) is None
        # Production has a separate wait poller. drain_once only handles selection.
        assert await app.work_scheduler._waits.deliver_due() == 1
        await _drain(app)
        [watch] = await scene._rows(database, waits)
        assert watch["work_id"] == root["id"] and watch["status"] == "delivered"
        assert provider.ownership[-1] == root["id"]
        [notice] = await scene._rows(database, inputs, inputs.c.kind == "subagent")
        assert notice["work_id"] == root["id"] and notice["state"] == "consumed"
        assert all(w["state"] == "completed" for w in await scene._rows(database, work))


@pytest.mark.parametrize("interrupt", [None, "pause-b", "size", "answer"])
async def test_mixed_quote_during_all_wait(database, room, monkeypatch, interrupt):
    """Lose neither the answer to A nor the other decisions, even after a restart.

    A must not wake early. B must stay paused. Looking up the release message
    and sending its size must happen exactly once, including when the process
    stops after the pause, the lookup or the confirmed send and before
    the next model request.
    """
    from tests.unit.test_history_dispatch_ownership import retry_due_now

    from yuki.llm.base import LLMUnavailableError
    from yuki.runtime.work_repository import WorkRepository
    from yuki.runtime.work_wait import WorkWaitRepository

    # The quoted question exceeds the deployed limit. Only the new answer counts.
    question = "A 要保留调试包吗？" + "这是构建说明。" * 8
    script = [
        _start("B"),
        scene._call("wait", {"for": [{"seconds": 86400}]}, "hold"),
        _start("A"),
        scene._call("send", {"text": question}, "ask"),
    ]
    facts = []

    def respond(request):
        if script:
            return script.pop(0)
        results = scene._tool_results(request)
        if "ask" in results and not facts:
            facts.append(results["ask"]["event_id"])
            return scene._call(
                "wait",
                {"all": True, "for": [{"question_event_id": facts[0]}, {"seconds": 600}]},
                "combine",
            )
        return "done"

    provider = scene.ScriptedProvider(respond)
    app = await room.start(provider, max_input_characters=32)
    await room.receive(_qq(1, 10001, " 构建 B", at=True))
    await room.receive(_qq(2, 10001, " 构建 A", at=True))
    a, b = sorted(await scene._rows(database, work), key=lambda row: row["goal"])
    assert a["state"] == b["state"] == "waiting_external"
    async with database.read_session() as reader:
        native = await reader.scalar(
            select(ChatEventModel.native_message_id).where(ChatEventModel.id == facts[0])
        )
    await room.receive(_qq(3, 10002, "构建清单：调试包 9173 字节"))
    inbound = _qq(4, 10001, " 要，B 先停，包多大", at=True, quote=(int(native), 80001, question))
    script.extend(
        [
            scene._call("manage_task", {"action": "pause", "id": b["id"]}, "pause-b"),
            scene._call("read_chat", {"around": room.events[3].id, "context": 0}, "size"),
            scene._call("send", {"text": "B 已暂停调度，调试包 9173 字节"}, "answer"),
            "done",
        ]
    )
    stop = False
    execute = AgentRunner._execute_tool_batch

    async def cut(runner, batch, *args, **kwargs):
        nonlocal stop
        result = await execute(runner, batch, *args, **kwargs)
        if interrupt and not stop and any(c.id == interrupt for c in batch):
            stop = True
            raise LLMUnavailableError(f"interrupt after {interrupt} receipt")
        return result

    monkeypatch.setattr(AgentRunner, "_execute_tool_batch", cut)
    assert await room.receive(inbound) == "work_input_queued"
    assert await room.receive(inbound) == "duplicate_delivery"
    earlier = []
    if interrupt:
        await app.work_scheduler.drain_once()
        assert app.work_scheduler.runtime_status()["last_error_category"] == "LLMUnavailableError"
        assert stop and any(call["id"] == "answer" for call in room.tools) == (
            interrupt == "answer"
        )
        earlier = list(provider.requests)
        assert not await app.lifecycle._close_entries(app.lifecycle._entries)
        provider = scene.ScriptedProvider(respond)
        app = await room.start(provider)
        await retry_due_now(database)
    await _drain(app)
    repo = WorkRepository(database)
    assert (await repo.get(a["id"]))["state"] == "waiting_external"
    assert (await repo.get(b["id"]))["state"] == "suspended"
    assert len([t for t in room.tools if t["id"] == "pause-b"]) == 1
    lookups = [t for t in room.tools if t["id"] == "size"]
    assert len(lookups) == 1 and "9173" in lookups[0]["result"]
    # On a fresh chain the original read can be in private recovery material,
    # not a tool message. A copy in ordinary conversation history won't do.
    request = next(
        r
        for r in [*earlier, *provider.requests]
        if any(
            "9173" in str(m.content)
            and (
                m.tool_call_id == "size"
                or ('"result"' in str(m.content) and "events" in str(m.content))
            )
            for m in r.messages
        )
    )
    assert "answer" not in scene._tool_results(request)
    # An answer held by the all-of wait is not new work, even for a completing turn.
    lease = await repo.acquire(a["conversation_id"], a["generation"])
    assert lease is not None
    try:
        for completing in (True, False):
            assert not await repo.has_pending_business_inputs(lease, a["id"], completing=completing)
    finally:
        await repo.release(lease)
    assert await WorkWaitRepository(repo).deliver_due(datetime.now(UTC).timestamp() + 900) == 1
    await _drain(app)
    assert (await repo.get(a["id"]))["state"] == "completed"
    assert (await repo.get(b["id"]))["state"] == "suspended"
    assert "另行处理" in scene._plain(provider.requests[-1])
    assert "要，B 先停，包多大" in scene._plain(provider.requests[-1])
    assert sorted(_replies(room)) == [question, "B 已暂停调度，调试包 9173 字节"]
    assert [t["id"] for t in room.tools].count("answer") == 1


@pytest.mark.parametrize("oversized", [False, True])
async def test_length_limit_counts_only_new_reply(room, oversized):
    """The original quotation stays visible, while oversized new input stays out."""
    provider = scene.ScriptedProvider(lambda _: "done")
    app = await room.start(provider, max_input_characters=24)

    async def feedback(*, event, message):
        return await room.bot.call_api(
            "send_group_msg",
            group_id=event.group_id,
            message=[{"type": message.type, "data": message.data}],
        )

    room.bot.send = feedback
    quote = "上一段的结尾" * 20
    first = _qq(1, 10001, quote)
    first.time -= 2
    assert await room.receive(first) == "group_observed"
    body = "继续" * (16 if oversized else 1)
    answer = _qq(2, 10001, body, at=True, quote=(1, 10001, quote))
    result = await room.receive(answer)
    assert room.events[2].reply_to_event_id == room.events[1].id
    admission = await app.processor.ordinary_admissions.get(room.events[2].id)
    if oversized:
        assert result == "input_too_long" and admission is None and not provider.requests
        assert "消息过长" in _replies(room)[-1]
    else:
        assert result == "chat" and admission is not None
        submitted = scene._plain(provider.requests[0])
        assert body in submitted and quote in submitted


@pytest.mark.parametrize("change", ["hidden", "edited", "live", "outside"])
async def test_deferred_quote_reads_original_event_at_preparation(
    database, room, monkeypatch, change
):
    provider = scene.ScriptedProvider(lambda _: "done")
    app = await room.start(provider, opened=True, max_input_characters=24)
    worker = app.autonomous_groups
    release = _hold_worker_window(worker, monkeypatch)
    original = "稿一未发布" * 14
    revised = "稿二已确认" * 14
    try:
        if change != "outside":
            first = _qq(1, 10001, original, photo=True)
            first.time -= 2
            assert await room.receive(first) == "ordinary_deferred"
        assert (
            await room.receive(_qq(2, 10002, "继续", quote=(1, 10001, original)))
            == "ordinary_deferred"
        )
        quote_id = room.events[2].reply_to_event_id
        assert quote_id == (None if change == "outside" else room.events[1].id)
        if change in {"hidden", "edited"}:
            async with database.immediate_session() as writer:
                changed = (
                    {"suppression_status": "duplicate", "utterance_fingerprint": "f" * 64}
                    if change == "hidden"
                    else {"content": revised}
                )
                await writer.execute(
                    update(ChatEventModel).where(ChatEventModel.id == quote_id).values(**changed)
                )
        assert not provider.requests
        key = next(iter(worker._states))
    finally:
        release.set()
    await asyncio.wait_for(_wait_for_worker(worker, key), 10)
    assert len(provider.requests) == 1
    assert await app.processor.ordinary_admissions.get(room.events[2].id)
    submitted = scene._plain(provider.requests[0])
    room.submitted_quote = {
        "trigger": room.events[2].id,
        "original": quote_id,
        "has_initial_text": original in submitted,
        "has_edited_text": revised in submitted,
        "has_attachment": '"source":"reply"' in submitted,
        "has_current_body": "继续" in submitted,
    }
    assert "继续" in submitted
    assert (original in submitted) == (change in {"live", "outside"})
    assert (revised in submitted) == (change == "edited")
    assert ('"source":"reply"' in submitted) == (change in {"live", "edited"})
    assert ("[回复的消息]" in submitted) == (change != "hidden")
