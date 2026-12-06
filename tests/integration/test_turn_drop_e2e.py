"""E2E: a user's message must not lose its reply to a redelivery or a plugin turn.

Real processor / Main / Work / plugin paths, an isolated SQLite and a fake
Provider (no paid API). Every scenario records its facts; the module writes them
to ``test-results/turn-drop-e2e.json``.

Failure cases written before the fix:

#765 redelivery (Feishu WS and QQ official resume deliver at least once)
- R1 private: the redelivery of a message whose turn is in flight cancels that
  turn (``preempt_private``), is itself rejected as already admitted, and the
  user gets no reply;
- R2 group @: the redelivery advances the input version, the in-flight turn is
  superseded, and the user gets no reply;
- R3 the redelivery waits for the original turn, opens a second Main or buys a
  second model request;
- R4 a redelivery after the reply is answered again (existing
  ``test_processor_foreground_outcomes``).

#769 plugin turns hold the Work lease
- P1 a group @ during a plugin background turn that already started an effect
  takes the free conversation lock, fails on the busy Work lease and is dropped
  as ``turn_interrupted`` with no model request;
- P2 the same during an SDK ``agent.run`` root activation, or while the
  WorkScheduler resumes that SDK Work;
- P3 the plugin turn is cancelled or loses its result while the user waits;
- P4 SDK ``agent.run`` while a user Main of the same conversation runs stalls for
  the callback window instead of reporting ``conversation_activation_busy``.

First input version while a Work is bound
- V1 the conversation's first user message in this process arrives while a resumed
  SDK Work is bound (right after a restart): the kept input version is 0, the turn
  snapshot is refused (``coordinator_version must be positive``) and the user gets
  no reply;
- V2 the fix supersedes, cancels or loses the bound Work's own turn.

Redelivered ``/ai new``
- N1 a platform redelivery of an already answered ``/ai new`` cancels the running
  stage of a later turn before deduplication, and that turn's user gets no reply;
- N2 the redelivery opens another generation, buys a model request or replies.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from tests.conftest import MemorySender
from tests.integration.test_execution_continuity_e2e import (
    ScriptedProvider,
    _call,
    _group,
    _private,
    _private_scene,
)
from tests.integration.test_self_common_capabilities import runtime, self_actor
from tests.support.background_authority import approve_background_plugin

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.conversation.hydrate import require_primary_alias_for_conversation
from yuki.persistence.models import ChatEventModel
from yuki.plugin_host.background_turns import PluginBackgroundTurnWorker
from yuki.plugin_host.db_models import PluginBackgroundTurnJobModel
from yuki.plugin_host.facades import HostPluginContext, PluginFacadeServices
from yuki.plugin_host.main_turn import resume_plugin_work
from yuki.runtime.work_repository import WorkConflict, WorkRepository
from yuki.runtime.work_wait import WorkWaitRepository
from yuki_plugin_sdk.models import NotificationTarget, PublishNotificationRequest
from yuki_plugin_sdk.permissions import PluginPermission

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "turn-drop-e2e.json"
RESULTS: dict[str, Any] = {}


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "suite": "tests/integration/test_turn_drop_e2e.py",
                "generated_at": datetime.now(UTC).isoformat(),
                "scenarios": RESULTS,
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )


def _replies(env) -> list[str]:
    """Texts the platform account actually sent; group Mains speak only through send."""
    return [
        "".join(
            str(segment["data"].get("text", ""))
            for segment in params["message"]
            if segment.get("type") == "text"
        )
        for action, params in env.bot.calls
        if action in {"send_private_msg", "send_group_msg"}
    ]


def _user_reply(first_user_request: int):
    """The user's Main sends one reply, then ends."""

    def respond(number: int):
        if number == first_user_request:
            return _call("send", {"text": "收到"}, f"reply-{number}")
        return "ok"

    return respond


# --------------------------------------------------------------------------- #765


@pytest.mark.parametrize("scope", ["private", "group"])
async def test_redelivery_keeps_the_in_flight_reply(database, tmp_path, scope):
    user = _user_reply(1)
    provider = ScriptedProvider(lambda _request: user(len(provider.requests)), pauses=(1,))
    env, harness, _, _ = await _private_scene(database, tmp_path, provider)
    build = _private if scope == "private" else _group
    key = f"redelivered-{scope}"
    original = asyncio.create_task(
        harness.processor.handle(build(env, "在吗", key), MemorySender())
    )
    await provider.wait(1)

    duplicate = asyncio.create_task(
        harness.processor.handle(build(env, "在吗", key), MemorySender())
    )
    await asyncio.wait({duplicate}, timeout=1)
    observed = {
        "duplicate_done_before_release": duplicate.done(),
        "original_done_before_release": original.done(),
    }
    provider.release[1].set()
    first = await asyncio.wait_for(original, 10)
    again = await asyncio.wait_for(duplicate, 10)

    facts = {
        **observed,
        "original_reason": first.reason,
        "duplicate_reason": again.reason,
        "duplicate_handled": again.handled,
        "replies": _replies(env),
        "requests_entered": len(provider.entered),
    }
    RESULTS[f"R1_R2_R3_redelivery_{scope}"] = facts
    assert facts == {
        "duplicate_done_before_release": True,
        "original_done_before_release": False,
        "original_reason": "chat",
        "duplicate_reason": "duplicate_delivery",
        "duplicate_handled": False,
        "replies": ["收到"],
        "requests_entered": 2,
    }


# --------------------------------------------------------------------------- #769


def _plugin_then_user(box: dict[str, ScriptedProvider], finish: dict[str, Any], *, primed=0):
    """``primed`` earlier user requests, then the plugin turn (an effect, a paused
    request that finishes), then the user's Main."""
    effect, last = primed + 1, primed + 2
    user = _user_reply(last + 1)

    def respond(_request):
        number = len(box["provider"].requests)
        if number == effect:
            return _call("set_short_note", {"slot": 1, "text": "plugin-effect"}, "plugin-effect")
        if number == last:
            return _call("manage_task", finish, "plugin-finish")
        return user(number)

    return respond


async def _user_during_plugin_turn(
    provider, harness, env, owner: asyncio.Task[Any], label: str, *, pause: int
):
    """Send a group @ while the plugin turn is paused after its effect."""
    await provider.wait(pause)
    user = asyncio.create_task(
        harness.processor.handle(_group(env, "@Yuki 现在呢", f"during-{label}"), MemorySender())
    )
    await asyncio.sleep(0.3)
    queued = not user.done()
    provider.release[pause].set()
    owner_result = await asyncio.wait_for(owner, 10)
    result = await asyncio.wait_for(user, 10)
    return {
        "user_queued_behind_plugin_turn": queued,
        "user_reason": result.reason,
        "replies": _replies(env),
        "requests_entered": len(provider.entered),
    }, owner_result


async def test_group_mention_queues_behind_plugin_background_turn(database, tmp_path):
    box: dict[str, ScriptedProvider] = {}
    provider = ScriptedProvider(
        _plugin_then_user(box, {"action": "finish", "result": "plugin done"}), pauses=(2,)
    )
    box["provider"] = provider
    env, harness, chat, _ = await _private_scene(database, tmp_path, provider)
    plugin_id = "test.turn-drop-background"
    notifications = await approve_background_plugin(
        database,
        plugin_id=plugin_id,
        bot_user_id="80001",
        group_id="20001",
        creator_user_id="10001",
    )
    await notifications.publish(
        plugin_id=plugin_id,
        request=PublishNotificationRequest(
            event_key="turn-drop-background-event",
            event_type="fixture",
            external_source="fixture",
            target=NotificationTarget(
                target_type="group",
                target_id=env.space,
                conversation_id=env.context.conversation_id,
            ),
            occurred_at=datetime.now(UTC),
            summary="external event",
            ask_agent=True,
            agent_intent="处理外部事件",
        ),
    )
    worker = PluginBackgroundTurnWorker(
        repository=notifications,
        ledger=harness.ledger,
        runtime_config=chat._runtime_config,
        chat=chat,
        turns=chat._turn_coordinator,
        conversation_scopes=chat._conversation_scopes,
    )
    job = await notifications.claim_turn()
    assert job is not None
    background = asyncio.create_task(worker._execute(job))

    facts, _ = await _user_during_plugin_turn(
        provider, harness, env, background, "background", pause=2
    )
    async with database.read_session() as reader:
        stored = (await reader.scalars(select(PluginBackgroundTurnJobModel))).one()
    facts["plugin_job_status"] = stored.status
    RESULTS["P1_P3_background_turn"] = facts
    assert facts == {
        "user_queued_behind_plugin_turn": True,
        "user_reason": "chat",
        "replies": ["收到"],
        "requests_entered": 4,
        "plugin_job_status": "completed",
    }


async def _sdk(database, env, harness, chat):
    host = HostPluginContext(
        plugin_id="test.turn-drop-sdk",
        approved_permissions=(PluginPermission.AGENT_RUN,),
        services=PluginFacadeServices(
            ledger=harness.ledger,
            agent_runner=chat.runtime.runner,
            runtime_config=chat._runtime_config,
        ),
    )
    actor = await self_actor(database, env)
    async with database.read_session() as reader:
        key = await require_primary_alias_for_conversation(reader, actor.conversation_id)
    source = replace(
        runtime(actor, env),
        conversation_key=key,
        runtime_config=await chat._runtime_config.snapshot(),
    )

    async def run(instruction: str):
        with host.invocation_scope(host.plugin_id, source):
            return await host.agent.run(instruction)

    return host, run


async def test_group_mention_queues_behind_sdk_agent_run(database, tmp_path):
    box: dict[str, ScriptedProvider] = {}
    provider = ScriptedProvider(
        _plugin_then_user(box, {"action": "finish", "result": "sdk done"}, primed=1), pauses=(3,)
    )
    box["provider"] = provider
    env, harness, chat, _ = await _private_scene(database, tmp_path, provider)
    _, run_sdk = await _sdk(database, env, harness, chat)
    # An earlier exchange: the conversation has a live input version, as in production.
    earlier = await harness.processor.handle(_group(env, "@Yuki 早", "earlier"), MemorySender())
    assert earlier.reason == "chat"

    sdk = asyncio.create_task(run_sdk("完成插件工作"))
    facts, sdk_result = await _user_during_plugin_turn(provider, harness, env, sdk, "sdk", pause=3)
    facts["sdk_state"] = sdk_result.data.get("state")
    RESULTS["P2_P3_sdk_agent_run"] = facts
    assert facts == {
        "user_queued_behind_plugin_turn": True,
        "user_reason": "chat",
        "replies": ["收到"],
        "requests_entered": 5,
        "sdk_state": "completed",
    }


async def test_group_mention_queues_behind_resumed_sdk_work(database, tmp_path):
    user = _user_reply(4)

    def respond(_request):
        number = len(provider.requests)
        if number == 2:
            return _call("wait", {"for": [{"seconds": 1}]}, "sdk-wait")
        if number == 3:
            return _call("manage_task", {"action": "finish", "result": "resumed"}, "sdk-finish")
        return user(number)

    provider = ScriptedProvider(respond, pauses=(3,))
    env, harness, chat, _ = await _private_scene(database, tmp_path, provider)
    host, run_sdk = await _sdk(database, env, harness, chat)
    earlier = await harness.processor.handle(_group(env, "@Yuki 早", "earlier"), MemorySender())
    assert earlier.reason == "chat"
    first = await run_sdk("等一会再继续")
    assert first.data["state"] == "waiting_external", first
    repository = WorkRepository(database)
    waits = WorkWaitRepository(repository)
    wait = await waits.describe(first.data["work_id"])
    assert await waits.deliver_due(now=wait["registered_at"] + 2) == 1
    row = await repository.get(first.data["work_id"])

    resumed = asyncio.create_task(
        resume_plugin_work(lambda _: host, harness.ledger, row, json.loads(row["source_json"]))
    )
    facts, _ = await _user_during_plugin_turn(provider, harness, env, resumed, "resume", pause=3)
    facts["sdk_work_state"] = (await repository.get(row["id"]))["state"]
    RESULTS["P2_P3_resumed_sdk_work"] = facts
    assert facts == {
        "user_queued_behind_plugin_turn": True,
        "user_reason": "chat",
        "replies": ["收到"],
        "requests_entered": 5,
        "sdk_work_state": "completed",
    }


async def test_sdk_agent_run_during_user_main_reports_busy_without_stalling(database, tmp_path):
    user_reply = _user_reply(1)
    provider = ScriptedProvider(lambda _request: user_reply(len(provider.requests)), pauses=(1,))
    env, harness, chat, _ = await _private_scene(database, tmp_path, provider)
    _, run_sdk = await _sdk(database, env, harness, chat)
    user = asyncio.create_task(
        harness.processor.handle(_group(env, "@Yuki 在吗", "user-before-sdk"), MemorySender())
    )
    await provider.wait(1)

    started = time.monotonic()
    error = None
    try:
        await run_sdk("同会话独立调用")
    except Exception as exc:  # the observed outcome is the fact under test
        error = exc
    elapsed = time.monotonic() - started
    provider.release[1].set()
    result = await asyncio.wait_for(user, 10)

    facts = {
        "sdk_error": f"{type(error).__name__}:{error}" if error is not None else None,
        "sdk_returned_within_seconds": round(elapsed, 2),
        "user_reason": result.reason,
        "replies": _replies(env),
        "requests_entered": len(provider.entered),
    }
    RESULTS["P4_sdk_during_user_main"] = facts
    assert isinstance(error, WorkConflict) and str(error) == "conversation_activation_busy", facts
    assert elapsed < 2, facts
    assert facts["user_reason"] == "chat" and facts["replies"] == ["收到"], facts
    assert facts["requests_entered"] == 2, facts


# --------------------------------------------------------------------------- V1/V2


async def test_first_message_while_a_resumed_sdk_work_is_bound(database, tmp_path):
    """No earlier exchange: the conversation has no input version in this process yet."""
    user = _user_reply(3)

    def respond(_request):
        number = len(provider.requests)
        if number == 1:
            return _call("wait", {"for": [{"seconds": 1}]}, "sdk-wait")
        if number == 2:
            return _call("manage_task", {"action": "finish", "result": "resumed"}, "sdk-finish")
        return user(number)

    provider = ScriptedProvider(respond, pauses=(2,))
    env, harness, chat, _ = await _private_scene(database, tmp_path, provider)
    host, run_sdk = await _sdk(database, env, harness, chat)
    first = await run_sdk("等一会再继续")
    assert first.data["state"] == "waiting_external", first
    repository = WorkRepository(database)
    waits = WorkWaitRepository(repository)
    wait = await waits.describe(first.data["work_id"])
    assert await waits.deliver_due(now=wait["registered_at"] + 2) == 1
    row = await repository.get(first.data["work_id"])

    resumed = asyncio.create_task(
        resume_plugin_work(lambda _: host, harness.ledger, row, json.loads(row["source_json"]))
    )
    try:
        facts, _ = await _user_during_plugin_turn(
            provider, harness, env, resumed, "first-input", pause=2
        )
    except ValueError as exc:  # the observed outcome is the fact under test
        provider.release[2].set()
        await asyncio.gather(resumed, return_exceptions=True)
        facts = {"user_error": str(exc), "replies": _replies(env)}
    else:
        facts["sdk_work_state"] = (await repository.get(row["id"]))["state"]
    RESULTS["V1_V2_first_input_while_bound"] = facts
    assert facts == {
        "user_queued_behind_plugin_turn": True,
        "user_reason": "chat",
        "replies": ["收到"],
        "requests_entered": 4,
        "sdk_work_state": "completed",
    }


# --------------------------------------------------------------------------- N1/N2


async def test_redelivered_new_command_leaves_the_later_turn_alone(database, tmp_path):
    user = _user_reply(1)
    provider = ScriptedProvider(lambda _request: user(len(provider.requests)), pauses=(1,))
    env, harness, _, _ = await _private_scene(database, tmp_path, provider)

    async def generation():
        async with database.read_session() as reader:
            return await reader.scalar(
                select(CanonicalConversationModel.generation)
                .join(
                    ChatEventModel,
                    ChatEventModel.canonical_conversation_id == CanonicalConversationModel.id,
                )
                .where(ChatEventModel.native_message_id == "new-command")
            )

    new = _private(env, "/ai new", "new-command")
    command = await harness.processor.handle(new, MemorySender())
    opened = await generation()
    later = asyncio.create_task(
        harness.processor.handle(_private(env, "在吗", "after-new"), MemorySender())
    )
    await provider.wait(1)
    redelivery_sender = MemorySender()
    redelivered = await asyncio.wait_for(harness.processor.handle(new, redelivery_sender), 10)
    provider.release[1].set()
    answered = await asyncio.wait_for(later, 10)
    facts = {
        "command_reason": command.reason,
        "redelivery_reason": redelivered.reason,
        "redelivery_messages": len(redelivery_sender.messages),
        "later_reason": answered.reason,
        "replies": _replies(env),
        "requests_entered": len(provider.entered),
        "generation_unchanged_by_redelivery": await generation() == opened,
    }
    RESULTS["N1_N2_redelivered_new"] = facts
    assert facts == {
        "command_reason": "command_new",
        "redelivery_reason": "duplicate_delivery",
        "redelivery_messages": 0,
        "later_reason": "chat",
        "replies": ["收到"],
        "requests_entered": 2,
        "generation_unchanged_by_redelivery": True,
    }
