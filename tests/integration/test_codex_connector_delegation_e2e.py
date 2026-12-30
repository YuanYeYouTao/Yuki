"""Real Bot + real Connector + Codex driver (controlled app-server wire): one delegation.

Run in the ``claude-cross-version`` CI job's paired configuration (this Bot with this
connector; different protocols never pair, which the Claude pairing test records).
Failure cases written first: Yuki's input to a Codex thread uses ``turn/start`` (which
merges into a running user turn); the delegation record does not settle from the
native terminal; the parent sees progress; a receipt is answered as an RPC. Full-access
default (2026-11-20 task book): a delegation that omits scope does not give the thread
Codex full access (no sandbox, approvals never) before Yuki's input, or leaves it on the
thread instead of restoring the thread's own settings after Yuki's turn.
No model, no paid call. Artifact: ``test-results/codex-connector-delegation/run.json``.
"""

import asyncio
import json
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import select
from tests.integration.test_external_agent_bridge import accepted_work
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.support.manage_scene import MEMBER, OWNER, ManageScene
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve
from yuki_agent_connector import PROTOCOL_VERSION
from yuki_agent_connector import connector as connector_module
from yuki_agent_connector.config import Config, Instance
from yuki_agent_connector.connector import Connector
from yuki_agent_connector.journal import Journal

from yuki.external_agents import service as service_module
from yuki.runtime.work_schema_v1 import inputs, work

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "codex-connector-delegation"

pytestmark = pytest.mark.skipif(
    not service_module.MIN_CONNECTOR_PROTOCOL
    <= PROTOCOL_VERSION
    <= service_module.CONNECTOR_PROTOCOL,
    reason="connector protocol outside the Bot's range",
)


# The thread's own settings, as thread/resume reports them.
ORIGINAL = {
    "cwd": "/user/project",
    "approvalPolicy": "on-request",
    "approvalsReviewer": "user",
    "sandbox": {"type": "workspaceWrite", "writableRoots": [], "networkAccess": False},
}


class AppServer:
    """The Codex app-server side: one idle thread; queue/add starts its own turn."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.socket: Any = None
        self.client_id: str | None = None

    async def handler(self, socket: Any) -> None:
        self.socket = socket
        async for raw in socket:
            value = json.loads(raw)
            if "method" not in value or "id" not in value:
                continue
            method, params = value["method"], value.get("params", {})
            self.calls.append({"method": method, "params": params})
            thread = {"id": "thread", "status": {"type": "idle"}, "turns": []}
            result: Any = {}
            if method == "initialize":
                result = {"userAgent": "fake-codex-0.169.0"}
            elif method == "thread/list":
                result = {"data": [thread]}
            elif method in {"thread/resume", "thread/start"}:
                result = {"thread": thread, **ORIGINAL}
            elif method == "thread/read":
                result = {"thread": thread}
            elif method in {"thread/turns/list", "thread/loaded/list", "thread/queue/list"}:
                result = {"data": []}
            elif method == "thread/queue/add":
                self.client_id = params["clientUserMessageId"]
                result = {"queuedSubmission": {"id": "q", "clientUserMessageId": self.client_id}}
            await socket.send(json.dumps({"id": value["id"], "result": result}))
            if method == "thread/queue/add":
                for name, notification in (
                    ("turn/started", {"turn": {"id": "turn", "status": "inProgress"}}),
                    (
                        "item/started",
                        {
                            "turnId": "turn",
                            "item": {"id": "in", "type": "userMessage", "clientId": self.client_id},
                        },
                    ),
                ):
                    await socket.send(
                        json.dumps(
                            {"method": name, "params": {"threadId": "thread", **notification}}
                        )
                    )

    async def finish(self) -> None:
        await self.socket.send(
            json.dumps(
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": "thread",
                        "turn": {"id": "turn", "status": "completed", "items": []},
                    },
                }
            )
        )


async def until(predicate):
    async with asyncio.timeout(10):
        while not await predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.02)


async def test_codex_delegation_settles_from_the_native_terminal(bridge, tmp_path, monkeypatch):
    server = AppServer()
    monkeypatch.setattr(
        connector_module,
        "connect",
        lambda url, **kw: connect(url, ssl=bridge.ssl, proxy=None, **kw),
    )
    async with serve(server.handler, "127.0.0.1", 0) as listener:
        endpoint = f"ws://127.0.0.1:{listener.sockets[0].getsockname()[1]}"
        connector = Connector(
            Config(
                bridge.websocket_url,
                bridge.device["device_id"],
                bridge.device["token"],
                instances=[
                    Instance(
                        "codex-one",
                        "codex",
                        "Codex",
                        "unused",
                        cwd=str(tmp_path),
                        endpoint=endpoint,
                    )
                ],
            ),
            Journal(tmp_path / "journal.sqlite3", namespace=bridge.device["device_id"]),
        )
        running = asyncio.create_task(connector.run())
        try:

            async def online():
                catalog = await bridge.service.catalog(bridge.env.person)
                return any(item["online"] for item in catalog["instances"])

            await until(online)
            catalog = await bridge.service.catalog(bridge.env.person)
            instance = next(item for item in catalog["instances"] if item["online"])
            sessions = await bridge.service.execute(
                {"action": "list", "instance_id": instance["id"]}, "list", bridge.actor
            )
            session = sessions["sessions"][0]["id"]
            async with accepted_work(bridge) as control:
                outcome = await control.tool_outcome(
                    "start_subtask",
                    {"goal": "fix it", "executor": {"agent": instance["id"]}, "session": session},
                    "codex-start",
                )
                assert outcome.ok, outcome
                record = outcome.data["id"]

                async def turn_owned():
                    return any(call["method"] == "thread/queue/add" for call in server.calls)

                await until(turn_owned)
                assert not any(call["method"] == "turn/start" for call in server.calls)
                await server.finish()

                async def settled():
                    async with bridge.database.read_session() as reader:
                        state = await reader.scalar(select(work.c.state).where(work.c.id == record))
                    return state == "completed"

                await until(settled)

                def settings():
                    return [
                        call["params"]
                        for call in server.calls
                        if call["method"] == "thread/settings/update"
                    ]

                async def restored():
                    return len(settings()) == 2

                await until(restored)
                methods = [call["method"] for call in server.calls]
                assert methods.index("thread/settings/update") < methods.index("thread/queue/add")
                full, original = settings()
                assert full == {
                    "threadId": "thread",
                    "approvalPolicy": "never",
                    "sandboxPolicy": {"type": "dangerFullAccess"},
                }
                assert original == {
                    "threadId": "thread",
                    "approvalPolicy": "on-request",
                    "approvalsReviewer": "user",
                    "sandboxPolicy": ORIGINAL["sandbox"],
                }
                async with bridge.database.read_session() as reader:
                    parent_inputs = list(
                        (
                            await reader.execute(
                                select(inputs.c.source_key).where(
                                    inputs.c.work_id == control.current["id"]
                                )
                            )
                        ).scalars()
                    )
                # Only the result card; no native progress reached the parent.
                assert parent_inputs == [
                    f"worker-result:{record}:{parent_inputs[0].split(':')[-1]}"
                ]
            ARTIFACT.mkdir(parents=True, exist_ok=True)
            (ARTIFACT / "run.json").write_text(
                json.dumps(
                    {
                        "connector_protocol": PROTOCOL_VERSION,
                        "record_state": "completed",
                        "app_server_methods": [call["method"] for call in server.calls],
                        "thread_settings_updates": settings(),
                        "parent_inputs": parent_inputs,
                    },
                    indent=2,
                )
                + "\n"
            )
        finally:
            running.cancel()
            if connector.stream is not None:
                await connector.stream.close()
            await asyncio.gather(running, return_exceptions=True)
            connector.journal.close()


@pytest.mark.parametrize("user", [OWNER, MEMBER], ids=["admin", "member"])
async def test_private_codex_limits(bridge, tmp_path, monkeypatch, caplog, user):
    """Owner lookup through both chat paths and the real Connector, no native turn."""
    secret = "fixture-account-not-for-transport"
    current = {
        "primary": {"usedPercent": 12, "windowDurationMins": 90, "resetsAt": 1893456000},
        "secondary": {"usedPercent": 100, "windowDurationMins": 10080},
        "rateLimitReachedType": "rate_limit_reached",
        "credits": {"balance": secret},
    }
    replies = [
        {
            "result": {
                "rateLimitsByLimitId": {
                    "codex": current,
                    "extra": {"primary": {"usedPercent": 50}},
                },
                "rateLimits": current,
                "accountId": secret,
                "ordinaryUsageAllowed": False,
            }
        },
        {"result": {"rateLimits": {"primary": {"usedPercent": 0}}, "ordinaryUsageAllowed": True}},
        {"result": {"rateLimits": {"primary": {"usedPercent": 100, "resetsAt": 2**62}}}},
        {"result": {"rateLimits": {"primary": {"usedPercent": True}, "secondary": {}}}},
        {"result": {"rateLimits": {"primary": None, "secondary": None}}},
        {"error": {"code": -32000, "message": secret, "data": {"email": secret}}},
        {"error": {"code": -32601, "message": secret}},
        {"error": {"code": -32600, "message": secret}},
        {"error": {"code": -32600, "message": secret, "data": {"reason": "usageUnavailable"}}},
    ]
    calls, frames = [], []

    async def handler(socket):
        async for raw in socket:
            message = json.loads(raw)
            if "id" not in message:
                continue
            method = message["method"]
            if method == "initialize":
                answer = {"result": {"userAgent": "codex-fixture"}}
            else:
                calls.append((socket.request.path, method))
                assert method == "account/rateLimits/read" and message.get("params") is None
                answer = replies.pop(0)
            await socket.send(json.dumps({"id": message["id"], **answer}))

    monkeypatch.setattr(
        connector_module,
        "connect",
        lambda url, **kw: connect(url, ssl=bridge.ssl, proxy=None, **kw),
    )
    async with (
        ManageScene(bridge.database, tmp_path) as scene,
        serve(handler, "127.0.0.1", 0) as listener,
    ):
        service = scene.app.external_agents
        monkeypatch.setattr(bridge, "service", service)
        person = scene.member if user == MEMBER else scene.owner
        other = OWNER if user == MEMBER else MEMBER
        grant = await bridge.chat.issue_for_operator(
            person, str(uuid4()), str(uuid4()), purpose="connector"
        )
        device = await service.identity.pair(grant["code"], "Office")
        endpoint = f"ws://127.0.0.1:{listener.sockets[0].getsockname()[1]}"
        connector = Connector(
            Config(
                bridge.websocket_url,
                device["device_id"],
                device["token"],
                instances=[
                    Instance(name, "codex", "Codex", "unused", endpoint=f"{endpoint}/{name}")
                    for name in ("one", "two")
                ],
            ),
            Journal(tmp_path / "limits.sqlite3", namespace=device["device_id"]),
        )
        dispatch = connector.dispatch

        async def capture(command):
            response = await dispatch(command)
            frames.append(response)
            return response

        monkeypatch.setattr(connector, "dispatch", capture)
        running = asyncio.create_task(connector.run())
        try:

            async def available():
                return [
                    item for item in (await service.catalog(person))["instances"] if item["online"]
                ]

            async def both():
                return len(await available()) == 2

            await until(both)
            chosen = next(item["id"] for item in await available() if item["local_id"] == "two")
            command = f"agent limits {chosen}"
            assert chosen in await scene.admin("agent Codex", user=user)
            assert "私聊" in await scene.admin(command, user=user, group=True)
            assert "本人" in await scene.admin(command, user=other)
            assert not calls
            (result,) = await scene.say("查一下第二台 Codex 额度", [command], user=user)
            report = result["output"]
            assert report.count("88%") == 1 and "90 分钟" in report
            assert "2030-01-01T08:00:00+08:00" in report and "获取" in report
            assert "剩余 0%" in report and "7 天" in report and "未知" in report
            assert "rate_limit_reached" in report and "普通用量不可用" in report
            assert "Yuki" in report
            assert "extra" in report and "50%" in report
            more = [await scene.admin(command, user=user) for _ in range(len(replies))]
            full, rounded, missing, absent, failed, unsupported, refused, unavailable = more
            assert "剩余 0%" in rounded and "已耗尽" not in rounded and "重置 未知" in rounded
            assert "100%" in full and "普通用量可用" in full
            assert "普通用量" not in rounded
            assert "登录" in refused and "不支持" in unavailable
            assert "未知" in missing and "未提供" in absent
            assert "查询失败" in failed and "不支持" in unsupported
            assert all("%" not in item for item in more[2:])
            assert calls == [("/two", "account/rateLimits/read")] * len(frames)
            assert secret not in str((frames, report, more, caplog.text))
            assert all(connector.journal.original(frame["id"]) is None for frame in frames)
            # An older connector can still list agents and use other commands.
            driver = connector.drivers["two"]
            driver.capabilities = [item for item in driver.capabilities if item != "rate_limits"]
            connector.catalog_changed.set()

            async def legacy():
                return "rate_limits" not in service.declared_capabilities(
                    device["device_id"], "two"
                )

            await until(legacy)
            assert "连接器" in await scene.admin(command, user=user)
            assert len(calls) == 1 + len(more)
            ARTIFACT.mkdir(parents=True, exist_ok=True)
            artifact = "limits-admin.json" if user == OWNER else "limits.json"
            (ARTIFACT / artifact).write_text(
                json.dumps(
                    {"calls": calls, "results": [report, *more]}, ensure_ascii=False, indent=2
                )
                + "\n",
                encoding="utf-8",
            )
        finally:
            running.cancel()
            if connector.stream is not None:
                await connector.stream.close()
            await asyncio.gather(running, return_exceptions=True)
            connector.journal.close()
