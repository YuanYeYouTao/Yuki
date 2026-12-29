"""X11. One real backend, two devices and SDK. Only the model and transport are fake.

Failure cases: an executing *earlier* send also reads as unknown, therefore it
cannot prove part 3 reached the peer. Crash after the peer accepts part 3, with
parts 1/2 confirmed, and again after settling the original operation. Never
recreate the input, approvals or accounts. Record calls outside the dying server.
"""

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from tests.unit.test_client_api import bearer

from yuki.client_sdk import Outbox, PersonalClient


@asynccontextmanager
async def _backend(root, port):
    state = root / "state.json"
    previous = state.stat().st_mtime_ns if state.exists() else None
    original_port = urlsplit(json.loads(state.read_text())["base_url"]).port if previous else 0
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "tests.support.desktop_reference_server",
        "--root",
        str(root),
        "--port",
        str(original_port),
        "--state-file",
        str(state),
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join(sys.path),
            "YUKI_TEST_PEER_PORT": str(port),
        },
    )
    try:
        while not state.exists() or state.stat().st_mtime_ns == previous:
            assert proc.returncode is None
            await asyncio.sleep(0.05)
        url = json.loads(state.read_text())["base_url"]
        async with httpx.AsyncClient(base_url=url + "/", trust_env=False, timeout=15) as http:
            yield http, url
    finally:
        if proc.returncode is None:
            proc.kill()
        await asyncio.wait_for(proc.wait(), 15)


async def _post(http, path, **data):
    response = await http.post(path, json=data)
    assert response.is_success, response.text[-1000:]
    return response.json()


async def _pair(http):
    code = await _post(http, "__test/link-code")
    device = await _post(http, "client/v1/pair", code=code["code"], device_label="App")
    return device["data"]["token"]


async def _facts(http, ready):
    async with asyncio.timeout(15):
        while True:
            current = (await http.get("__test/delivery-facts")).raise_for_status().json()
            if ready(current):
                return current
            await asyncio.sleep(0.05)


def _evidence(data):
    folder = Path("test-results/phase3/joint")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "joint.json").write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


async def test_joint_original_delivery(tmp_path):
    calls = []
    received = asyncio.Event()
    started = perf_counter()

    async def platform(reader, writer):
        try:
            part = json.loads(await reader.readline())
            calls.append({"text": part, "seconds": perf_counter() - started})
            if len(calls) == 3:
                received.set()
                # The server is killed with the response still in flight.
                await reader.read()
            else:
                writer.write(f"{1000 + len(calls)}\n".encode())
                await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(platform, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server, asyncio.timeout(65):
        async with _backend(tmp_path, port) as (http, url):
            await _post(http, "__test/delivery-scenario?boundary=joint")
            a, b, c = await _pair(http), await _pair(http), await _pair(http)
            message = {"request_id": str(uuid4()), "text": "請傳送進度", "attachments": []}
            http.headers.update(bearer(a))
            original = (await _post(http, "client/v1/messages", **message))["data"]
            status = await _facts(http, lambda item: item["permission_id"])
            http.headers.update(bearer(b))
            path = (
                f"client/v1/works/{status['work_id']}/native-requests/"
                f"{status['permission_id']}/answer"
            )
            await _post(http, path, request_id=str(uuid4()), option_id="decline")
            await _post(
                http,
                f"client/v1/works/{status['parent_id']}/inputs",
                request_id=str(uuid4()),
                text="請保留分段，按原順序傳送。",
            )
            await _post(http, "__test/delivery-continue")
            await received.wait()
            partial = ["succeeded", "succeeded", "unknown", "not_sent"]
            before = await _facts(http, lambda item: item["parts"] == partial)
            assert before["event_id"] == original["event_id"]
            assert before["web"] == ["search", "fetch", "evidence_seen"]
            assert before["joint"] == [
                "queued_before_return",
                "answered_once",
                "plugin_revoked",
                "received_original",
            ]
            sdk = PersonalClient(url, c, Outbox(tmp_path / "app-2.sqlite"))
            try:
                receipt = await sdk.receipt(original["event_id"])
                first = receipt["result_event_ids"]
                assert len(first) == 2
            finally:
                await sdk.close()
        async with _backend(tmp_path, port) as (http, url):
            restart = await _facts(http, lambda item: item["parts"] == partial)
            assert len(calls) == 3
            http.headers.update(bearer(a))
            assert (await _post(http, "client/v1/messages", **message))["data"]["replay"]
            await _post(http, "__test/delivery-confirm")
            complete = ["succeeded"] * 4
            after = await _facts(http, lambda item: item["parts"] == complete)
            assert len(calls) == 4
        async with _backend(tmp_path, port) as (http, url):
            final = await _facts(http, lambda item: item["parts"] == complete)
            assert final["operations"] == after["operations"]
            assert before["operations"][:3] == restart["operations"][:3] == after["operations"][:3]
            devices = []
            for index, token in enumerate((a, b, c)):
                sdk = PersonalClient(url, token, Outbox(tmp_path / f"app-{index}.sqlite"))
                try:
                    view = (
                        await sdk.query(message["request_id"])
                        if token == a
                        else await sdk.receipt(original["event_id"])
                    )
                    devices.append(view["result_event_ids"])
                finally:
                    await sdk.close()
            assert devices[0] == devices[1] == devices[2]
            assert len(set(devices[0])) == 4 and devices[0][:2] == first
            assert [row["text"] for row in calls] == ["第一段", "第二段", "第三段", "第四段"]
            _evidence(
                dict(
                    before=before,
                    restart=restart,
                    after=after,
                    final=final,
                    calls=calls,
                    visible=devices,
                    seconds=perf_counter() - started,
                )
            )
