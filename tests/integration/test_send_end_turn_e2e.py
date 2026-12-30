"""Main private chat, real adapters and SnowLuma receipts, synthetic HTTP and OneBot.

Failure cases before implementation:
* A confirmed explicit send (or a whole batch of them) buys a final model call.
* Omitted, false, malformed or empty sends accidentally stop the chain.
* Rejection, lost acknowledgement or a confirmed prefix is treated as delivery.
* A mixed batch loses later tools, skips another model call or mismatches results.
* Ordinary sends create Work, leak private text or repeat a physical operation.
* An already active Work loses its subsequent wait or the wait in the same batch.

Evidence: test-results/send-end-turn/<protocol>-<case>.json
"""

import json
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select
from tests.integration.test_current_material_main_contract import _catalog, _deployment, _profile
from tests.integration.test_work_wake_rule_e2e import _calls
from tests.support.provider_wire import answer, wire_calls_and_results

from yuki.domain.conversations import ScopeType
from yuki.domain.messages import ChatResponse
from yuki.gateway.social import TransportEffectError
from yuki.model_runtime.db_models import ModelInvocationModel
from yuki.model_runtime.models import ModelProtocol
from yuki.model_runtime.pool import ModelClientPool, create_model_provider
from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_wait_schema import waits
from yuki.social.db_models import SocialOperationModel

OUT = Path("test-results/send-end-turn")
FIRST = ("send", {"text": "first", "end_turn": True}, "a")
LAST = ("send", {"text": "last", "end_turn": True}, "b")
PROGRESS = ("send", {"text": "progress", "end_turn": False}, "progress")
READ = ("read_chat", {}, "read")


dialects = pytest.mark.parametrize(
    ("vendor", "protocol"), [("openai_compatible", "chat_completions"), ("openai", "responses")]
)


@dialects
@pytest.mark.parametrize(
    ("case", "batch", "attempts", "expected_requests"),
    [
        ("confirmed", [FIRST], ["first"], 1),
        ("all", [FIRST, LAST], ["first", "last"], 1),
        ("split", [("send", {"text": "first\nlast", "end_turn": True}, "a")], ["first", "last"], 1),
        ("legacy", [("send", {"text": "legacy"}, "legacy")], ["legacy"], 2),
        ("progress", [PROGRESS], ["progress"], 2),
        ("empty", [("send", {"end_turn": True}, "empty")], [], 2),
        ("invalid", [("send", {"text": "not a bool", "end_turn": "true"}, "bad")], [], 2),
        ("rejected", [FIRST], ["first"], 2),
        ("unknown", [FIRST], ["first"], 2),
        (
            "partial",
            [("send", {"text": "first\nlost\nnever", "end_turn": True}, "a")],
            ["first", "lost"],
            2,
        ),
        ("failed_pair", [FIRST, LAST], ["first", "last"], 2),
        ("tail", [FIRST, READ], ["first"], 2),
        ("head", [READ, LAST], ["last"], 2),
        ("mixed", [FIRST, PROGRESS], ["first", "progress"], 2),
        ("last_only", [PROGRESS, LAST], ["progress", "last"], 2),
    ],
)
async def test_end_turn_requires_complete_delivery_batch(
    database, tmp_path, vendor, protocol, case, batch, attempts, expected_requests
):
    report, wire = await _run(database, tmp_path, vendor, protocol, case, [batch])
    if case == "confirmed":
        assert report["end_turn_type"] == "boolean" and not report["end_turn_required"], report
    assert report["physical"] == attempts, report
    assert report["work"] == ([] if READ not in batch else ["completed"]), report
    assert len(wire) == report["invocations"] == expected_requests, report
    expected = {
        "rejected": ["failed"],
        "unknown": ["uncertain"],
        "partial": ["succeeded", "uncertain"],
        "failed_pair": ["succeeded", "failed"],
    }.get(case, ["succeeded"] * len(attempts))
    assert [state for state, _ in report["receipts"]] == expected, report
    assert [text for _, text in report["events"]] == attempts[: expected.count("succeeded")], report
    assert [event for event, _ in report["events"]] == [
        event for state, event in report["receipts"] if state == "succeeded"
    ], report
    if expected_requests > 1:
        calls, results = wire_calls_and_results(wire[1], protocol)
        assert calls == [name for name, _, _ in batch], report
        assert [key for key, _ in results] == [key for _, _, key in batch], report
        if READ in batch:
            assert not json.loads(dict(results)["read"]).get("error"), report


@dialects
@pytest.mark.parametrize("together", [False, True], ids=["later", "same"])
@pytest.mark.parametrize("explicit", [False, True], ids=["legacy", "end"])
async def test_work_keeps_its_own_wait(database, tmp_path, vendor, protocol, together, explicit):
    start = ("manage_task", {"action": "start", "goal": "follow up"}, "start")
    wait = ("wait", {"for": [{"seconds": 3600}]}, "wait")
    send = FIRST if explicit else ("send", {"text": "first"}, "a")
    batches = [[start], [send, wait]] if together else [[start], [send], [wait]]
    case = f"work-{'same' if together else 'later'}-{'end' if explicit else 'legacy'}"
    report, wire = await _run(database, tmp_path, vendor, protocol, case, batches)
    assert report["physical"] == ["first"], report
    assert len(wire) == report["invocations"] == len(batches), report
    assert report["work"] == ["waiting_external"] and report["waits"] == 1, report
    assert report["events"] == [[report["receipts"][0][1], "first"]], report


async def _run(database, tmp_path, vendor, protocol, case, batches, **settings):
    scripted = iter(batches)
    wire = []
    physical = []

    def transport(request):
        wire.append(json.loads(request.content))
        batch = next(scripted, None)
        if callable(batch):
            batch = batch(wire[-1])
        response = _calls(*batch) if batch is not None else ChatResponse("INTERNAL_ONLY", 0)
        return httpx.Response(200, json=answer(response, protocol, len(wire)))

    profile = _profile().model_copy(
        update={"provider": vendor, "protocol": ModelProtocol(protocol), "model": "synthetic"}
    )
    async with httpx.AsyncClient(
        base_url=profile.base_url, transport=httpx.MockTransport(transport)
    ) as client:
        adapter = create_model_provider(profile, "synthetic", client=client)
        app, env, message, sender = await _deployment(database, tmp_path, adapter, **settings)
        app.models.apply_catalog(
            _catalog(profile), ModelClientPool(injected_profiles={"main": adapter})
        )
        original = env.bot.call_api

        async def deliver(action, **params):
            if action != "send_private_msg":
                return await original(action, **params)
            text = "".join(item["data"]["text"] for item in params["message"])
            physical.append(text)
            if case == "rejected" or (case == "failed_pair" and text == "last"):
                raise TransportEffectError("rejected", uncertain=False)
            result = await original(action, **params)
            if case == "unknown" or (case == "partial" and text == "lost"):
                raise TimeoutError
            return result

        env.bot.call_api = deliver
        private = replace(
            message,
            scope_type=ScopeType.PRIVATE,
            group_id=None,
            event_type="message:private:friend",
            mentions_bot=False,
            person_id=env.person,
            presence_id=env.presence,
        )
        try:
            outcome = await app.processor.handle(private, sender)
            await app.model_invocations.writer.drain()
        finally:
            assert not await app.lifecycle._close_entries(app.lifecycle._entries)

    async with database.read_session() as reader:
        states = list(await reader.scalars(select(work.c.state)))
        active_waits = await reader.scalar(
            select(func.count()).select_from(waits).where(waits.c.status == "active")
        )
        model_count = await reader.scalar(select(func.count()).select_from(ModelInvocationModel))
        receipts = [
            [row.status, row.event_id]
            for row in await reader.scalars(
                select(SocialOperationModel)
                .where(
                    SocialOperationModel.action == "send_message",
                    SocialOperationModel.status != "prepared",
                )
                .order_by(SocialOperationModel.created_at)
            )
        ]
        events = [
            [row.id, row.content]
            for row in await reader.scalars(
                select(ChatEventModel)
                .where(ChatEventModel.direction == "outbound")
                .order_by(ChatEventModel.id)
            )
        ]
    pairs = [wire_calls_and_results(payload, protocol) for payload in wire[1:]]
    send = next(
        schema
        for tool in wire[0]["tools"]
        if (schema := tool.get("function", tool)).get("name") == "send"
    )["parameters"]
    report = {
        "case": case,
        "protocol": protocol,
        "outcome": outcome.reason,
        "requests": len(wire),
        "invocations": model_count,
        "work": states,
        "waits": active_waits,
        "physical": physical,
        "events": events,
        "receipts": receipts,
        "calls": [calls for calls, _ in pairs],
        "results": [[key for key, _ in results] for _, results in pairs],
        "end_turn_type": send["properties"].get("end_turn", {}).get("type"),
        "end_turn_required": "end_turn" in send.get("required", []),
    }
    _write(case, protocol, report)
    assert outcome.reason == "chat", report
    return report, wire


def _write(case, protocol, report):
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{protocol}-{case}.json").write_text(json.dumps(report, indent=2) + "\n")
