"""X1. Contrast two clients' HTTP receipts and a third device's SDK query with the peer."""

import asyncio
import json
import os
import sys
from uuid import uuid4

import httpx
from tests.integration.test_phase2_client_receipts import evidence
from tests.unit.test_client_api import bearer

from yuki.client_sdk import Outbox, PersonalClient


async def test_joint_original_delivery(tmp_path):
    state = tmp_path / "state.json"
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "tests.support.desktop_reference_server",
        "--root",
        str(tmp_path),
        "--state-file",
        str(state),
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
    )
    try:
        async with asyncio.timeout(40):
            while not state.exists():
                assert proc.returncode is None
                await asyncio.sleep(0.05)
            url = json.loads(state.read_text())["base_url"]
            async with httpx.AsyncClient(base_url=url + "/", trust_env=False, timeout=15) as http:
                await _exercise(http, url, tmp_path)
    finally:
        if proc.returncode is None:
            proc.terminate()
        await asyncio.wait_for(proc.wait(), 15)


async def _exercise(http, url, root):
    async def post(path, **data):
        response = await http.post(path, json=data)
        assert response.is_success, response.text[-1000:]
        return response.json()

    async def pair():
        code = await post("__test/link-code")
        device = await post("client/v1/pair", code=code["code"], device_label="App")
        return device["data"]["token"]

    async def facts(ready):
        async with asyncio.timeout(15):
            while True:
                current = (await http.get("__test/delivery-facts")).raise_for_status().json()
                if ready(current):
                    return current
                await asyncio.sleep(0.1)

    await post("__test/delivery-scenario?boundary=joint")
    a, b, c = await pair(), await pair(), await pair()
    uid = str(uuid4())
    http.headers.update(bearer(a))
    message = {"request_id": uid, "text": "請傳送進度", "attachments": []}
    original = (await post("client/v1/messages", **message))["data"]
    status = await facts(lambda item: item["permission_id"])
    http.headers.update(bearer(b))
    path = f"client/v1/works/{status['work_id']}/native-requests/{status['permission_id']}/answer"
    await post(path, request_id=str(uuid4()), option_id="decline")
    await post(
        f"client/v1/works/{status['parent_id']}/inputs",
        request_id=str(uuid4()),
        text="請保留分段，按原順序傳送。",
    )
    await post("__test/delivery-continue")
    before = await facts(lambda item: "unknown" in item["parts"])
    assert before["joint"] == [
        "queued_before_return",
        "answered_once",
        "plugin_revoked",
        "received_original",
    ]
    sdk = PersonalClient(url, c, Outbox(root / "app.sqlite"))
    try:
        receipt = await sdk.receipt(original["event_id"])
        assert len(receipt["result_event_ids"]) == 2
        http.headers.update(bearer(a))
        assert (await post("client/v1/messages", **message))["data"]["replay"]
        await post("__test/delivery-confirm")
        after = await facts(lambda item: item["parts"] == ["succeeded"] * 4)
        assert len(after["calls"]) == 4
        assert len((await sdk.query(uid))["result_event_ids"]) == 4
        evidence("joint", before=before, after=after)
    finally:
        await sdk.close()
