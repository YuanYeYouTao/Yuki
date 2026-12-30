"""Live conversation settings across real QQ admission, yuki tools and durable state.

Failure cases: a changed input limit still admits long messages, quiet group posts
remain saved after observation is turned off, direct requests get dropped, SELF
remains available (or its tool declaration changes), disabled catchup still runs,
an old effect timeout is used and the maintenance worker sleeps on its old timer.

Run pytest -q tests/integration/test_inbound_live_settings_e2e.py. The result is
test-results/inbound-live-settings-e2e.json.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from nonebot.adapters.onebot.v11 import Message
from sqlalchemy import select
from tests.support.manage_scene import ManageScene

from yuki.conversation.canonical_db_models import ConversationLegacyAliasModel
from yuki.persistence.models import ChatEventModel, ToolArtifactModel

pytestmark = pytest.mark.usefixtures("loopback_provider")
ARTIFACT = Path("test-results/inbound-live-settings-e2e.json")
RESULTS = {}


@pytest.fixture(scope="module", autouse=True)
def artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(json.dumps(RESULTS, indent=2, sort_keys=True) + "\n", encoding="utf-8")


async def test_ordinary_messages_and_self_tool_contract(database, tmp_path):
    async with ManageScene(database, tmp_path) as scene:
        await scene.say("调整消息长度", ["config set conversation.max_input_characters 50"])
        content = "问" * 51
        result = await scene.deliver(scene.event(content))
        assert result.reason == "input_too_long"
        await scene.admin("config unset conversation.max_input_characters")
        assert (await scene.deliver(scene.event(content))).reason != "input_too_long"

        async def observed(text):
            raw = scene.event(text, group=True)
            raw.message = raw.original_message = Message(text)
            raw.raw_message = text
            raw.to_me = False
            await scene.deliver(raw)
            async with database.read_session() as reader:
                return (
                    await reader.scalar(
                        select(ChatEventModel.id).where(ChatEventModel.content == text)
                    )
                    is not None
                )

        assert await observed("一条未点名的群消息")
        await scene.admin("config set conversation.observe_enabled_groups false")
        assert not await observed("另一条未点名的群消息")
        before = len(scene.chats)
        await scene.say("问好", group=True)
        assert len(scene.chats) > before
        RESULTS["admission"] = {"long": result.reason, "untagged_saved": False, "direct": True}


async def test_self_memory_switch_keeps_the_same_tools(database, tmp_path):
    async with ManageScene(database, tmp_path) as scene:
        lookup = ("search_memory", {"query": "昨天", "target": {"self": True}})
        disabled = await scene.say(
            "暂时关闭自我记忆", ["config set memory.self_enabled false"], [lookup]
        )
        assert disabled[-1].get("error") == "self_memory_unavailable"
        assert not (await scene.app.runtime_config.snapshot()).memory.self_enabled
        declarations = scene.chats[-1]["tools"]
        enabled = await scene.say("恢复自我记忆", ["config unset memory.self_enabled"], [lookup])
        assert enabled[-1].get("error") is None
        assert (await scene.app.runtime_config.snapshot()).memory.self_enabled
        assert declarations == scene.chats[-1]["tools"]
        RESULTS["self"] = {"off": disabled[-1]["error"], "restored": True, "same_tools": True}


async def test_next_qq_reconnect_and_effect_gate_wait(database, tmp_path):
    async with ManageScene(database, tmp_path) as scene:
        catchup = scene.app.onebot_catchup
        await scene.admin("config set conversation.onebot_reconnect_catchup_max_age_seconds 0")
        try:
            assert catchup.schedule(scene.bot) is None
            await scene.admin("config unset conversation.onebot_reconnect_catchup_max_age_seconds")
            assert catchup.schedule(scene.bot) is not None
        finally:
            await catchup.close()
        await scene.admin("config set conversation.effect_gate_timeout_seconds 0.05")
        async with database.read_session() as reader:
            key = await reader.scalar(
                select(ConversationLegacyAliasModel.scope_key)
                .join(
                    ChatEventModel,
                    ChatEventModel.canonical_conversation_id
                    == ConversationLegacyAliasModel.conversation_id,
                )
                .where(ConversationLegacyAliasModel.is_primary == 1)
            )
        assert key
        async with scene.app.conversation_effect_gate.hold(key, timeout_seconds=1):
            result = await asyncio.wait_for(scene.deliver(scene.event("/ai new")), timeout=3)
        assert result.reason == "new_effect_gate_timeout"
        RESULTS["gate"] = {"wait": result.reason, "reconnect": [False, True]}


async def test_cleanup_interval_change_wakes_sleeping_worker(database, tmp_path):
    async with ManageScene(
        database, tmp_path, overrides={"processed_event_cleanup_seconds": 3600}
    ) as scene:

        async def expired_artifact():
            handle = await scene.app.tool_artifacts.write_artifact(
                provider_id="local", tool_name="sample", content="{}", media_type="application/json"
            )
            async with database.immediate_session() as writer:
                row = await writer.get(ToolArtifactModel, handle)
                row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            return handle

        async def wait_deleted(handle):
            commits = database.commit_hints.subscribe()
            try:
                async with asyncio.timeout(5):
                    while True:
                        async with database.read_session() as reader:
                            if await reader.get(ToolArtifactModel, handle) is None:
                                return
                        await commits.get()
            finally:
                database.commit_hints.unsubscribe(commits)

        first = await expired_artifact()
        await scene.app._start_cleanup()
        try:
            await wait_deleted(first)
            second = await expired_artifact()
            await scene.admin("config set diagnostics.processed_event_cleanup_seconds 1")
            await wait_deleted(second)
            RESULTS["cleanup"] = {"previous_seconds": 3600, "expired_removed": 2}
        finally:
            await scene.app._close_cleanup()
