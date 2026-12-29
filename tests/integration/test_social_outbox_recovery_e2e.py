"""#968 O1–O9 and X1. Cases fixed before implementation.

O1: ten physical parts, absent child, pre-plan history, confirmed, rejected, unknown;
    instant, move and automation views must agree without counting a reservation.
O2: before layout, layout only, authority denied or rolled back, first accepted then
    offline. Reauthorizing an unaccepted send must not start it after a reboot.
O3: commit before entering transport, platform accepted without ACK, ACK before local
    event, commit before notification. Process death in a writer leaves no half-event.
O4: correlated late success, duplicate, opposite evidence, rejection, source removed.
O5: concurrent owner and two continuations, active delay, lost wake, offline then
    reconnect, unknown heads ahead of ready operations, final receipt before exit.
O6: no Work, Work reservations and cancellation/generation fence. Replaying a call
    cannot take ownership. Moving or replacing an account never retargets a plan.
O7: first attachment already delivered then gone, text and illustration interrupted,
    direct text vs name resolution. Reuse test_sticker_text_admission_recovery,
    test_send_part_receipts and test_work_move_delivery_e2e for their original routes.
O8: local rollback/commit, independent plugin/command retain their owner and privacy.
    Reuse existing real App, ACP, command privacy and notification delivery tests.
O9: scheduled run, lost ACK and no forced retry. Existing watchdog_capacity_incident
    covers same incident, recurrence, recovery before notification and cold restart.
Artifacts: test-results/phase2/outbox/<test node>.json plus pytest's JUnit output.
"""

import asyncio
import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import delete, select, update
from tests.integration.test_send_part_receipts import _texts
from tests.support.automation_unified_delivery_helpers import setup_run
from tests.support.social_identity_cases import social_env
from tests.support.workspace_snapshots import snapshot_bytes
from tests.unit.test_history_dispatch_ownership import _tool

from yuki.admin.models import ReplyRuntimeConfig
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.gateway.social import TransportEffectError, TransportReceipt
from yuki.persistence.database import Database
from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_repository import WorkRepository
from yuki.services.main_agent_contract import MainAgentContract
from yuki.social.db_models import SocialOperationModel as Operation
from yuki.social.repository import sequence_prefix
from yuki.workspace.short_state import ShortState


@pytest.fixture
def trace(request):
    path = Path("test-results/phase2/outbox") / f"{request.node.name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"calls": []}
    yield data
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False))


async def scene(database, tmp_path, trace):
    env = await social_env(database, tmp_path)
    async with database.read_session() as reader:
        source = await reader.scalar(select(ChatEventModel))
    env.context = replace(
        env.context,
        trigger_event_id=source.id,
        presence_id=env.presence,
        runtime_snapshot=SimpleNamespace(reply=ReplyRuntimeConfig(0, 0, 1800, 20)),
    )
    transport = env.bot.call_api

    async def record(action, **params):
        if action in {"send_group_msg", "upload_group_file"}:
            trace["calls"].append(_texts(params) or params.get("name") or action)
        return await transport(action, **params)

    env.bot.call_api = record
    return env


@pytest.mark.parametrize("outcome", ["unknown", "failed", "success", "gap", "legacy"])
async def test_o1_original_parts_in_run_history(database, tmp_path, monkeypatch, trace, outcome):
    case = await setup_run(database, tmp_path, mode="silent")
    env = case.env
    case.chat.runtime.runner.main_contract = MainAgentContract(case.chat, ShortState(env.store))
    monkeypatch.setattr("yuki.social.service.random.uniform", lambda *_: 0)
    original = env.bot.call_api

    async def physical(action, **params):
        trace["calls"].append(_texts(params))
        if len(trace["calls"]) == 3 and outcome != "success":
            raise TransportEffectError("response_lost", uncertain=outcome != "failed")
        return await original(action, **params)

    env.bot.call_api = physical
    args = {"text": "\n".join(f"part {n}" for n in range(10))}

    def respond(request):
        if len(case.provider.requests) == 1:
            return _tool("send", args, "scheduled-send")
        trace["instant"] = json.loads(request.messages[-1].content)
        return "NO_REPLY"

    case.provider._responder = respond
    case.clock.advance(2)
    result = await case.dispatch()
    identity = trace["instant"]["operation_id"]
    assert len(trace["instant"]["parts"]) == 10
    if outcome in {"gap", "legacy"}:
        async with database.immediate_session() as writer:
            parent = await writer.get(Operation, identity)
            if outcome == "gap":
                await writer.execute(
                    delete(Operation).where(
                        Operation.source_turn_id == parent.source_turn_id,
                        Operation.tool_call_id == sequence_prefix(parent.tool_call_id) + "9",
                    )
                )
            else:
                parent.planned_parts = None
    _, (run,) = await case.service.history(case.row.id, actor=case.actor)
    trace.update(run=result.id, history=run.delivery)
    history = run.delivery
    assert len(trace["calls"]) == (10 if outcome == "success" else 3)
    assert history["confirmed_parts"] == (10 if outcome == "success" else 2)
    assert history["failed_parts"] == int(outcome == "failed")
    assert history["unconfirmed_parts"] == int(outcome not in {"success", "failed"})
    assert history["not_sent_parts"] == (0 if outcome == "success" else 7)
    (summary,) = history["sequences"]
    assert summary["operation_id"] == identity
    assert summary["status"] == ("succeeded" if outcome == "success" else "unknown")
    assert summary["planned_parts"] == (None if outcome == "legacy" else 10)


async def crash(url, context, boundary, evidence):
    """Child alone is terminated. Each boundary is entered by the real sender."""
    from tests.support.service_dependencies import social_service

    from yuki.gateway.providers import builtin_provider_catalog
    from yuki.gateway.registry import GatewayConnectionRegistry
    from yuki.identity.routing import PresenceRouter
    from yuki.identity.write_settings import (
        IdentityWriteSettings,
        configure_identity_write_settings,
    )
    from yuki.persistence.scoped_event_uow import ScopedEventLedgerUnitOfWork
    from yuki.social.service import SocialContext

    configure_identity_write_settings(IdentityWriteSettings())
    db = Database(url)
    registry = GatewayConnectionRegistry(providers=builtin_provider_catalog())
    router = PresenceRouter(db, registry)
    service = social_service(db, router, ScopedEventLedgerUnitOfWork(db))
    ctx = SocialContext(
        **json.loads(context),
        runtime_snapshot=SimpleNamespace(reply=ReplyRuntimeConfig(0, 0, 1800, 20)),
    )

    def checkpoint(label):
        if label == boundary:
            os._exit(73)

    class Gateway:
        self_id = "80001"

        async def call_api(self, action, **params):
            text = _texts(params)
            with Path(evidence).open("a") as stream:  # noqa: ASYNC230 - durable before crash
                print(text, file=stream)
            if text == "two":
                checkpoint("accepted")
            if text == "three":
                checkpoint("third_accepted")
            return {"message_id": {"one": 951, "two": 952, "three": 953, "four": 954}[text]}

    registry.connect(Gateway(), provider_id="snowluma", presence_id=ctx.presence_id)
    prepare = service.receipts.prepare_sequence
    claim = service.receipts.claim
    send = service._dispatch_claimed
    append = service._append_delivery
    effect = service._effect

    async def layout(**kw):
        checkpoint("before")
        result = await prepare(**kw)
        checkpoint("layout")
        return result

    async def acquiring(*args, **kw):
        claimed = await claim(*args, **kw)
        if kw.get("sequence_part_index") == 0:
            checkpoint("rollback")
        return claimed

    async def claimed(*args, **kw):
        if kw["context"].sequence_part_index == 1:
            checkpoint("claimed")
        return await send(*args, **kw)

    async def appending(*args, **kw):
        if kw.get("content") == "two":
            checkpoint("ack")
        result = await append(*args, **kw)
        if kw.get("content") == "two":
            checkpoint("appended")
        return result

    async def settled(*args, **kw):
        result = await effect(*args, **kw)
        if args[2].sequence_part_index == 0:
            checkpoint("committed")
        if args[2].sequence_part_index == 1:
            checkpoint("second_committed")
        if args[2].sequence_part_index == 2:
            checkpoint("final")
        return result

    service.receipts.prepare_sequence = layout
    service.receipts.claim = acquiring
    service._dispatch_claimed = claimed
    service._append_delivery = appending
    service._effect = settled
    body = "one\ntwo\nthree"
    if boundary in {"second_committed", "third_accepted"}:
        body += "\nfour"
    await service.execute("send", {"text": body}, ctx)
    raise AssertionError("boundary not reached")


@pytest.mark.parametrize(
    "boundary",
    [
        "before",
        "layout",
        "rollback",
        "claimed",
        "accepted",
        "ack",
        "appended",
        "committed",
        "final",
    ],
)
async def test_o2_o3_process_death(database, tmp_path, boundary, trace, monkeypatch):
    env = await scene(database, tmp_path, trace)
    context = {k: v for k, v in vars(env.context).items() if k != "runtime_snapshot"}
    evidence = tmp_path / "gateway"
    code = (
        "import asyncio,sys; "
        "from tests.integration.test_social_outbox_recovery_e2e import crash; "
        "asyncio.run(crash(*sys.argv[1:]))"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", code, database.url, json.dumps(context), boundary, str(evidence)
    )
    assert await asyncio.wait_for(proc.wait(), 45) == 73
    trace["calls"].extend(evidence.read_text().splitlines() if evidence.exists() else [])
    trace["at_exit"] = trace["calls"].copy()
    trace["boundary"] = boundary
    monkeypatch.setattr("yuki.social.service.random.uniform", lambda *_: 0)
    for _ in range(2):
        await env.service.receipts.recover_interrupted()
        await env.service.resume_deliveries()
    async with database.read_session() as reader:
        trace["ledger"] = list(
            await reader.scalars(
                select(ChatEventModel.content)
                .where(ChatEventModel.direction == "outbound")
                .order_by(ChatEventModel.id)
            )
        )
    if boundary in {"before", "layout", "rollback"}:
        assert trace["calls"] == trace["ledger"] == []
    elif boundary in {"committed", "final"}:
        assert trace["calls"] == trace["ledger"] == ["one", "two", "three"]
    else:
        assert trace["ledger"] == ["one"]
        assert trace["calls"] == (["one"] if boundary == "claimed" else ["one", "two"])
        receipt = await env.service.receipts.find("turn", sequence_prefix("call") + "1")
        assert receipt.status == "uncertain"


@pytest.mark.parametrize("result", ["confirmed", "failed", "revoked", "removed"])
async def test_o4_original_ack(database, tmp_path, monkeypatch, trace, result):
    env = await scene(database, tmp_path, trace)
    original = env.bot.call_api

    async def lost(action, **params):
        response = await original(action, **params)
        if _texts(params) == "two":
            trace["ack"] = str(response["message_id"])
            raise TimeoutError
        return response

    env.bot.call_api = lost
    args = {"text": "one\ntwo\nthree"}
    sent = await env.service.execute("send", args, env.context)
    assert [part["status"] for part in sent["parts"]] == ["succeeded", "uncertain", "prepared"]
    assert await env.service.execute("send", args, env.context) == sent
    assert trace["calls"] == ["one", "two"]
    operation = sent["parts"][1]["operation_id"]
    if result == "revoked":
        await WorkRepository(database).cancel(env.context.conversation_id)
    if result == "removed":
        async with database.immediate_session() as writer:
            await writer.execute(
                delete(ChatEventModel).where(ChatEventModel.id == env.context.trigger_event_id)
            )
    monkeypatch.setattr("yuki.social.service.random.uniform", lambda *_: 0)
    reject = TransportEffectError("definitive_rejection", uncertain=False)
    ack = TransportReceipt(trace["ack"])
    first, conflict = (reject, ack) if result == "failed" else (ack, reject)
    for proof in (first, first, conflict):
        actual = await env.service.settle_delivery(operation, proof)
        assert actual.status == ("failed" if result == "failed" else "succeeded")
    await env.service.resume_deliveries()
    async with database.read_session() as reader:
        trace["ledger"] = list(
            await reader.scalars(
                select(ChatEventModel.content)
                .where(ChatEventModel.direction == "outbound")
                .order_by(ChatEventModel.id)
            )
        )
    assert trace["ledger"].count("two") == int(result not in {"failed", "removed"})
    assert trace["calls"] == ["one", "two"] + (["three"] if result == "confirmed" else [])


@pytest.mark.parametrize("stop", ["offline", "interrupt", "generation", "file"])
async def test_o5_o6_o7_handoff(database, tmp_path, monkeypatch, trace, stop):
    env = await scene(database, tmp_path, trace)
    original = env.service._effect
    entered, release = asyncio.Event(), asyncio.Event()

    async def delay(*args, **kw):
        result = await original(*args, **kw)
        if args[2].sequence_part_index == 0:
            entered.set()
            await release.wait()
        return result

    monkeypatch.setattr(env.service, "_effect", delay)
    monkeypatch.setattr("yuki.social.service.random.uniform", lambda *_: 0)
    args = {"text": "one\ntwo\nthree"}
    expected = ["one", "two", "three"]
    if stop == "file":
        artifact = snapshot_bytes(env.store, "proof.txt", b"proof")
        args = {"text": "caption", "file": {"artifact_id": artifact["artifact_id"]}}
        expected = ["proof.txt", "caption"]
    active = asyncio.create_task(env.service.execute("send", args, env.context))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        await env.service.resume_deliveries()
        assert trace["calls"] == expected[:1]
        if stop == "offline":
            env.registry.disconnect(env.bot)
            release.set()
            await active
            env.registry.connect(env.bot, provider_id="snowluma", presence_id=env.presence)
        else:
            active.cancel()
            with pytest.raises(asyncio.CancelledError):
                await active
    finally:
        release.set()
        await asyncio.gather(active, return_exceptions=True)
    if stop == "generation":
        async with database.immediate_session() as writer:
            await writer.execute(
                update(CanonicalConversationModel).values(
                    generation=CanonicalConversationModel.generation + 1
                )
            )
        expected = expected[:1]
    if stop == "file":

        def gone(*_):
            raise FileNotFoundError

        monkeypatch.setattr(env.store, "read_bytes", gone)
    await env.service.execute("send", args, env.context)
    assert len(trace["calls"]) == 1
    await asyncio.gather(env.service.resume_deliveries(), env.service.resume_deliveries())
    await env.service.resume_deliveries()
    assert trace["calls"] == expected


async def test_o2_denied_first_claim_is_not_a_restart_grant(database, tmp_path, trace, monkeypatch):
    from yuki.social.models import SocialError

    env = await scene(database, tmp_path, trace)
    args = {"text": "one\ntwo"}
    with monkeypatch.context() as patch:

        async def deny(*_args, **_kwargs):
            raise SocialError("permission_denied")

        patch.setattr(env.router, "validate_prepared_send", deny)
        with pytest.raises(SocialError):
            await env.service.execute("send", args, env.context)
    parent = await env.service.receipts.find("turn", "call")
    assert parent.status == "failed"
    await env.service.receipts.recover_interrupted()
    await env.service.resume_deliveries()
    await env.service.execute("send", args, env.context)
    assert not trace["calls"]


async def test_o5_only_exact_next_child_is_eligible(database, tmp_path, trace, monkeypatch):
    env = await scene(database, tmp_path, trace)
    captured = asyncio.Event()
    prepare = env.service.receipts.prepare_sequence

    async def hold(**kw):
        await prepare(**kw)
        captured.set()
        raise asyncio.CancelledError

    monkeypatch.setattr(env.service.receipts, "prepare_sequence", hold)
    with pytest.raises(asyncio.CancelledError):
        await env.service.execute("send", {"text": "one\ntwo"}, env.context)
    assert captured.is_set()
    parent = await env.service.receipts.find("turn", "call")
    second = await env.service.receipts.find("turn", sequence_prefix("call") + "1")
    for index in (1, 0):
        assert not await env.service.receipts.claim(
            second.operation_id,
            parent_operation_id=parent.operation_id,
            sequence_part_index=index,
            presence_id=env.presence,
        )
    assert not trace["calls"]


async def test_o7_plain_text_opens_no_empty_reader(database, tmp_path, trace, monkeypatch):
    from contextlib import asynccontextmanager

    from sqlalchemy import event

    env = await scene(database, tmp_path, trace)
    borrowed = set()
    read = database.read_session

    @event.listens_for(database.engine.sync_engine, "before_cursor_execute")
    def statement(*_):
        borrowed.clear()

    @asynccontextmanager
    async def session():
        async with read() as reader:
            borrowed.add(reader)
            yield reader
            if reader in borrowed:
                trace.setdefault("empty_read", []).append("entry preparation")
                borrowed.discard(reader)

    monkeypatch.setattr(database, "read_session", session)
    await env.service.execute("send", {"text": "plain"}, env.context)
    assert not trace.get("empty_read")


@pytest.mark.parametrize("outcome", ["success", "rejection"])
async def test_o4_late_gateway_return_settles_its_original_operation(
    database, tmp_path, trace, outcome, monkeypatch
):
    """The original adapter actually returns after attempted dispatch was left uncertain.

    A stale normal finish must not overwrite later evidence, discard this ACK or
    force a second network call. No manual recovery call supplies the proof here.
    """
    env = await scene(database, tmp_path, trace)
    received, reply = asyncio.Event(), asyncio.Event()
    original = env.bot.call_api

    async def late(action, **params):
        response = await original(action, **params)
        if _texts(params) == "two":
            received.set()
            await reply.wait()
            if outcome == "rejection":
                raise TransportEffectError("rejected", uncertain=False)
        return response

    monkeypatch.setattr(env.bot, "call_api", late)
    task = asyncio.create_task(
        env.service.execute("send", {"text": "one\ntwo\nthree"}, env.context)
    )
    async with asyncio.timeout(8):
        await received.wait()
        assert await env.service.receipts.recover_interrupted() == 1
        await env.service.resume_deliveries()
        assert trace["calls"] == ["one", "two"]
        reply.set()
        result = await task
    trace["result"] = [part["status"] for part in result["parts"]]
    if outcome == "success":
        assert trace["result"] == ["succeeded"] * 3
        assert trace["calls"] == ["one", "two", "three"]
    else:
        assert trace["result"] == ["succeeded", "failed", "prepared"]
        assert trace["calls"] == ["one", "two"]


def test_x1_upgrade_preserves_old_layout_without_dispatching(tmp_path, monkeypatch, trace):
    """An 0187 layout without admission remains read-only. Ready lookup uses its index."""
    import sqlite3
    from contextlib import closing

    from alembic import command
    from alembic.config import Config

    path = tmp_path / "before.sqlite"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{path.as_posix()}")
    config = Config("alembic.ini")
    command.upgrade(config, "0187")
    with closing(sqlite3.connect(path)) as db:
        db.execute("""
            INSERT INTO social_operation_receipts
                (id, source_turn_id, tool_call_id, source_conversation_id, action, payload_hash,
                 target_kind, target_id, status, created_at, updated_at, planned_parts)
            VALUES ('parent','source','call','conversation','send_message_sequence','hash',
                    'person','target','prepared',CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,10)
        """)
        db.commit()
    command.upgrade(config, "0188")
    command.upgrade(config, "head")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("""
          SELECT status, planned_parts, dispatch_source_json, next_part
          FROM social_operation_receipts WHERE id = 'parent'
        """).fetchone() == ("prepared", 10, None, None)
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        trace["integrity"] = db.execute("PRAGMA integrity_check").fetchone()[0]
        assert trace["integrity"] == "ok"
        trace["head"] = db.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        trace["plan"] = db.execute("""
          EXPLAIN QUERY PLAN SELECT id FROM social_operation_receipts
          WHERE next_part IS NOT NULL AND id > '' ORDER BY id LIMIT 64
        """).fetchall()
        assert any("ix_social_dispatch_ready" in step[-1] for step in trace["plan"])
        from yuki.persistence.schema_guard import _REQUIRED_COLUMNS

        for table, required in (
            (
                "social_operation_receipts",
                {"dispatch_source_json", "next_part", "parent_operation_id"},
            ),
            ("canonical_event_receipts", {"client_request_id"}),
        ):
            assert required <= {c[1] for c in db.execute(f"PRAGMA table_info({table})")}
            assert required <= _REQUIRED_COLUMNS[table]


@pytest.mark.parametrize("boundary", ["lease", "finish", "cancel"])
async def test_o6_work_transfer_preserves_accepted_slots(
    database, tmp_path, trace, boundary, monkeypatch
):
    """A fenced old owner must not stop, double reserve or redeliver a paid plan.

    Distinguish a lost lease, a legitimately completed run and an explicit
    cancellation. Route readiness is signalled on the original gateway.
    """
    from tests.support.work_runner_helpers import case

    from yuki.runtime.work_activation import current_work_control
    from yuki.runtime.work_recovery_schema import deliveries

    probe = await case(database, tmp_path, [])
    env, control = probe.env, probe.control
    identity = control.current["id"]
    context = replace(
        env.context,
        runtime_snapshot=SimpleNamespace(reply=ReplyRuntimeConfig(0, 0, 1800, 20)),
    )
    original = env.bot.call_api

    async def transport(action, **params):
        result = await original(action, **params)
        if action == "send_group_msg":
            trace["calls"].append(_texts(params))
            if len(trace["calls"]) == 1:
                if boundary == "lease":
                    await probe.repository.release(control.lease)
                else:
                    env.registry.disconnect(env.bot)
        return result

    env.bot.call_api = transport
    monkeypatch.setattr("yuki.social.service.random.uniform", lambda *_: 0)
    token = current_work_control.set(control)
    try:
        await env.service.execute("send", {"text": "one\ntwo\nthree"}, context)
        assert trace["calls"] == ["one"]
        if boundary == "finish":
            await control.execute("manage_task", {"action": "finish", "result": "done"}, "finish")
            await control.settle(pending_inputs=False)
        elif boundary == "cancel":
            await probe.repository.cancel(context.conversation_id)
    finally:
        current_work_control.reset(token)
        await probe.repository.release(control.lease)
    prior = await probe.repository.get(identity)
    assert prior["sent_messages"] == 3
    if boundary == "finish":
        assert prior["state"] == "completed"
    if boundary == "cancel":
        assert prior["state"] == "cancelled"
    env.registry.on_ready = env.service.wake_deliveries
    await env.service.start_deliveries()
    try:
        await env.service._resume_task
        if boundary != "lease":
            env.registry.connect(env.bot, provider_id="snowluma", presence_id=env.presence)
            await env.service._resume_task
        await env.service.resume_deliveries()
    finally:
        await env.service.close_deliveries()
    final = await probe.repository.get(identity)
    trace["state"] = final["state"]
    assert final["state"] == prior["state"]
    assert final["sent_messages"] == prior["sent_messages"]
    async with database.read_session() as reader:
        trace["deliveries"] = list(
            await reader.scalars(
                select(deliveries.c.state)
                .where(deliveries.c.work_id == identity)
                .order_by(deliveries.c.created)
            )
        )
    if boundary == "cancel":
        assert trace["calls"] == ["one"]
        assert trace["deliveries"].count("accepted") == 1
    else:
        assert trace["calls"] == ["one", "two", "three"]
        assert trace["deliveries"] == ["accepted"] * 3


@pytest.mark.parametrize("mode", ["ready", "cancel", "unknown", "late", "revoked"])
async def test_x1_second_committed_and_third_unconfirmed(
    database, tmp_path, monkeypatch, trace, mode
):
    """Before/after third acceptance, two recovery passes and original late proof."""
    env = await scene(database, tmp_path, trace)
    context = {k: v for k, v in vars(env.context).items() if k != "runtime_snapshot"}
    evidence = tmp_path / "scope"
    trace["boundary"] = stop = (
        "second_committed" if mode in {"ready", "cancel"} else "third_accepted"
    )
    code = (
        "import asyncio,sys; "
        "from tests.integration.test_social_outbox_recovery_e2e import crash; "
        "asyncio.run(crash(*sys.argv[1:]))"
    )
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", code, database.url, json.dumps(context), stop, str(evidence)
    )
    assert await asyncio.wait_for(proc.wait(), 45) == 73
    trace["at_exit"] = evidence.read_text().splitlines()
    trace["calls"].extend(trace["at_exit"])
    assert trace["at_exit"] == ["one", "two"] + (["three"] if stop == "third_accepted" else [])
    if mode in {"cancel", "revoked"}:
        await WorkRepository(database).cancel(env.context.conversation_id)
    monkeypatch.setattr("yuki.social.service.random.uniform", lambda *_: 0)
    for _ in range(2):
        await env.service.receipts.recover_interrupted()
        await env.service.resume_deliveries()
    expected = ["one", "two", "three", "four"]
    assert trace["calls"] == (expected if mode == "ready" else trace["at_exit"])
    if mode in {"late", "revoked"}:
        third = await env.service.receipts.find("turn", sequence_prefix("call") + "2")
        assert third.status == "uncertain"
        for _ in range(2):
            await env.service.settle_delivery(third.operation_id, TransportReceipt("953"))
        await env.service.resume_deliveries()
    assert trace["calls"] == (expected if mode in {"ready", "late"} else trace["at_exit"])
    async with database.read_session() as reader:
        trace["ledger"] = list(
            await reader.scalars(
                select(ChatEventModel.content)
                .where(ChatEventModel.direction == "outbound")
                .order_by(ChatEventModel.id)
            )
        )
    assert trace["ledger"] == (expected[:2] if mode == "unknown" else trace["calls"])


@pytest.mark.parametrize("mode", ["offline", "active", "changed"])
async def test_o6_sender_uses_original_private_route_after_cross_send(
    database, tmp_path, monkeypatch, trace, mode
):
    """A frozen default private route differs from an explicitly selected binding."""
    from yuki.conversation.canonical_db_models import PersonActiveRouteModel

    env = await scene(database, tmp_path, trace)
    assert await env.router.cas_takeover_person(env.person) == "taken"
    original = env.bot.call_api

    async def cut(action, **params):
        response = await original(action, **params)
        if action == "send_private_msg":
            trace["calls"].append(_texts(params))
            if len(trace["calls"]) == 1:
                env.registry.disconnect(env.bot)
        return response

    env.bot.call_api = cut
    monkeypatch.setattr("yuki.social.service.random.uniform", lambda *_: 0)
    args = {"target": {"person_id": env.person}, "text": "one\ntwo\nthree"}
    await env.service.execute("send", args, env.context)
    assert trace["calls"] == ["one"]
    if mode == "offline":
        await env.service.resume_deliveries()
    if mode == "changed":
        async with database.immediate_session() as writer:
            original_route = await writer.get(PersonActiveRouteModel, env.person)
            original_route.route_generation += 1
    env.registry.connect(env.bot, provider_id="snowluma", presence_id=env.presence)
    for _ in range(2):
        await env.service.resume_deliveries()
    assert trace["calls"] == (["one"] if mode == "changed" else ["one", "two", "three"])


async def test_o6_pause_after_first_commit(database, tmp_path, trace, monkeypatch):
    """An operator pauses a root while the first remote sender still holds a lease."""
    from tests.support.work_runner_helpers import case

    from yuki.runtime.work_activation import current_work_control
    from yuki.runtime.work_management import manage_work

    probe = await case(database, tmp_path, [])
    env, control = probe.env, probe.control
    identity = control.current["id"]
    original = env.bot.call_api

    async def pause(action, **params):
        response = await original(action, **params)
        if action == "send_group_msg":
            trace["calls"].append(_texts(params))
            if len(trace["calls"]) == 1:
                row = await probe.repository.get(identity)
                async with database.immediate_session() as writer:
                    await manage_work(writer, identity, row["revision"], "pause")
        return response

    monkeypatch.setattr("yuki.social.service.random.uniform", lambda *_: 0)
    env.bot.call_api = pause
    token = current_work_control.set(control)
    try:
        await env.service.execute("send", {"text": "one\ntwo\nthree"}, env.context)
    finally:
        current_work_control.reset(token)
        await probe.repository.release(control.lease)
    await env.service.resume_deliveries()
    trace["state"] = (await probe.repository.get(identity))["state"]
    assert trace["state"] == "suspended"
    assert trace["calls"] == ["one"]


@pytest.mark.parametrize("race", ["replace", "late"])
async def test_o5_wake_before_owner_releases_plan(database, tmp_path, trace, monkeypatch, race):
    """A real reconnect or a late receipt arrives while continuation owns the plan."""
    env = await scene(database, tmp_path, trace)
    service = env.service
    original = env.bot.call_api
    effect = service._effect
    did_replace = False

    async def transport(action, **params):
        response = await original(action, **params)
        if action == "send_group_msg" and _texts(params) == "two" and race == "late":
            trace["ack"] = str(response["message_id"])
            raise TimeoutError
        return response

    async def boundary(*args, **kw):
        result = await effect(*args, **kw)
        if args[2].sequence_part_index == 0:
            raise asyncio.CancelledError
        if args[2].sequence_part_index == 1 and race == "late":
            assert result["status"] == "uncertain"
            await service.settle_delivery(result["operation_id"], TransportReceipt(trace["ack"]))
        return result

    async def replace_connection(_snapshot):
        nonlocal did_replace
        if not did_replace and race == "replace":
            did_replace = True
            env.registry.disconnect(env.bot)
            env.registry.connect(env.bot, provider_id="snowluma", presence_id=env.presence)

    env.bot.call_api = transport
    monkeypatch.setattr(service, "_effect", boundary)
    monkeypatch.setattr(service, "_part_delay", replace_connection)
    with pytest.raises(asyncio.CancelledError):
        await service.execute("send", {"text": "one\ntwo\nthree"}, env.context)
    assert trace["calls"] == ["one"]
    env.registry.on_ready = service.wake_deliveries
    await service.start_deliveries()
    try:
        await service._resume_task
    finally:
        await service.close_deliveries()
    assert trace["calls"] == ["one", "two", "three"]


async def test_o5_ready_page_skips_active_owners(database, tmp_path, trace, monkeypatch):
    """The first complete keyset page still belongs to live synchronous sends."""
    env = await scene(database, tmp_path, trace)
    service = env.service
    owners = {}
    arrived = asyncio.Event()
    release = asyncio.Event()
    original = service._effect

    async def hold(*args, **kwargs):
        result = await original(*args, **kwargs)
        context = args[2]
        if context.sequence_part_index == 0:
            owners[context.parent_operation_id] = asyncio.current_task()
            if len(owners) == 65:
                arrived.set()
            await release.wait()
        return result

    monkeypatch.setattr("yuki.social.service.random.uniform", lambda *_: 0)
    monkeypatch.setattr(service, "_effect", hold)
    tasks = [
        asyncio.create_task(
            service.execute(
                "send", {"text": f"{i}\nlast {i}"}, replace(env.context, call_id=str(i))
            )
        )
        for i in range(65)
    ]
    try:
        await asyncio.wait_for(arrived.wait(), 40)
        owner = owners[max(owners)]
        owner.cancel()
        await asyncio.gather(owner, return_exceptions=True)
        await service.resume_deliveries()
        assert len(trace["calls"]) == 66
        assert trace["calls"][-1] == f"last {tasks.index(owner)}"
    finally:
        for task in tasks:
            task.cancel()
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
