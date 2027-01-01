"""Exercise real Main boundaries for #1015 and #1018. See phase1-inbox.md."""

import asyncio
import gzip
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_automation_lifecycle import resumer
from tests.support.automation_unified_delivery_helpers import setup_run
from tests.support.canonical_identity import ensure_person
from tests.support.event_seed import seed_scoped_event

from yuki.domain.conversations import ConversationScope
from yuki.domain.messages import AttachmentKind, MessageAttachment, SenderIdentity
from yuki.execution_trace.db_models import ExecutionTraceEntryModel as Trace
from yuki.execution_trace.recorder import TraceRecorder
from yuki.persistence.models import AutomationRunModel, ChatEventModel
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_scheduler import WorkScheduler
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_wait_schema import waits
from yuki.social.db_models import SocialOperationModel


@pytest.fixture
def timeline(request):
    data = {}
    yield data
    folder = Path("test-results/private-schedule-group-delta")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{request.node.name}.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


class _Provider(scene.ScriptedProvider):
    """Mark the scripted provider's actual start and return, including test pauses."""

    def __init__(self, responder, *, pauses=()):
        super().__init__(responder, pauses=pauses)
        self.requests_at = []

    async def _complete(self, request):
        step = {"start": datetime.now(UTC).isoformat()}
        self.requests_at.append(step)
        response = await super()._complete(request)
        step["return"] = datetime.now(UTC).isoformat()
        return response


def _image(message):
    return replace(
        message,
        segments=({"type": "image", "data": {"file": "fixture.png"}},),
        attachments=(MessageAttachment(AttachmentKind.IMAGE, "image", file="fixture.png"),),
    )


async def _phases(database):
    async with database.read_session() as reader:
        entries = list(await reader.scalars(select(Trace).order_by(Trace.id)))
    phases = []
    for row in entries:
        step = dict(
            at=row.created_at.isoformat(),
            kind=row.kind,
            origin=row.origin,
            trigger=row.source_event_id,
            delivered=row.delivered_event_id,
        )
        if row.kind in {"conversation_lock", "phase_metrics", "model_phases", "tool_disposition"}:
            step["metrics"] = json.loads(gzip.decompress(row.payload_gzip))["data"]
        phases.append(step)
    return phases


def _lines(request, event):
    return [
        line
        for message in request.messages
        if message.role == "user"
        for line in (message.content or "").splitlines()
        if line.startswith((f"#{event}>", f"#{event}|"))
    ]


@pytest.mark.parametrize("owned", [False, True], ids=["rootless", "root"])
@pytest.mark.parametrize("media", [False, True], ids=["question", "image"])
async def test_private_schedule_and_ordinary_owner(
    database, tmp_path, monkeypatch, timeline, owned, media
):
    order = []
    inspection = []
    created = False

    def respond(request):
        control = current_work_control.get()
        if control is not None and control.source.origin == "scheduled_automation":
            inspection.append(request)
            if owned and len(inspection) == 1:
                order.append("start")
                return scene._call("manage_task", {"action": "start", "goal": "检查报告"}, "start")
            if "read" not in order:
                order.append("read")
                return scene._call("get_schedules", {}, "read")
            order.append("finish")
            return "巡检结束"
        if not created:
            return scene._automation_create("reminder") if len(provider.entered) == 1 else "done"
        order.append("ordinary")
        return scene._call("send", {"text": "收到", "end_turn": True}, "reply")

    provider = _Provider(respond)
    env, harness, chat, settings = await scene._private_scene(database, tmp_path, provider)
    _, clock, dispatch = await scene._automation(env, chat, settings, database)
    await scene._create_reminder(env, harness, "original")
    chat.runtime.runner._models.traces = TraceRecorder(database)
    initial = database.sqlite_diagnostics.snapshot()
    created = True
    pause_at = len(provider.entered) + 1 + int(owned)
    provider.arrived[pause_at] = asyncio.Event()
    provider.release[pause_at] = asyncio.Event()
    clock.advance(2)
    ready = asyncio.Event()
    lock_for = chat._concurrency._lock_for

    async def on_lock(key):
        lock = await lock_for(key)
        if lock.locked():
            ready.set()
        return lock

    async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
        tasks.create_task(dispatch())
        await provider.wait(pause_at)
        message = scene._private(env, "" if media else "另一个项目进度如何", "guest")
        monkeypatch.setattr(chat._concurrency, "_lock_for", on_lock)
        user = tasks.create_task(
            harness.processor.handle(_image(message) if media else message, MemorySender())
        )
        user.add_done_callback(lambda _: ready.set())
        await ready.wait()
        provider.release[pause_at].set()
    event = await scene._event_id(database, "guest")
    admission = await harness.processor.ordinary_admissions.get(event)
    case = SimpleNamespace(works=chat._work_repository, chat=chat, env=env, settings=settings)
    await WorkScheduler(case.works, resumer(case).resume, chat_admission_enabled=True).drain_once()
    async with database.read_session() as reader:
        run = (await reader.scalars(select(AutomationRunModel))).one()
    assigned = await scene._rows(database, inputs, inputs.c.event_id == event)
    timings = database.sqlite_diagnostics.snapshot()
    before_user = order.index("ordinary") if "ordinary" in order else len(order)
    visible = [_lines(req, event) for req in inspection[:before_user]]
    timeline.update(
        order=order,
        admission=admission.route,
        event=event,
        owner=admission.work_id,
        assignment=[row["kind"] for row in assigned],
        schedule_before_ordinary=visible,
        status=run.status,
        paid=run.llm_calls,
        sends=len(scene._private_sends(env)),
        ordinary_result=user.result().reason,
        request_events=[_lines(req, event) for req in provider.entered],
        model=provider.requests_at,
        trace=await _phases(database),
        sqlite_seconds={k: v["seconds"] - initial[k]["seconds"] for k, v in timings.items()},
    )
    assert admission.route == "ordinary" and not assigned
    assert user.result().reason == "chat"
    assert order == (
        ["start", "read", "ordinary", "finish"] if owned else ["read", "finish", "ordinary"]
    )
    assert not any(visible)
    assert timeline["sends"] == 1
    assert [row["origin"] for row in timeline["trace"] if row["delivered"]] == ["user_message"]
    assert run.status == "succeeded" and run.llm_calls == len(inspection)
    assert "五分钟后提醒我" in scene._plain(inspection[0])
    assert any(timeline["request_events"])


@pytest.mark.parametrize("explicit", [True, False], ids=["reply", "message"])
async def test_private_schedule_wait(database, tmp_path, timeline, explicit):
    created = False
    question = None
    resumed = []
    scheduled_steps = iter(
        ["start", "ask", "wait", "finish"] if explicit else ["start", "wait", "finish"]
    )

    def respond(request):
        nonlocal question
        control = current_work_control.get()
        if not created:
            return scene._automation_create("reminder") if len(provider.entered) == 1 else "done"
        if control is None or control.source.origin != "scheduled_automation":
            return "ordinary"
        step = next(scheduled_steps)
        if step == "start":
            return scene._call("manage_task", {"action": "start", "goal": "检查报告"}, "start")
        if step == "ask":
            return scene._call("send", {"text": "继续？"}, "ask")
        if step == "wait":
            condition = {"message": True}
            if explicit:
                question = scene._tool_results(request)["ask"]["event_id"]
                condition = {"question_event_id": question}
            return scene._call("wait", {"for": [condition]}, "wait")
        resumed.append(request)
        return "done"

    provider = scene.ScriptedProvider(respond)
    env, harness, chat, settings = await scene._private_scene(database, tmp_path, provider)
    _, clock, dispatch = await scene._automation(env, chat, settings, database)
    await scene._create_reminder(env, harness, "original")
    created = True
    clock.advance(2)
    await dispatch()
    (schedule,) = await scene._rows(database, work, work.c.state == "waiting_user")
    owner = schedule["id"]
    answer = scene._private(env, "继续处理", "answer")
    if explicit:
        async with database.read_session() as reader:
            sent = await reader.get(ChatEventModel, question)
        answer = replace(
            answer, reply_to_event_id=question, reply_to_message_id=sent.native_message_id
        )
    await harness.processor.handle(answer, MemorySender())
    event = await scene._event_id(database, "answer")
    admission = await harness.processor.ordinary_admissions.get(event)
    case = SimpleNamespace(works=chat._work_repository, chat=chat, env=env, settings=settings)
    await WorkScheduler(case.works, resumer(case).resume, chat_admission_enabled=True).drain_once()
    (wait,) = await scene._rows(database, waits, waits.c.work_id == owner)
    (item,) = await scene._rows(database, inputs, inputs.c.work_id == owner)
    timeline.update(
        event=event,
        route=admission.route,
        wait=wait["status"],
        kind=item["kind"],
        owned=admission.work_id == owner,
        observed=[_lines(req, event) for req in resumed],
    )
    assert wait["status"] == "delivered"
    assert json.loads(wait["conditions_json"])[0]["matched"]["event_id"] == event
    assert timeline["owned"] is explicit
    assert item["kind"] == ("message" if explicit else "control")
    assert len(resumed) == 1


async def test_group_schedule_still_sees_observations(database, tmp_path, timeline):
    provider = scene.ScriptedProvider(
        lambda _: (
            scene._call("get_schedules", {}, "read") if len(provider.entered) == 1 else "done"
        ),
        pauses={1},
    )
    case = await setup_run(
        database, tmp_path, provider=provider, conversation_auto_reply_enabled=False
    )
    case.clock.advance(2)
    async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
        scheduled = tasks.create_task(case.dispatch())
        await provider.wait(1)
        message = replace(scene._group(case.env, "刚才的报告", "guest"), mentions_bot=False)
        observed = await case.harness.processor.handle(message, MemorySender())
        provider.release[1].set()
    event = await scene._event_id(database, "guest")
    timeline.update(event=event, visible=[_lines(req, event) for req in provider.entered])
    assert observed.reason == "group_observed"
    assert scheduled.result().status == "succeeded"
    assert not timeline["visible"][0] and timeline["visible"][1]


@pytest.mark.parametrize(
    "case",
    [
        "before",
        "quote",
        "after",
        "another",
        "plain",
        "during_model",
        "awaiting_confirmation",
        "after_confirmation",
        "thread",
        "removed",
    ],
)
async def test_group_question_and_passive_media(database, tmp_path, timeline, case):
    immediate = case in {"during_model", "awaiting_confirmation", "after_confirmation"}

    def respond(_):
        if len(provider.entered) == 1 and not immediate:
            return scene._call("get_tasks", {}, "lookup")
        return scene._call("send", {"text": "群消息回复", "end_turn": True}, "reply")

    provider = _Provider(respond, pauses={1})
    env, harness, chat, _ = await scene._private_scene(
        database, tmp_path, provider, conversation_auto_reply_enabled=False
    )
    chat.runtime.runner._models.traces = TraceRecorder(database)
    accepted, confirm = asyncio.Event(), asyncio.Event()
    call = env.bot.call_api

    async def gateway(action, **params):
        result = await call(action, **params)
        if action == "send_group_msg":
            timeline["accepted_at"] = datetime.now(UTC).isoformat()
            timeline["wire_text"] = "".join(
                part["data"]["text"] for part in params["message"] if part["type"] == "text"
            )
            accepted.set()
            await confirm.wait()
            timeline["acknowledged_at"] = datetime.now(UTC).isoformat()
        return result

    env.bot.call_api = gateway
    question = scene._group(env, "帮我看一下", "question")
    passive = replace(
        scene._group(env, "另一件事" if case == "plain" else "", "guest"), mentions_bot=False
    )
    if case != "plain":
        passive = _image(passive)
    if case == "another":
        async with database.immediate_session() as writer:
            other = await ensure_person(writer, "10002")
        passive = replace(
            passive, sender=SenderIdentity("10002", nickname="Other"), person_id=other
        )

    async def observe():
        if case == "thread":
            entry = await seed_scoped_event(
                env.service.writer,
                scope=ConversationScope.group("80001", "20001", thread_id="other"),
                origin_key="other",
                sender_user_id="10001",
                direction="inbound",
                content="其他话题图片",
                segments=passive.segments,
            )
            return entry.event.id
        result = await harness.processor.handle(passive, MemorySender())
        assert result.reason == "group_observed"
        return await scene._event_id(database, "guest")

    early = case in {"before", "quote"}
    if early:
        event = await observe()
        if case == "quote":
            question = replace(question, reply_to_event_id=event, reply_to_message_id="guest")
    async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
        answer = tasks.create_task(harness.processor.handle(question, MemorySender()))
        await provider.wait(1)
        if not early and case not in {"awaiting_confirmation", "after_confirmation"}:
            event = await observe()
            if case == "removed":
                async with database.immediate_session() as writer:
                    await writer.delete(await writer.get(ChatEventModel, event))
        provider.release[1].set()
        await accepted.wait()
        if case == "awaiting_confirmation":
            event = await observe()
        async with database.read_session() as reader:
            pending = (await reader.scalars(select(SocialOperationModel))).one()
            assert pending.status == "executing" and pending.event_id is None
            timeline["pending"] = {
                "operation": pending.id,
                "status": pending.status,
                "event": pending.event_id,
            }
        confirm.set()
    if case == "after_confirmation":
        event = await observe()
    question_id = await scene._event_id(database, "question")
    async with database.read_session() as reader:
        delivery = await reader.get(SocialOperationModel, pending.id)
        assert delivery.status == "succeeded" and delivery.event_id
        outgoing = await reader.get(ChatEventModel, delivery.event_id)
        timeline["delivery"] = {
            "operation": delivery.id,
            "status": delivery.status,
            "event": delivery.event_id,
            "content": outgoing.content,
        }
        times = await reader.execute(
            select(ChatEventModel.id, ChatEventModel.observed_at).where(
                ChatEventModel.id.in_((question_id, event))
            )
        )
    assert timeline["wire_text"] == outgoing.content == "群消息回复"
    timeline.update(
        question=question_id,
        event=event,
        reason=answer.result().reason,
        passive=[_lines(req, event) for req in provider.entered],
        direct=[_lines(req, question_id) for req in provider.entered],
        sent=sum(action == "send_group_msg" for action, _ in env.bot.calls),
        observed_at={k: v.replace(tzinfo=UTC).isoformat() for k, v in times},
        model=provider.requests_at,
        trace=await _phases(database),
    )
    assert await harness.processor.ordinary_admissions.get(event) is None
    assert not await scene._rows(database, inputs, inputs.c.event_id == event)
    assert timeline["sent"] == 1
    assert timeline["direct"][0]
    assert [bool(lines) for lines in timeline["passive"]] == (
        [False] if immediate else [early, case not in {"thread", "removed"}]
    )
    if case == "quote":
        assert f"回复:#{event}" in scene._plain(provider.entered[0])
