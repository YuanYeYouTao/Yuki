"""Drive Yuki chat, a paired installer's HTTP requests and a Bot restart.

Failures to exercise before implementing the command:
* The public version check leaks an installation, or a group/member can operate another host.
* An empty directory invents an update path for an unmanaged installation.
* Asking for one item updates a sibling or a build the caller never selected.
* A command says "installed" before a host has claimed the request and returned a result.
* A restart, a lost claim reply or another status lookup causes a second installation.
* A bounced result cannot be read through the original person and request after restart.

Repeat with pytest tests/integration/test_yuki_update_chat_e2e.py. The evidence in
test-results/managed-update-chat.json contains public example versions and operation IDs only.
"""

import json
from pathlib import Path
from uuid import uuid4

import httpx
from fastapi import FastAPI
from tests.support.manage_scene import MEMBER, ManageScene

from yuki.client_api.http import attach_client_api

OUTPUT = Path(__file__).resolve().parents[2] / "test-results" / "managed-update-chat.json"


async def test_chat_update_and_reconcile_after_restart(database, tmp_path):
    async with ManageScene(database, tmp_path) as scene:
        (empty,) = await scene.say("哪些可以一键更新", ["update inventory"])
        assert empty["targets"] == []
        code = await scene.app.client_identity.issue_for_operator(
            scene.owner, str(uuid4()), str(uuid4())
        )
        device = await scene.app.client_identity.pair(code["code"], "Laptop")
        app = FastAPI()
        attach_client_api(app, lambda: scene.app.client_api)
        server = dict(
            id="bot",
            scope="deployment",
            label="Server",
            current="1.0",
            available="1.1",
            detail="Includes Manager",
            reference="build-b",
        )
        addon = dict(
            id="extra",
            scope="device",
            label="Extra",
            current="2.0",
            available="2.1",
            detail="Managed locally",
            reference="build-c",
        )
        targets = [server, addon]
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test/client/v1/",
            headers={"Authorization": "Bearer " + device["token"]},
        ) as host:

            async def post(action, **body):
                response = await host.post("updates/" + action, json=body)
                response.raise_for_status()
                return response.json()["data"]

            assert not (await post("sync", targets=targets))["pending"]
            (inventory,) = await scene.say("先看看我的电脑有哪些可以更新", ["update inventory"])
            options = {row["label"]: row for row in inventory["targets"]}
            assert set(options) == {"Server", "Extra"}
            token = options["Server"]["token"]
            (hidden,) = await scene.say("我的电脑呢", ["update inventory"], user=MEMBER)
            assert hidden["targets"] == []
            (refused,) = await scene.say("升级一下", [f"update apply {token}"], group=True)
            assert refused["error"] == "private_chat_required"
            assert not (await post("sync", targets=targets))["pending"]
            (answer,) = await scene.say("只升级我的服务器，别动其他的", [f"update apply {token}"])
            (operation,) = answer["operations"]
            assert operation["status"] == "pending"
            assert operation["label"] == "Server"
            op_id = operation["operation_id"]
            req_id = operation["request_id"]
            (pending,) = (await post("sync", targets=targets))["pending"]
            assert pending["target"]["reference"] == server["reference"]
            assert pending["operation_id"] == op_id
            assert (await post("claim", operation_id=op_id))["claimed"]
            await scene.close()
            await scene.start()
            assert not (await post("claim", operation_id=op_id))["claimed"]
            running = await scene.admin("update status " + req_id)
            assert op_id in running and "running" in running
            assert op_id not in await scene.admin("update status " + req_id, user=MEMBER)
            assert (
                await post(
                    "result", operation_id=op_id, status="succeeded", detail="Server 1.1 verified"
                )
            )["recorded"]
            (done,) = await scene.say("刚才更新好了吗", ["update status"])
            (result,) = done["operations"]
            assert result["operation_id"] == op_id
            assert result["status"] == "succeeded"
            assert result["detail"] == "Server 1.1 verified"
            assert not (await post("sync", targets=targets))["pending"]
            OUTPUT.parent.mkdir(parents=True, exist_ok=True)
            OUTPUT.write_text(
                json.dumps(
                    {
                        "checked_labels": sorted(options),
                        "request_id": req_id,
                        "operation_id": op_id,
                        "selected": operation["label"],
                        "initial": operation["status"],
                        "restart": "running",
                        "after": result["status"],
                        "verified": result["detail"],
                    },
                    indent=2,
                )
                + "\n"
            )
