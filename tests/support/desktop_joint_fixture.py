"""X1. A real queued worker and a connector share the App request, alongside a QQ wait."""

import asyncio
import json
import time

import httpx
from sqlalchemy import select
from tests.support.desktop_native_work_fixture import call, pair_native_peer, request_permission
from tests.support.notification_fixture import BRANCH, PLUGIN, install

from yuki.domain.messages import ChatResponse
from yuki.external_agents.db_models import AgentEventModel, AgentOperationModel
from yuki.identity.canonical_repository import find_presence
from yuki.persistence.models import ChatEventModel
from yuki.runtime.subagent_schema import children
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_control import WorkControl
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_source import MessageWorkSource
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.web.deepseek import DeepSeekWebSearchProvider
from yuki.web.tavily import TavilyWebSearchProvider
from yuki_plugin_sdk.models import NotificationTarget

PAGE = "https://example.org/progress"
BODY = "joint-evidence-in-original-runner"


class JointDelivery:
    def __init__(self, fixture):
        self.fixture = fixture
        self.runtime = fixture.runtime
        self.db = self.runtime.database
        self.timeline = []
        self.permission = None
        self.worker = None
        self.parent = None
        self.original = fixture.respond
        self.web = []

    def _transport(self, request):
        # A hot replacement between the two tools must leave the in-flight
        # Runner on its original provider. Both endpoints are entirely local.
        if request.url.host == "api.tavily.com":
            self.web.append("unexpected_new_backend")
            return httpx.Response(400)
        if request.url.path == "/v1/tools/search":
            self.web.append("search")
            self.runtime.web_provider.activate(
                TavilyWebSearchProvider(
                    api_key="fixture",
                    client=httpx.AsyncClient(
                        base_url=TavilyWebSearchProvider.base_url,
                        transport=httpx.MockTransport(self._transport),
                    ),
                )
            )
            return httpx.Response(
                200, json={"results": [{"url": PAGE, "title": "Progress", "snippet": "read page"}]}
            )
        assert request.url.path == "/v1/tools/fetch" and json.loads(request.content) == {
            "url": PAGE
        }
        self.web.append("fetch")
        return httpx.Response(200, json={"title": "Progress", "content": BODY})

    async def start(self, base, code, entry):
        self.peer, instance, _ = await pair_native_peer(base, code)
        await self.independent_wait(entry)
        script = self.fixture.work_scenario["script"]
        self.runtime.web_provider.activate(
            DeepSeekWebSearchProvider(
                api_key="fixture",
                client=httpx.AsyncClient(
                    base_url=DeepSeekWebSearchProvider.base_url,
                    transport=httpx.MockTransport(self._transport),
                ),
            )
        )
        script[1:1] = [
            ("web_search", {"query": "progress"}),
            ("read_webpage", {"url": PAGE}),
            ("start_subtask", {"goal": "核對本機進度"}),
            (
                "start_subtask",
                {
                    "goal": "核對原生進度",
                    "executor": {"agent": instance},
                    "cwd": "/isolated/native-project",
                },
            ),
            ("manage_task", {"action": "finish", "result": "已分派"}),
        ]
        self.fixture.respond = self.respond
        self.observer = asyncio.create_task(self.ask_once())

    async def ask_once(self):
        async with asyncio.timeout(65):
            while not self.parent:
                await self.ready()
                if not self.parent:
                    await asyncio.sleep(0.05)

    async def independent_wait(self, entry):
        repo = self.plugin = await install(self.db)
        works = self.works = WorkRepository(self.db)
        async with self.db.read_session() as reader:
            event = await reader.get(ChatEventModel, entry["event_id"])
            presence = await find_presence(reader, "8000")
        self.target = NotificationTarget(
            target_type="private",
            target_id=self.fixture.person,
            conversation_id=entry["conversation_id"],
        )
        await repo.grant_target(
            plugin_id=PLUGIN,
            target=self.target,
            bot_user_id="8000",
            created_by_user_id=self.fixture.person,
            presence_id=presence.id,
        )
        lease = await works.acquire(entry["conversation_id"], 1)
        assert lease

        async def validate():
            assert await works.valid(lease)

        control = WorkControl(
            works,
            lease,
            "independent",
            MessageWorkSource.of(event, generation=1, is_superuser=True),
            validate,
            deployment=self.runtime.chat.work_deployment,
        )
        try:
            await control.execute(
                "manage_task", {"action": "start", "goal": "核對定時結果"}, "start"
            )
            self.other = control.current["id"]
            result = await control.tool_outcome(
                "wait", {"for": [BRANCH, {"seconds": 3600}]}, "both"
            )
            assert result.ok, result
            await control.settle(pending_inputs=False)
        finally:
            await works.release(lease)

    async def respond(self, request):
        control = current_work_control.get()
        current = control.current["id"] if control and control.current else None
        if current and current in {self.other, self.worker}:
            if control.ending:
                return ChatResponse("完成。", 0)
            return call("manage_task", {"action": "finish", "result": "核對完成"})
        scenario = self.fixture.work_scenario
        if current and current == scenario["work_id"] and scenario["script"]:
            if scenario["script"][0][0] == "start_subtask" and BODY in str(request.messages):
                if "evidence_seen" not in self.web:
                    self.web.append("evidence_seen")
            if scenario["script"][0][0] == "send":
                if not self.worker:
                    return ChatResponse("已分派。", 0)
                async with self.db.read_session() as reader:
                    cards = await reader.scalars(
                        select(inputs.c.payload_json).where(
                            inputs.c.work_id == current,
                            inputs.c.source_key.startswith(f"worker-result:{self.worker}:"),
                        )
                    )
                    shown = "\n".join(str(m.content or "") for m in request.messages)
                    if not any(json.loads(card)["text"] in shown for card in cards):
                        return call("wait", {"for": [{"run": self.worker}]})
                self.timeline.append("received_original")
        return await self.original(request)

    async def ready(self):
        parent = self.fixture.work_scenario["work_id"]
        if not parent or self.parent:
            return
        async with self.db.read_session() as reader:
            parent_row = await reader.execute(select(work.c.reason).where(work.c.id == parent))
            if parent_row.scalar() != "work_owned_execution_pending":
                return
            self.worker = await reader.scalar(
                select(children.c.work_id)
                .join(work, children.c.work_id == work.c.id)
                .where(
                    work.c.parent_work_id == parent,
                    children.c.executor_json.is_(None),
                    children.c.owner.is_(None),
                )
            )
            operation = await reader.scalar(
                select(AgentOperationModel)
                .join(work, AgentOperationModel.work_id == work.c.id)
                .where(work.c.parent_work_id == parent, AgentOperationModel.action == "prompt")
            )
        assert self.worker and operation
        self.parent, self.operation = parent, operation.id
        self.timeline.append("queued_before_return")
        await request_permission(self.peer, operation.id)
        async with self.db.read_session() as reader:
            permission = await reader.scalar(
                select(AgentEventModel.id).where(
                    AgentEventModel.operation_id == operation.id,
                    AgentEventModel.kind == "permission",
                )
            )
            assert permission
            self.permission = str(permission)
            self.delegation = operation.work_id

    async def resume(self):
        async with asyncio.timeout(10):
            while True:
                ack = await self.peer.receipt_acks.get()
                receipt = self.peer.receipts[ack]
                if receipt["payload"]["result"].get("response_submitted"):
                    break
        assert len([c for c in self.peer.commands if c["action"] == "respond"]) == 1
        self.timeline.append("answered_once")
        assert await self.plugin.revoke_target(plugin_id=PLUGIN, target=self.target)
        wr = WorkWaitRepository(self.works)
        assert (await wr.describe(self.other))["status"] == "active"
        await wr.deliver_due(now=time.time() + 7200)
        async with self.db.read_session() as reader:
            signal = await reader.scalar(
                select(inputs.c.payload_json).where(
                    inputs.c.work_id == self.other, inputs.c.source_key.startswith("wait:")
                )
            )
            assert (
                json.loads(json.loads(signal)["text"])["conditions"][-1]["matched"]["kind"]
                == "time_due"
            )
        self.timeline.append("plugin_revoked")
        await self.runtime.subagent_execution.run(self.worker)
        completed = await self.peer.event(
            self.operation, "completed", {"status": "completed", "text": "外部核對完成"}
        )
        await self.peer.event(
            self.operation, "completed", completed["payload"], event_id=completed["event_id"]
        )
        await self.peer.close()
