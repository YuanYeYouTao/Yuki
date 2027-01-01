"""Isolated cutover of QQ ingress and active work. See phase1-handover.md.

Catch-up must keep a slow unrelated group or private history off the path
of a ready peer, wait for group routing where needed, keep local history
order and dedup late delivery. A restart with an operation in flight must
neither buy the original response again nor replay or forget the operation.
"""

import asyncio
import json
import sqlite3
import time
from contextlib import closing
from datetime import UTC
from pathlib import Path

import pytest
from nonebot.adapters.onebot.v11 import ActionFailed, PrivateMessageEvent
from sqlalchemy import select, update
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration import test_main_connection_lifespan as lifecycle
from tests.integration import test_work_foreground_e2e as foreground
from tests.integration.test_work_contract_cutover_e2e import upgrade
from tests.unit.test_history_dispatch_ownership import retry_due_now

from yuki import main
from yuki.adapters.onebot.catchup import OneBotReconnectCatchup
from yuki.adapters.onebot.lifecycle import OneBotConnectionMonitor
from yuki.adapters.onebot.normalizer import normalize_event
from yuki.adapters.onebot.sender import OneBotSender
from yuki.conversation.ordinary_admission_db_models import OrdinaryTurnAdmissionModel
from yuki.identity.db_models import PresenceModel
from yuki.persistence.database import Database
from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_schema_v1 import effects, scope, work
from yuki.services.main_agent_backend import MainAgentBackend


@pytest.fixture
def trace(request):
    facts = {}
    yield facts
    folder = Path("test-results/onebot-handover")
    folder.mkdir(exist_ok=True, parents=True)
    (folder / f"{request.node.name}.json").write_text(json.dumps(facts, indent=2) + "\n")


def incoming(number, stamp, text, *, image=False, peer=10001):
    parts = [{"type": "text", "data": {"text": text}}]
    if image:
        parts.append({"type": "image", "data": {"file": "fixture.jpg"}})
    return {
        "time": stamp,
        "self_id": 80001,
        "post_type": "message",
        "message_type": "private",
        "sub_type": "friend",
        "message_id": number,
        "user_id": peer,
        "message": parts,
        "raw_message": text,
        "font": 0,
        "sender": {"user_id": peer},
    }


@pytest.mark.parametrize("block", ["probe", "history", "peer", "status", "disabled"])
async def test_resume_private_during_unrelated_io(database, tmp_path, monkeypatch, trace, block):
    def reply(request):
        if len(provider.entered) > 2:
            return scene._call("send", {"text": "ok", "end_turn": True}, "answer")
        return "prior turn"

    provider = scene.ScriptedProvider(reply)
    env, harness, _, _ = await scene._private_scene(database, tmp_path, provider)
    await harness.processor.handle(scene._private(env, "before", "warm"), MemorySender())
    peer = incoming(404, int(time.time()), "other", peer=10002)
    prior = PrivateMessageEvent.model_validate(peer)
    await harness.processor.handle(normalize_event(prior), OneBotSender(env.bot, prior))
    driver, app, settings = lifecycle.stack(database, monkeypatch)
    main.bootstrap(settings)
    bot = env.bot
    catchup = app.onebot_catchup
    catchup._processor_provider = lambda: harness.processor
    hold, release, recovered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    timeline = trace["timeline"] = []
    base = int(time.time()) - 3

    def mark(label):
        timeline.append([label, round(time.time() - base, 6)])

    text = incoming(401, base, "during-stop")
    media = incoming(402, base + 1, "before-reconnect", image=True)
    current = incoming(403, base + 2, "live")
    history = [current, media, text]
    original = bot.call_api
    route = app.route_monitor.on_connection_change

    async def pause():
        hold.set()
        await release.wait()

    async def reconcile():
        if block == "status":
            # QQ comes back online on the very same socket during reconciliation.
            app.onebot_monitor.record_bot_status(bot, online=False)
            app.onebot_monitor.record_bot_status(bot, online=True)
            await pause()
        if block == "probe":
            await pause()
        result = await route()
        if block == "disabled":
            await pause()
        mark("routes_settled")
        return result

    async def rpc(name, **params):
        if name == "get_group_msg_history":
            mark("group_history")
            if block == "history":
                await pause()
            return []
        if name == "get_friend_msg_history":
            if params["user_id"] == 10002:
                mark("other_history")
                if block == "peer":
                    await pause()
                return []
            mark("private_history")
            if block == "peer":
                # Both peers must be able to issue their independent reads.
                await hold.wait()
            return history
        if name == "send_private_msg":
            mark("send")
        return await original(name, **params)

    tasks = []
    schedule = catchup.schedule

    def scheduled(*args, **kwargs):
        task = schedule(*args, **kwargs)
        tasks.append(task)
        return task

    handle = harness.processor.handle

    committed = []

    def record(row):
        mark(f"commit-{row.event.id}")
        if row.created:
            committed.append(row.event.id)

    async def observe(message, sender):
        result = await handle(message, sender, on_committed=record)
        if len(committed) == 3:
            recovered.set()
        return result

    monkeypatch.setattr(harness.processor, "handle", observe)
    monkeypatch.setattr(bot, "call_api", rpc)
    monkeypatch.setattr(catchup, "schedule", scheduled)
    monkeypatch.setattr(app.onebot_monitor, "on_recovered", scheduled)
    monkeypatch.setattr(app.route_monitor, "on_connection_change", reconcile)
    async with driver.server_app.router.lifespan_context(driver.server_app):
        app.gateway_registry.connect(bot, provider_id="snowluma")
        app.onebot_monitor.on_connect(bot)
        (hook,) = driver._bot_connection_hook
        mark("connected")
        event = PrivateMessageEvent.model_validate(current)
        await observe(normalize_event(event), OneBotSender(bot, event))
        connect = asyncio.create_task(hook.call(bot))
        try:
            await asyncio.wait_for(hold.wait(), 5)
            await asyncio.wait_for(recovered.wait(), 3)
            if block == "disabled":
                async with database.immediate_session() as writer:
                    (await writer.get(PresenceModel, env.presence)).enabled = False
        finally:
            mark("unblock")
            hold.set()
            release.set()
            await connect
            await asyncio.gather(*tasks[:-1], return_exceptions=True)
            report = await tasks[-1]
        if block == "disabled":
            assert "group_history" not in [label for label, _ in timeline]
            return
        duplicate = PrivateMessageEvent.model_validate(text)
        replay = await observe(normalize_event(duplicate), OneBotSender(bot, duplicate))
        async with database.read_session() as reader:
            rows = (
                await reader.execute(
                    select(ChatEventModel, OrdinaryTurnAdmissionModel)
                    .join(
                        OrdinaryTurnAdmissionModel,
                        OrdinaryTurnAdmissionModel.event_id == ChatEventModel.id,
                    )
                    .where(ChatEventModel.id.in_(committed))
                    .order_by(ChatEventModel.id)
                )
            ).all()
        trace["events"] = [
            {
                "id": row.id,
                "occurred": row.occurred_at.replace(tzinfo=UTC).timestamp() - base,
                "observed": row.observed_at.replace(tzinfo=UTC).timestamp() - base,
                "admitted": admission.created - base,
                "media": "image" in row.segments_json,
            }
            for row, admission in rows
        ]
        app.gateway_registry.disconnect(bot)
        assert report.messages_replayed == 2 and replay.reason == "duplicate_delivery"
        assert [(x["occurred"], x["media"]) for x in trace["events"]] == [
            (2, False),
            (0, False),
            (1, True),
        ]
        labels = [label for label, _ in timeline]
        assert labels.index("routes_settled") < labels.index("group_history")
        assert len(scene._private_sends(env)) == 3


@pytest.mark.parametrize("cut", ["normal", "crash", "rollback"])
async def test_inflight_operation_preserved_at_cutover(database, tmp_path, monkeypatch, trace, cut):
    provider = scene.ScriptedProvider(
        lambda _: (
            scene._call("read_chat", {"limit": 1}, "inflight")
            if len(provider.entered) == 1
            else "finished"
        )
    )
    env, harness, chat, settings = await scene._private_scene(database, tmp_path, provider)
    if cut == "rollback":
        with monkeypatch.context() as edits:
            upgrade(chat, edits)
    dispatched = asyncio.Event()
    operations = []
    execute = MainAgentBackend.execute_call

    async def blocked(self, invocation):
        operations.append(invocation.identity.operation_id)
        if len(operations) == 1:
            dispatched.set()
            await asyncio.Event().wait()
        return await execute(self, invocation)

    monkeypatch.setattr(MainAgentBackend, "execute_call", blocked)
    trace["sample_active"] = chat.runtime.executions.active_count
    start = time.time()
    task = asyncio.create_task(
        harness.processor.handle(scene._private(env, "after idle check", "a"), MemorySender())
    )
    url = database.url
    try:
        await asyncio.wait_for(dispatched.wait(), 5)
        trace["dispatched"] = time.time() - start
        (prior,) = await scene._rows(database, work)
        if cut == "crash":
            # Take the durable image while the process still owns the lease.
            # Reopen this image without any of the original task's cleanup.
            snapshot = tmp_path / "crash.db"
            with (
                closing(sqlite3.connect(settings.sqlite_path)) as source,
                closing(sqlite3.connect(snapshot)) as target,
            ):
                source.backup(target)
            url = f"sqlite+aiosqlite:///{snapshot}"
    finally:
        await asyncio.wait_for(chat.runtime.close(), 5)
        await asyncio.gather(task, return_exceptions=True)
        await database.close()
    reopened = Database(url)
    try:
        new, router = foreground._reopen(reopened, settings, provider, env)
        if cut == "rollback":
            assert new.processor._chat.runtime.contract.revision != chat.runtime.contract.revision
        if cut == "crash":
            async with reopened.immediate_session() as writer:
                await writer.execute(update(scope).values(lease_until=0))
            await foreground._drain(reopened, new, router)
        await retry_due_now(reopened)
        trace["reopened"] = time.time() - start
        await foreground._drain(reopened, new, router)
        trace["recovered"] = time.time() - start
        (after,) = await scene._rows(reopened, work)
        (budget,) = await scene._rows(reopened, budgets)
        (effect,) = await scene._rows(reopened, effects)
        trace.update(
            original_work=prior["id"] == after["id"] == budget["root_id"],
            same_operation=operations == [effect["effect_key"]],
            models=budget["models"],
            tools=budget["tools"],
            state=after["state"],
            unknown="execution_outcome_unknown" in scene._plain(provider.entered[-1]),
        )
        assert trace["sample_active"] == 0 and trace["original_work"] and trace["same_operation"]
        assert after["state"] == "completed"
        assert len(provider.entered) == after["model_requests"] == budget["models"] == 2
        assert trace["unknown"] and after["tool_calls"] == budget["tools"] == 1
    finally:
        await reopened.close()


def recovery_stack(database, env, harness, settings):
    monitor = OneBotConnectionMonitor(env.registry)
    monitor.on_connect(env.bot)
    catchup = OneBotReconnectCatchup(
        database=database,
        settings=settings,
        registry=env.registry,
        monitor=monitor,
        processor_provider=lambda: harness.processor,
    )
    return monitor, catchup


async def test_failed_peer_history_keeps_gap_without_blocking_others(
    database, tmp_path, trace, caplog
):
    """Failed reads must neither advance the window nor block or replay a ready peer."""
    blocked = {10002, 1003}
    provider = scene.ScriptedProvider(
        lambda _: scene._call("send", {"text": "received", "end_turn": True}, "reply")
    )
    env, harness, _, settings = await scene._private_scene(database, tmp_path, provider)
    bot = env.bot
    now = int(time.time())
    for number, peer in enumerate(sorted(blocked), start=600):
        raw = PrivateMessageEvent.model_validate(incoming(number, now, "prior", peer=peer))
        await harness.processor.handle(normalize_event(raw), OneBotSender(bot, raw))
    await harness.processor.handle(scene._private(env, "prior", "warm"), MemorySender())
    prior_models, prior_sends = len(provider.entered), len(scene._private_sends(env))
    monitor, catchup = recovery_stack(database, env, harness, settings)
    original = bot.call_api
    entered, release, answered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    pending = set(blocked)
    history = [incoming(700, now, "first gap")]
    missed = incoming(701, now, "unreadable", peer=10002)

    async def rpc(name, **params):
        if name == "get_friend_msg_history":
            peer = params["user_id"]
            if peer in blocked:
                pending.discard(peer)
                if not pending:
                    entered.set()
                await release.wait()
                if peer == 1003:
                    return {"messages": "unreadable-private-page"}
                raise ActionFailed(status="failed", retcode=100, wording="private-platform-error")
            if peer == history[0]["user_id"]:
                await entered.wait()
                return list(history)
            return [missed] if peer == missed["user_id"] else {"data": {"messages": []}}
        result = await original(name, **params)
        if name == "send_private_msg":
            answered.set()
        return result

    bot.call_api = rpc
    tasks = []
    monitor.on_recovered = lambda handle: tasks.append(catchup.schedule(handle))

    def reconnect():
        monitor.record_bot_status(bot, online=False)
        monitor.record_bot_status(bot, online=True)
        return tasks[-1]

    reports = []
    try:
        async with asyncio.timeout(20):
            first = reconnect()
            gap = monitor.disconnected_at(bot.self_id)
            assert gap is not None
            await answered.wait()
            trace["answered_while_blocked"] = not first.done() and not release.is_set()
            release.set()
            reports.append(await first)
            assert monitor.disconnected_at(bot.self_id) == gap
            history.append(incoming(702, int(time.time()), "second gap"))
            reports.append(await reconnect())
            trace["original_gap_retained"] = monitor.disconnected_at(bot.self_id) == gap
            blocked.clear()
            reports.append(await reconnect())
            trace["released_on_success"] = monitor.disconnected_at(bot.self_id) is None
            reports.append(await reconnect())
    finally:
        release.set()
        await catchup.close()
    trace.update(
        errors=[r.target_errors for r in reports],
        replays=[r.messages_replayed for r in reports],
        duplicates=[r.messages_skipped_duplicate for r in reports],
        models=len(provider.entered) - prior_models,
        replies=len(scene._private_sends(env)) - prior_sends,
    )
    failures = [r.getMessage() for r in caplog.records if "onebot_catchup_fetch_failed" in r.msg]
    assert len(failures) == 4
    assert all(
        "private-platform-error" not in line
        and "unreadable-private-page" not in line
        and "target=10002" not in line
        and "target=1003" not in line
        for line in failures
    )
    trace["rejected"] = sum("retcode=100" in line for line in failures)
    trace["malformed"] = sum("invalid_history" in line for line in failures)
    assert trace["rejected"] == trace["malformed"] == 2
    assert trace["answered_while_blocked"]
    assert trace["original_gap_retained"] and trace["released_on_success"]
    assert trace["errors"] == [2, 2, 0, 0]
    assert trace["replays"] == [1, 1, 1, 0]
    assert trace["duplicates"] == [0, 1, 2, 3]
    assert trace["models"] == trace["replies"] == 3


@pytest.mark.parametrize("edge", ["online", "replace"])
async def test_recovery_overlap(database, tmp_path, trace, edge):
    """An online edge must not strand an admitted turn or detach a retiring socket."""
    from tests.support.social_identity_cases import Bot

    def reply(_):
        if len(provider.entered) == 1:
            return "warm"
        return scene._call("send", {"text": "received", "end_turn": True}, "reply")

    provider = scene.ScriptedProvider(reply, pauses={2} if edge == "online" else set())
    env, harness, _, settings = await scene._private_scene(database, tmp_path, provider)
    await harness.processor.handle(scene._private(env, "prior", "warm"), MemorySender())
    bot = env.bot
    monitor, catchup = recovery_stack(database, env, harness, settings)
    now = int(time.time())
    first = incoming(501, now - 2, "first")
    second = incoming(502, now - 1, "next")
    history = [first]
    entered, cleaning = asyncio.Event(), asyncio.Event()
    release = asyncio.Event()
    original = bot.call_api

    async def rpc(name, **kwargs):
        if name == "get_friend_msg_history":
            if edge == "online":
                return list(history)
            # Hold a real SQLite reader through asynchronous cleanup on retirement.
            async with database.read_session() as reader:
                await reader.scalar(select(ChatEventModel.id))
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    cleaning.set()
                    await release.wait()
            return []
        if name == "get_group_msg_history":
            return []
        return await original(name, **kwargs)

    bot.call_api = rpc
    gate = asyncio.Event()
    initial = catchup.schedule(bot, routes_settled=gate)
    assert initial is not None
    async with asyncio.timeout(20):
        if edge == "online":
            await provider.wait(2)
            history.append(second)
            updates = []
            monitor.on_recovered = lambda handle: updates.append(catchup.schedule(handle))
            monitor.record_bot_status(bot, online=False)
            monitor.record_bot_status(bot, online=True)
            monitor.record_heartbeat(bot, status={"online": True, "good": True})
            async with database.read_session() as reader:
                route = await reader.scalar(
                    select(OrdinaryTurnAdmissionModel.route)
                    .join(ChatEventModel, ChatEventModel.id == OrdinaryTurnAdmissionModel.event_id)
                    .where(ChatEventModel.native_message_id == "501")
                )
            gate.set()
            provider.release[2].set()
            await asyncio.gather(initial, *updates, return_exceptions=True)
            await catchup.close()
            trace.update(
                route=route,
                status_events=len(updates),
                cancelled=initial.cancelled(),
                replies=len(scene._private_sends(env)),
                observed=[
                    scene._plain(request).splitlines()[-1] for request in provider.entered[1:]
                ],
            )
            assert route == "ordinary" and len(updates) == 1
            assert not initial.cancelled()
            assert trace["replies"] == 2
            assert len(provider.entered) == len(provider.requests) == 3
            assert "next" in scene._plain(provider.entered[-1])
            return

        await entered.wait()
        monitor.on_disconnect(bot)
        env.registry.disconnect(bot)
        catchup.cancel_for_presence(env.presence, bot=bot)
        await cleaning.wait()
        try:
            newer = Bot(bot.self_id)
            env.registry.connect(newer, provider_id="snowluma", presence_id=env.presence)
            monitor.on_connect(newer)
            later = catchup.schedule(newer)
            assert later is not None
            catchup.cancel_for_presence(env.presence, bot=bot)
            await later

            async def close():
                await catchup.close()
                trace["old_done_at_close"] = initial.done()

            closing = asyncio.create_task(close())
            async with database.read_session() as reader:
                await reader.scalar(select(ChatEventModel.id))
            trace.update(cancels=initial.cancelling(), closing_done=closing.done())
        finally:
            release.set()
            await asyncio.gather(initial, return_exceptions=True)
        await closing
        assert trace["cancels"] == 1 and not trace["closing_done"]
        assert trace["old_done_at_close"]
