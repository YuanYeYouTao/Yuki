"""Native retirement keeps its original owner; ordinary Shell cancellation remains live.

Failure cases written before the change (production run 6362035a, cancelled 11-21):
- the computer answers a cancel or close with "I have no such command", nothing records
  that answer, and the same cancel goes out every second for weeks;
- the same after the connector lost the process it had started;
- the answer is recorded for a computer that is merely offline, so a command that is still
  running is never stopped when the computer comes back;
- recording it wakes, reopens or notifies the Work that already ended.
"""

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import select, update
from tests.integration.test_external_agent_bridge import (
    NativeComputer,
    accepted_work,
    directory,
    settled,
)
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_local_device_transport import actual_connector, python_command

from yuki.client_api.db_models import ClientDeviceModel
from yuki.external_agents.transport import DeviceConnection
from yuki.runtime.subagent_repository import SubagentRepository
from yuki.runtime.work_schema_v1 import work
from yuki.sandbox.client import SandboxClient
from yuki.sandbox.db_models import SandboxTaskContinuationModel, SandboxTaskRunModel
from yuki.services.subagent_execution import SubagentExecution


def executor(control, client):
    return SubagentExecution(
        control.repository,
        SubagentRepository(control.repository),
        SimpleNamespace(sandbox_client=client),
    )


async def stop_work(bridge, identity, state="cancelled"):
    async with bridge.database.immediate_session() as writer:
        await writer.execute(update(work).where(work.c.id == identity).values(state=state))


@pytest.mark.parametrize("revoked", [False, True])
async def test_native_retirement_is_not_duplicated_by_shell_cancel_scan(bridge, tmp_path, revoked):
    computer = await NativeComputer(bridge).start()
    try:
        instance, session = await directory(bridge)
        async with accepted_work(bridge) as control:
            operation_id = str(uuid4())
            await bridge.service.execute(
                {
                    "action": "prompt",
                    "instance_id": instance,
                    "session_id": session,
                    "prompt": "Native protocol fixture, no model",
                },
                operation_id,
                bridge.actor,
            )
            # The prompt is written by the service after registration; this test is
            # about retiring an actually dispatched native prompt once the Work stops. Its
            # receipt event (protocol 5) is settled before the facts below are captured.
            await settled(bridge)
        await stop_work(bridge, control.current["id"])
        if revoked:
            async with bridge.database.immediate_session() as writer:
                device = await writer.get(ClientDeviceModel, bridge.device["device_id"])
                device.revoked_at = datetime.now(UTC)
        original = await bridge.service.tasks.get(operation_id)
        before = (original.run_id, original.source_json, original.progress_json)
        client = SandboxClient(tmp_path / "not-the-native-owner", tasks=bridge.service.tasks)
        client.local_devices = bridge.service.local_devices

        await executor(control, client).cancel_commands()

        assert [command["action"] for command in computer.commands] == ["list", "prompt"]
        await bridge.service.reconcile()
        await asyncio.gather(*bridge.service._retiring.values())
        # The registered cleanup control is written in the background (protocol 5).
        await settled(bridge)
        actions = [command["action"] for command in computer.commands]
        if revoked:
            assert actions == ["list", "prompt"]
            retained = await bridge.service.tasks.get(operation_id)
            assert retained.status == "waiting" and retained.completion_json is None
            assert (retained.run_id, retained.source_json, retained.progress_json) == before
        else:
            assert actions == ["list", "prompt", "cancel"]
            command = computer.commands[-1]
            assert command["arguments"]["operation_id"] == operation_id
            # One attempt per connection (a refused-before-writing attempt is retried
            # on the next connection, never twice on one).
            assert command["id"].startswith(
                f"external-retire:{operation_id}:{operation_id}:cancel:"
            )
            await computer.event(operation_id, "completed", {"status": "cancelled"})
            retained = await bridge.service.tasks.get(operation_id)
            assert retained.status == "completed" and retained.run_id == original.run_id
            assert json.loads(retained.completion_json)["status"] == "cancelled"
    finally:
        await computer.close()


async def test_local_shell_without_native_operation_still_cancels_original_process(
    bridge, tmp_path, monkeypatch
):
    async with actual_connector(bridge, tmp_path, monkeypatch):
        client = SandboxClient(tmp_path / "not-the-local-owner", tasks=bridge.service.tasks)
        client.local_devices = bridge.service.local_devices
        script = tmp_path / "running.py"
        script.write_text("import time\nprint('running',flush=True)\ntime.sleep(60)\n")
        async with accepted_work(bridge) as control:
            source = {
                **bridge.source,
                "work_id": control.current["id"],
                "conversation_id": control.lease.conversation_id,
                "generation": control.lease.generation,
            }
            result = await client.execute(
                "terminal_exec",
                {"device_id": bridge.device["device_id"], "command": python_command(script)},
                request_id="original-local-shell",
                source=source,
            )
        assert result["pending"]
        await stop_work(bridge, control.current["id"])

        await executor(control, client).cancel_commands()

        async with asyncio.timeout(8):
            while True:
                retained = await bridge.service.tasks.get("original-local-shell")
                if retained.status == "completed":
                    break
                await asyncio.sleep(0.01)
        assert retained.run_id == result["run_id"]
        assert json.loads(retained.completion_json)["status"] == "cancelled"


@pytest.mark.parametrize("case", ["never_arrived", "owner_lost", "close_after_finish"])
async def test_a_command_the_computer_does_not_have_is_settled_once(
    bridge, tmp_path, monkeypatch, case, tool_delivery_evidence
):
    tasks = bridge.service.tasks
    device = bridge.device["device_id"]
    client = SandboxClient(tmp_path / "not-the-local-owner", tasks=tasks)
    client.local_devices = bridge.service.local_devices
    finish = {"on_finish": "close"} if case == "close_after_finish" else {}
    async with accepted_work(bridge) as control:
        source = {
            **bridge.source,
            "work_id": control.current["id"],
            "conversation_id": control.lease.conversation_id,
            "generation": control.lease.generation,
        }
        if case != "owner_lost":
            # Registered here, never written to the computer (the production row).
            row = await tasks.prepare(
                "lost-command",
                {
                    "tool": "terminal_exec",
                    "arguments": {"device_id": device, "command": "serve", **finish},
                },
                {**source, "terminal_target": {"device_id": device, "command": "serve"}},
                run_id=str(uuid4()),
            )
            await stop_work(bridge, control.current["id"], "completed" if finish else "cancelled")
            # Offline proves nothing: the command stays open until the computer answers.
            await executor(control, client).cancel_commands()
            assert (await tasks.get("lost-command")).status == "waiting"
        async with actual_connector(bridge, tmp_path, monkeypatch) as connector:
            if case == "owner_lost":
                script = tmp_path / "running.py"
                script.write_text("import time\ntime.sleep(60)\n")
                await client.execute(
                    "terminal_exec",
                    {"device_id": device, "command": python_command(script)},
                    request_id="lost-command",
                    source=source,
                )
                row = await tasks.get("lost-command")
                await stop_work(bridge, control.current["id"])
                # What a restarted connector knows: the record, not the process.
                run = connector.terminal.runs.pop(row.run_id)
            sent = []
            request = DeviceConnection.request

            async def count(self, command):
                sent.append(command["action"])
                return await request(self, command)

            monkeypatch.setattr(DeviceConnection, "request", count)
            try:
                for _ in range(3):
                    await executor(control, client).cancel_commands()
            finally:
                if case == "owner_lost":
                    connector.terminal.runs[row.run_id] = run
        action = "close" if finish else "cancel"
        settled_row = await tasks.get("lost-command")
        assert sent == [action], sent
        assert settled_row.run_id == row.run_id
        observed = bridge.service.local_devices.view(settled_row)
        tool_delivery_evidence[1].update(control=sent, observed=observed)
        assert observed["status"] == "unknown" and observed["uncertain"] is True
        assert observed["error"] == (
            "process_owner_lost" if case == "owner_lost" else "run_not_found"
        )
        async with bridge.database.read_session() as reader:
            assert await reader.scalar(
                select(work.c.state).where(work.c.id == control.current["id"])
            ) == ("completed" if finish else "cancelled")
            assert (
                await reader.scalar(
                    select(SandboxTaskContinuationModel.state).where(
                        SandboxTaskContinuationModel.request_id == "lost-command"
                    )
                )
                != "ready"
            )
        result = {"status": "succeeded", "pending": False, "run_id": row.run_id, "exit_code": 0}
        event = {"request_id": row.request_id, "run_id": row.run_id, "result": result}
        await bridge.service.local_devices.receive(device, event)
        await bridge.service.local_devices.receive(device, event)
        final = await tasks.get(row.request_id)
        assert json.loads(final.completion_json) == result
        tool_delivery_evidence[1].update(late=json.loads(final.completion_json))
        async with bridge.database.read_session() as reader:
            assert await reader.scalar(
                select(work.c.state).where(work.c.id == control.current["id"])
            ) == ("completed" if finish else "cancelled")
            assert (
                await reader.scalar(
                    select(SandboxTaskContinuationModel.state).where(
                        SandboxTaskContinuationModel.request_id == row.request_id
                    )
                )
                != "ready"
            )


async def test_get_refusal_cannot_settle_an_original_execution(
    bridge, monkeypatch, tool_delivery_evidence
):
    tasks = bridge.service.tasks
    device = bridge.device["device_id"]
    async with accepted_work(bridge) as control:
        row = await tasks.prepare(
            "query-refused",
            {"tool": "terminal_exec", "arguments": {"command": "serve"}},
            {
                **bridge.source,
                "work_id": control.current["id"],
                "conversation_id": control.lease.conversation_id,
                "generation": control.lease.generation,
                "terminal_target": {"device_id": device, "command": "serve"},
            },
            run_id=str(uuid4()),
        )

    async def refused(command):
        assert command["action"] == "get"
        return {"error": {"code": "denied", "executed": False}}

    monkeypatch.setattr(
        type(bridge.service.connections),
        "get",
        lambda self, device: SimpleNamespace(request=refused),
    )
    result = await bridge.service.local_devices.execute(
        "get_code_run_by_request",
        {"request_id": row.request_id},
        request_id="lookup",
        source=bridge.source,
    )
    tool_delivery_evidence[1].update(lookup=result)
    assert result["status"] == "unknown" and result["uncertain"]
    assert (await tasks.get(row.request_id)).completion_json is None


async def test_legacy_cleanup_only_yields_to_real_evidence(bridge, tool_delivery_evidence):
    tasks = bridge.service.tasks
    device = bridge.device["device_id"]
    async with accepted_work(bridge) as control:
        row = await tasks.prepare(
            "legacy-cleanup",
            {"tool": "terminal_exec", "arguments": {"command": "serve"}},
            {
                **bridge.source,
                "work_id": control.current["id"],
                "conversation_id": control.lease.conversation_id,
                "generation": control.lease.generation,
                "terminal_target": {"device_id": device, "command": "serve"},
            },
            run_id=str(uuid4()),
        )
    await stop_work(bridge, control.current["id"])
    legacy = {
        "status": "cancelled",
        "run_id": row.run_id,
        "pending": False,
        "error": "process_owner_lost",
    }
    async with bridge.database.immediate_session() as writer:
        saved = await writer.get(SandboxTaskRunModel, row.request_id)
        saved.status = "completed"
        saved.completion_json = json.dumps(legacy, sort_keys=True)
    local = bridge.service.local_devices
    before = local.view(await tasks.get(row.request_id))
    assert before["status"] == "unknown" and before["uncertain"]
    assert json.loads((await tasks.get(row.request_id)).completion_json) == legacy
    result = {"status": "failed", "run_id": row.run_id, "pending": False, "exit_code": 42}
    event = {"request_id": row.request_id, "run_id": row.run_id, "result": result}
    await local.receive(device, event)
    assert json.loads((await tasks.get(row.request_id)).completion_json) == result
    with pytest.raises(ValueError, match="conflicting_task_completion"):
        await local.receive(device, {**event, "result": {**result, "status": "succeeded"}})
    tool_delivery_evidence[1].update(legacy=legacy, before=before, late=result)
