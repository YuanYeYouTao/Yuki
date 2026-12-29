"""I1–I2. A notification must reach the entry a Work is actually waiting in.

Failure cases fixed before implementation:
* The only grant belongs to a sibling topic or another private entry. A null
  legacy Conversation, stopped installation or lost grant also cannot publish.
  Conversely, a valid entry remains usable when both are present.
* Revoke may race registration, publication, partial matching and the clock.
  Replaying the accepted call must neither extend it nor bind a different wait.
* any loses a branch, not its other clocks, watermarks or deadline. all must
  keep actual evidence and report the missed required source only once.
  Pause holds a signal. Cancel, disabled principal, a generation change or
  a later grant never resurrect anything.
* Boot twice over pre-upgrade invalidation. Only the original decision and
  exact recorded grant loss prove that the old binding can be settled.

Real SQLite, Host grant and publication, Work and scheduler. The group path
starts with inbound chat and ends on the next Main request. No live platform.
Each scenario writes a decision trace in test-results/phase2/inbox.
"""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import update
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_work_completion_lookup_e2e import Script, start
from tests.integration.test_work_foreground_e2e import _drain, _reopen
from tests.integration.test_work_tool_surface_e2e import _running_work
from tests.support.notification_fixture import BRANCH, PLUGIN, install
from tests.support.person_merge import merge_persons
from tests.support.work_sources import message_source

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.conversation.hydrate import ensure_canonical_conversation
from yuki.identity.canonical_repository import (
    create_person_binding,
    create_presence,
    create_space_binding,
    find_identity_binding,
)
from yuki.identity.db_models import CanonicalPersonModel
from yuki.plugin_host.db_models import PluginBackgroundTargetGrantModel as Grant
from yuki.plugin_host.db_models import PluginBackgroundTurnJobModel
from yuki.plugin_host.ownership import PluginOwnershipError
from yuki.plugin_host.repository import PluginInstallationRepository
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_management import manage_work
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_scheduler import WorkScheduler
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits
from yuki_plugin_sdk.errors import PluginPermissionError
from yuki_plugin_sdk.models import NotificationTarget, PublishNotificationRequest


@pytest.fixture
def trace(request):
    facts = {}
    yield facts
    root = Path(__file__).resolve().parents[2] / "test-results" / "phase2" / "inbox"
    root.mkdir(exist_ok=True, parents=True)
    (root / (request.node.name + ".json")).write_text(json.dumps(facts, indent=2) + "\n")


async def grant(repo, target, presence, person):
    result = await repo.grant_target(
        plugin_id=PLUGIN,
        target=target,
        bot_user_id="80001",
        created_by_user_id=person,
        presence_id=presence,
    )
    assert result.enabled


async def publish(repo, target, key="first"):
    return await repo.publish(
        plugin_id=PLUGIN,
        request=PublishNotificationRequest(
            event_key=key,
            event_type="done",
            external_source="fixture",
            target=target,
            occurred_at=datetime.now(UTC),
            summary="fixture completion",
            ask_agent=True,
            resume_waiting_work=True,
        ),
    )


async def entries(database, kind):
    now = datetime.now(UTC)
    async with database.immediate_session() as writer:
        creator = await find_identity_binding(writer, "1001")
        bots = [
            await create_presence(writer, external_account_id=bot, platform="telegram", now=now)
            for bot in ("80001", "80002")
        ]
        if kind == "private":
            owner = await create_person_binding(
                writer, external_account_id="57", display_name="P", now=now, platform="telegram"
            )
            conversations = [
                await ensure_canonical_conversation(
                    writer,
                    kind="private",
                    person_id=owner.person_id,
                    identity_binding_id=owner.id,
                    presence_id=bot.id,
                    primary_scope_key=f"telegram:bot:{bot.external_account_id}:private:57",
                )
                for bot in bots
            ]
            target_id = owner.person_id
        else:
            owner = await create_space_binding(
                writer,
                external_space_id="-10099",
                name="G",
                enabled=True,
                autonomous_enabled=False,
                require_mention=True,
                now=now,
                platform="telegram",
            )
            conversations = [
                await ensure_canonical_conversation(
                    writer,
                    kind="space",
                    space_id=owner.space_id,
                    space_binding_id=owner.id,
                    thread_id=topic,
                    primary_scope_key=f"telegram:bot:80001:group:-10099:thread:{topic}",
                )
                for topic in ("10", "20")
            ]
            target_id = owner.space_id
            bots[1] = bots[0]
    targets = [
        NotificationTarget(
            target_type=kind, target_id=target_id, conversation_id=item.conversation_id
        )
        for item in conversations
    ]
    return creator.person_id, bots, targets


@pytest.mark.parametrize("kind", ["group", "private"])
@pytest.mark.parametrize("case", ["sibling", "both", "missing_id", "implicit", "stopped"])
async def test_entry_matches_publication(database, trace, kind, case):
    person, bots, (a, b) = await entries(database, kind)
    repo = await install(database)
    if case in {"both", "sibling"}:
        await grant(repo, b, bots[1].id, person)
    if case != "sibling":
        await grant(repo, a, bots[0].id, person)
    if case == "implicit" and kind == "private":
        # The original human was explicitly merged after the grant was made.
        async with database.immediate_session() as writer:
            await merge_persons(writer, a.target_id, person)
        a = a.model_copy(update={"target_id": person})
    if case == "stopped":
        await PluginInstallationRepository(database).set_status(PLUGIN, status="approved")
    if case == "missing_id":
        async with database.immediate_session() as writer:
            await writer.execute(update(Grant).values(canonical_conversation_id=None))
    works = WorkRepository(database)
    lease = await works.acquire(a.conversation_id, 1)
    assert lease

    async def validate():
        assert await works.valid(lease)

    control = WorkControl(
        works,
        lease,
        "entry",
        message_source(actor_person_id=person, principal_kind="person"),
        validate,
        deployment=WorkDeployment(subagents_enabled=True),
    )
    await control.execute("manage_task", {"action": "start", "goal": "fixture"}, "start")
    result = await control.tool_outcome("wait", {"for": [BRANCH]}, "wait")
    if not result.ok:
        assert result.error_code == "plugin_wait_target_not_granted"
    trace["accepted"] = result.ok
    await control.settle(pending_inputs=False)
    await works.release(lease)
    binding = WorkWaitRepository(works)
    if case in {"sibling", "both"}:
        assert (await publish(repo, b)).event_created
        desc = await binding.describe(control.current["id"])
        assert not desc or desc["status"] == "active"
    try:
        receipt = await publish(
            repo, a.model_copy(update={"conversation_id": None}) if case == "implicit" else a
        )
    except (PluginOwnershipError, PluginPermissionError):
        trace["published"] = False
    else:
        trace["published"] = receipt.event_created
    desc = await binding.describe(control.current["id"])
    trace["status"] = desc["status"] if desc else None
    assert trace["accepted"] == trace["published"] == (case in {"both", "implicit"})
    assert trace["status"] == ("delivered" if trace["published"] else None)


@pytest.mark.parametrize("order", ["replay", "concurrent", "revoke_first", "resolved"])
async def test_original_wait_survives_authority_change(database, tmp_path, trace, order):
    env, works, lease, control = await _running_work(database, tmp_path)
    repo = await install(database)
    target = NotificationTarget(
        target_type="group", target_id=env.space, conversation_id=lease.conversation_id
    )
    await grant(repo, target, env.presence, env.person)
    args = {"for": [BRANCH, {"seconds": 3600}, {"message": True}]}

    if order == "resolved":
        args = {"for": [BRANCH]}

    async def register():
        result = await control.tool_outcome("wait", args, "same")
        if not result.ok:
            assert result.error_code == "plugin_wait_target_not_granted"
            return "refused"
        return result.model_payload()["status"]

    revoke = repo.revoke_target(plugin_id=PLUGIN, target=target)
    original = None
    if order == "concurrent":
        first, _ = await asyncio.gather(register(), revoke)
    elif order == "revoke_first":
        await revoke
        first = await register()
    else:
        first = await register()
        (original,) = await scene._rows(database, waits)
        await revoke
    trace["calls"] = [first, await register()]
    assert trace["calls"][0] == trace["calls"][1]
    if first == "waiting":
        (current,) = await scene._rows(database, waits)
        assert current["id"] == control.accepted["wait_id"]
        if order == "resolved":
            assert current["status"] == "delivered"
            assert (
                len(
                    [
                        row
                        for row in await scene._rows(database, inputs)
                        if row["source_key"] == f"wait:{current['id']}"
                    ]
                )
                == 1
            )
            await works.release(lease)
            return
        assert current["status"] == "active"
        assert [c["kind"] for c in json.loads(current["conditions_json"])] == [
            "time_due",
            "conversation",
        ]
        if original:
            assert current["request_json"] == original["request_json"]
            assert (
                json.loads(current["conditions_json"])
                == json.loads(original["conditions_json"])[1:]
            )
        conflict = await control.tool_outcome("wait", {"for": [BRANCH]}, "same")
        assert not conflict.ok and conflict.error_code == "wait_call_conflict"
    else:
        assert order != "replay" and not await scene._rows(database, waits)
    await works.release(lease)


@pytest.mark.parametrize(
    "case",
    [
        "timer",
        "partial",
        "deadline",
        "only",
        "required",
        "paused",
        "cancelled",
        "expired",
        "regrant",
        "legacy",
        "unproven",
        "disabled",
        "generation",
        "before",
        "concurrent",
    ],
)
async def test_revoke_one_wait_branch(database, tmp_path, trace, case):
    script = Script({"responses": [], "inputs": []})
    env, harness, _, settings = await scene._private_scene(database, tmp_path, script.provider)
    repo = await install(database)
    target = NotificationTarget(
        target_type="group", target_id=env.space, conversation_id=env.context.conversation_id
    )
    await grant(repo, target, env.presence, env.person)
    now = datetime.now(UTC)
    args = {"all": case in {"partial", "required"}, "for": [BRANCH]}
    if case not in {"only", "deadline"}:
        args["for"].append({"seconds": 3600})
    if case in {"deadline", "expired"}:
        args["deadline"] = (now + timedelta(hours=1 if case == "deadline" else -1)).isoformat()
    msg = scene._group(env, "请等事件或计时结束后继续", "wait-request")
    await script.turn(harness, msg, start("等待", "start"), ("wait", args, "observe"))
    (parent,) = await scene._rows(database, work)
    (original,) = await scene._rows(database, waits)
    assert parent["state"] == "waiting_external"
    assert json.loads(parent["checkpoint_json"])["accepted_control"]["wait_id"] == original["id"]
    if case == "partial":
        assert not (await publish(repo, target)).agent_turn_enqueued
    if case in {"paused", "cancelled"}:
        async with database.immediate_session() as writer:
            await manage_work(
                writer, parent["id"], parent["revision"], "pause" if case == "paused" else "cancel"
            )
    wr = WorkWaitRepository(WorkRepository(database))
    future = (now + timedelta(hours=2)).timestamp()
    if case == "before":
        assert await wr.deliver_due(now=future) == 1
    if case in {"legacy", "unproven"}:
        now = datetime.now(UTC)
        async with database.immediate_session() as writer:
            await writer.execute(
                update(waits).values(status="invalidated", updated=now.timestamp())
            )
            if case == "legacy":
                await writer.execute(update(Grant).values(enabled=False, updated_at=now))
        for _ in range(2):
            scheduler = WorkScheduler(WorkRepository(database), None, chat_admission_enabled=True)
            await scheduler.start()
            await scheduler.close()
    elif case == "concurrent":
        await asyncio.gather(
            repo.revoke_target(plugin_id=PLUGIN, target=target), wr.deliver_due(now=future)
        )
    else:
        assert await repo.revoke_target(plugin_id=PLUGIN, target=target)
    (after,) = await scene._rows(database, waits)
    trace["after_revoke"] = after["status"]
    assert after["id"] == original["id"] and after["request_json"] == original["request_json"]
    if case == "regrant":
        await grant(repo, target, env.presence, env.person)
        assert (await publish(repo, target)).event_created
        assert (await wr.describe(parent["id"]))["status"] == "active"
    elif case != "unproven":
        with pytest.raises(PluginPermissionError):
            await publish(repo, target, "denied")
    if case in {"disabled", "generation"}:
        async with database.immediate_session() as writer:
            if case == "disabled":
                await writer.execute(
                    update(CanonicalPersonModel)
                    .where(CanonicalPersonModel.id == original["principal_id"])
                    .values(enabled=False)
                )
            else:
                await writer.execute(
                    update(CanonicalConversationModel)
                    .where(CanonicalConversationModel.id == original["conversation_id"])
                    .values(generation=1 + original["generation"])
                )
    if case == "deadline":
        assert await wr.deliver_due(now=now.timestamp() + 60) == 0
    if case in {"required", "only", "expired"}:
        assert after["status"] == ("expired" if case == "expired" else "delivered")
    await wr.deliver_due(now=future)
    assert await wr.deliver_due(now=future + 1) == 0
    (final,) = await scene._rows(database, waits)
    signals = [
        json.loads(json.loads(i["payload_json"])["text"])
        for i in await scene._rows(database, inputs)
        if i["source_key"] == f"wait:{original['id']}"
    ]
    trace["signals"] = [s["reason"] for s in signals]
    trace["wait"] = final["status"]
    if case in {"cancelled", "unproven", "generation"}:
        assert not signals
        assert final["status"] == ("cancelled" if case == "cancelled" else "invalidated")
        return
    assert len(signals) == 1
    signal = signals[0]
    if case in {"deadline", "expired"}:
        assert signal["reason"] == "deadline"
    elif case in {"required", "only"}:
        assert signal["reason"] == "plugin_grant_revoked"
        assert signal["conditions"][0]["matched"] is None
        assert signal["conditions"][0]["unavailable"] == signal["reason"]
    else:
        assert signal["reason"] == "signal"
        assert signal["conditions"][-1]["matched"]["kind"] == "time_due"
    if case == "partial":
        assert signal["conditions"][0]["matched"]["kind"] == "plugin_event"
        (job,) = await scene._rows(database, PluginBackgroundTurnJobModel.__table__)
        assert job["status"] == "cancelled" and job["model_requests"] == 0
    if case == "paused":
        (paused,) = await scene._rows(database, work)
        assert paused["state"] == "suspended"
        async with database.immediate_session() as writer:
            await manage_work(writer, parent["id"], paused["revision"], "resume")
    new, router = _reopen(database, settings, script.provider, env)
    script.queue.append("NO_REPLY")
    if case == "disabled":
        from types import SimpleNamespace

        from tests.integration.test_automation_lifecycle import resumer

        works = WorkRepository(database)
        resume = resumer(
            SimpleNamespace(works=works, env=env, chat=new.processor._chat, settings=settings)
        )
        scheduler = WorkScheduler(works, resume.resume, chat_admission_enabled=True)
        await scheduler.drain_once()
        await scheduler.drain_once()
    else:
        for _ in range(2):
            await _drain(database, new, router)
    (settled,) = await scene._rows(database, work)
    trace["state"] = settled["state"]
    if case == "disabled":
        # Its real timer signal remains in the audit trail. Original source
        # validation must settle the invalid actor without another model call.
        assert script.queue == ["NO_REPLY"]
        assert settled["state"] == "failed"
        return
    assert settled["state"] == "completed"
    assert not script.queue and "accepted_control" not in json.loads(settled["checkpoint_json"])
