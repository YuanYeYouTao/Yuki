"""Real proactive turns, scripted Main, Social and the recipient's private transport.

Failure matrix, written before implementation:
* losing the current chain makes every alert silent, or the technical receipt
  incorrectly closes the original issue (including an interrupted settlement);
* a live failure is probed every tick, an old head wakes the batch, or the
  current head's return fails to wake it without a new issue;
* personal tasks expose their details or get a second administrator message;
* a split/unknown send is repeated after recovery, or an unknown operational
  notice is sent twice across another batch in the same outage;
* cleared issues, user preemption, lost privileges and a paused route are ignored;
* historical failed turns with empty receipts never become reportable.

Run with pytest tests/integration/test_watchdog_model_outage_e2e.py.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import update
from tests.integration.test_watchdog_capacity_incident_e2e import (
    MIN_INTERVAL,
    Scene,
    _call,
    _runtime_context,
)
from tests.integration.test_watchdog_own_task_e2e import People, _failed

from yuki.conversation.canonical_db_models import PersonActiveRouteModel
from yuki.identity.db_models import CanonicalPersonModel
from yuki.llm.base import LLMQuotaExhaustedError
from yuki.model_runtime.db_models import ModelInvocationModel
from yuki.model_runtime.models import ModelRequestKind, ModelTask
from yuki.runtime.proactive_schema import proactive_turns, watchdog_issues
from yuki.social.db_models import SocialOperationModel

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "watchdog-model-outage.json"
EVIDENCE = {}


@pytest.fixture(scope="module", autouse=True)
def _artifact():
    yield
    ARTIFACT.parent.mkdir(exist_ok=True, parents=True)
    ARTIFACT.write_text(
        json.dumps(EVIDENCE, sort_keys=True, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


async def _success(scene, head):
    """A real model_invocations row. The fake provider doesn't write telemetry."""
    scene.clock.offset += 1
    async with scene.database.immediate_session() as writer:
        writer.add(
            ModelInvocationModel(
                task=ModelTask.CHAT_AGENT,
                profile_id=head,
                route_head_id=head,
                request_kind=ModelRequestKind.MAIN,
                model="scripted",
                provider="fixture",
                success=True,
                latency_seconds=0,
                created_at=datetime.fromtimestamp(scene.clock(), UTC),
            )
        )


def _fail(_request):
    raise LLMQuotaExhaustedError("SECRET upstream body")


async def _blocked(database, tmp_path):
    scene = await Scene(database, tmp_path).build()
    scene.loops["maintenance"] = {"running": False, "errors": {}}
    scene.provider._responder = _fail
    assert await scene.tick() == ["failed"]
    return scene


async def test_report_after_recovery_without_new_issues(database, tmp_path):
    scene = await _blocked(database, tmp_path)
    assert await scene.tick(MIN_INTERVAL) == ["failed"]
    [notice] = scene.sends()
    assert "LLMQuotaExhaustedError" in notice and "SECRET" not in notice
    [turn] = await scene.rows(proactive_turns)
    summary = json.loads(turn["result_json"])
    assert summary["deliveries"] == []
    [operation] = await scene.rows(SocialOperationModel.__table__)
    assert summary["model_alert"]["operation_id"] == operation["id"]
    assert summary["model_alert"]["status"] == "succeeded"

    # Process loss after the operational delivery, before attempt settlement.
    async with database.immediate_session() as writer:
        await writer.execute(
            update(proactive_turns).values(state="running", reason=None, result_json=None)
        )
    scene.restart()
    await scene.turns.recover()
    assert await scene.tick(MIN_INTERVAL) == []
    scene.provider._responder = scene.respond
    await _success(scene, "previous")
    assert await scene.tick(MIN_INTERVAL) == []
    await _success(scene, "current")
    assert await scene.tick(MIN_INTERVAL) == ["finished"]
    assert len(scene.sends()) == 2
    assert "loop_stopped:maintenance" in scene.sends()[-1]
    [original] = await scene.rows(proactive_turns, proactive_turns.c.id == turn["id"])
    assert json.loads(original["result_json"])["deliveries"] == []
    assert json.loads(original["result_json"])["model_alert"] == summary["model_alert"]
    assert await scene.tick(MIN_INTERVAL) == []
    EVIDENCE["recovered"] = {
        "operational_receipt": summary["model_alert"]["status"],
        "messages": len(scene.sends()),
        "original_issues": _runtime_context(scene.notice_requests[-2])["watchdog"]["issues_total"],
        "old_head_woke_batch": False,
    }


@pytest.mark.parametrize("change", ["cleared", "revoked", "paused"])
async def test_recheck_before_reporting(database, tmp_path, change):
    scene = await _blocked(database, tmp_path)
    assert await scene.tick(MIN_INTERVAL) == ["failed"]
    scene.provider._responder = scene.respond
    if change == "cleared":
        scene.loops.clear()
    elif change == "revoked":
        async with database.immediate_session() as writer:
            await writer.execute(update(CanonicalPersonModel).values(is_superuser=False))
    else:
        async with database.immediate_session() as writer:
            await writer.execute(update(PersonActiveRouteModel).values(paused=True))
    await _success(scene, "current")
    await scene.tick(MIN_INTERVAL)
    assert scene.notice_requests == []
    assert len(scene.sends()) == 1
    if change == "paused":
        async with database.immediate_session() as writer:
            await writer.execute(update(PersonActiveRouteModel).values(paused=False))
        assert await scene.tick(MIN_INTERVAL) == ["finished"]
        assert len(scene.sends()) == 2
    EVIDENCE[change] = {"messages": len(scene.sends())}


async def test_own_tasks_never_get_operational_details(database, tmp_path):
    scene = await People(database, tmp_path).build()
    async with scene.speaking():
        await _failed(scene, "资料甲", goal="私人内容")
    scene.provider._responder = _fail
    assert await scene.tick() == ["failed", "failed"]
    assert await scene.tick(MIN_INTERVAL) == ["failed", "failed"]
    assert not scene.sent_to("10002")
    [notice] = scene.sent_to("10001")
    assert "LLMQuotaExhaustedError" in notice and "私人内容" not in notice
    scene.provider._responder = scene.respond
    await _success(scene, "current")
    assert await scene.tick(MIN_INTERVAL) == ["finished", "finished"]
    [own] = scene.sent_to("10002")
    assert "私人内容" in own and "LLMQuotaExhaustedError" not in own
    EVIDENCE["recipients"] = {"owner": len(scene.sent_to("10001")), "personal": 1}


async def test_unknown_operational_delivery_is_not_blindly_repeated(database, tmp_path):
    scene = await _blocked(database, tmp_path)
    bot = scene.env.bot
    send = bot.call_api

    async def lose_receipt(action, **params):
        if action == "send_private_msg":
            bot.calls.append((action, params))
            raise RuntimeError("timeout after dispatch")
        return await send(action, **params)

    bot.call_api = lose_receipt
    assert await scene.tick(MIN_INTERVAL) == ["failed"]
    [turn] = await scene.rows(proactive_turns)
    assert json.loads(turn["result_json"])["model_alert"]["status"] == "unknown"
    scene.restart()
    scene.loops["runtime_work"] = {"running": False, "errors": {}}
    await scene.tick(MIN_INTERVAL)
    await scene.tick(MIN_INTERVAL)
    assert len(scene.sends()) == 1
    bot.call_api = send
    scene.provider._responder = scene.respond
    await _success(scene, "current")
    assert await scene.tick(MIN_INTERVAL) == ["finished"]
    assert len(scene.sends()) == 2
    assert len(await scene.rows(watchdog_issues)) == 2
    EVIDENCE["unknown_operational_notice"] = {"attempts": 1, "reports": 1, "issues": 2}


async def test_historical_failure_with_no_delivery(database, tmp_path):
    scene = await _blocked(database, tmp_path)
    async with database.immediate_session() as writer:
        await writer.execute(
            update(proactive_turns).values(
                attempts=2, reason="LLMError", result_json=json.dumps({"deliveries": []})
            )
        )
    scene.restart()
    await _success(scene, "current")
    scene.provider._responder = scene.respond
    assert await scene.tick(MIN_INTERVAL) == ["finished"]
    assert len(scene.sends()) == 1
    EVIDENCE["pre_upgrade"] = {"reports": 1}


@pytest.mark.parametrize("interruption", ["human", "revoked", "paused"])
async def test_interruption_during_last_model_request(database, tmp_path, interruption):
    scene = await _blocked(database, tmp_path)

    async def interrupted(**kwargs):
        if interruption == "human":
            token = kwargs["turn_token"]
            await scene.chat._turn_coordinator.notify_message(token.conversation_key)
        else:
            async with database.immediate_session() as writer:
                if interruption == "revoked":
                    await writer.execute(update(CanonicalPersonModel).values(is_superuser=False))
                else:
                    await writer.execute(update(PersonActiveRouteModel).values(paused=True))
        _fail(None)

    scene.turns._generate = interrupted
    await scene.tick(MIN_INTERVAL)
    assert not scene.sends()
    EVIDENCE["before_dispatch_" + interruption] = {"messages": 0}


@pytest.mark.parametrize("split", [True, False])
async def test_lost_report_receipt_does_not_get_operational_retry(
    database, tmp_path, monkeypatch, split
):
    scene = await _blocked(database, tmp_path)
    bot = scene.env.bot
    send = bot.call_api
    monkeypatch.setattr("yuki.social.service.random.uniform", lambda low, high: 0)

    async def lost(action, **params):
        if action == "send_private_msg" and "LOST" in str(params["message"]):
            bot.calls.append((action, params))
            raise RuntimeError("timeout after dispatch")
        return await send(action, **params)

    bot.call_api = lost

    def first_send_then_error(request):
        if any(message.role == "tool" for message in request.messages):
            _fail(request)
        text = "sent\nLOST" if split else "LOST"
        return _call("send", {"text": text}, "original")

    scene.provider._responder = first_send_then_error
    assert await scene.tick(MIN_INTERVAL) == ["unknown"]
    scene.restart()
    await _success(scene, "current")
    assert await scene.tick(MIN_INTERVAL) == []
    assert len(scene.sends()) == (2 if split else 1)
    [turn] = await scene.rows(proactive_turns)
    EVIDENCE[turn["reason"]] = {"attempts": turn["attempts"], "sends": len(scene.sends())}
