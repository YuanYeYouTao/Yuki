"""M14: after switching, a missing main model is immediately reported through Watchdog.

Failures: no report between periodic checks, report sent to the requester in place of
the administrator, repeated alert for the same outage, or marking a tool call delivered
without the platform receipt. Exercise real private turns, loopback HTTP and OneBot.
"""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

from tests.support.manage_scene import MEMBER, OWNER, ManageScene, tool_calls
from tests.support.one_api_vendor import chat_answer, refusal


def save(result, name="notice"):
    output = Path(f"test-results/yuki-fallback-{name}.json")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, indent=2))


def _missing_model(_body):
    return 404, {"error": {"code": "model_not_found"}}


async def test_404_message_alone_does_not_trigger_a_fallback_notice(database, tmp_path):
    from yuki.model_runtime.health import model_fallback_facts

    async with ManageScene(database, tmp_path, names=("main", "second")) as scene:
        await scene.admin("model use second")
        scene.models["second-model"] = lambda _: refusal(404, "Model not found")
        await scene.say("你好")
        await scene.app.model_invocations.writer.drain()
        attempted = [body["model"] for body in scene.chats]
        assert attempted == ["second-model"]
        assert scene.transcript[-1]["handled"] == "llm_failure"
        assert not scene.app.watchdog.check_requested.is_set()
        facts = await model_fallback_facts(scene.app.models, scene.app.model_invocations)
        assert facts["model_fallback:chat_agent"]["healthy"] is None
        save({"attempted": attempted, "facts": facts}, "uncoded")


async def test_delayed_fallback_receipt_wakes_watchdog_only_after_commit(
    database, tmp_path, monkeypatch
):
    """An early wake sees the previous head. A blocked writer must not block the reply."""
    from yuki.model_runtime.health import model_fallback_facts

    async with ManageScene(database, tmp_path, names=("main", "second")) as scene:
        await scene.admin("model use second")
        scene.models["second-model"] = _missing_model
        store = scene.app.model_invocations
        prepare = store._prepare_write
        arrived, release = asyncio.Event(), asyncio.Event()

        async def delayed(frozen, *args, **kwargs):
            row = dict(frozen)
            if row["success"] and row["profile_id"] == "main" and row["route_head_id"] == "second":
                arrived.set()
                await release.wait()
            return await prepare(frozen, *args, **kwargs)

        monkeypatch.setattr(store, "_prepare_write", delayed)
        wake = scene.app.watchdog.check_requested
        try:
            async with asyncio.timeout(6):
                await scene.say("你好")
                assert scene.transcript[-1]["handled"] == "chat"
                await arrived.wait()
                assert not wake.is_set()
        finally:
            release.set()
        async with asyncio.timeout(6):
            await wake.wait()
        facts = await model_fallback_facts(scene.app.models, store)
        assert facts["model_fallback:chat_agent"]["state"] == "main"
        save({"replied_before_commit": True, "at_wake": facts}, "delayed")


async def test_missing_head_wakes_owner_notice(database, tmp_path):
    async with ManageScene(
        database,
        tmp_path,
        names=("main", "second"),
        overrides={
            "watchdog_check_interval_seconds": 300,
            "watchdog_notify_min_interval_seconds": 0,
        },
    ) as scene:
        await scene.admin("model use second")
        await scene.say("确认模型正常工作")
        await scene.app.model_invocations.writer.drain()
        watchdog = scene.app.watchdog
        # ManageScene only starts the diagnostic writer and the model runtime. Exclude
        # unrelated alarms about loops that do not exist in this isolated instance.
        watchdog._loops = AsyncMock(return_value={})
        await watchdog.start()
        try:
            async with asyncio.timeout(6):
                while watchdog.status()["last_check_at"] is None:  # noqa: ASYNC110
                    await asyncio.sleep(0.03)
            await watchdog.drain()
            delivered = "原来的模型已经接手了"
            notices = []

            def fallback(body):
                if "component:model_fallback:chat_agent:main" in json.dumps(body):
                    if not notices:
                        notices.append("report")
                        return tool_calls(("send", {"text": delivered}), prefix="fallback-notice")
                return chat_answer("好了")

            scene.models["second-model"] = _missing_model
            scene.models["main-model"] = fallback
            await scene.say("现在请回答", user=MEMBER)
            async with asyncio.timeout(6):
                while not notices:  # noqa: ASYNC110
                    await asyncio.sleep(0.03)
            outcomes = await watchdog.drain()
            recipients = [
                str(args.get("user_id"))
                for method, args in scene.bot.calls
                if method == "send_private_msg" and delivered in str(args)
            ]
            assert recipients == [str(OWNER)], (outcomes, recipients)
            await watchdog.tick()
            assert not await watchdog.drain()
            save({"notice": outcomes, "owner_received": True, "repeat": False})
        finally:
            await watchdog.close()


async def test_prior_main_success_is_not_a_fallback_alert(database, tmp_path):
    """M14. Old requests keep their own head after switching. Never blame the new head."""
    from yuki.model_runtime.health import model_fallback_facts

    async with ManageScene(database, tmp_path, names=("main", "second")) as scene:
        await scene.say("切换前的聊天")
        await scene.app.model_invocations.writer.drain()
        await scene.admin("model use second")
        facts = await model_fallback_facts(scene.app.models, scene.app.model_invocations)
        assert facts["model_fallback:chat_agent"]["healthy"] is None
        await scene.say("切换后")
        await scene.app.model_invocations.writer.drain()
        current = await model_fallback_facts(scene.app.models, scene.app.model_invocations)
        assert current["model_fallback:chat_agent"]["healthy"] is True
        save({"before": facts, "after": current}, "head")
