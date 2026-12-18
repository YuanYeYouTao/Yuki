"""The first-result read of an admitted computer command (#891) adds only what it saw.

An exec the device admitted is followed by one ``read`` of the same run, so the first
result carries early output or the exit. Failure cases, written before the change:

R1 the read is refused (``run_not_found``, ``invalid_command``): its ``executed: False``
   must not turn the admitted exec into "never ran" (failed, completion recorded).
R2 the read is uncertain (``status: unknown`` without a run): the admission stands; the
   run is not reported unknown because one observation was not confirmed.
R3 the read names another run: refused as ``local_terminal_run_mismatch``, the same
   check the exec answer gets; it is never merged into this run's result.
R4 the read reports on this run: its status, exit and output come in; the exec's own
   admission facts (run, request, admitted, shell, cwd) are not replaced by the read's.
R5 the device drops the connection during the read: the admission stands.

A TLS protocol peer answers each held command exactly as written below; no model.
Artifact: ``test-results/device-first-read/<case>.json``.
"""

import asyncio
import json
from pathlib import Path

import pytest
from tests.integration.test_device_terminal_offline_e2e import source
from tests.integration.test_external_agent_bridge import NativeComputer, accepted_work, until
from tests.integration.test_external_agent_bridge import bridge as bridge

ARTIFACTS = Path(__file__).resolve().parents[2] / "test-results" / "device-first-read"
ADMITTED = {
    "status": "running",
    "pending": True,
    "admitted": True,
    "shell": "/bin/zsh",
    "cwd": "/home/owner",
}


def _read_reply(case, run_id):
    """The device's answer to the first read: (result, error)."""
    if case == "refused":
        return None, {"code": "run_not_found", "message": "gone", "executed": False}
    if case == "uncertain":
        return {"status": "unknown", "reason": "native_result_not_confirmed"}, None
    if case == "other_run":
        return {"run_id": "another-run", "status": "succeeded", "pending": False}, None
    return {
        "run_id": run_id,
        "request_id": "first-read-case",
        "status": "failed",
        "pending": False,
        "exit_code": 128,
        "output": "fatal: not a git repository\n",
        "next_cursor": 29,
        "eof": True,
        # A receipt field of the same name: the admission's value is the one kept.
        "cwd": "/somewhere/else",
    }, None


@pytest.mark.parametrize("case", ["refused", "uncertain", "other_run", "same_run", "offline"])
async def test_first_read_adds_only_what_it_observed(bridge, case):
    peer = await NativeComputer(bridge).start()
    peer.hold = {"exec", "read"}
    try:
        async with accepted_work(bridge) as control:
            call = asyncio.create_task(
                bridge.service.local_devices.execute(
                    "terminal_exec",
                    {"device_id": bridge.device["device_id"], "command": "gh pr checks 1 --watch"},
                    request_id="first-read-case",
                    source=source(control),
                )
            )
            async def held(action):
                return any(c["action"] == action for c in peer.held.values())

            await until(lambda: held("exec"))
            [exec_command] = [c for c in peer.held.values() if c["action"] == "exec"]
            run_id = exec_command["run_id"]
            await peer.reply(
                exec_command, {**ADMITTED, "run_id": run_id, "request_id": exec_command["id"]}
            )
            await until(lambda: held("read"))
            [read_command] = [c for c in peer.held.values() if c["action"] == "read"]
            if case == "offline":
                await peer.socket.close()
            else:
                result, error = _read_reply(case, run_id)
                await peer.reply(read_command, result, error=error)
            try:
                outcome = await asyncio.wait_for(call, 10)
            except ValueError as error:
                outcome = {"raised": str(error)}
            row = await bridge.service.tasks.by_run(run_id)
            facts = {
                "case": case,
                "result": {k: v for k, v in outcome.items() if k not in {"device_id"}},
                "row_status": row.status,
                "completion": json.loads(row.completion_json) if row.completion_json else None,
            }
            ARTIFACTS.mkdir(parents=True, exist_ok=True)
            (ARTIFACTS / f"{case}.json").write_text(
                json.dumps(facts, sort_keys=True, indent=2, default=str) + "\n", encoding="utf-8"
            )
            if case == "other_run":
                assert outcome == {"raised": "local_terminal_run_mismatch"}, outcome
                return
            assert outcome["run_id"] == run_id
            assert outcome["admitted"] is True
            assert outcome["shell"] == ADMITTED["shell"] and outcome["cwd"] == ADMITTED["cwd"]
            if case == "same_run":
                assert outcome["status"] == "failed" and outcome["pending"] is False
                assert outcome["exit_code"] == 128
                assert "not a git repository" in outcome["output"]
                assert "error" not in outcome
            else:
                # R1, R2, R5: one lost observation; the admitted run is still running.
                assert outcome["status"] == "running" and outcome["pending"] is True, outcome
                assert "error" not in outcome and "uncertain" not in outcome, outcome
                assert facts["completion"] is None, facts
    finally:
        await peer.close()
