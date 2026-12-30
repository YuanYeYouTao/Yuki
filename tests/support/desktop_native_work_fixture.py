"""Opt-in Main model script; native transport, Work and receipts remain real."""

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
from fastapi import Request
from sqlalchemy import select

from yuki.client_api.agent_target import AgentTarget, stored_target, tool_arguments
from yuki.domain.messages import ChatResponse, FunctionCallOutput, ToolCall, ToolFunction
from yuki.external_agents.db_models import AgentEventModel, AgentOperationModel
from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_repository import TERMINAL
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.sandbox.db_models import SandboxTaskRunModel
from yuki.social.db_models import SocialOperationModel


def call(name, arguments):
    return ChatResponse(
        content="",
        latency_seconds=0,
        tool_calls=(ToolCall(str(uuid4()), ToolFunction(name, json.dumps(arguments))),),
    )


def target_call(target, record=None, **extra):
    """The App's rendered selection, called as the one subtask tool it names."""
    arguments = tool_arguments(target, record)
    return call(arguments.pop("tool"), {**arguments, **extra})


async def _post(client, path, **args):
    response = await client.post(path, json=args)
    return response.raise_for_status().json()


async def _pair_client(client, code):
    paired = await _post(client, "client/v1/pair", code=code, device_label="Fixture control")
    client.headers["Authorization"] = "Bearer " + paired["data"]["token"]


async def pair_native_peer(base: str, code: str):
    """Pair the native protocol peer with a disposable App code for this test owner."""
    from tests.integration.test_external_agent_bridge import NativeComputer

    async with httpx.AsyncClient(base_url=base + "/", trust_env=False) as client:
        await _pair_client(client, code)
        grant = await _post(
            client, "client/v1/link-codes", request_id=str(uuid4()), purpose="connector"
        )
        device = await _post(
            client, "agents/v1/pair", code=grant["data"]["code"], device_label="Test peer"
        )
        peer = await NativeComputer(
            SimpleNamespace(
                websocket_url=base.replace("http:", "ws:") + "/agents/v1/connect",
                ssl=None,
                device=device,
            )
        ).start()
        catalog = (await client.get("agents/v1/devices")).raise_for_status().json()
        instance = next(
            row for row in catalog["instances"] if row["device_id"] == device["device_id"]
        )
        return peer, instance["id"], device["device_id"]


async def request_permission(peer, operation_id: str, *, dynamic: bool = False) -> None:
    """Only the native request is scripted. The server records its own permission ID."""
    await peer.event(
        operation_id,
        "permission",
        {
            "native_request_id": "test-native-callback",
            "native_method": "item/permissions/requestApproval"
            if dynamic
            else "item/commandExecution/requestApproval",
            "native_request": {
                "cwd": "/isolated/native-project",
                **(
                    {"permissions": {"network": {"enabled": True}}}
                    if dynamic
                    else {"command": "isolated-probe", "availableDecisions": ["accept", "decline"]}
                ),
            },
        },
    )


class DesktopNativeWorkScenario:
    """Choose tools from the original App input and wait for its actual delegation."""

    def __init__(self, container):
        self.container = container
        self.marker = None
        self.event_id = None
        self.work_id = None
        self.delegation_id = None
        self.operation_id = None
        self.finish_phase = 0
        self.get_tasks_call_id = None
        self.responded = set()
        self.prompt_ready = asyncio.Event()
        self.peer = None
        self.shared_target = None

    async def respond(self, request):
        control = current_work_control.get()
        if self.marker is None or control is None:
            return None
        async with self.container.database.read_session() as reader:
            original = await reader.get(ChatEventModel, control.source.trigger_event_id)
            if original is None:
                return None
            # A reply can join the running Work before its accepted wait settles.
            # Its activation source remains the original prompt; use only inputs
            # already admitted to this actual model session, never newer history.
            if (
                self.operation_id is not None
                and control.current is not None
                and control.current["id"] == self.work_id
                and control.session is not None
            ):
                admitted = await reader.scalars(
                    select(ChatEventModel)
                    .join(inputs, inputs.c.event_id == ChatEventModel.id)
                    .where(
                        inputs.c.id.in_(control.session.input_ids),
                        inputs.c.work_id == self.work_id,
                        inputs.c.kind == "message",
                        inputs.c.state.in_(("staged", "consumed")),
                    )
                    .order_by(inputs.c.id)
                )
                for event in admitted:
                    target = stored_target(json.loads(event.segments_json))
                    if (
                        event.id not in self.responded
                        and target is not None
                        and target.intent == "respond"
                        and target.operation_id == self.operation_id
                    ):
                        original = event
                        break
            segments = json.loads(original.segments_json)
            target = stored_target(segments) or self.shared_target
            if target is None:
                return None
            text = segments[0]["data"]["text"]
            operation = (
                await reader.get(AgentOperationModel, self.operation_id)
                if self.operation_id is not None
                else None
            )
            if target.intent == "respond" and target.operation_id == self.operation_id:
                if original.id not in self.responded:
                    self.responded.add(original.id)
                    return target_call(target, self.delegation_id, text=text)
                if control.current is None:
                    return ChatResponse(content="原問題回覆已提交。", latency_seconds=0)
            elif self.marker not in text or target.intent != "prompt":
                return None
            else:
                if self.event_id is None:
                    self.event_id = original.id
                assert original.id == self.event_id
                if control.current is None:
                    return call("manage_task", {"action": "start", "goal": self.marker})
                self.work_id = control.current["id"]
                self.delegation_id = await reader.scalar(
                    select(work.c.id).where(work.c.parent_work_id == self.work_id)
                )
                if self.delegation_id is None:
                    return target_call(target, goal=text)
                operation = (
                    await reader.scalars(
                        select(AgentOperationModel).where(
                            AgentOperationModel.work_id == self.delegation_id,
                            AgentOperationModel.action == "prompt",
                        )
                    )
                ).one()
                self.operation_id = operation.id
                self.prompt_ready.set()
            assert operation is not None and operation.run_id is not None
            task = await reader.get(SandboxTaskRunModel, operation.id)
            assert task is not None
            record = await reader.scalar(
                select(work.c.state).where(work.c.id == self.delegation_id)
            )
            if record not in TERMINAL:
                return call("wait", {"for": [{"run": self.delegation_id}]})
            assert task.status == "completed"
            completion = json.loads(task.completion_json)
        self.finish_phase += 1
        if self.finish_phase == 1:
            query = call("get_tasks", {"id": self.delegation_id})
            self.get_tasks_call_id = query.tool_calls[0].id
            return query
        if self.finish_phase == 2:
            # Work inputs can follow the receipt. Only this lookup proves the result was read.
            assert any(
                message.role == "tool"
                and message.tool_call_id == self.get_tasks_call_id
                and operation.id in (message.content or "")
                for message in reversed(request.messages)
            ) or any(
                isinstance(item, FunctionCallOutput)
                and item.call_id == self.get_tasks_call_id
                and operation.id in item.output
                for item in request.continuation_items
            )
            return call(
                "send",
                {
                    "text": json.dumps(
                        {
                            "status": completion["status"],
                            "text": completion.get("text"),
                            "operation_id": operation.id,
                        }
                    )
                },
            )
        if self.finish_phase == 3:
            return call("manage_task", {"action": "finish", "result": completion["status"]})
        return ChatResponse(content="原生任務回執已結算。", latency_seconds=0)

    def attach(self, app):
        @app.post("/__test/native-scenario")
        async def setup(body: dict[str, str]):
            self.marker = body["marker"]
            return {"marker": self.marker}

        @app.post("/__test/native-permission")
        async def permission(request: Request, body: dict[str, str]):
            """Attach a protocol peer and ask for a choice on an actual running delegation."""
            base = f"http://127.0.0.1:{request.scope['server'][1]}{request.scope['root_path']}"
            self.peer, instance_id, device_id = await pair_native_peer(base, body["code"])
            async with httpx.AsyncClient(base_url=base + "/", trust_env=False) as client:
                code = await _post(client, "__test/link-code")
                await _pair_client(client, code["code"])
                self.marker = "核對原生請求"
                if "guest" in body:
                    grant = await _post(
                        client,
                        "client/v1/agent-shares",
                        request_id=str(uuid4()),
                        instance_id=instance_id,
                        grantee_person_id=body["grantee"],
                        label="Reviewer",
                    )
                    # The guest's Main chooses the published grant.
                    # The guest never authenticates as the owner of the local device.
                    self.shared_target = AgentTarget(
                        intent="prompt", instance_id=grant["data"]["id"]
                    )
                    del client.headers["Authorization"]
                    await _pair_client(client, body["guest"])
                    target = {}
                else:
                    target = {
                        "agent_target": {
                            "intent": "prompt",
                            "device_id": device_id,
                            "instance_id": instance_id,
                            "cwd": "/isolated/native-project",
                        }
                    }
                await _post(
                    client,
                    "client/v1/messages",
                    request_id=str(uuid4()),
                    text=self.marker,
                    **target,
                )
                await asyncio.wait_for(self.prompt_ready.wait(), 15)
                await request_permission(self.peer, self.operation_id, dynamic="guest" in body)
            async with self.container.database.read_session() as reader:
                identity = await reader.scalar(
                    select(AgentEventModel.id).where(
                        AgentEventModel.operation_id == self.operation_id,
                        AgentEventModel.kind == "permission",
                    )
                )
                return {"work_id": self.delegation_id, "permission_id": str(identity)}

        @app.post("/__test/native-disconnect")
        async def disconnect(body: dict[str, str]):
            connection = self.container.external_agents.connections.get(body["device_id"])
            await connection.socket.close(code=1012, reason="isolated_native_acceptance")
            return {"device_id": connection.device_id, "connection_id": connection.id}

        @app.get("/__test/native-facts")
        async def facts():
            async with self.container.database.read_session() as reader:
                rows = (
                    (
                        await reader.scalars(
                            select(AgentOperationModel).where(
                                AgentOperationModel.work_id == self.delegation_id
                            )
                        )
                    ).all()
                    if self.delegation_id
                    else []
                )
                delegation = (
                    (
                        (await reader.execute(select(work).where(work.c.id == self.delegation_id)))
                        .mappings()
                        .one()
                    )
                    if self.delegation_id
                    else None
                )
                current = (
                    (
                        (await reader.execute(select(work).where(work.c.id == self.work_id)))
                        .mappings()
                        .one_or_none()
                    )
                    if self.work_id
                    else None
                )
                mailbox = (
                    (
                        await reader.execute(
                            select(inputs)
                            .where(inputs.c.work_id == self.work_id)
                            .order_by(inputs.c.id)
                        )
                    )
                    .mappings()
                    .all()
                    if self.work_id
                    else []
                )
                operations = []
                events = []
                deliveries = []
                for row in rows:
                    task = await reader.get(SandboxTaskRunModel, row.id) if row.run_id else None
                    operations.append(
                        {
                            "id": row.id,
                            "action": row.action,
                            "actor_person_id": row.actor_person_id,
                            "work_id": row.work_id,
                            "run_id": row.run_id,
                            "session_id": row.session_id,
                            "execution_id": row.native_execution_id,
                            "command": json.loads(row.command_json),
                            "result": json.loads(row.result_json) if row.result_json else None,
                            "task_status": task.status if task else None,
                            "completion": json.loads(task.completion_json)
                            if task and task.completion_json
                            else None,
                        }
                    )
                    events.extend(
                        {
                            "event_id": item.event_id,
                            "operation_id": item.operation_id,
                            "kind": item.kind,
                            "payload": json.loads(item.payload_json),
                        }
                        for item in await reader.scalars(
                            select(AgentEventModel)
                            .where(AgentEventModel.operation_id == row.id)
                            .order_by(AgentEventModel.id)
                        )
                    )
                if current is not None and self.operation_id is not None:
                    for receipt, event in await reader.execute(
                        select(SocialOperationModel, ChatEventModel)
                        .join(ChatEventModel, ChatEventModel.id == SocialOperationModel.event_id)
                        .where(
                            ChatEventModel.canonical_conversation_id == current["conversation_id"],
                            ChatEventModel.direction == "outbound",
                            ChatEventModel.content.contains(self.operation_id),
                        )
                    ):
                        deliveries.append(
                            {
                                "operation_id": receipt.id,
                                "status": receipt.status,
                                "source_conversation_id": receipt.source_conversation_id,
                                "original_event_id": receipt.original_event_id,
                                "original_conversation_id": receipt.original_conversation_id,
                                "event_id": event.id,
                                "content": event.content,
                                "author_kind": event.author_kind,
                                "direction": event.direction,
                                "conversation_id": event.canonical_conversation_id,
                            }
                        )
            return {
                "event_id": self.event_id,
                "work": dict(current) if current else None,
                "delegation": dict(delegation) if delegation else None,
                "operations": operations,
                "native_responses": [
                    row["arguments"]["response"]
                    for row in self.peer.commands
                    if row["action"] == "respond"
                ]
                if self.peer
                else [],
                "events": events,
                "deliveries": deliveries,
                "inputs": [dict(row) for row in mailbox],
                "connections": [
                    {"device_id": row.device_id, "connection_id": row.id}
                    for row in self.container.external_agents.connections.active()
                ],
            }
