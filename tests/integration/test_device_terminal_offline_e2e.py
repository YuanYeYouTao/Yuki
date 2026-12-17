"""A personal computer goes offline while its Work is still active.

Reproduce before fixing:
- A new exec cannot obtain a connection. Its phantom process blocks completion even
  after another computer succeeds. Replay or a later read can lose non-execution.
- An exec reaches the device but the reply is lost. Offline retry, read, control or a
  lookup miss after reconnect must not turn it into a refusal or resend it.
- Concurrent submissions of the same request both see no row. Only the inserter may
  submit. Otherwise an offline retry could also settle someone else's in-flight run.
- A late receipt must settle only the original execution and release its deferred Work.

The first case uses the model tools and a real second Connector. The other cases use
a TLS peer to control exactly when a command has crossed the connection.
"""

import asyncio
import json
from copy import copy
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from tests.integration.test_device_computer_e2e import call, runtime_for, tools_for
from tests.integration.test_external_agent_bridge import NativeComputer, accepted_work, until
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_local_device_transport import actual_connector, python_command

ARTIFACTS = Path(__file__).resolve().parents[2] / "test-results" / "device-terminal-offline"


def record(name, **facts):
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    (ARTIFACTS / f"{name}.json").write_text(
        json.dumps(facts, sort_keys=True, indent=2) + "\n", encoding="utf-8"
    )


def source(control):
    return {
        **control.source.as_json(),
        "conversation_id": control.lease.conversation_id,
        "work_id": control.current["id"],
    }


async def finish(control):
    owner = control.current["id"]
    await control.complete_final("done", "final")
    await control.settle(pending_inputs=False)
    return (await control.repository.get(owner))["state"]


async def test_offline_start_and_success_on_another_computer(bridge, tmp_path, monkeypatch):
    other = copy(bridge)
    code = await bridge.chat.issue_for_operator(
        bridge.actor, str(uuid4()), str(uuid4()), purpose="connector"
    )
    paired = await bridge.http.post(
        "/agents/v1/pair", json={"code": code["code"], "device_label": "second computer"}
    )
    assert paired.status_code == 200
    other.device = paired.json()
    script = tmp_path / "probe.py"
    script.write_text("print('confirmed')\n", encoding="utf-8")
    tools = tools_for(bridge.database, bridge)
    tasks = bridge.service.tasks
    async with accepted_work(bridge) as control:
        runtime = replace(
            runtime_for(bridge.actor),
            conversation_id=control.lease.conversation_id,
            target_presence_id=bridge.env.presence,
            sandbox_source=control.source.model_copy(
                update={"conversation_id": control.lease.conversation_id}
            ),
        )

        async def launch(device, key):
            return await call(
                tools,
                runtime,
                key,
                "run_command",
                device=device["device_id"],
                command=python_command(script),
                cwd=str(tmp_path),
            )

        first = await launch(bridge.device, "offline")
        assert first.error_code == "device_offline"
        original = first.data["run_id"]
        async with actual_connector(other, tmp_path, monkeypatch):
            second = await launch(other.device, "online")
            assert second.ok
            succeeded = second.data["run_id"]

            async def finished():
                return (await tasks.by_run(succeeded)).status == "completed"

            await until(finished)
            row = await tasks.by_run(succeeded)
            assert json.loads(row.completion_json)["status"] == "succeeded"

        async with actual_connector(bridge, tmp_path / "reconnected", monkeypatch) as peer:
            replay = await launch(bridge.device, "offline")
            desktop = await bridge.service.local_devices.read(bridge.actor, original)
            recovered = await tools.sandbox_client.execute(
                "get_code_run_by_request",
                {"request_id": first.data["request_id"]},
                request_id="recover",
                source=source(control),
            )
            dispatched = peer.journal.db.execute(
                "SELECT COUNT(*) FROM operations WHERE json_extract(command,'$.action')='exec'"
            ).fetchone()[0]
        receipts = await control.repository.completed_children(
            control.lease, control.current["id"], [original, succeeded]
        )
        state = await finish(control)
        record(
            "offline",
            original=original,
            second=succeeded,
            receipts=receipts,
            state=state,
            sent_after_reconnect=dispatched,
        )
        assert state == "completed"
        assert not first.uncertain and not replay.uncertain and dispatched == 0
        for receipt in (
            first.data,
            replay.data,
            desktop,
            recovered,
            next(item for item in receipts if item["run_id"] == original),
        ):
            assert receipt["run_id"] == original and receipt["error"] == "device_offline"
            assert receipt["status"] == "failed" and receipt["pending"] is False
            assert receipt["executed"] is False


async def test_disconnected_after_dispatch_waits_for_the_original_receipt(bridge):
    local = bridge.service.local_devices
    device = bridge.device["device_id"]
    peer = await NativeComputer(bridge).start()
    peer.drop_next = "exec"
    async with accepted_work(bridge) as control:
        owner = control.current["id"]
        actor = source(control)

        async def launch():
            return await local.execute(
                "terminal_exec",
                {"device_id": device, "command": "probe"},
                request_id="lost",
                source=actor,
            )

        started = await launch()
        await peer.close()
        assert started["uncertain"] and started["status"] == "unknown"
        run = started["run_id"]
        assert (await launch())["uncertain"]
        assert (await local.read(bridge.actor, run))["uncertain"]
        assert (await local.control(bridge.actor, run, "stop", "cancel"))["uncertain"]
        peer.not_found.add("lost")
        await peer.start()
        try:
            assert (await launch())["uncertain"]
            actions = [cmd["action"] for cmd in peer.commands]
            assert actions == ["exec", "get"]
            assert (await bridge.service.tasks.by_run(run)).status == "waiting"
            before = await finish(control)
            assert before == "waiting_external"
            event = {
                "request_id": "lost",
                "run_id": run,
                "result": {"run_id": run, "status": "succeeded", "pending": False},
            }
            await local.receive(device, event)
            await local.receive(device, event)
            after = (await control.repository.get(owner))["state"]
            assert after == "queued"
            record("disconnected", run=run, actions=actions, before=before, after=after)
        finally:
            await peer.close()


async def test_same_request_entering_twice_dispatches_once(bridge, monkeypatch):
    peer = await NativeComputer(bridge).start()
    try:
        async with accepted_work(bridge) as control:
            gate = asyncio.Barrier(2)
            validate = control.validate

            async def together():
                await validate()
                await gate.wait()

            monkeypatch.setattr(control, "validate", together)

            async def submit():
                return await bridge.service.local_devices.execute(
                    "terminal_exec",
                    {"device_id": bridge.device["device_id"], "command": "probe"},
                    request_id="shared-call",
                    source=source(control),
                )

            async with asyncio.timeout(8):
                first, second = await asyncio.gather(submit(), submit())
            assert first["run_id"] == second["run_id"]
            actions = sorted(cmd["action"] for cmd in peer.commands)
            record("concurrent", run=first["run_id"], actions=actions)
            # One dispatch; only the inserter also reads that run's first result.
            assert actions == ["exec", "get", "read"]
    finally:
        await peer.close()


async def test_confirmed_non_execution_releases_older_deferred_finish(bridge):
    """Resolving a previously unknown run cannot imply it ran or undo a finish."""
    tasks = bridge.service.tasks
    async with accepted_work(bridge) as control:
        owner = control.current["id"]
        run = str(uuid4())
        device = bridge.device["device_id"]
        await tasks.prepare(
            "older",
            {"tool": "terminal_exec", "arguments": {"device_id": device}},
            {**source(control), "terminal_target": {"device_id": device, "command": "probe"}},
            run_id=run,
        )
        assert await finish(control) == "waiting_external"
        before = await control.repository.get(owner)
        completion = {
            "run_id": run,
            "pending": False,
            "executed": False,
            "status": "failed",
            "error": "device_offline",
        }
        event = {"request_id": "older", "run_id": run, "result": completion}
        await tasks.receive(event)
        await tasks.receive(event)
        after = await control.repository.get(owner)
        assert after["state"] == "queued"
        assert after["checkpoint_json"] == before["checkpoint_json"]
        assert json.loads(after["checkpoint_json"])["accepted_control"]["action"] == "complete"
        [receipt] = await control.repository.completed_children(control.lease, owner, [run])
        record("late-refusal", before=before["state"], after=after["state"], receipt=receipt)
        assert receipt["executed"] is False and receipt["pending"] is False
