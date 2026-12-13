"""Original reply ownership and personal Work moves.

Failure cases before implementation:

* Two open waits share the original event. Swapping update order changes who
  receives an exact reply. The answer to a successful part of a multi-part
  send misses or wakes a different Work. An old, failed or unknown send, or a
  send without an owning effect, becomes an invented question.
* A private App/ACP message with several waiting roots selects the newest.
  An exact quote falling through to the broad subscription wakes both.
* Moving A from one private entry to another hands all traffic, including
  unrelated comments and replies to another question, to A. A real quote of
  a newly delivered question fails to reach A, changes its original source,
  creates two admissions, or cannot survive journal validation and restart.
* A second move (including moving back), a reset, withdrawn source, wrong
  actor or disabled destination still authorizes a pending reply. A late quote
  can be mistaken for the latest question. Groups do not inherit personal moves.
* Explicit forwarding loses its source, overwrites a previous message, creates
  another root, changes budget or replays the same operation. A running target
  is reactivated, a completed target reopens, or an unauthorized event works.
* A reply or forward received before the target's wait registration gets lost
  or is reclassified as an unrelated broadcast.
* A single exact question implicitly accepts unquoted App traffic. Pausing
  makes a real answer vanish or resumes work. A mixed wait loses one condition
  when the reply arrives first, last, or before registration. A second quote
  reuses a closed question after the owner has been reactivated.

Synthetic private users, real SQLite, Work/Social receipts and wait matching.
No live model, gateway or device. Run with
pytest -q tests/integration/test_work_reply_ownership_e2e.py.
Deterministic artifact in test-results/work-reply-ownership-e2e.json.
"""

import json
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import func, insert, select, update
from tests.support.event_seed import seed_scoped_event
from tests.support.person_merge import merge_persons
from tests.support.work_sources import message_source

from yuki.capabilities.invocation import direct_invocations
from yuki.conversation.ordinary_admission import OrdinaryAdmissionRepository
from yuki.domain.conversations import ConversationScope
from yuki.domain.messages import ToolCall, ToolFunction
from yuki.identity.canonical_repository import create_person_binding, create_presence
from yuki.persistence.scoped_event_uow import ScopedEventLedgerUnitOfWork
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_management import manage_work
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_source_guard import WorkSourceGuard
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.social.db_models import SocialOperationModel
from yuki.social.repository import sequence_prefix

OUTPUT = Path(__file__).resolve().parents[2] / "test-results" / "work-reply-ownership-e2e.json"
FACTS = {}
AUTHOR, BOT = "10001", "80001"


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(FACTS, sort_keys=True, indent=2) + "\n", encoding="utf-8")


async def _scope(database, platform, person=None):
    now = datetime.now(UTC)
    async with database.immediate_session() as writer:
        await create_presence(writer, external_account_id=BOT, now=now, platform=platform)
        account = await create_person_binding(
            writer, external_account_id=AUTHOR, display_name=AUTHOR, now=now, platform=platform
        )
        if person:
            await merge_persons(writer, account.person_id, person)
    return ConversationScope.private(BOT, AUTHOR, platform=platform)


async def _event(db, scope, name, *, posted=False, quote=None):
    return (
        await seed_scoped_event(
            ScopedEventLedgerUnitOfWork(db),
            scope=scope,
            origin_key=name,
            sender_user_id=BOT if posted else AUTHOR,
            direction="outbound" if posted else "inbound",
            content=name,
            reply_to_event_id=quote,
        )
    ).event


async def _control(repo, original, label, *, start=True):
    cid = original.canonical_conversation_id
    lease = await repo.acquire(cid, 1)
    assert lease is not None

    async def validate():
        assert await repo.valid(lease)

    source = message_source(
        actor_person_id=original.author_person_id,
        actor_user_id=AUTHOR,
        principal_kind="person",
        trigger_event_id=original.id,
        presence_id=original.ingress_presence_id,
        bot_user_id=BOT,
        conversation_id=cid,
        generation=1,
    )
    control = WorkControl(
        repo, lease, f"{label}:{original.id}", source, validate, deployment=WorkDeployment()
    )
    if start:
        await control.admit_goal(label)
    return control


async def _question(control, scope, label, *, part=False, status="succeeded"):
    repo, owner = control.repository, control.current["id"]
    text = f"Approve {label}?"
    call = ToolCall(f"ask-{label}", ToolFunction("send", json.dumps({"text": text})))
    (invocation,) = direct_invocations(
        (call,), SimpleNamespace(execution_id=owner), request_sequence=1
    )
    key = invocation.identity.operation_id
    assert await repo.prepare_effect(
        control.lease, owner, key, "tool", invocation=invocation.durable_metadata()
    )
    assert await repo.admit_dispatch(control.lease, owner, key)
    sent = await _event(repo.database, scope, text, posted=True)
    now = datetime.now(UTC)
    receipt = str(uuid4())
    cid = control.lease.conversation_id
    fields = dict(
        source_turn_id=f"{cid}:event:{control.source.trigger_event_id}",
        source_conversation_id=cid,
        payload_hash=invocation.durable_metadata()["arguments_digest"],
        target_kind="person",
        target_id=control.source.actor_person_id,
        created_at=now,
        updated_at=now,
    )
    async with repo.database.immediate_session() as writer:
        if part:
            writer.add(
                SocialOperationModel(
                    id=receipt,
                    tool_call_id=key,
                    action="send_message_sequence",
                    status="failed",
                    planned_parts=2,
                    **fields,
                )
            )
        writer.add(
            SocialOperationModel(
                id=str(uuid4()) if part else receipt,
                tool_call_id=f"{sequence_prefix(key)}0" if part else key,
                action="send_message",
                status=status,
                event_id=sent.id,
                **fields,
            )
        )
        await repo.bind_domain_receipt(writer, owner, key, f"social:{receipt}")
    await repo.record_effect(
        key, "accepted", {"outcome": {"tool": "send", "ok": status == "succeeded"}}
    )
    return sent.id


async def _park(control, question=None):
    condition = {"question_event_id": question} if question else {"message": True}
    try:
        outcome = json.loads(await control.execute("wait", {"for": [condition]}, "arm"))
        assert outcome["status"] == "waiting", outcome
        await control.settle(pending_inputs=False)
    finally:
        await control.repository.release(control.lease)
    return control.current["id"]


async def _match(repo, reply):
    admissions = OrdinaryAdmissionRepository(repo.database)
    publish = admissions.publisher(admissions.prepare(reply, 1, 1))
    matching = await WorkWaitRepository(repo).match_input(reply.id, on_delivery=publish)
    if matching is not None and matching.input_id:
        assert await repo.prepare_input(
            matching.input_id, {"text": reply.content}, before_publish=publish
        )
    async with repo.database.read_session() as reader:
        rows = (
            (await reader.execute(select(inputs).where(inputs.c.event_id == reply.id)))
            .mappings()
            .all()
        )
    assert len(rows) <= 1
    admission = await admissions.get(reply.id)
    if rows:
        assert (
            admission
            and admission.input_id == rows[0]["id"]
            and admission.work_id == rows[0]["work_id"]
        )
        assert admission.conversation_id == reply.canonical_conversation_id
        return rows[0]
    assert not admission
    return None


@pytest.mark.parametrize("quoted", ["A", "B"])
@pytest.mark.parametrize("newest", ["A", "B"])
@pytest.mark.parametrize("part", [False, True])
async def test_shared_turn_exact_owner(database, quoted, newest, part):
    repo = WorkRepository(database)
    scope = await _scope(database, "qq")
    original = await _event(database, scope, "both")
    roots, questions = {}, {}
    for label in ("A", "B"):
        control = await _control(repo, original, label)
        questions[label] = await _question(control, scope, label, part=part)
        roots[label] = await _park(control)
    lease = await repo.acquire(original.canonical_conversation_id, 1)
    await repo.checkpoint(lease, roots[newest], None)
    await repo.release(lease)
    reply = await _event(database, scope, "answer", quote=questions[quoted])
    row = await _match(repo, reply)
    assert row and row["work_id"] == roots[quoted] and row["ready"]
    states = {k: (await repo.get(v))["state"] for k, v in roots.items()}
    assert states[quoted] == "queued" and sorted(states.values()) == ["queued", "waiting_user"]
    FACTS[f"quote/{quoted}/{newest}/{part}"] = states


@pytest.mark.parametrize(
    "case", ["failed", "uncertain", "other", "early", "match", "app_ambiguous"]
)
async def test_question_condition(database, case):
    repo = WorkRepository(database)
    scope = await _scope(database, "app" if case == "app_ambiguous" else "qq")
    original = await _event(database, scope, "start")
    control = await _control(repo, original, "open")
    previous = await _question(control, scope, "previous")
    target = await _question(
        control, scope, "target", status=case if case in {"uncertain", "failed"} else "succeeded"
    )
    if case in {"uncertain", "failed"}:
        result = json.loads(
            await control.execute("wait", {"for": [{"question_event_id": target}]}, "arm")
        )
        await repo.release(control.lease)
        assert result["ok"] is False
        FACTS[f"question/{case}"] = result["error"]
        return
    if case == "early":
        reply = await _event(database, scope, "answer", quote=target)
        assert (await _match(repo, reply))["work_id"] == control.current["id"]
    owner = await _park(control, target)
    if case == "app_ambiguous":
        second = await _control(repo, original, "second")
        await _park(second, await _question(second, scope, "other"))
    if case != "early":
        reply = await _event(
            database,
            scope,
            "answer",
            quote=None if case == "app_ambiguous" else previous if case == "other" else target,
        )
        row = await _match(repo, reply)
        assert bool(row) == (case == "match")
    state = (await repo.get(owner))["state"]
    assert state == ("queued" if case in {"match", "early"} else "waiting_user")
    if case in {"match", "early"}:
        wait = await WorkWaitRepository(repo).describe(owner)
        assert wait["status"] == "delivered"
        assert wait["conditions"][0]["matched"]["event_id"] == reply.id
        lease = await repo.acquire(original.canonical_conversation_id, 1)
        current = await repo.get(owner)
        await repo.transition(lease, owner, current["revision"], "running")
        try:
            late = await _event(database, scope, "late", quote=target)
            assert await _match(repo, late) is None
        finally:
            await repo.release(lease)
    FACTS[f"question/{case}"] = state


@pytest.mark.parametrize("order", ["paused", "unquoted_app", "before", "first", "last"])
async def test_mixed_answer_order(database, order):
    repo = WorkRepository(database)
    waiting = WorkWaitRepository(repo)
    scope = await _scope(database, "app" if order == "unquoted_app" else "qq")
    original = await _event(database, scope, "start")
    control = await _control(repo, original, "open")
    target = await _question(control, scope, "confirm")
    owner = control.current["id"]
    if order in {"paused", "unquoted_app"}:
        await _park(control, target)
        if order == "paused":
            revision = (await repo.get(owner))["revision"]
            async with database.immediate_session() as writer:
                await manage_work(writer, owner, revision, "pause")
        reply = await _event(
            database, scope, "confirm", quote=None if order == "unquoted_app" else target
        )
        row = await _match(repo, reply)
        assert bool(row) == (order == "paused")
        assert (await repo.get(owner))["state"] == (
            "suspended" if order == "paused" else "waiting_user"
        )
    else:
        if order == "before":
            reply = await _event(database, scope, "confirm", quote=target)
            assert (await _match(repo, reply))["work_id"] == owner
        outcome = json.loads(
            await control.execute(
                "wait",
                {"all": True, "for": [{"question_event_id": target}, {"seconds": 60}]},
                "combine",
            )
        )
        assert outcome["status"] == "waiting", outcome
        await control.settle(pending_inputs=False)
        await repo.release(control.lease)
        if order == "last":
            await waiting.deliver_due(time.time() + 120)
        assert (await repo.get(owner))["state"] == "waiting_external"
        if order != "before":
            reply = await _event(database, scope, "confirm", quote=target)
            assert (await _match(repo, reply))["work_id"] == owner
        if order != "last":
            assert (await repo.get(owner))["state"] == "waiting_external"
            assert await waiting.deliver_due(time.time() + 120) == 1
        assert (await repo.get(owner))["state"] == "queued"
        assert await waiting.deliver_due(time.time() + 120) == 0
        wait = await waiting.describe(owner)
        assert wait["status"] == "delivered"
        assert wait["conditions"][0]["matched"]["event_id"] == reply.id
        assert wait["conditions"][1]["matched"]["kind"] == "time_due"
        async with database.read_session() as reader:
            queued = await reader.scalars(
                select(inputs.c.payload_json).where(
                    inputs.c.work_id == owner, inputs.c.state == "pending"
                )
            )
            assert sum("time_due" in payload for payload in queued) == 1
    FACTS[f"order/{order}"] = (await repo.get(owner))["state"]


async def _move(repo, owner, marker):
    # Isolate inbound matching from the separate command/HTTP suite.
    from yuki.runtime.work_moves import moves

    move_id = str(uuid4())
    async with repo.database.immediate_session() as writer:
        previous = await writer.scalar(
            select(func.json_extract(work.c.checkpoint_json, "$.move_id")).where(work.c.id == owner)
        )
        await writer.execute(
            insert(moves).values(
                id=move_id,
                work_id=owner,
                conversation_id=marker.canonical_conversation_id,
                generation=1,
                actor_person_id=marker.author_person_id,
                previous_id=previous,
                command_key=str(uuid4()),
                after_event_id=marker.id,
            )
        )
        await writer.execute(
            update(work)
            .where(work.c.id == owner)
            .values(checkpoint_json=func.json_set(work.c.checkpoint_json, "$.move_id", move_id))
        )
    return move_id


@pytest.mark.parametrize(
    "case", ["ordinary", "quote", "old_question", "moved_again", "named", "wrong_person"]
)
async def test_moved_private_reply(database, case):
    repo = WorkRepository(database)
    qq = await _scope(database, "qq")
    original = await _event(database, qq, "start")
    destination = await _scope(
        database, "telegram", None if case == "wrong_person" else original.author_person_id
    )
    control = await _control(repo, original, "A")
    owner = control.current["id"]
    if case == "old_question":
        question = await _question(control, destination, "before")
    marker = await _event(database, destination, "new entry")
    move = await _move(repo, owner, marker)
    if case != "old_question":
        question = await _question(control, destination, "after")
    await _park(control)
    if case == "moved_again":
        await _move(repo, owner, await _event(database, qq, "back"))
        await _move(repo, owner, await _event(database, destination, "here again"))
    before = await repo.get(owner)
    reply = await _event(
        database,
        destination,
        "add a summary",
        quote=None if case in {"ordinary", "named"} else question,
    )
    if case == "named":
        from yuki.runtime.work_replies import forward_input

        current = await _control(repo, reply, "forward", start=False)
        try:
            result = await forward_input(current, owner, reply.id, "add a summary", "same-op")
            assert result["id"] == owner
            assert (
                await forward_input(current, owner, reply.id, "add a summary", "same-op") == result
            )
        finally:
            await repo.release(current.lease)
        async with database.read_session() as reader:
            row = (
                (await reader.execute(select(inputs).where(inputs.c.event_id == reply.id)))
                .mappings()
                .one()
            )
    else:
        row = await _match(repo, reply)
    after = await repo.get(owner)
    assert before["source_json"] == after["source_json"]
    assert before["model_requests"] == after["model_requests"]
    assert bool(row) == (case in {"quote", "named"})
    if row:
        assert (
            row["work_id"] == owner and row["conversation_id"] == original.canonical_conversation_id
        )
        payload = json.loads(row["payload_json"])
        assert (
            payload["move_id"] == move
            and payload["source_conversation_id"] == reply.canonical_conversation_id
        )
        assert payload["origin"] != "client_input" and payload["text"] == "add a summary"
        async with database.read_session() as reader:
            assert (
                await reader.scalar(
                    WorkSourceGuard._accepted_cross_query(
                        owner, original.author_person_id, {reply.id}
                    )
                )
                == reply.id
            )
    assert after["state"] == ("queued" if row else "waiting_user")
    FACTS[f"move/{case}"] = {"state": after["state"], "accepted": bool(row)}
