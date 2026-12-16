"""Per-delegation selection and the owner's actual model/usage facts (#859).

Real Work tools, device TLS WebSocket and SQLite, with the protocol-5 peer from
the next-result E2E. Failure cases written before changing the Bot:

* The tool rejects model selection, drops it on dispatch, queue or resume, leaks
  it to a parallel delegation or assumes an old connector can enforce it.
  A reconnect between registration and writing must not drop the selection either.
* Observation changes the session. A request covering all descendants silently
  becomes a main-session request. An omitted selection changes default dispatch.
* The tool confuses a request, driver acceptance, a native model and the models
  of its child agents. Missing attribution or totals become guesses or zero.
* A replay, another snapshot of one request, a task snapshot, or a session
  aggregate is charged again; same-content distinct calls collapse. Changing
  order or nesting alone changes known totals. A different Person can read them.
* A late child report reopens the record or publishes a second result. Reopening
  the database, reconnecting or replaying a tool call loses facts or repays work.
"""

import json
from dataclasses import replace
from pathlib import Path

import jsonschema
import pytest
from tests.integration.test_delegation_next_result_e2e import Device
from tests.integration.test_external_agent_bridge import accepted_work, directory, settled
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_external_agent_delegation import (
    _delegate,
    _inputs,
    _row,
    _set_state,
    _start,
)
from tests.integration.test_external_agent_observability_e2e import read
from tests.support.canonical_identity import ensure_person

from yuki.persistence.database import Database
from yuki.runtime.subagent_repository import SubagentRepository
from yuki.runtime.subagent_tools import subagent_tools
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_control import work_control_tools
from yuki.runtime.work_repository import WorkRepository


@pytest.fixture
def evidence(request):
    data = {}
    yield data
    target = Path(__file__).resolve().parents[2] / "test-results" / "delegation-models"
    target.mkdir(parents=True, exist_ok=True)
    (target / f"{request.node.name}.json").write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


class ModelPeer(Device):
    def __init__(self, bridge):
        super().__init__(bridge)
        self.capabilities.append("model")

    async def reply(self, message, result, *, error=None):
        if message["action"] in {"prompt", "queue"}:
            result["execution_id"] = "turn-" + message["id"]
            if "model" in message["arguments"]:
                result["accepted_model"] = message["arguments"]["model"]
        await super().reply(message, result, error=error)

    def inputs(self):
        return [c for c in self.commands if c["action"] in {"prompt", "queue"}]


async def test_capability_and_selection(bridge, evidence):
    peer = ModelPeer(bridge)
    peer.capabilities.remove("model")
    await peer.start()
    try:
        instance, session = await directory(bridge)
        async with accepted_work(bridge) as control:
            executor = {"agent": instance, "model": "opus"}
            refused = await _start(control, "old", executor=executor)
            evidence["old"] = refused.error_code
            assert not refused.ok and refused.error_code == "model_unsupported"
            peer.capabilities.append("model")
            await peer.catalog()
            await peer.catalog_ready.wait()
            everyone = {**executor, "model_scope": "all"}
            jsonschema.validate(
                {"goal": "work", "executor": everyone}, subagent_tools()[0].parameters
            )
            for key, selected, extra, expected in (
                ("all", everyone, {}, "model_scope_unsupported"),
                ("empty", {"agent": instance, "model_scope": "all"}, {}, "model_required"),
                (
                    "observe",
                    executor,
                    {"relationship": "observe", "session": session},
                    "observe_only",
                ),
            ):
                result = await _start(control, key, executor=selected, **extra)
                evidence[key] = result.error_code
                assert not result.ok and result.error_code == expected
            assert peer.inputs() == []
            # The connection's catalog changes as prepare stores the command.
            original = bridge.service.repository.prepare

            async def change_catalog(**kwargs):
                operation = await original(**kwargs)
                peer.capabilities.remove("model")
                peer.catalog_ready.clear()
                await peer.catalog()
                await peer.catalog_ready.wait()
                return operation

            bridge.service.repository.prepare = change_catalog
            try:
                await _start(control, "downgrade", executor=executor)
                await settled(bridge)
                evidence["attempted"] = peer.inputs()
                assert peer.inputs() == []
            finally:
                bridge.service.repository.prepare = original
            default, op = await _delegate(bridge, control, instance, key="default")
            await peer.fact(
                op.id, "completed", {"status": "completed", "usage": {"input_tokens": 9}}
            )
            [prompt] = peer.inputs()
            assert not ({"model", "model_scope"} & prompt["arguments"].keys())
            view = await read(control, default, "summary-only")
            evidence["summary_only"] = view["card"]
            evidence["operations"] = view["timeline"]["operations"]
            assert view["card"]["models"]["main"] == "unknown"
            assert view["card"]["models"]["children"] == "unknown"
            assert view["card"]["request_usage"]["known"] == "unknown"
            assert view["timeline"]["operations"][0]["reported_usage"] == {"input_tokens": 9}
    finally:
        await peer.close()


async def test_model_receipts_and_original_turn(bridge, evidence):
    peer = await ModelPeer(bridge).start()
    try:
        instance, _ = await directory(bridge)
        async with accepted_work(bridge) as control:
            parent = control.current["id"]
            executor = {"agent": instance, "model": "opus"}
            record, op = await _delegate(bridge, control, instance, key="select", executor=executor)
            await _delegate(bridge, control, instance, key="select", executor=executor)
            [prompt] = peer.inputs()
            evidence["prompt"] = prompt
            assert prompt["arguments"].get("model") == "opus"
            assert prompt["arguments"]["model_scope"] == "main"
            running = await read(control, record, "running")
            assert running["card"]["models"] == {
                "requested": "opus",
                "scope": "main",
                "accepted": ["opus"],
                "main": "unknown",
                "children": "unknown",
            }
            queued = await control.tool_outcome("message_task", {"id": record, "text": "more"}, "q")
            assert queued.ok
            await settled(bridge)
            queue = peer.inputs()[-1]
            assert queue["action"] == "queue" and queue["arguments"]["model"] == "opus"
            await peer.fact(queue["id"], "completed", {"status": "completed"})
            await peer.fact(
                op.id,
                "progress",
                {"assistant": {"model": "opus-4", "request_id": "A", "usage": {"input_tokens": 2}}},
            )
            await peer.fact(
                op.id,
                "progress",
                {"native_task": {"task_id": "child", "tool_use_id": "tool-1", "frame": "started"}},
            )
            assert not await _inputs(bridge, parent)
            await peer.close()
            await peer.start()
            replay = await _start(control, "select", executor=executor)
            assert replay.ok and replay.data["id"] == record
            assert len(peer.inputs()) == 2
            ending = await peer.fact(
                op.id,
                "completed",
                {
                    "status": "completed",
                    "usage": {"input_tokens": 99},
                    "model_usage": {"foo": {"inputTokens": 99}},
                    "background_tasks": [{"task_id": "child"}],
                },
            )
            await peer.replay(ending)
            await _set_state(bridge, parent, "waiting_external")
            late = await peer.fact(
                op.id,
                "progress",
                {
                    "assistant": {
                        "model": "haiku-4",
                        "request_id": "B",
                        "parent_tool_use_id": "tool-1",
                        "task_id": "child",
                        "usage": {"input_tokens": 7},
                    }
                },
            )
            await peer.replay(late)
            await peer.fact(
                op.id,
                "progress",
                {
                    "native_task": {
                        "task_id": "child",
                        "frame": "notification",
                        "ended": True,
                        "usage": {"total_tokens": 94},
                    }
                },
            )
            view = await read(control, record, "late")
            card = view["card"]
            evidence["after_replay"] = {"card": card, "timeline": view["timeline"]}
            assert card["models"]["main"] == ["opus-4"]
            assert card["models"]["children"] == ["haiku-4"]
            assert card["request_usage"]["known"] == {"input_tokens": 9}
            assert card["background"] == {"open": [], "ended": 1}
            assert card["after_result"] == {"events": 2}
            assert (await _row(bridge, parent))["state"] == "waiting_external"
            results = [
                r["source_key"]
                for r in await _inputs(bridge, parent)
                if r["source_key"].startswith("worker-result:")
            ]
            evidence["results"] = results
            assert len(results) == 1
            entry = next(o for o in view["timeline"]["operations"] if o["operation_id"] == op.id)
            assert (
                entry["execution_id"]
                and entry["requested_model"] == entry["accepted_model"] == "opus"
            )
            assert entry["model_usage"] == {"foo": {"inputTokens": 99}}
            reopened = Database(bridge.database.url)
            try:
                fresh = replace(control, repository=WorkRepository(reopened))
                assert (await read(fresh, record, "reopened"))["card"] == card
            finally:
                await reopened.close()
            await _set_state(bridge, parent, "running")
            resumed = await control.tool_outcome(
                "manage_task", {"id": record, "action": "resume", "text": "continue"}, "r"
            )
            assert resumed.ok
            await settled(bridge)
            evidence["dispatch"] = peer.inputs()
            assert len(peer.inputs()) == 3 and peer.inputs()[-1]["arguments"]["model"] == "opus"
    finally:
        await peer.close()


@pytest.mark.parametrize("shape", ["sequential", "parallel", "nested"])
async def test_same_requests_different_tree(bridge, evidence, shape):
    peer = await ModelPeer(bridge).start()
    try:
        instance, _ = await directory(bridge)
        async with accepted_work(bridge) as root:
            parent = root.current["id"]
            second = root
            if shape == "nested":
                workers = SubagentRepository(root.repository)
                child = await workers.start(
                    root.lease, parent, "worker", {"goal": "part"}, admission_enabled=True
                )
                second = replace(
                    root,
                    lease=await workers.acquire(child),
                    current=await root.repository.get(child),
                )

            async def finish(op, label):
                for tokens in (1, 3):
                    event = await peer.fact(
                        op.id,
                        "progress",
                        {"assistant": {"request_id": label, "usage": {"output_tokens": tokens}}},
                    )
                    await peer.replay(event)
                await peer.fact(
                    op.id,
                    "progress",
                    {
                        "assistant": {
                            "usage": {"input_tokens": 50},
                            "parent_tool_use_id": "unassigned",
                        }
                    },
                )
                await peer.fact(
                    op.id, "completed", {"status": "completed", "usage": {"output_tokens": 100}}
                )

            _, a = await _delegate(
                bridge, root, instance, key="a", executor={"agent": instance, "model": "alpha"}
            )
            if shape == "sequential":
                await finish(a, "A")
            token = current_work_control.set(second)
            try:
                _, b = await _delegate(
                    bridge, second, instance, key="b", executor={"agent": instance, "model": "beta"}
                )
            finally:
                current_work_control.reset(token)
            await finish(b, "B")
            if shape != "sequential":
                await finish(a, "A")
            view = await read(root, parent, "root", native_usage=True)
            evidence.update(dispatch=peer.inputs(), root=parent, usage=view.get("native_usage"))
            evidence["receipts"] = [
                {
                    "operation": op.id,
                    "parent": json.loads(op.source_json)["delegation_parent_id"],
                    "execution": peer.results[op.id]["execution_id"],
                    "reports": [
                        e["payload"]
                        for e in peer.sent_events.values()
                        if e["operation_id"] == op.id
                    ],
                }
                for op in (a, b)
            ]
            assert [c["arguments"].get("model") for c in peer.inputs()] == ["alpha", "beta"]
            jsonschema.validate(
                {"id": parent, "native_usage": True}, work_control_tools()[0].parameters
            )
            assert view["native_usage"]["known"] == {"output_tokens": 6}
            assert view["native_usage"]["unidentified_frames"] == 2
            assert view["native_usage"]["reported_requests"] == 2
            async with bridge.database.immediate_session() as writer:
                other = await ensure_person(writer, "10002")
            stranger = replace(
                root, source=root.source.model_copy(update={"actor_person_id": other})
            )
            hidden = await stranger.tool_outcome(
                "get_tasks", {"id": parent, "native_usage": True}, "x"
            )
            assert not hidden.ok or hidden.data["native_usage"]["known"] == "unknown"
    finally:
        await peer.close()
