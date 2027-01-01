"""Real management and platform transports. See phase3-directory.md for the failure matrix."""

import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import event, text
from tests.integration.test_person_execution_receipts import invocation
from tests.support.manage_scene import GROUP, MEMBER, ManageScene
from tests.support.plugin_services import plugin_context
from tests.support.social_identity_cases import social_env

from yuki.conversation.canonical_db_models import (
    SpaceActiveRouteModel,
    SpaceBindingIngestRouteModel,
)
from yuki.gateway.providers.feishu import FeishuClient
from yuki.gateway.providers.telegram import TelegramClient
from yuki.identity.canonical_repository import (
    create_presence,
    create_space_binding,
    find_space_binding,
)
from yuki.identity.db_models import (
    AccountModel,
    CanonicalPersonModel,
    CanonicalSpaceModel,
    SpaceBindingModel,
)
from yuki.persistence.models import ChatEventModel
from yuki.social.models import SocialError
from yuki.time.formatting import stored_utc
from yuki_plugin_sdk.permissions import PluginPermission

pytestmark = pytest.mark.usefixtures("loopback_provider")


def report(name, **evidence):
    path = Path("test-results/group-directory") / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n")


async def domain(scene):
    # A real incoming chat updates the sender's observed nickname. Compare identities
    # for accounts and people, and the complete configuration for Spaces and routes.
    return [
        [
            {
                col.name: getattr(row, col.name)
                for col in model.__table__.columns
                if not col.name.endswith("_at")
                and (model not in (AccountModel, CanonicalPersonModel) or col.name == "id")
            }
            for row in await scene.rows(model)
        ]
        for model in (
            CanonicalSpaceModel,
            SpaceBindingModel,
            SpaceActiveRouteModel,
            SpaceBindingIngestRouteModel,
            AccountModel,
            CanonicalPersonModel,
        )
    ]


async def test_off_find_at_home_then_enable(database, tmp_path):
    async with ManageScene(database, tmp_path) as scene:
        now = datetime.now(UTC)
        async with database.immediate_session() as session:
            qq = await find_space_binding(session, str(GROUP))
            qq.display_name = "测试_小组"
            (await session.get(CanonicalSpaceModel, scene.space)).name = "群名称"
            other = await create_space_binding(
                session,
                platform="telegram",
                external_space_id=str(GROUP),
                name="测试_小组",
                enabled=True,
                autonomous_enabled=True,
                require_mention=True,
                now=now,
            )
            other.status = "disabled"
            unbound = str(uuid4())
            session.add(
                CanonicalSpaceModel(
                    id=unbound, name="未绑定", enabled=False, updated_at=now, created_at=now
                )
            )
        await scene.deliver(scene.event("/ai off", group=True))
        closed = await domain(scene)
        assert not next(r["enabled"] for r in closed[0] if r["id"] == scene.space)
        before = len(await scene.rows(ChatEventModel))
        await scene.deliver(scene.event("群关了", group=True))
        assert len(await scene.rows(ChatEventModel)) == before and not scene.chats
        local, number, by_id, none, lonely, literal, non_action = await scene.say(
            "查关闭群",
            [
                "group list 小组",
                f"group list {GROUP}",
                f"group list {scene.space}",
                "group list 200",
                "group list 未绑定",
                "group list %",
                "group list disable",
            ],
        )
        assert local["source"] == "local"
        # Other synthetic subjects also contain 2001 in their names.
        assert all(group in number["groups"] for group in local["groups"])
        assert scene.space not in [g["space_id"] for g in none["groups"]]
        assert not literal["groups"] and not non_action["groups"]
        assert len(local["groups"]) == 2
        (target,) = by_id["groups"]
        assert target["space_id"] == scene.space and not target["enabled"]
        assert target["revision"] == next(
            r["revision"] for r in closed[0] if r["id"] == scene.space
        )
        identities = {
            (b["platform"], b["external_space_id"], b["status"])
            for row in local["groups"]
            for b in row["bindings"]
        }
        assert identities == {("qq", str(GROUP), "active"), ("telegram", str(GROUP), "disabled")}
        assert lonely["groups"][0]["space_id"] == unbound and not lonely["groups"][0]["bindings"]
        assert closed == await domain(scene)
        (blocked,) = await scene.say("查其他群", ["group list"], user=MEMBER)
        assert blocked["error"] == "superuser_required"
        (public,) = await scene.say(
            "查联系人",
            [("find_contacts", {"type": "group", "platform": "qq", "account": str(GROUP)})],
        )
        assert not public["items"]
        (enabled,) = await scene.say("恢复刚才的群", [f"group {target['space_id']} enable"])
        assert scene.space in enabled["output"]
        again = json.loads(await scene.admin(f"group list {scene.space}"))["groups"][0]
        assert again["enabled"] and again["revision"] > target["revision"]
        restricted = await scene.admin("group list", group=True)
        assert "私聊" in restricted and unbound not in restricted
        command_rows = [r for r in await scene.receipts() if r.result_resource_id == scene.space]
        assert [row.status for row in command_rows] == ["succeeded", "succeeded"]
        assert not any(r.content == "群关了" for r in await scene.rows(ChatEventModel))
        report(
            "switch",
            states=[target["enabled"], again["enabled"]],
            revisions=[target["revision"], again["revision"]],
            statuses=[r.status for r in command_rows],
            bindings=sorted((p, s) for p, _, s in identities),
        )


@pytest.mark.parametrize("kind", ["space_id", "person_id"])
async def test_unknown_internal_target(database, tmp_path, kind):
    env = await social_env(database, tmp_path)
    with pytest.raises(SocialError, match="target_not_found"):
        await env.service.execute("find_contacts", {"target": {kind: str(uuid4())}}, env.context)
    report(kind, result="target_not_found")


async def connect(scene, client, platform):
    async with scene.database.immediate_session() as session:
        presence = await create_presence(
            session, platform=platform, external_account_id=client.self_id, now=datetime.now(UTC)
        )
    scene.app.gateway_registry.connect(client, provider_id=platform, presence_id=presence.id)
    return presence.id


@pytest.mark.parametrize("platform", ["feishu", "lark"])
async def test_platform_directory(database, tmp_path, monkeypatch, platform):
    actions = []
    pages = []

    def http(request):
        if request.url.path.endswith("/tenant_access_token/internal"):
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "secret", "expire": 7200}
            )
        assert request.url.path == "/open-apis/im/v1/chats" and request.method == "GET"
        token = request.url.params.get("page_token")
        pages.append(token)
        data = {
            "has_more": token is None,
            "items": [
                {
                    "chat_id": "a" if token is None else "b",
                    "name": "first" if token is None else "second",
                }
            ],
        }
        if token is None:
            data["page_token"] = "second-token"
        return httpx.Response(200, json={"code": 0, "data": data})

    async with (
        ManageScene(database, tmp_path) as scene,
        httpx.AsyncClient(transport=httpx.MockTransport(http)) as client,
    ):
        original = scene.bot.call_api

        async def native(action, **params):
            if action == "get_group_list":
                actions.append(action)
                return [
                    {"group_id": GROUP, "group_name": "one"},
                    {"group_id": 9001, "group_name": "unregistered"},
                ]
            return await original(action, **params)

        monkeypatch.setattr(scene.bot, "call_api", native)
        bot = FeishuClient("app", "secret", platform=platform, client=client)
        bot.self_id = "app:bot"
        feishu = await connect(scene, bot, platform)
        tg = TelegramClient("hidden", client=client)
        tg.self_id = "998"
        telegram = await connect(scene, tg, "telegram")
        before = await domain(scene)
        available = json.loads(await scene.admin("group live"))
        assert not actions and not pages
        providers = {r["presence_id"]: r for r in available["accounts"]}
        assert providers[scene.presence]["platform"] == "qq"
        assert providers[feishu]["platform"] == platform
        assert providers[telegram]["status"] == "unsupported"
        blocked = await scene.admin(f"group live {scene.presence}", user=MEMBER)
        assert "unregistered" not in blocked and not actions
        qq, fetched = await scene.say(
            "看看平台列表", [f"group live {scene.presence}", f"group live {feishu} second"]
        )
        assert qq["source"] == fetched["source"] == "platform"
        assert (
            qq["presence_id"] == scene.presence and qq["external_account_id"] == scene.bot.self_id
        )
        assert [r["external_space_id"] for r in qq["groups"]] == [str(GROUP), "9001"]
        known, unknown = qq["groups"]
        assert known["local"]["space_id"] == scene.space and unknown["local"] is None
        assert [g["external_space_id"] for g in fetched["groups"]] == ["b"]
        assert actions == ["get_group_list"] and pages == [None, "second-token"]
        assert "secret" not in json.dumps([qq, fetched])
        scene.app.gateway_registry.disconnect(bot)
        assert json.loads(await scene.admin(f"group live {feishu}"))["status"] == "disconnected"
        assert json.loads(await scene.admin(f"group live {telegram}"))["status"] == "unsupported"
        assert json.loads(await scene.admin(f"group live {uuid4()}"))["status"] == "not_found"

        async def refused(action, **params):
            if action == "get_group_list":
                raise RuntimeError("secret")
            return await original(action, **params)

        monkeypatch.setattr(scene.bot, "call_api", refused)
        error = json.loads(await scene.admin(f"group live {scene.presence}"))
        assert error["status"] == "unavailable" and "secret" not in json.dumps(error)
        assert before == await domain(scene)
        report(
            platform,
            actions=actions,
            page_count=len(pages),
            found=len(fetched["groups"]),
            local=[g["local"] is not None for g in qq["groups"]],
            unchanged=True,
            failure=error["status"],
        )


async def plugin_switch(scene):
    await scene.admin("group list")
    source = next(row for row in await scene.rows(ChatEventModel) if row.direction == "inbound")
    host = plugin_context(
        scene.database,
        plugin_id="fixture.switch",
        approved_permissions=(PluginPermission.GROUP_SETTINGS_WRITE,),
    )
    original = await invocation(scene.database, host.plugin_id, source, platform="qq")
    try:
        with host.bind(original):
            await host.groups.set_setting(scene.space, "enabled", False)
            closed = datetime.now(UTC)
            await host.groups.set_setting(scene.space, "enabled", True)
    finally:
        await host.close_host_resources()
    return closed, source.id


async def test_plugin_audit_rollback(database, tmp_path):
    from sqlalchemy.exc import IntegrityError

    async with ManageScene(database, tmp_path) as scene:
        async with database.immediate_session() as writer:
            await writer.execute(
                text("""
                CREATE TRIGGER abort_switch BEFORE INSERT ON admin_operation_events
                WHEN NEW.operation = 'group.set.enabled'
                BEGIN SELECT RAISE(ABORT, 'audit refused'); END
            """)
            )
        before = await domain(scene)
        with pytest.raises(IntegrityError, match="audit refused"):
            await plugin_switch(scene)
        assert before == await domain(scene)
        report("plugin-rollback", committed=False)


@pytest.mark.parametrize("reopen", ["private", "native", "plugin"])
async def test_catchup_respects_closed_period(database, tmp_path, monkeypatch, reopen):
    async with ManageScene(database, tmp_path) as scene:
        before = datetime.now(UTC)
        if reopen == "plugin":
            closed, source_id = await plugin_switch(scene)
        else:
            await scene.deliver(scene.event("/ai off", group=True))
            closed = datetime.now(UTC)
            if reopen == "private":
                await scene.admin(f"group {scene.space} enable")
            else:
                await scene.deliver(scene.event("/ai on", group=True))
        after = datetime.now(UTC)
        await scene.admin(f"group {scene.space} enable")
        timeline = {"before-close": before, "while-closed": closed, "after-open": after}
        original = scene.bot.call_api

        async def history(action, **params):
            if action == "get_group_msg_history" and params["group_id"] == GROUP:
                return [
                    {
                        "time": stamp.timestamp(),
                        "user_id": MEMBER,
                        "message_id": 7000 + i,
                        "group_id": GROUP,
                        "message": label,
                        "sender": {"user_id": MEMBER},
                    }
                    for i, (label, stamp) in enumerate(timeline.items())
                ]
            if action in ("get_group_msg_history", "get_friend_msg_history"):
                return []
            return await original(action, **params)

        monkeypatch.setattr(scene.bot, "call_api", history)
        monkeypatch.setattr(scene.app.onebot_monitor, "disconnected_at", lambda _: before)
        plans = []

        def capture(connection, cursor, statement, parameters, context, executemany):
            if "admin_operation_events" in statement and statement.startswith("SELECT"):
                plans.append((statement, parameters))

        event.listen(database.engine.sync_engine, "before_cursor_execute", capture)
        try:
            result = await scene.app.onebot_catchup.run_for_connection(
                scene.bot, presence_id=scene.presence
            )
        finally:
            event.remove(database.engine.sync_engine, "before_cursor_execute", capture)
        details = []
        async with database.engine.connect() as conn:
            for statement, parameters in plans:
                sql = await conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)
                details.extend(r.detail for r in sql)

        received = [
            row.content for row in await scene.rows(ChatEventModel) if row.content in timeline
        ]
        report(
            "catchup-" + reopen,
            received=received,
            filtered=result.messages_skipped_filtered,
            plans=details,
        )
        assert result.messages_fetched == 3 and not result.target_errors
        assert received == ["before-close", "after-open"]
        assert result.messages_skipped_filtered == 1

        assert any("ix_admin_operation_events_target_created" in plan for plan in details)
        assert not any("SCAN admin_operation_events" in plan for plan in details)
        if reopen == "plugin":
            audits = [r for r in await scene.audits() if r.operation == "group.set.enabled"]
            assert len(audits) == 2
            facts = [json.loads(row.after_json) for row in audits]
            assert [row["status"] for row in facts] == ["disabled", "enabled"]
            assert all(
                row.target_id == scene.space and row.actor_principal_id == scene.owner
                for row in audits
            )
            assert all(
                row["source_event_id"] == source_id and row["plugin_id"] == "fixture.switch"
                for row in facts
            )


async def test_onebot_seconds_crossing_switches(database, tmp_path, monkeypatch):
    async with ManageScene(database, tmp_path) as scene:
        await scene.deliver(scene.event("/ai off", group=True))
        await scene.deliver(scene.event("/ai on", group=True))
        changes = [r for r in await scene.audits() if r.target_id == scene.space and r.success]
        assert [row.target_type for row in changes] == ["group", "space"]
        stop, start = (int(stored_utc(row.created_at).timestamp()) for row in changes)
        stamps = {
            "previous-second": stop - 1,
            "close-second": stop,
            "open-second": start,
            "following-second": start + 1,
            "invalid": 10**30,
        }
        original = scene.bot.call_api

        async def history(action, **params):
            if action == "get_group_msg_history" and params["group_id"] == GROUP:
                return [
                    {
                        "time": stamp,
                        "user_id": MEMBER,
                        "message_id": 8100 + i,
                        "group_id": GROUP,
                        "message": label,
                    }
                    for i, (label, stamp) in enumerate(stamps.items())
                ]
            if action in ("get_group_msg_history", "get_friend_msg_history"):
                return []
            return await original(action, **params)

        monkeypatch.setattr(scene.bot, "call_api", history)
        monkeypatch.setattr(
            scene.app.onebot_monitor,
            "disconnected_at",
            lambda _: datetime.fromtimestamp(stop - 1, UTC),
        )
        result = await scene.app.onebot_catchup.run_for_connection(
            scene.bot, presence_id=scene.presence
        )
        received = [
            row.content for row in await scene.rows(ChatEventModel) if row.content in stamps
        ]
        report("whole-seconds", received=received, filtered=result.messages_skipped_filtered)
        # An enable at the exact start of a new second covers that whole second.
        first_instant = changes[-1].created_at.microsecond == 0 and start > stop
        expected = ["previous-second", "following-second"]
        if first_instant:
            expected.insert(1, "open-second")
        assert received == expected
        assert (
            result.messages_skipped_filtered == len(stamps) - len(expected)
            and not result.target_errors
        )


async def test_group_directory_partial_names_and_missing_ids(database, tmp_path, monkeypatch):
    async with ManageScene(database, tmp_path) as scene:
        original = scene.bot.call_api
        pages = iter(
            (
                [],
                [{"group_id": GROUP, "group_name": None}],
                [{"group_id": None, "group_name": "non-addressable"}],
            )
        )

        async def history(action, **params):
            if action == "get_group_list":
                return next(pages)
            return await original(action, **params)

        monkeypatch.setattr(scene.bot, "call_api", history)
        command = f"group live {scene.presence}"
        empty = json.loads(await scene.admin(command))
        partial = json.loads(await scene.admin(f"{command} {GROUP}"))
        invalid = json.loads(await scene.admin(command))
        assert empty["status"] == "available" and not empty["groups"]
        assert partial["groups"][0]["name"] is None
        assert partial["groups"][0]["local"]["space_id"] == scene.space
        assert invalid["status"] == "unavailable" and "groups" not in invalid
        report(
            "provider-shape",
            empty=True,
            label=partial["groups"][0]["name"],
            malformed=invalid["status"],
        )
