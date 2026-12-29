"""``run_command(device=…, on_finish=…)`` on the person's own computer.

Failures to reproduce before implementation
- Any explicit on_finish is refused before the command runs, even ``wait``, which is what
  the same call does without it.
- The choice crosses into the Connector protocol, which has no such argument.
- keep: the Work waits for the command anyway, or its ending stops the command; the choice
  is lost once a later status of the run replaces the stored progress.
- wait: the Work finishes before the command does.
- close: the process outlives its completed Work, or is stopped before that completion is
  committed, or another Work's command is stopped with it.
- close while the computer is offline: the command is reported closed although nothing
  reached it, or it stays open after the computer returns.
- close without a Work is dropped silently and the command runs with nobody to close it.
- A stored choice alone makes Yuki Desktop show an unconfirmed run as certain.

A real Connector runs real processes over the TLS connection; the model's tool, the
durable run, the Work and the close scan are the product's own.
Artifact: test-results/device-finish-policy/<case>.json.
"""

import asyncio
import json
import time
from dataclasses import replace
from pathlib import Path

import pytest
from tests.integration.test_device_computer_e2e import call, runtime_for, tools_for
from tests.integration.test_external_agent_bridge import NativeComputer, accepted_work, until
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_local_device_transport import actual_connector, python_command
from tests.integration.test_subagent_cancel_ownership import executor

from yuki.external_agents import local_device
from yuki.runtime.work_activation import current_work_control

ARTIFACTS = Path(__file__).resolve().parents[2] / "test-results" / "device-finish-policy"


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


@pytest.fixture(autouse=True)
def short_first_read(monkeypatch):
    monkeypatch.setattr(local_device, "FIRST_RESULT_SECONDS", 0.2)


@pytest.fixture
def program(tmp_path):
    """Appends the time while it runs, and ends by itself once ``stop`` exists."""
    script = tmp_path / "program.py"
    script.write_text(
        "import pathlib, sys, time\n"
        "here = pathlib.Path(__file__).parent\n"
        "print('started', flush=True)\n"
        "while not (here / 'stop').exists():\n"
        "    (here / 'alive').write_text(str(time.time()))\n"
        "    time.sleep(0.02)\n"
        "print('ended itself', flush=True)\n",
        encoding="utf-8",
    )
    return python_command(script)


async def alive(tmp_path):
    """Whether the program still writes after this moment."""
    beat, now = tmp_path / "alive", time.time()
    for _ in range(50):
        await asyncio.sleep(0.02)
        if beat.exists() and (text := beat.read_text()) and float(text) > now:
            return True
    return False


async def ended(tasks, run):
    async def completed():
        return (await tasks.by_run(run)).status == "completed"

    await until(completed)
    return json.loads((await tasks.by_run(run)).completion_json)


@pytest.mark.parametrize("policy", ["wait", "keep", "close"])
@pytest.mark.parametrize("immediate", [False, True])
async def test_on_finish_means_the_same_on_the_own_computer(
    bridge, tmp_path, monkeypatch, program, policy, immediate
):
    tools, tasks = tools_for(bridge.database, bridge), bridge.service.tasks
    async with (
        actual_connector(bridge, tmp_path, monkeypatch) as peer,
        accepted_work(bridge) as control,
    ):
        owner = control.current["id"]
        scheduler = executor(control, tools.sandbox_client)
        runtime = replace(
            runtime_for(bridge.actor),
            conversation_id=control.lease.conversation_id,
            target_presence_id=bridge.env.presence,
            sandbox_source=control.source.model_copy(
                update={"conversation_id": control.lease.conversation_id}
            ),
        )

        async def launch(key, **options):
            return await call(
                tools,
                runtime,
                key,
                "run_command",
                device=bridge.device["device_id"],
                command=program,
                cwd=str(tmp_path),
                **options,
            )

        observations = []
        connection = bridge.service.connections.get(bridge.device["device_id"])
        request = connection.request

        async def trace(command, *args, **kwargs):
            observations.append(command["action"])
            return await request(command, *args, **kwargs)

        monkeypatch.setattr(connection, "request", trace)
        options = {"wait_for_result": False} if immediate else {}
        started = await launch(f"device-{policy}", on_finish=policy, **options)
        assert started.ok, started
        run = started.data["run_id"]
        [sent] = [
            json.loads(row[0])
            for row in peer.journal.db.execute(
                "SELECT command FROM operations WHERE json_extract(command,'$.action')='exec'"
            )
        ]
        assert "on_finish" not in sent["arguments"]
        assert "wait_for_result" not in sent["arguments"]
        assert observations == (["exec"] if immediate else ["exec", "read"])
        # A later status of the same run replaces the stored progress.
        again = await tools.sandbox_client.execute(
            "get_code_run_by_request",
            {"request_id": started.data["request_id"]},
            request_id="look-again",
            source=source(control),
        )
        assert again["pending"] and await alive(tmp_path)

        await control.complete_final("done", "final")
        await scheduler.cancel_commands()
        assert await alive(tmp_path), "stopped before the completion was committed"
        await control.settle(pending_inputs=False)
        state = (await control.repository.get(owner))["state"]
        assert state == ("waiting_external" if policy == "wait" else "completed")
        await scheduler.cancel_commands()
        running = await alive(tmp_path)
        assert running == (policy != "close")
        if policy != "close":
            read = await call(tools, runtime, "read", "read_command", id=run)
            assert read.ok and read.data["status"] == "running"
            (tmp_path / "stop").touch()
        completion = await ended(tasks, run)
        assert completion["status"] == ("cancelled" if policy == "close" else "succeeded")
        after = (await control.repository.get(owner))["state"]
        assert after == ("queued" if policy == "wait" else "completed")
        await scheduler.cancel_commands()
        record(
            policy + ("-immediate" if immediate else ""),
            observations=observations,
            sent=sorted(sent["arguments"]),
            state_after_finish=state,
            running_after_finish=running,
            completion=completion,
            state_after_exit=after,
        )


async def test_close_reaches_an_offline_computer_after_it_returns(bridge):
    peer = await NativeComputer(bridge).start()
    tools, tasks = tools_for(bridge.database, bridge), bridge.service.tasks
    client = tools.sandbox_client
    try:
        async with accepted_work(bridge) as control:
            scheduler = executor(control, client)
            other = await control.repository.accept(
                control.lease, source_key="other", source=control.source, goal="Independent work"
            )

            async def launch(key, owned):
                token = current_work_control.set(owned)
                try:
                    return await client.execute(
                        "terminal_exec",
                        {
                            "device_id": bridge.device["device_id"],
                            "command": "serve",
                            "on_finish": "close",
                        },
                        request_id=key,
                        source=source(owned),
                    )
                finally:
                    current_work_control.reset(token)

            run = (await launch("mine", control))["run_id"]
            unrelated = (await launch("theirs", replace(control, current=other)))["run_id"]
            await peer.close()
            await control.complete_final("done", "final")
            await control.settle(pending_inputs=False)
            assert control.current["state"] == "completed"
            await scheduler.cancel_commands()
            offline = (await tasks.by_run(run)).status
            assert offline == "waiting", "nothing reached the computer"
            await peer.start()
            await scheduler.cancel_commands()
            controls = [
                (command["action"], command["run_id"])
                for command in peer.commands
                if command["action"] in {"close", "cancel"}
            ]
            assert controls == [("close", run)]
            assert (await tasks.by_run(unrelated)).status == "waiting"
            record("offline", stored_while_offline=offline, controls=controls, unrelated=unrelated)
    finally:
        await peer.close()


async def test_close_without_work_is_refused_before_anything_runs(bridge):
    peer = await NativeComputer(bridge).start()
    client = tools_for(bridge.database, bridge).sandbox_client
    try:
        with pytest.raises(ValueError, match="close_on_finish_requires_work"):
            await client.execute(
                "terminal_exec",
                {
                    "device_id": bridge.device["device_id"],
                    "command": "serve",
                    "on_finish": "close",
                },
                request_id="unowned",
                source={
                    **bridge.source,
                    "conversation_id": bridge.env.context.conversation_id,
                    "parent_execution_id": "isolated-integration",
                },
            )
        assert not [command for command in peer.commands if command["action"] == "exec"]
        assert await bridge.service.tasks.get("unowned") is None
    finally:
        await peer.close()


async def test_desktop_shows_an_unconfirmed_kept_run_as_unknown(bridge):
    device = bridge.device["device_id"]
    async with accepted_work(bridge) as control:
        row = await bridge.service.tasks.prepare(
            "kept",
            {
                "tool": "terminal_exec",
                "arguments": {"device_id": device, "command": "serve", "on_finish": "keep"},
            },
            {**source(control), "terminal_target": {"device_id": device, "command": "serve"}},
            run_id="00000000-0000-5000-8000-000000000001",
        )
        shown = bridge.service.local_devices.view(row)
    assert json.loads(row.progress_json) == {"terminal_on_finish": "keep"}
    assert shown["status"] == "unknown" and shown["uncertain"] is True and shown["pending"] is True
