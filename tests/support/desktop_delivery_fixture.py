"""A recording QQ peer for the two-Electron restart scenario. Only the peer is simulated."""

import asyncio
import json
import os

from fastapi import Request
from sqlalchemy import func, select
from tests.support.desktop_reference_server import seed_qq_entry

from yuki.gateway.social import TransportEffectError, TransportReceipt
from yuki.identity.canonical_repository import find_presence
from yuki.persistence.models import ChatEventModel
from yuki.social.db_models import SocialOperationModel
from yuki.social.repository import delivery_facts_many


class DeliveryPeer:
    self_id = "8000"

    def __init__(self, fixture):
        self.fixture = fixture
        self.runtime = fixture.runtime
        self.path = fixture.root / "delivery-peer.json"
        self.calls = []
        self.event = None
        self.joint = None

    async def call_api(self, action, **params):
        if action == "set_input_status":
            return {}
        assert action == "send_private_msg", action
        self.calls.append(
            "".join(part["data"]["text"] for part in params["message"] if part["type"] == "text")
        )
        if self.event is None:
            self.event = self.fixture.work_scenario["event_id"]
        await asyncio.to_thread(
            self.path.write_text, json.dumps({"event": self.event, "calls": self.calls})
        )
        if port := os.environ.get("YUKI_TEST_PEER_PORT"):
            reader, writer = await asyncio.open_connection("127.0.0.1", int(port))
            try:
                writer.write((json.dumps(self.calls[-1]) + "\n").encode())
                await writer.drain()
                return {"message_id": int(await reader.readline())}
            finally:
                writer.close()
                await writer.wait_closed()
        if len(self.calls) == 3:
            raise TransportEffectError("response_lost", uncertain=True)
        return {"message_id": 1000 + len(self.calls)}

    async def attach(self, app):
        runtime = self.runtime
        if await asyncio.to_thread(self.path.exists):
            state = json.loads(await asyncio.to_thread(self.path.read_text))
            self.calls, self.event = state["calls"], state["event"]
            async with runtime.database.read_session() as reader:
                presence = await find_presence(reader, self.self_id)
            runtime.gateway_registry.connect(self, provider_id="snowluma", presence_id=presence.id)
            await runtime.social_service.receipts.recover_interrupted()
            await runtime.social_service.resume_deliveries()

        @app.post("/__test/delivery-scenario")
        async def setup(request: Request, boundary: str):
            assert boundary in {"unknown", "joint"}
            entry = await seed_qq_entry(runtime, self.fixture.person, self)
            async with runtime.database.read_session() as reader:
                last = await reader.scalar(select(func.max(ChatEventModel.id)))
            self.fixture.work_scenario = {
                "after_event_id": last,
                "event_id": None,
                "work_id": None,
                "script": [
                    ("manage_task", {"action": "start", "goal": "原請求跨裝置接續"}),
                    (
                        "send",
                        {
                            "target": {"conversation_id": entry["conversation_id"]},
                            "text": "第一段\n第二段\n第三段\n第四段",
                        },
                    ),
                    ("wait", {"for": [{"message": True}]}),
                ],
            }
            if boundary == "joint":
                from uuid import uuid4

                from tests.support.desktop_joint_fixture import JointDelivery

                code = await runtime.client_identity.issue_for_operator(
                    self.fixture.person, str(uuid4()), str(uuid4())
                )
                base = f"http://127.0.0.1:{request.scope['server'][1]}{request.scope['root_path']}"
                self.joint = JointDelivery(self.fixture)
                await self.joint.start(base, code["code"], entry)
            return {"target": entry["conversation_id"]}

        @app.post("/__test/delivery-continue")
        async def resume():
            await self.joint.resume()
            return {"continued": True}

        async def parts():
            async with runtime.database.read_session() as reader:
                op = SocialOperationModel
                identity = await reader.scalar(
                    select(op.id).where(op.action == "send_message_sequence", op.planned_parts == 4)
                )
                if identity is None:
                    return []
                facts = await delivery_facts_many(reader, [identity])
                return facts[identity]["parts"]

        @app.get("/__test/delivery-facts")
        async def facts():
            if self.joint and self.joint.observer.done():
                self.joint.observer.result()
            layout = await parts()
            return {
                "operations": [p.get("operation_id") for p in layout],
                "web": self.joint.web if self.joint else [],
                "joint": self.joint.timeline if self.joint else [],
                "parent_id": self.joint.parent if self.joint else None,
                "permission_id": self.joint.permission if self.joint else None,
                "work_id": self.joint.delegation if self.joint and self.joint.permission else None,
                "calls": self.calls,
                "event_id": self.event,
                "parts": [p["status"] for p in layout],
            }

        @app.post("/__test/delivery-confirm")
        async def confirm():
            third = (await parts())[2]
            assert self.calls[2] == "第三段"
            await runtime.social_service.settle_delivery(
                third["operation_id"], TransportReceipt("1003")
            )
            return await facts()
