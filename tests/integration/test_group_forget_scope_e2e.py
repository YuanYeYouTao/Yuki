"""Forget one member in an active shared Conversation.

Failure cases, before changing the erasure path:
- An ordinary group post, before or after A's paid request, destroys A's Work,
  counters, timer, effects or authority. A wake replays effects, sees the deleted
  history from its paid prefix, or fails to wake exactly once. A paid request
  with raw tail A and checkpoint covering B can still authorize the old summary
  after B is deleted, even if normal paired recovery rebuilds public history.
- Removing only B's own Work leaves an original trigger, explicit input, unclaimed
  input or a worker's copied result containing B's event. Removing a whole scope
  also loses a different tree or retires its ACP session.
- A copy committed after preparation, in an already affected Conversation, slips
  through the writer. An unbound task acting for B survives or loses its identity
  before peer cleanup. A bystander's unbound task is cleaned with it.
- An unrelated concurrent commit makes the original reader stale. Scanning
  every Work/receipt again after writer admission blocks otherwise independent
  writers. A copy committed in that gap must still force fresh preparation.

- A user confirms deletion by private message while the group model is busy.
  An unrelated already-dispatched result gets discarded, or the response to
  a stale prompt crosses the external effect gate. A deleted Work can send
  with a surviving shared lease. A deletion between preparing a social send
  and its separate durable claim can race past an earlier tool validation.
  Restart can re-admit the stale tail of an already split send. Keep the first
  confirmation, never issue or retain the unclaimed body and never replay the prefix.
- Confirmation can arrive just before the first durable plan is written, or
  between native acceptance and the final ACK. Preserve the original transport
  fact, but leave no stale draft, reservation body or newly appended chat event.

Reproduce with pytest on this file. JSON contains synthetic labels and counts.
"""

import asyncio
import json
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import event as sql_event
from sqlalchemy import insert, select, update
from tests.conftest import MemorySender
from tests.integration.test_execution_continuity_e2e import (
    ScriptedProvider,
    _call,
    _group,
    _private,
    _private_scene,
)
from tests.integration.test_model_invocation_request_kind_e2e import Wire
from tests.integration.test_work_note_read_check_e2e import (
    OTHER,
    SCRIPT_A,
    calls_per_label,
    facts,
    harness_for,
    write_note,
)
from tests.support.canonical_identity import ensure_person
from tests.support.event_seed import seed_scoped_event
from tests.support.person_forget import delete_person
from tests.support.public_history import _publish_checkpoint
from tests.support.social_identity_cases import social_env
from tests.support.work_sources import message_source
from tests.unit.test_acp_resource_cleanup import CleanupClient, seed_task
from tests.unit.test_work_owner_recovery import original_scheduler

from yuki.domain.conversations import ConversationScope
from yuki.domain.messages import ChatResponse, SenderIdentity
from yuki.persistence.models import ChatEventModel
from yuki.persistence.people_repository import PeopleRepository, PrivacyPreparationChanged
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_journal import WorkJournal
from yuki.runtime.work_recovery_schema import deliveries
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import effects, inputs, journal, work
from yuki.runtime.work_source_guard import WorkSourceGuard
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.sandbox.db_models import SandboxTaskRunModel
from yuki.social.db_models import SocialOperationModel

MARKER = "FORGOTTEN_GROUP_EVENT"


@pytest.fixture
def report(request):
    result = {}
    yield result
    folder = Path(__file__).resolve().parents[2] / "test-results/group-forget-scope"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{request.node.name}.json").write_text(json.dumps(result, indent=2) + "\n")


async def post(database, env):
    async with database.immediate_session() as writer:
        await ensure_person(writer, OTHER)
    appended = await seed_scoped_event(
        env.service.writer,
        scope=ConversationScope.group("80001", "20001"),
        origin_key="person-B",
        sender_user_id=OTHER,
        direction="inbound",
        content=MARKER,
    )
    return appended.event


@pytest.mark.parametrize("order", ["before", "after", "compact", "later"])
async def test_wait_resume_after_group_forget(database, tmp_path, report, order):
    script = list(SCRIPT_A)

    def respond(_):
        return script.pop(0) if script else ChatResponse("NO_REPLY", 0)

    env, provider, harness, chat = await harness_for(database, tmp_path, respond)
    repo = WorkRepository(database)
    waiter = WorkWaitRepository(repo)
    start = time.time()
    async with Wire(database, provider, "chat") as wire:
        chat.runtime.runner._models = wire.executor
        try:
            if order == "later":
                async with database.read_session() as reader:
                    coverage = await reader.scalar(select(ChatEventModel.id))
                await _publish_checkpoint(
                    database, env.context.conversation_id, coverage, "retained"
                )
            if order in ("before", "compact"):
                event = await post(database, env)
                if order == "compact":
                    await _publish_checkpoint(
                        database, env.context.conversation_id, event.id, MARKER
                    )
            row = await write_note(harness, _group, env, database)
            if order in ("after", "later"):
                await post(database, env)
            conversation = row["conversation_id"]
            before = await facts(database, conversation)
            paid = len(wire.sent)
            report["seen_before"] = any(
                MARKER in str(item["request"].messages) for item in wire.sent
            )
            async with database.read_session() as reader:
                budget = (await reader.execute(select(budgets))).one()
                saved = await reader.scalar(
                    select(journal.c.payload_json).where(journal.c.work_id == row["id"])
                )
            payload = await WorkJournal(repo).objects.hydrate(json.loads(saved))
            guard = WorkSourceGuard.restore(payload["metadata"]["source_guard"])
            assert await guard.check(None, database=database)
            report["summary_seen"] = MARKER in (guard.version.selected_summary_text or "")
            assert await delete_person(PeopleRepository(database), OTHER)
            report["paid_prefix_still_allowed"] = await guard.check(None, database=database)
            after = await facts(database, conversation)
            async with database.read_session() as reader:
                report["same_budget"] = (await reader.execute(select(budgets))).first() == budget
            report.update(
                same_work=before["rows"] == after["rows"],
                same_effects=before["effects"] == after["effects"],
                waits=after["active_waits"],
                same_generation=before["generation"] == after["generation"],
                privacy_advanced=after["privacy"] > before["privacy"],
            )
            report["delivery"] = [await waiter.deliver_due(now=start + 600) for _ in range(2)]
            await original_scheduler(repo, env, harness, chat).drain_once()
            resumed = wire.sent[paid:]
            report["requests_after"] = len(resumed)
            report["seen_after"] = any(MARKER in str(item["request"].messages) for item in resumed)
            assert report["same_work"] and report["same_effects"] and report["waits"] == 1
            assert (
                report["same_generation"] and report["privacy_advanced"] and report["same_budget"]
            )
            assert report["delivery"] == [1, 0]
            assert report["seen_before"] == (order in ("before", "compact"))
            assert report["summary_seen"] == (order == "compact")
            assert report["paid_prefix_still_allowed"] == (order in ("after", "later"))
            assert resumed and not report["seen_after"]
            current = await facts(database, conversation)
            assert calls_per_label(current["effects"]) == calls_per_label(before["effects"])
        finally:
            await wire.writer.close()


async def test_select_related_trees_and_resources(database, tmp_path, report):
    env = await social_env(database, tmp_path)
    event = await post(database, env)
    conversation = env.context.conversation_id
    people = PeopleRepository(database)
    now = time.time()
    async with database.immediate_session() as writer:
        original = await writer.scalar(
            select(ChatEventModel.id).where(ChatEventModel.author_person_id == env.person)
        )
        for identity, parent in (
            ("kept", None),
            ("kept-child", "kept"),
            ("owned", None),
            ("trigger", None),
            ("input", None),
            ("copied", None),
            ("copy-child", "copied"),
        ):
            source = message_source(
                actor_person_id=event.author_person_id if identity == "owned" else env.person,
                trigger_event_id=event.id if identity == "trigger" else original,
            )
            await writer.execute(
                insert(work).values(
                    id=identity,
                    parent_work_id=parent,
                    conversation_id=conversation,
                    generation=1,
                    source_key=identity,
                    source_json=source.encode(),
                    goal=identity,
                    state="running",
                    created=now,
                    updated=now,
                )
            )
        for key, owner, target in (
            ("direct", "input", event.id),
            ("unclaimed", None, event.id),
            ("kept-pending", None, original),
        ):
            await writer.execute(
                insert(inputs).values(
                    event_id=target,
                    work_id=owner,
                    conversation_id=conversation,
                    generation=1,
                    source_key=key,
                    kind="message",
                    created=now,
                )
            )
    for label, owner in (
        ("kept", "kept-child"),
        ("copied", "copied"),
        ("unbound-B", None),
        ("unbound-A", None),
    ):
        task = await seed_task(database, conversation, owner, request=label)
        if owner is None:
            source = json.loads(task.source_json)
            source["actor_person_id"] = (
                event.author_person_id if label == "unbound-B" else env.person
            )
            async with database.immediate_session() as writer:
                await writer.execute(
                    update(SandboxTaskRunModel)
                    .where(SandboxTaskRunModel.request_id == label)
                    .values(source_json=json.dumps(source))
                )
    async with database.read_session() as reader:
        prepared = await people.prepare_person_forget(event.author_person_id, session=reader)
    async with database.immediate_session() as writer:
        await writer.execute(
            insert(effects).values(
                effect_key="copy",
                work_id="copy-child",
                kind="tool",
                state="accepted",
                receipt_json=json.dumps(
                    {"result": MARKER, "outcome": {"source_event_ids": [event.id]}}
                ),
                created=now,
                updated=now,
            )
        )
    with pytest.raises(PrivacyPreparationChanged):
        async with database.read_session() as reader:
            await people.verify_person_forget(reader, prepared)
    report["late_copy_detected"] = True
    cleanup = CleanupClient(database)
    assert await people.delete_person_id(event.author_person_id, cleanup)
    report["retired"] = sorted(item for tasks, _, _ in cleanup.calls for item in tasks)
    async with database.read_session() as reader:
        report["remaining"] = sorted(await reader.scalars(select(work.c.id)))
        report["resources"] = sorted(await reader.scalars(select(SandboxTaskRunModel.request_id)))
        report["inputs"] = sorted(await reader.scalars(select(inputs.c.source_key)))
        assert not await reader.scalar(select(effects.c.effect_key))
        assert await reader.get(ChatEventModel, event.id) is None
    assert report["remaining"] == ["kept", "kept-child"]
    assert report["retired"] == ["copied", "unbound-B"]
    assert report["resources"] == ["kept", "unbound-A"]
    assert report["inputs"] == ["kept-pending"]


@pytest.mark.parametrize("visible", [False, True])
@pytest.mark.parametrize("phase", ["model", "prepare", "claim", "tail", "ack"])
async def test_confirm_while_group_request_in_flight(
    database, tmp_path, report, visible, phase, monkeypatch
):
    def respond(_):
        if len(provider.requests) == 1:
            return _call("manage_task", {"action": "start", "goal": "A"}, "begin-A")
        if len(provider.requests) == 2:
            text = MARKER if visible else "A finished"
            if phase == "tail":
                text = "A received" + "\n" + text
            return _call("send", {"text": text}, "send-A")
        return "NO_REPLY"

    provider = ScriptedProvider(respond, pauses=(2,) if phase == "model" else ())
    env, harness, _, _ = await _private_scene(database, tmp_path, provider)
    if phase == "tail":
        prepared, release = asyncio.Event(), asyncio.Event()

        async def after_first(_snapshot):
            prepared.set()
            await release.wait()

        monkeypatch.setattr(env.service, "_part_delay", after_first)
    elif phase == "ack":
        prepared, release = asyncio.Event(), asyncio.Event()
        native = env.bot.call_api

        async def pause_before_ack(*args, **kwargs):
            outcome = await native(*args, **kwargs)
            prepared.set()
            await release.wait()
            return outcome

        monkeypatch.setattr(env.bot, "call_api", pause_before_ack)
    elif phase in {"prepare", "claim"}:
        prepared, release = asyncio.Event(), asyncio.Event()
        original = env.service.receipts.prepare

        async def pause_before_claim(*args, **kwargs):
            if phase == "claim":
                receipt = await original(*args, **kwargs)
            prepared.set()
            await release.wait()
            return receipt if phase == "claim" else await original(*args, **kwargs)

        monkeypatch.setattr(env.service.receipts, "prepare", pause_before_claim)
    else:
        prepared, release = provider.arrived[2], provider.release[2]
    async with database.immediate_session() as writer:
        person = await ensure_person(writer, OTHER)
    await env.router.cas_takeover_person(person)

    async def private(text, key):
        sender = MemorySender()
        await harness.processor.handle(
            replace(_private(env, text, key), sender=SenderIdentity(OTHER), person_id=person),
            sender,
        )
        return sender.messages[-1].text

    preview = await private("/ai forgetme", "forget-request")
    number = preview.split("确认 ", 1)[1].split("”")[0]
    report["preview"] = "无关任务" in preview
    if visible:
        await post(database, env)
    sender = MemorySender()
    running = asyncio.create_task(
        harness.processor.handle(_group(env, "Check project A.", "original-A"), sender)
    )
    try:
        await asyncio.wait_for(prepared.wait(), 10)
        assert (MARKER in str(provider.entered[-1].messages)) == visible
        if not visible:
            await post(database, env)
        reply = await private(f"确认 {number}", "forget-confirmed")
        report["receipt"] = "已彻底删除" in reply and "无关任务" in reply
    finally:
        release.set()
        result = await running
    await env.service.resume_deliveries()
    after = await facts(database, env.context.conversation_id)
    delivered = [
        str(params["message"]) for action, params in env.bot.calls if action == "send_group_msg"
    ]
    report.update(
        result=result.reason,
        prefix_count=sum("A received" in message for message in delivered),
        a_delivered=any("A finished" in message for message in delivered),
        b_disclosed=any(MARKER in message for message in delivered),
        works=[item["state"] for item in after["rows"]],
        requests=len(provider.entered),
    )
    async with database.read_session() as reader:
        report["stale_preparation"] = any(
            MARKER in (body or "")
            for body in await reader.scalars(select(SocialOperationModel.prepared_json))
        )
        report["stale_reservation"] = any(
            MARKER in body for body in await reader.scalars(select(deliveries.c.payload_json))
        )
        report["stale_ledger"] = any(
            MARKER in body for body in await reader.scalars(select(ChatEventModel.content))
        )
    assert not report["stale_preparation"]
    assert not report["stale_reservation"] and not report["stale_ledger"]
    assert report["preview"] and report["receipt"]
    assert report["prefix_count"] == int(phase == "tail")
    assert report["b_disclosed"] == (phase == "ack" and visible)
    assert report["a_delivered"] != visible
    assert [row["id"] for row in after["rows"]] == [provider.ownership[1]]
    assert calls_per_label(after["effects"])["begin-A"] == 1


async def test_copy_racing_person_forget_rechecked_before_writer(
    database, tmp_path, report, monkeypatch
):
    env = await social_env(database, tmp_path)
    event = await post(database, env)
    repo = WorkRepository(database)
    lease = await repo.acquire(env.context.conversation_id, 1)
    row = await repo.accept(
        lease,
        source_key="foreign",
        source=message_source(actor_person_id=env.person),
        goal="foreign",
    )
    await repo.release(lease)
    original = database.immediate_session
    attempts = 0
    scans = []

    def inspect(_conn, _cursor, statement, *_args):
        if "json_each(runtime_work_effects.receipt_json" in statement:
            scans.append("effects")

    @asynccontextmanager
    async def concurrent(**kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            now = time.time()
            async with original() as writer:
                await writer.execute(
                    insert(effects).values(
                        effect_key="concurrent",
                        work_id=row["id"],
                        kind="tool",
                        state="accepted",
                        receipt_json=json.dumps({"outcome": {"source_event_ids": [event.id]}}),
                        created=now,
                        updated=now,
                    )
                )
        async with original(**kwargs) as writer:
            sql_event.listen(database.engine.sync_engine, "before_cursor_execute", inspect)
            try:
                yield writer
            finally:
                sql_event.remove(database.engine.sync_engine, "before_cursor_execute", inspect)

    monkeypatch.setattr(database, "immediate_session", concurrent)
    assert await delete_person(PeopleRepository(database), OTHER)
    report["attempts"] = attempts
    report["history_scans_inside_writer"] = scans
    report["copy_erased"] = await repo.get(row["id"]) is None
    assert report["copy_erased"] and not scans
