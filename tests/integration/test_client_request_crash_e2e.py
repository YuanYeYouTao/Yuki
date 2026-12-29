"""C1. Abruptly exit the producer at an observed boundary, then read and replay."""

import asyncio
import json
import os
import sys
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from tests.integration.test_phase2_client_receipts import evidence
from tests.support.client_reference_server import reference_app
from tests.unit.test_admin_api import admin as admin_fixture
from tests.unit.test_app_messages import app_env as app_fixture
from tests.unit.test_client_api import bearer, pair
from tests.unit.test_client_works import owner

from yuki.client_api.http import attach_client_api
from yuki.conversation.ordinary_admission_db_models import OrdinaryTurnAdmissionModel
from yuki.domain.messages import ChatResponse, ToolCall, ToolFunction
from yuki.llm.fake import FakeLLMProvider

admin = admin_fixture
app_env = app_fixture


def client(app):
    http = FastAPI()
    attach_client_api(http, lambda: app.client_api)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=http), base_url="http://test")


async def producer(root, url, token, payload, enabled, cut):
    boundary = asyncio.Event()

    async def stop(*args, **kwargs):
        boundary.set()
        await asyncio.Future()

    def script(request):
        if request.messages[-1].role == "tool" or cut == "silent":
            return "end"
        return ChatResponse(
            content="",
            latency_seconds=0,
            tool_calls=(ToolCall(str(uuid4()), ToolFunction("send", '{"text":"two"}')),),
        )

    provider = FakeLLMProvider(script)
    app = await reference_app(Path(root), url, enabled, provider)
    if cut == "committed":
        app.processor._commit_ordinary = stop
    elif cut == "admitted":
        app.processor._chat.handle_turn = stop
    elif cut == "model":
        complete = provider._complete

        async def paid(request):
            await complete(request)
            await stop()

        provider._complete = paid
    elif cut == "dispatch":
        app.social_service._append_delivery = stop
    elif cut == "sent":
        app.app_gateway.on_finished = stop
    async with client(app) as http, asyncio.timeout(15):
        response = await http.post("/client/v1/messages", headers=bearer(token), json=payload)
        assert response.status_code == 200, response.text
        if cut in {"ended", "silent"}:
            await asyncio.gather(*tuple(app.app_gateway.tasks))
        else:
            await boundary.wait()
        (Path(root) / "first.json").write_text(
            json.dumps(
                {"event": response.json()["data"]["event_id"], "calls": len(provider.requests)}
            )
        )
        if cut not in {"ended", "silent"}:
            os._exit(73)
    await app.work_scheduler.close()
    assert not await app.lifecycle._close_entries(app.lifecycle._entries)


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    ("cut", "paid", "confirmed"),
    [
        ("committed", 0, 0),
        ("admitted", 0, 0),
        ("model", 1, 0),
        ("dispatch", 1, 0),
        ("sent", 2, 1),
        ("ended", 2, 1),
        ("silent", 1, 0),
    ],
)
async def test_cold_original_request(app_env, database, tmp_path, enabled, cut, paid, confirmed):
    a, _ = await owner(app_env, database)
    actor = await app_env.identity.authenticate(a["token"])
    code = await app_env.identity.issue_for_device(actor, str(uuid4()))
    b = await pair(app_env.client, code["code"])
    uid = str(uuid4())
    payload = {"request_id": uid, "text": "1 + 1?", "attachments": []}
    args = [str(tmp_path), database.url, a["token"], payload, enabled, cut]
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "tests.integration.test_client_request_crash_e2e",
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        stdin=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(45):
            await proc.communicate(json.dumps(args).encode())
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    ended = cut in {"ended", "silent"}
    assert proc.returncode == (0 if ended else 73)
    first = json.loads((tmp_path / "first.json").read_text())
    event = first["event"]
    assert first["calls"] == paid
    model = FakeLLMProvider()
    cold = await reference_app(tmp_path, database.url, enabled, model)
    try:
        async with cold.database.read_session() as session:
            admitted = await session.get(OrdinaryTurnAdmissionModel, event)
            assert (admitted is not None) == (cut != "committed")
        async with client(cold) as http:
            path = f"/client/v1/requests/{uid}"
            headers = bearer(a["token"])
            original = (await http.get(path, headers=headers)).json()["data"]
            assert original["turn"]["state"] == ("ended" if ended else "unknown")
            assert len(original["result_event_ids"]) == confirmed
            assert not original.get("works")
            url = "/client/v1/messages"
            for response in await asyncio.gather(
                *(http.post(url, json=payload, headers=headers) for _ in range(2))
            ):
                data = response.json()["data"]
                assert data["replay"] and data["event_id"] == event
            conflict = await http.post(url, headers=headers, json={**payload, "text": "different"})
            assert conflict.status_code == 409
            await cold.work_scheduler.drain_once()
            by_event = f"/client/v1/events/{event}/request"
            after = await http.get(by_event, headers=bearer(b["token"]))
            assert after.json()["data"] == original
            assert not model.requests
            evidence(
                f"cold-{enabled}-{cut}",
                **first,
                state=original["turn"]["state"],
                deliveries=original["deliveries"],
                recovered_calls=len(model.requests),
            )
    finally:
        await cold.work_scheduler.close()
        assert not await cold.lifecycle._close_entries(cold.lifecycle._entries)


if __name__ == "__main__":
    asyncio.run(producer(*json.load(sys.stdin)))
