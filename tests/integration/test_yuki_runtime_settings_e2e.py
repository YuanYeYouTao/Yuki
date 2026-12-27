"""Chat settings → receipt and stored override → actual cold startup on the same database.

Failures to catch before implementing the new keys:
* A key is absent in list/search, writes a different field, misreports immediate activation,
  forgets the override at restart, or leads to a different scheduler/worker configuration.
* A member or a group-scoped change writes a global value. An invalid timezone, schedule,
  depth, numeric limit, or non-finite timeout breaks the next startup or replaces a valid value.
* The yuki tool and /ai admin disagree on history, undo, unset or pending-restart state.
* Zero quiet time and zero retries are rejected despite support in the owning services.

Run uv run --extra dev pytest -q tests/integration/test_yuki_runtime_settings_e2e.py.
Compare test-results/yuki-runtime-settings-e2e.json between runs.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from tests.integration.test_config_integrity_e2e import _stored
from tests.support.manage_scene import MEMBER, ManageScene

from yuki.container import ApplicationContainer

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


async def test_settings_reach_the_next_application(database, tmp_path):
    async with ManageScene(database, tmp_path) as scene:
        settings = scene.app.settings
        categories = {key.split(".")[0] for key in CHANGES}
        catalog = {
            category: await scene.admin(f"config list {category}", user=MEMBER)
            for category in categories
        }
        missing = [key for key in CHANGES if key not in catalog[key.split(".")[0]]]
        assert not missing
        for key, value in CHANGES.items():
            reply = await scene.admin(f"config set {key} {value}")
            assert "需要重启" in reply and "立即生效" not in reply, (key, reply)
        assert await _stored(database) == CHANGES
        assert await scene.app.runtime_config.pending_restart_count() == len(CHANGES)
        assert (await scene.app.subagent_scheduler.health())["admission_enabled"] is True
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


async def test_rejected_changes_leave_valid_schedule_intact(database, tmp_path):
    async with ManageScene(database, tmp_path) as scene:
        key = "memory.self_reflection_timezone"
        assert "需要重启" in await scene.admin(f"config set {key} UTC")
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
        (changed,) = await scene.say("子任务并发改成 5", [f"config set {key} 5"])
        assert "需要重启" in changed["output"]
        undo = changed["output"].split("撤回：")[1]
        assert "无需重启" in await scene.admin(undo)
        assert not await _stored(database)
        assert "需要重启" in await scene.admin("config set web.search_depth basic")
        assert "无需重启" in await scene.admin("config unset web.search_depth")
        assert not await _stored(database)
        assert await scene.app.runtime_config.pending_restart_count() == 0
        RESULTS["pending_after_undo_and_unset"] = 0
