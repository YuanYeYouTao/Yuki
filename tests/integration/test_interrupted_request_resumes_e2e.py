"""E2E: a request that Yuki herself interrupted is sent again; the Work goes on.

Production fact (Work 26c562cf, plugin Job 1486): the owner's message arrived 15 s
after a plugin background Work had sent its request. The message cancelled that
request, the journal stayed ``dispatched``, and the Work failed with
``work_response_not_persisted``: the external event was never handled and nobody was
told. A deploy restart in the middle of a request ended Works the same way.

Failure cases written before the change:

I1 a chat message that cuts a plugin Work's request ends the Work: it fails, the Job
   fails, the external event is lost;
I2 a graceful shutdown in the middle of a request does the same to a root Work;
I3 or to a subtask's Work;
I4 the person's message waits for the request it interrupted instead of being
   answered first;
I5 the resumed Work is cut again by every further message, so a busy conversation
   starves it and buys the same request without end;
I6 resuming loses or doubles what the interrupted request carried: the goal, the
   external event, an earlier tool result, a staged instruction;
I7 the request budget is reset or counts something other than the requests sent;
I8 a private compaction request that was cut leaves the Work with neither the summary
   nor its original transcript (``context_compaction_outcome_unknown``);
I9 a Work the person stopped comes back and sends again.

Unchanged and covered elsewhere: a killed process and an unknown provider outcome are
never bought again (``test_lost_response_work_material_e2e``, ``test_work_paid_retry_e2e``).

Processor, Main, plugin worker, Work, WorkScheduler, compaction, Social and SQLite are
the product's own; only model replies are scripted. No paid call.
Artifact: ``test-results/interrupted-request-resumes-e2e.json``.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_execution_continuity_e2e import (
    ScriptedProvider,
    _call,
    _group,
    _private_scene,
)
from tests.integration.test_model_invocation_request_kind_e2e import oracle
from tests.integration.test_turn_drop_e2e import _replies
from tests.support.background_authority import approve_background_plugin
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.runtime_execution import make_child_executor, make_work_resumer
from tests.unit.test_history_dispatch_ownership import retry_due_now
from tests.unit.test_self_initiative_runtime import self_source

from yuki.domain.messages import ChatResponse
from yuki.plugin_host.background_turns import PluginBackgroundTurnWorker
from yuki.plugin_host.db_models import PluginBackgroundTurnJobModel
from yuki.runtime.subagent_repository import SubagentRepository
from yuki.runtime.subagent_schema import children
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_scheduler import WorkScheduler
from yuki.runtime.work_schema_v1 import journal, work
from yuki_plugin_sdk.models import NotificationTarget, PublishNotificationRequest

ARTIFACT = (
    Path(__file__).resolve().parents[2] / "test-results" / "interrupted-request-resumes-e2e.json"
)
RESULTS: dict[str, Any] = {}
PLUGIN = "test.interrupted-background"
EVENT = "EXTERNAL_EVENT: a comment asks for the release notes."
INTENT = "EXTERNAL_GOAL: answer the comment."
PARTS = ["PART_1 " + "independent branch; " * 4000, "PART_2 short", "PART_3 short"]


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {"suite": "tests/integration/test_interrupted_request_resumes_e2e.py", **RESULTS},
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


async def _plugin_worker(database, env, harness, chat):
    """One external event waiting for its background turn, and the worker that runs it."""
    notifications = await approve_background_plugin(
        database,
        plugin_id=PLUGIN,
        bot_user_id="80001",
        group_id="20001",
        creator_user_id="10001",
    )
    await notifications.publish(
        plugin_id=PLUGIN,
        request=PublishNotificationRequest(
            event_key="interrupted-event",
            event_type="fixture",
            external_source="fixture",
            target=NotificationTarget(
                target_type="group",
                target_id=env.space,
                conversation_id=env.context.conversation_id,
            ),
            occurred_at=datetime.now(UTC),
            summary=EVENT,
            ask_agent=True,
            agent_intent=INTENT,
        ),
    )
    return notifications, PluginBackgroundTurnWorker(
        repository=notifications,
        ledger=harness.ledger,
        runtime_config=chat._runtime_config,
        chat=chat,
        turns=chat._turn_coordinator,
        conversation_scopes=chat._conversation_scopes,
    )


def _scheduler(database, env, harness, chat, worker=None):
    resumer = make_work_resumer(
        WorkRepository(database),
        ledger=harness.ledger,
        scopes=chat._conversation_scopes,
        turns=chat._turn_coordinator,
        router=env.router,
        config=chat._runtime_config,
        generate_self=chat.generate_self_initiative,
        generate_wakeup=chat.generate_main_agent_wakeup,
        bindings=chat.runtime.bindings,
        concurrency=chat._concurrency,
    )
    if worker is not None:
        resumer.services = replace(resumer.services, resume_plugin=worker.resume_work)
    return WorkScheduler(WorkRepository(database), resumer.resume, chat_admission_enabled=True)


async def _one(database, table, *where) -> dict[str, Any]:
    async with database.read_session() as reader:
        return dict((await reader.execute(select(table).where(*where))).mappings().one())


def _text(request) -> str:
    return "\n".join(
        str(getattr(item, "content", "") or getattr(item, "output", "") or "")
        for item in (*request.messages, *request.continuation_items)
    )


def _pause_next(provider) -> int:
    number = len(provider.ownership) + 1
    provider.arrived[number] = asyncio.Event()
    provider.release[number] = asyncio.Event()
    return number


async def _settled(tasks) -> None:
    await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 20)


async def test_chat_message_interrupts_a_plugin_request_and_the_event_is_still_handled(
    database, tmp_path
):
    """I1, I4, I5, I6, I7: the production sequence, with a second message on the resumed request."""

    def respond(request):
        number = len(provider.requests)
        owner = provider.ownership[-1]
        if number == 1:
            # A read: a turn that already wrote something is not cut by a message at all.
            return _call("read_chat", {}, "earlier-read")
        if owner is None:
            user["requests"] += 1
            if user["requests"] % 2:  # each user turn: one reply, then it ends
                text = f"收到：{len(_replies(env)) + 1}"
                return _call("send", {"text": text}, f"reply-{number}")
            return "ok"
        return _call("manage_task", {"action": "finish", "result": "event handled"}, "finish")

    user = {"requests": 0}
    provider = ScriptedProvider(respond, pauses=(2,))
    env, harness, chat, _ = await _private_scene(database, tmp_path, provider)
    notifications, worker = await _plugin_worker(database, env, harness, chat)
    job = await notifications.claim_turn()
    background = asyncio.create_task(worker._execute(job))
    await provider.wait(2)
    before = await _one(database, work)

    # The owner writes while the plugin request is out: answered first, nothing released.
    first = await asyncio.wait_for(
        harness.processor.handle(_group(env, "@Yuki 在吗", "during-1"), MemorySender()), 10
    )
    await _settled([background])
    interrupted = await _one(database, work)
    answered = _replies(env)

    # The Work resumes; its repeated request meets another message.
    resumed_number = _pause_next(provider)
    await retry_due_now(database)
    scheduler = _scheduler(database, env, harness, chat, worker)
    drained = asyncio.create_task(scheduler.drain_once())
    resumed = "never"
    second = None
    waiter = asyncio.create_task(provider.arrived[resumed_number].wait())
    await asyncio.wait({waiter, drained}, timeout=10, return_when="FIRST_COMPLETED")
    if waiter.done():
        resumed = "sent"
        follow = asyncio.create_task(
            harness.processor.handle(_group(env, "@Yuki 还在吗", "during-2"), MemorySender())
        )
        await asyncio.sleep(0.3)
        cut_again = drained.done()
        provider.release[resumed_number].set()
        second = (await asyncio.wait_for(follow, 10)).reason
        await _settled([drained])
    else:
        waiter.cancel()
        cut_again = None
    final = await _one(database, work)
    # The Job follows its Work on the worker's own maintenance.
    await notifications.reconcile_terminal_turns()
    job_row = await _one(database, PluginBackgroundTurnJobModel.__table__)

    owned = [index for index, owner in enumerate(provider.ownership) if owner == before["id"]]
    entered = [_text(provider.entered[index]) for index in owned]
    facts = {
        "first_message": first.reason,
        "answered_before_the_work_resumed": answered,
        "after_interruption": [interrupted["state"], interrupted["reason"]],
        "resumed_request": resumed,
        "second_message": second,
        "cut_again_by_second_message": cut_again,
        "final": [final["state"], final["reason"]],
        "work_requests_sent": len(owned),
        "work_requests_counted": final["model_requests"],
        "event_in_each_work_request": [text.count(EVENT) for text in entered],
        # The result the cut request would have read, handed over once as evidence.
        "unread_tool_round_in_each_work_request": [
            text.count("work_unobserved_tool_round") for text in entered
        ],
        "replies": _replies(env),
        "job": job_row["status"],
    }
    RESULTS["chat_message"] = facts
    assert facts == {
        "first_message": "chat",
        "answered_before_the_work_resumed": ["收到：1"],
        "after_interruption": ["queued", "activation_cancelled"],
        "resumed_request": "sent",
        "second_message": "chat",
        "cut_again_by_second_message": False,
        "final": ["completed", "completed"],
        "work_requests_sent": 3,
        "work_requests_counted": 3,
        "event_in_each_work_request": [1, 1, 1],
        "unread_tool_round_in_each_work_request": [0, 0, 1],
        "replies": ["收到：1", "收到：2"],
        "job": "completed",
    }


async def test_a_stopped_work_does_not_come_back(database, tmp_path):
    """I9: the same cut, but the person said stop."""

    def respond(request):
        if len(provider.requests) == 1:
            return _call("manage_task", {"action": "start", "goal": INTENT}, "accept")
        return _call("send", {"text": "SENT_AFTER_STOP"}, "late")

    provider = ScriptedProvider(respond, pauses=(2,))
    env, harness, chat, _ = await _private_scene(database, tmp_path, provider)
    notifications, worker = await _plugin_worker(database, env, harness, chat)
    background = asyncio.create_task(worker._execute(await notifications.claim_turn()))
    await provider.wait(2)
    stopped = await asyncio.wait_for(
        harness.processor.handle(_group(env, "/ai stop", "stop"), MemorySender()), 10
    )
    provider.release[2].set()
    await _settled([background])
    after_stop = await _one(database, work)
    sent = len(provider.ownership)
    await retry_due_now(database)
    await _scheduler(database, env, harness, chat, worker).drain_once()
    facts = {
        "command": stopped.reason,
        "state": after_stop["state"],
        "final_state": (await _one(database, work))["state"],
        "requests_after_stop": len(provider.ownership) - sent,
        "replies": _replies(env),
    }
    RESULTS["stopped_by_the_person"] = facts
    assert facts == {
        "command": "command_stop",
        "state": "cancelled",
        "final_state": "cancelled",
        "requests_after_stop": 0,
        "replies": [],
    }


async def test_a_subtask_cut_by_shutdown_asks_again_and_reports(database, tmp_path):
    """I3, I6, I7: the subtask worker is stopped in the middle of its second request."""

    def respond(request):
        number = len(provider.requests)
        if number == 1:
            return _call("set_short_note", {"slot": 1, "text": "CHILD_NOTE"}, "note")
        return ChatResponse("CHILD_RESULT", 0)

    provider = ScriptedProvider(respond, pauses=(2,))
    source, _admissions, _binding = await self_source(database)
    harness = build_harness(
        database,
        make_settings(
            database.url,
            runtime_work_enabled=True,
            enabled_groups_csv="2001",
            subagents_enabled=True,
        ),
        provider,
    )
    bind_main_contract(harness, tmp_path)
    chat = harness.processor._chat
    repository = WorkRepository(database)
    lease = await repository.acquire(source.conversation_id, source.generation)
    root = await repository.accept(
        lease,
        source_key=f"initiative:{source.initiative_run_id}",
        source=source,
        goal="PARENT_GOAL",
    )
    child = await SubagentRepository(repository).start(
        lease, root["id"], "child", {"goal": "CHILD_GOAL"}, admission_enabled=True
    )
    await repository.release(lease)
    executor = make_child_executor(
        repository,
        chat=chat,
        config=chat._runtime_config,
        runner=chat.runtime.runner,
        load_tools=chat.runtime.runner.main_contract.definitions,
    )
    running = asyncio.create_task(executor.run(child))
    await provider.wait(2)
    running.cancel("yuki_runtime_shutdown")
    await _settled([running])
    interrupted = await repository.get(child)
    await retry_due_now(database)
    async with database.immediate_session() as writer:
        await writer.execute(update(children).values(lease_until=0))
    outcome = await executor.run(child)
    final = await repository.get(child)
    second, repeated = (_text(provider.entered[index]) for index in (1, 2))
    facts = {
        "after_interruption": [interrupted["state"], interrupted["reason"]],
        "failure": outcome,
        "final": [final["state"], final["reason"]],
        "requests_sent": len(provider.ownership),
        "requests_counted": final["model_requests"],
        "tool_calls": final["tool_calls"],
        "goal_and_result_repeated": [
            repeated.count(marker) == second.count(marker) > 0
            for marker in ("CHILD_GOAL", "CHILD_NOTE")
        ],
    }
    RESULTS["subtask_shutdown"] = facts
    assert facts == {
        "after_interruption": ["queued", "activation_cancelled"],
        "failure": None,
        "final": ["completed", "completed"],
        "requests_sent": 3,
        "requests_counted": 3,
        "tool_calls": 1,
        "goal_and_result_repeated": [True, True],
    }


async def test_a_cut_compaction_continues_from_the_input_it_kept(database, tmp_path):
    """I8: the request that was cut is the Work's own compaction."""
    state = {"parts": 0, "compactions": 0}
    kinds: list[str] = []
    cut = asyncio.Event()

    def respond(request):
        kind = oracle(request)
        kinds.append(kind)
        if kind != "main":
            return ChatResponse(f"SUMMARY: {len(PARTS)} parts were sent.", 0)
        control = current_work_control.get()
        if control is None or control.current is None:
            return _call("manage_task", {"action": "start", "goal": "LONG_GOAL"}, "accept")
        if state["parts"] < len(PARTS):
            state["parts"] += 1
            return _call("send", {"text": PARTS[state["parts"] - 1]}, f"part-{state['parts']}")
        return _call("manage_task", {"action": "finish", "result": "all sent"}, "finish")

    provider = ScriptedProvider(respond)
    env, harness, chat, _ = await _private_scene(
        database, tmp_path, provider, context_compact_trigger_tokens=30000
    )
    complete = provider._complete

    async def cut_first_compaction(request):
        if oracle(request) == "execution_compact" and not cut.is_set():
            provider.ownership.append("cut")
            provider.entered.append(request)
            cut.set()
            await asyncio.Event().wait()
        return await complete(request)

    provider._complete = cut_first_compaction
    turn = asyncio.create_task(
        harness.processor.handle(_group(env, "@Yuki LONG_GOAL", "long"), MemorySender())
    )
    await asyncio.wait_for(cut.wait(), 30)
    turn.cancel("yuki_runtime_shutdown")
    await _settled([turn])
    interrupted = await _one(database, work)
    phase = (await _one(database, journal))["phase"]
    sent_before = len(provider.entered)
    delivered = _replies(env)
    scheduler = _scheduler(database, env, harness, chat)
    for _ in range(3):
        await retry_due_now(database)
        await asyncio.wait_for(scheduler.drain_once(), 30)
    final = await _one(database, work)
    mains = [item for item in provider.entered[sent_before:] if oracle(item) == "main"]
    facts = {
        "after_interruption": [interrupted["state"], interrupted["reason"], phase],
        "delivered_before": len(delivered),
        "resumed_kinds": [oracle(item) for item in provider.entered[sent_before:]],
        "goal_in_first_main": bool(mains) and "LONG_GOAL" in _text(mains[0]),
        "final": [final["state"], final["reason"]],
        # A long part leaves as several messages; its marker opens the first one.
        "each_part_sent_once": [
            sum(marker in text for text in _replies(env))
            for marker in ("PART_1", "PART_2", "PART_3")
        ]
        == [1, 1, 1],
        "requests_sent": len(provider.entered),
        "requests_counted": final["model_requests"],
    }
    RESULTS["compaction_cut"] = facts
    assert facts["after_interruption"] == ["queued", "activation_cancelled", "paired"], facts
    assert facts["final"] == ["completed", "completed"], facts
    assert facts["goal_in_first_main"] and facts["each_part_sent_once"], facts
    assert facts["requests_counted"] == facts["requests_sent"], facts
