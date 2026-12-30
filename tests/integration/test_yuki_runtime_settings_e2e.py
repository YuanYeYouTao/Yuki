"""Chat settings, receipts, live application and cold startup on one database.

Failures to catch before implementing the new keys:
* A key is absent in list/search, writes a different field, misreports immediate activation,
  forgets the override at restart, or leads to a different scheduler/worker configuration.
* A member or a group-scoped change writes a global value. An invalid timezone, schedule,
  depth, numeric limit, or non-finite timeout breaks the next startup or replaces a valid value.
* The yuki tool and /ai admin disagree on history, undo, unset or pending-restart state.
* A rolled back write or savepoint changes live state. A prior release's restart_required
  value disappears, or unset reuses the overridden value instead of the environment.
* Queue shrink cancels a running operation, losing a waiter blocks the next one, growth
  never wakes waiters, or rate limits forget the already spent window.
* A command prefix shadows an installed plugin binding, aliases replace the character,
  or changing timezone or Work admission leaves running services on startup values.
* Zero quiet time and zero retries are rejected despite support in the owning services.

Run uv run --extra dev pytest -q tests/integration/test_yuki_runtime_settings_e2e.py.
Compare test-results/yuki-runtime-settings-e2e.json between runs.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import update
from tests.integration.test_config_integrity_e2e import _stored
from tests.support.manage_scene import MEMBER, ManageScene

from yuki.container import ApplicationContainer
from yuki.persistence.models import RuntimeConfigOverrideModel

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results/yuki-runtime-settings-e2e.json"
RESULTS: dict[str, object] = {}

# Public key and value, independent of the registry that maps them to Settings.
CHANGES = {
    "agent.subagents_enabled": False,
    "agent.subagent_concurrency": 7,
    "agent.recent_history_tool_limit": 31,
    "conversation.history_around_context": 9,
    "diagnostics.model_stats_recent_error_limit": 11,
    "plugins.ai_session_max_history_messages": 51,
    "web.search_depth": "basic",
    "web.timeout_seconds": 61.25,
    "web.max_retries": 0,
    "vision.max_download_bytes": 13000000,
    "vision.max_prepared_bytes": 9500000,
    "vision.max_dimension": 1536,
    "vision.max_pixels": 2100000,
    "memory.self_reflection_schedule_hours": "5,17",
    "memory.self_reflection_timezone": "America/New_York",
    "memory.self_reflection_poll_seconds": 70.5,
    "memory.self_reflection_quiet_seconds": 0.0,
    "memory.self_reflection_max_batches_per_run": 3,
    "memory.self_reflection_max_daily_calls": 25,
    "memory.self_reflection_event_threshold": 25,
    "memory.self_reflection_character_threshold": 6500,
    "memory.self_reflection_max_wait_seconds": 14000.5,
    "memory.self_reflection_max_events": 80,
    "memory.self_reflection_max_characters": 13000,
    "memory.self_reflection_max_output_tokens": 7000,
    "memory.self_reflection_timeout_seconds": 122.5,
    "memory.self_reflection_tool_receipt_characters": 1600,
    "memory.self_reflection_tool_receipt_retention_days": 10,
    "memory.dream_max_model_calls_per_run": 93,
    "memory.dream_schedule_hour": 9,
    "memory.dream_max_clusters_per_run": 51,
    "memory.dream_timezone": "Europe/Paris",
    "memory.dream_poll_seconds": 35.5,
    "memory.dream_max_cluster_size": 4,
    "memory.dream_max_input_characters": 18000,
    "memory.dream_max_output_tokens": 7400,
    "memory.dream_evidence_per_fact": 3,
    "memory.dream_evidence_excerpt_characters": 320,
    "memory.resident_max_selections_per_run": 18,
    "memory.embedding_request_timeout_seconds": 15.5,
    "memory.embedding_max_text_characters": 4100,
    "memory.embedding_worker_enabled": True,
    "memory.embedding_worker_interval_seconds": 7.5,
    "memory.embedding_worker_claim_limit": 18,
    "memory.embedding_retry_initial_seconds": 31.25,
    "memory.embedding_http_concurrency": 3,
    "memory.embedding_query_cache_ttl_seconds": 300.25,
    "memory.embedding_query_cache_max_entries": 128,
}


@pytest.fixture(scope="module", autouse=True)
def write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(json.dumps(RESULTS, sort_keys=True, indent=2) + "\n", encoding="utf-8")


async def test_settings_reach_live_and_restarted_application(database, tmp_path):
    async with ManageScene(database, tmp_path) as scene:
        settings = scene.app.settings
        original_memory = settings.memory
        categories = {key.split(".")[0] for key in CHANGES}
        catalog = {
            category: await scene.admin(f"config list {category}", user=MEMBER)
            for category in categories
        }
        missing = [key for key in CHANGES if key not in catalog[key.split(".")[0]]]
        assert not missing
        for key, value in CHANGES.items():
            reply = await scene.admin(f"config set {key} {value}")
            assert "立即生效" in reply and "需要重启" not in reply, (key, reply)
            assert (await scene.app.runtime_config.get_effective(key)).value == value
            for field in scene.app.runtime_config.registry.get(key).settings_fields:
                assert getattr(settings, field) == value, key
        assert await _stored(database) == CHANGES
        assert await scene.app.runtime_config.pending_restart_count() == 0
        assert (await scene.app.subagent_scheduler.health())["admission_enabled"] is False
        assert (await scene.app.subagent_scheduler.health())["max_concurrency"] == 7
        assert not scene.app.chat.work_deployment.subagents_enabled
        assert settings.memory.memory_dream_max_model_calls_per_run == 93
        assert original_memory.memory_dream_max_model_calls_per_run != 93
        reflection = await scene.app.memory_self_reflection_worker.health()
        assert reflection.timezone == "America/New_York" and reflection.backlog["daily_limit"] == 25
        assert "agent.subagent_concurrency" in await scene.admin("config search 子任务 并发")
        assert "5,17" in await scene.admin("config history memory.self_reflection_schedule_hours")

    restarted = await ApplicationContainer.create(settings)
    try:
        active = {}
        for key, value in CHANGES.items():
            category, name = key.split(".")
            if category in {"agent", "diagnostics"}:
                field = name
            elif category == "plugins":
                field = f"plugin_{name}"
            else:
                field = key.replace(".", "_")
            active[key] = getattr(restarted.settings, field)
            assert active[key] == value
            assert (await restarted.runtime_config.get_effective(key)).value == value
        assert await restarted.runtime_config.pending_restart_count() == 0
        workers = await restarted.subagent_scheduler.health()
        assert workers["max_concurrency"] == 7 and workers["admission_enabled"] is False
        reflection = await restarted.memory_self_reflection_worker.health()
        assert reflection.schedule_hours == (5, 17)
        assert reflection.timezone == "America/New_York" and reflection.backlog["daily_limit"] == 25
        RESULTS["active"] = active
        RESULTS["workers"] = {
            "concurrency": workers["max_concurrency"],
            "admission": workers["admission_enabled"],
            "hours": reflection.schedule_hours,
            "timezone": reflection.timezone,
            "daily_limit": reflection.backlog["daily_limit"],
        }
    finally:
        await restarted.close()
        await restarted.database.close()


async def test_rejected_changes_leave_valid_schedule_intact(database, tmp_path):
    async with ManageScene(database, tmp_path) as scene:
        key = "memory.self_reflection_timezone"
        assert "立即生效" in await scene.admin(f"config set {key} UTC")
        denied = await scene.admin("config set agent.subagent_concurrency 5", user=MEMBER)
        assert "超级管理员" in denied
        rejected = [
            f"{key} Not/AZone",
            "memory.self_reflection_schedule_hours 1,24",
            "memory.dream_timezone Not/AZone",
            "memory.dream_max_output_tokens 0",
            "memory.embedding_http_concurrency 0",
            "memory.self_reflection_quiet_seconds -1",
            "web.timeout_seconds nan",
            "web.search_depth random",
            "web.max_retries -1",
            "vision.max_pixels 0",
            "agent.subagent_concurrency 0",
            "agent.subagents_enabled false group current",
            "plugins.ai_session_max_history_messages -1",
        ]
        for item in rejected:
            reply = await scene.admin(f"config set {item}", group=True)
            assert "操作未完成" in reply and "已处理" not in reply, (item, reply)
        assert await _stored(database) == {key: "UTC"}
        RESULTS["refused"] = rejected


async def test_undo_and_unset_use_the_same_receipts(database, tmp_path):
    async with ManageScene(database, tmp_path) as scene:
        key = "agent.subagent_concurrency"
        initial = scene.app.settings.subagent_concurrency
        (changed,) = await scene.say("子任务并发改成 5", [f"config set {key} 5"])
        assert "立即生效" in changed["output"]
        assert scene.app.settings.subagent_concurrency == 5
        undo = changed["output"].split("撤回：")[1]
        assert "立即生效" in await scene.admin(undo)
        assert scene.app.settings.subagent_concurrency == initial
        assert not await _stored(database)
        assert "立即生效" in await scene.admin("config set web.search_depth basic")
        assert "立即生效" in await scene.admin("config unset web.search_depth")
        assert not await _stored(database)
        assert await scene.app.runtime_config.pending_restart_count() == 0
        RESULTS["pending_after_undo_and_unset"] = 0


async def test_live_projection_only_after_commit_and_old_values_survive(database, tmp_path):
    key = "memory.dream_max_model_calls_per_run"
    async with ManageScene(database, tmp_path) as scene:
        settings = scene.app.settings
        original = settings.memory_dream_max_model_calls_per_run
        runtime = scene.app.runtime_config
        async with database.immediate_session() as session:
            with pytest.raises(RuntimeError, match="savepoint discarded"):
                async with session.begin_nested():
                    change = await runtime.set_override(
                        key,
                        65,
                        scope_type="global",
                        scope_id="",
                        actor_user_id="9000",
                        trigger_message_id="savepoint",
                        session=session,
                    )
                    assert change.success
                    assert settings.memory_dream_max_model_calls_per_run == original
                    raise RuntimeError("savepoint discarded")
        assert settings.memory_dream_max_model_calls_per_run == original
        assert not await _stored(database)
        changed, shown = await scene.say(
            "把梦的模型预算调整到93再核对", [f"config set {key} 93"], [f"config get {key}"]
        )
        assert "立即生效" in changed["output"] and "93" in shown["output"]
        assert settings.memory_dream_max_model_calls_per_run == 93
        async with database.immediate_session() as session:
            await session.execute(
                update(RuntimeConfigOverrideModel)
                .where(RuntimeConfigOverrideModel.config_key == key)
                .values(apply_mode="restart_required", value_json="71")
            )
        base = settings.model_copy(update={"memory_dream_max_model_calls_per_run": original})
    restarted = await ApplicationContainer.create(base)
    try:
        assert restarted.settings.memory_dream_max_model_calls_per_run == 71
        assert (await restarted.runtime_config.get_effective(key)).value == 71
        assert await restarted.runtime_config.pending_restart_count() == 0
        result = await restarted.runtime_config.delete_override(
            key,
            scope_type="global",
            scope_id="",
            actor_user_id="9000",
            trigger_message_id="unset",
        )
        assert result.success and result.after == original
        assert restarted.settings.memory_dream_max_model_calls_per_run == original
        RESULTS["legacy"] = {"live": 93, "cold": 71, "unset": original}
    finally:
        await restarted.close()
        await restarted.database.close()


async def test_limits_retain_work_in_progress(database, tmp_path):
    from yuki.runtime.capacity import Capacity

    async with ManageScene(database, tmp_path) as scene:
        rate = scene.app.processor._rate_limiter

        async def take():
            return (await rate.check(user_id="caller", group_id=None, category="chat")).allowed

        await scene.admin("config set execution_trace.retention_days 3")
        assert scene.app.models.traces.retention_days == 3
        await scene.admin("config set global.llm_concurrency 8")
        assert scene.app.models._max_concurrency == 8
        # The owner also uses this limiter, so keep their real chat and command window open.
        for _ in range(8):
            assert await take()
        assert "立即生效" in await scene.admin("config set rate_limit.per_user_per_minute 8")
        assert not await take()
        assert "立即生效" in await scene.admin("config set rate_limit.per_user_per_minute 9")
        assert await take()

    capacity = Capacity(2)
    async with capacity:
        async with capacity:
            capacity.resize(1)
            first = asyncio.create_task(capacity.acquire())
            second = asyncio.create_task(capacity.acquire())
            await asyncio.sleep(0)
            assert not first.done()
        assert not first.done()
        capacity.resize(2)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        await asyncio.wait_for(second, 2)
        assert capacity.locked()
        capacity.release()
    assert not capacity.locked()
    RESULTS["resize"] = {"quota_preserved": True, "cancelled_waiter_released": True}


async def test_live_admission_clock_and_command_settings(database, tmp_path):
    overrides = {
        "runtime_work_enabled": False,
        "default_timezone": "Asia/Shanghai",
        "plugin_direct_command_bindings": {"!help": "demo:help"},
    }
    async with ManageScene(database, tmp_path, overrides=overrides) as scene:
        app = scene.app
        name = app.settings.character_identity.display_name
        replies = await scene.say(
            "把默认时区改成欧洲巴黎，增加称呼和聊天前缀",
            [
                "config set global.default_timezone Europe/Paris",
                "config set conversation.bot_aliases Snow,雪",
                "config set conversation.ai_prefix !hello",
            ],
        )
        assert len(replies) == 3 and all("立即生效" in item["output"] for item in replies), replies
        assert app.time_context.default_timezone == "Europe/Paris"
        assert app.management_facts.zone.key == "Europe/Paris"
        assert app.settings.character_identity.display_name == name
        assert app.settings.character_identity.aliases == (name, "Snow", "雪")
        assert app.settings.onebot.ai_prefix == "!hello"
        await scene.admin("config set conversation.ai_prefix !help")
        assert app.settings.ai_prefix == "!hello"
        assert "立即生效" in await scene.admin("config set agent.work_enabled true")
        assert (await app.work_scheduler.health())["chat_admission_enabled"] is True
        assert "立即生效" in await scene.admin("config unset agent.work_enabled")
        assert (await app.work_scheduler.health())["chat_admission_enabled"] is False
        assert "立即生效" in await scene.admin("config unset global.default_timezone")
        assert app.time_context.default_timezone == "Asia/Shanghai"
        assert app.management_facts.zone.key == "Asia/Shanghai"
        RESULTS["additional"] = {"live": True, "command_collision_rejected": True}


async def test_overlapping_model_save_and_scalar_publish(database, tmp_path, monkeypatch):
    """A prepared web timeout must not revert the mode loaded from a newer model file."""
    async with ManageScene(database, tmp_path, overrides={"web_mode": "native"}) as scene:
        settings = scene.app.settings
        publish = type(settings).apply_runtime
        delayed = []

        def defer(owner, checked, fields):
            delayed.append((owner, checked, fields))

        with monkeypatch.context() as pause:
            pause.setattr(type(settings), "apply_runtime", defer)
            await scene.admin("config set web.timeout_seconds 17")
        await scene.admin("model search mode both")
        assert settings.web.mode.value == "both"
        (pending,) = delayed
        publish(*pending)
        assert settings.web.web_timeout_seconds == settings.web_timeout_seconds == 17
        assert settings.web_mode == settings.web.mode == "both"
        assert (await scene.app.runtime_config.snapshot()).web.mode == "both"
        RESULTS["web_interleave"] = {"timeout": 17, "mode": "both"}


async def test_live_background_intervals_wake_sleeping_workers(database, tmp_path, monkeypatch):
    """Sleeping services must not wait out the old interval or consume a stale enabled flag."""
    overrides = {
        "watchdog_check_interval_seconds": 0,
        "memory_maintenance_enabled": False,
        "memory_maintenance_interval_seconds": 3600,
    }
    async with ManageScene(database, tmp_path, overrides=overrides) as scene:
        watchdog = scene.app.watchdog
        maintenance = scene.app.memory_maintenance_worker
        facts = scene.app.persistence.memories.repository
        check_expiration = facts.list_expired_candidates
        scanned = asyncio.Event()
        limits = []

        async def record(**kwargs):
            result = await check_expiration(**kwargs)
            # The outer call opens a reader and delegates to this same method.
            if kwargs.get("session") is not None:
                limits.append(kwargs["limit"])
                scanned.set()
            return result

        monkeypatch.setattr(facts, "list_expired_candidates", record)

        async def enabled(value):
            async with asyncio.timeout(3):
                while watchdog.status()["enabled"] is not value:  # noqa: ASYNC110
                    await asyncio.sleep(0.01)

        await watchdog.start()
        await maintenance.start()
        try:
            await enabled(False)
            await scene.admin("config set watchdog.check_interval_seconds 3600")
            await enabled(True)
            await scene.admin("config unset watchdog.check_interval_seconds")
            await enabled(False)
            await scene.admin("config set memory.maintenance_batch_limit 7")
            await scene.admin("config set memory.maintenance_enabled true")
            await asyncio.wait_for(scanned.wait(), 3)
            assert limits == [7]
            scanned.clear()
            await scene.admin("config set memory.maintenance_interval_seconds 600")
            await asyncio.wait_for(scanned.wait(), 3)
            assert limits == [7, 7]
            RESULTS["sleeping"] = {"watchdog": [False, True, False], "maintenance": limits}
        finally:
            await maintenance.close()
            await watchdog.close()
