"""Exercise the delivered content and cost of one real Social send and its replay."""

import json
import time
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import delete, event, inspect, select, update
from tests.integration.test_canonical_social_history import private_entry
from tests.integration.test_send_part_receipts import _texts
from tests.integration.test_social_outbox_recovery_e2e import scene
from tests.support.canonical_identity import ensure_person
from tests.support.memory_identity import transfer_account
from tests.support.sticker_delivery import make_delivery, settle

from yuki.execution_trace.db_models import ExecutionTraceEntryModel as Entry
from yuki.execution_trace.recorder import TraceRecorder, trace_span
from yuki.gateway.social import TransportEffectError, TransportReceipt
from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_repository import WorkRepository
from yuki.services.commands.ops_trace import data
from yuki.social.db_models import SocialOperationModel
from yuki.social.models import SocialError


@pytest.fixture
def evidence(request):
    report = {"calls": [], "attempts": [], "outbound_loads": [], "selects": 0}
    yield report
    path = Path("test-results/turn-latency/social") / f"{request.node.name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2))


@pytest.mark.parametrize("outcome", ["direct", "sequence", "quote", "lost", "rejected"])
async def test_social_confirmed_projection(database, tmp_path, monkeypatch, evidence, outcome):
    env = await scene(database, tmp_path, evidence)
    trigger = env.context.trigger_event_id
    text = "x" * (256 * 1024)
    segments = json.dumps([{"type": "text", "data": {"text": text}}])
    async with database.immediate_session() as writer:
        await writer.execute(
            update(ChatEventModel)
            .where(ChatEventModel.id == trigger)
            .values(content=text, segments_json=segments)
        )
    evidence["source_bytes"] = len(text) + len(segments)
    evidence["source_bytes_loaded"] = 0
    lines = ["one"] if outcome == "direct" else ["one", "two", "three", "four"]
    args = {"text": "\n".join(lines)}
    if outcome == "quote":
        args["reply_to"] = trigger
    original = env.bot.call_api
    elapsed = []

    async def transport(action, **params):
        started = time.perf_counter()
        text = _texts(params)
        evidence["attempts"].append(text)
        if text == "two" and outcome == "rejected":
            raise TransportEffectError("rejected", uncertain=False)
        response = await original(action, **params)
        if text == "two" and outcome == "lost":
            evidence["ack"] = str(response["message_id"])
            raise TimeoutError
        elapsed.append(time.perf_counter() - started)
        return response

    def loaded(row, _context):
        fields = inspect(row).dict
        if row.id == trigger:
            evidence["source_bytes_loaded"] += sum(
                len(fields.get(field, "")) for field in ("content", "segments_json")
            )
        if fields.get("direction") == "outbound":
            evidence["outbound_loads"].append(row.id)

    def count_reads(_connection, statement, *_):
        if getattr(statement, "is_select", False):
            evidence["selects"] += 1

    env.bot.call_api = transport
    async with trace_span(
        "turn",
        {},
        recorder=TraceRecorder(database),
        conversation_id=env.context.conversation_id,
        source_event_id=env.context.trigger_event_id,
    ):
        event.listen(database.engine.sync_engine, "before_execute", count_reads)
        event.listen(ChatEventModel, "load", loaded)
        try:
            sent = await env.service.execute("send", args, env.context)
        finally:
            event.remove(ChatEventModel, "load", loaded)
            event.remove(database.engine.sync_engine, "before_execute", count_reads)
        evidence["sent"] = sent
        assert await env.service.execute("send", args, env.context) == sent
    async with database.read_session() as reader:
        entries = list(await reader.scalars(select(Entry).order_by(Entry.id)))
        deliveries = [data(row) for row in entries if row.kind == "social_delivery"]
        metrics = next(data(row) for row in entries if row.kind == "phase_metrics")
    evidence["transport_total"] = metrics["social_transport_seconds"]
    evidence["deliveries"] = deliveries
    evidence["gateway_elapsed"] = list(elapsed)
    assert "transport_seconds" not in json.dumps(sent)
    parts = sent.get("parts", [sent])
    confirmed = [p for p in parts if p["status"] == "succeeded"]
    stopped = outcome in {"lost", "rejected"}
    assert evidence["attempts"] == (lines[:2] if stopped else lines)
    assert [p["delivered_text"] for p in confirmed] == (lines[:1] if stopped else lines)
    assert [p["event_id"] for p in confirmed] == [d["event_id"] for d in deliveries]
    assert [p["operation_id"] for p in confirmed] == [d["social_operation_id"] for d in deliveries]
    if stopped:
        second = "uncertain" if outcome == "lost" else "failed"
        assert [p["status"] for p in parts[1:]] == [second, "prepared", "prepared"]
    if outcome == "lost":
        monkeypatch.setattr("yuki.social.service.random.uniform", lambda *_: 0)
        await env.service.settle_delivery(
            parts[1]["operation_id"], TransportReceipt(evidence["ack"])
        )
        await env.service.resume_deliveries()
        await env.service.resume_deliveries()
        replayed = await env.service.execute("send", args, env.context)
        evidence["recovered"] = replayed
        assert replayed["operation_id"] == sent["operation_id"]
        assert [p["delivered_text"] for p in replayed["parts"]] == lines
        assert evidence["attempts"] == lines
    loads = evidence["outbound_loads"]
    assert len(loads) == len(set(loads))
    if outcome == "quote":
        async with database.read_session() as reader:
            evidence["reply_anchors"] = list(
                await reader.scalars(
                    select(ChatEventModel.reply_to_event_id)
                    .where(ChatEventModel.direction == "outbound")
                    .order_by(ChatEventModel.id)
                )
            )
        assert evidence["reply_anchors"] == [trigger, None, None, None]
        # The adapter still needs the original platform/thread from the segments.
        assert evidence["source_bytes_loaded"] <= evidence["source_bytes"]
    else:
        assert evidence["source_bytes_loaded"] == 0
    for delivery, duration in zip(deliveries, evidence["gateway_elapsed"], strict=True):
        assert delivery["transport_seconds"] >= duration
    assert sum(row["transport_seconds"] for row in deliveries) <= evidence["transport_total"]


@pytest.mark.parametrize("text", ["one", "one\ntwo"], ids=["direct", "sequence"])
async def test_delivery_facts_reuses_its_original_plan(
    database, tmp_path, monkeypatch, evidence, text
):
    env = await scene(database, tmp_path, evidence)
    sent = await env.service.execute("send", {"text": text}, env.context)
    async with database.read_session() as reader:
        parent = await reader.get(SocialOperationModel, sent["operation_id"])
        original = json.loads
        evidence["plan_decodes"] = 0

        def decode(value, *args, **kwargs):
            if value == parent.prepared_json:
                evidence["plan_decodes"] += 1
            return original(value, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(json, "loads", decode)
            facts = await env.service.receipts.delivery_facts(
                reader,
                sent["operation_id"],
                conversation_id=env.context.conversation_id,
                tool_call_id=env.context.call_id,
                planned_file_parts=None,
                origin=env.context.origin,
            )
    evidence["facts"] = facts
    assert facts["operation_id"] == sent["operation_id"]
    assert [part["delivered_text"] for part in facts["parts"]] == text.splitlines()
    assert [part["event_id"] for part in facts["parts"]] == [
        part["event_id"] for part in sent.get("parts", [sent])
    ]
    assert evidence["plan_decodes"] <= 1


@pytest.mark.parametrize("unavailable", ["removed", "other_entry"])
async def test_quote_requires_original_conversation(database, tmp_path, evidence, unavailable):
    env = await scene(database, tmp_path, evidence)
    if unavailable == "removed":
        source = env.context.trigger_event_id
        async with database.immediate_session() as writer:
            await writer.execute(delete(ChatEventModel).where(ChatEventModel.id == source))
    else:
        source = (await private_entry(env, env.bot.self_id, "other-entry")).id
    with pytest.raises(SocialError, match="reply_event_unavailable"):
        await env.service.execute(
            "send", {"text": "one", "reply_to": source}, replace(env.context, trigger_event_id=None)
        )
    assert not evidence["calls"]


@pytest.mark.parametrize("change", ["group_transfer", "private_transfer", "cancel", "cause_only"])
async def test_sequence_rechecks_original_actor(database, tmp_path, monkeypatch, evidence, change):
    env = await scene(database, tmp_path, evidence)
    context = env.context
    source = context.trigger_event_id
    if change == "private_transfer":
        private = await private_entry(env, env.bot.self_id, "original-private")
        source = private.id
        context = replace(
            context,
            space_id=None,
            conversation_id=private.canonical_conversation_id,
            person_refs={"current_speaker": env.person},
            trigger_event_id=source,
        )
    if change == "cause_only":
        context = replace(context, caused_by_event_id=source, trigger_event_id=None)

    async def between_parts(_snapshot):
        if change == "cancel":
            await WorkRepository(database).cancel(context.conversation_id)
        else:
            async with database.immediate_session() as writer:
                await ensure_person(writer, "10002")
            await transfer_account(database, "10001", "10002")

    monkeypatch.setattr(env.service, "_part_delay", between_parts)
    args = {"text": "one\ntwo"}
    sent = await env.service.execute("send", args, context)
    evidence["sent"] = sent
    await env.service.resume_deliveries()
    assert await env.service.execute("send", args, context) == sent
    evidence["attempts"] = [
        _texts(params)
        for action, params in env.bot.calls
        if action in {"send_group_msg", "send_private_msg"}
    ]
    stopped = change in {"private_transfer", "cancel"}
    assert evidence["attempts"] == (["one"] if stopped else ["one", "two"])
    assert sent["parts"][0]["delivered_text"] == "one"
    async with database.read_session() as reader:
        assert (await reader.get(ChatEventModel, source)).author_person_id == env.person


@pytest.mark.parametrize("removed", [False, True])
async def test_illustration_keeps_cause_only_source(database, tmp_path, evidence, removed):
    env = await scene(database, tmp_path, evidence)
    delivery, _ = make_delivery(env)
    source = env.context.trigger_event_id
    context = replace(env.context, caused_by_event_id=source, trigger_event_id=None)
    sent = await env.service.execute("send", {"sticker": {"goal": "happy"}}, context)
    assert sent["status"] == "accepted"
    if removed:
        async with database.immediate_session() as writer:
            await writer.execute(delete(ChatEventModel).where(ChatEventModel.id == source))
    await delivery.start()
    try:
        evidence["final"] = await settle(delivery, context)
    finally:
        await delivery.close()
    assert evidence["calls"] == ([] if removed else ["send_group_msg"])
