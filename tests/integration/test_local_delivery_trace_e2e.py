"""App delivery diagnostics follow the original committed events, including split messages."""

import gzip
import json
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select
from tests.unit.test_app_messages import admin as admin
from tests.unit.test_app_messages import app_env as app_env
from tests.unit.test_app_messages import drain
from tests.unit.test_client_api import bearer, pair, person_and_code

from yuki.domain.messages import ChatResponse, ToolCall, ToolFunction
from yuki.execution_trace.db_models import ExecutionTraceEntryModel as Trace
from yuki.execution_trace.recorder import TraceRecorder
from yuki.persistence.models import ChatEventModel
from yuki.social.db_models import SocialOperationModel as Receipt


@pytest.mark.parametrize("parts", [[], ["answer"], ["answer", "source"]])
async def test_committed_local_delivery_is_linked_once_after_client_retry(app_env, database, parts):
    env = app_env
    env.harness.processor._chat.runtime.runner._models.traces = TraceRecorder(database)
    args = json.dumps({"text": "\n".join(parts), "end_turn": True})
    env.provider._responder = lambda _: (
        ChatResponse("", 0, tool_calls=(ToolCall("deliver", ToolFunction("send", args)),))
        if len(env.provider.requests) == 1
        else "done"
    )
    _, code = await person_and_code(env.client)
    headers = bearer((await pair(env.client, code))["token"])
    request = {"request_id": str(uuid4()), "text": "report", "attachments": []}
    for retry in (False, True):
        response = await env.client.post("/client/v1/messages", json=request, headers=headers)
        assert response.status_code == 200
        submitted = response.json()["data"]
        assert submitted["replay"] is retry
        await drain(env)
    event = submitted["event_id"]
    original = await env.client.get(f"/client/v1/events/{event}/request", headers=headers)
    assert original.status_code == 200
    scope = submitted["conversation_id"]
    async with database.read_session() as reader:
        outgoing = (
            await reader.execute(
                select(ChatEventModel.id, ChatEventModel.content, Receipt.id)
                .join(Receipt, Receipt.event_id == ChatEventModel.id)
                .where(
                    ChatEventModel.canonical_conversation_id == scope,
                    ChatEventModel.direction == "outbound",
                    Receipt.status == "succeeded",
                )
                .order_by(ChatEventModel.id)
            )
        ).all()
        traces = list(
            await reader.scalars(
                select(Trace)
                .where(Trace.conversation_id == scope, Trace.kind == "social_delivery")
                .order_by(Trace.id)
            )
        )
        start = (
            await reader.scalars(
                select(Trace).where(Trace.source_event_id == event, Trace.kind == "turn_start")
            )
        ).one()
    delivered = [entry.delivered_event_id for entry in traces]
    expected = [item[0] for item in outgoing]
    result = {"parts": parts, "confirmed": len(expected), "links": len(delivered)}
    path = Path("test-results/critical-path") / f"local-{len(parts)}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result), encoding="utf-8")
    assert [item[1] for item in outgoing] == parts
    assert original.json()["data"]["result_event_ids"] == expected
    assert delivered == expected
    for entry, (out_id, _, operation) in zip(traces, outgoing, strict=True):
        assert entry.turn_id == start.turn_id and entry.source_event_id == event
        data = json.loads(gzip.decompress(entry.payload_gzip))["data"]
        assert data == {"social_operation_id": operation, "event_id": out_id}
