"""Race Manager launch with close over its real socket and durable completion outbox.

Failure cases before the fix:
- Close while execd creates a PTY publishes cancelled_before_launch, but the
  returning launch revives the job, runs the command or leaks the unused PTY.
- A repeated launch or close replaces the original result or emits a second receipt.
- A normal launch no longer attaches to its PTY or loses its successful receipt.
"""

import asyncio
import json
import os
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from tests.unit.test_terminal_environment import manager_at

from yuki.sandbox.client import SandboxClient

ARTIFACTS = Path("test-results/terminal-dispatch-close")


def save_trace(case, trace):
    ARTIFACTS.mkdir(exist_ok=True, parents=True)
    (ARTIFACTS / f"{case}.json").write_text(json.dumps(trace, indent=2) + "\n")


@pytest.mark.skipif(os.name != "posix", reason="Unix socket Manager")
@pytest.mark.parametrize("race", [True, False], ids=["close-during-launch", "normal"])
async def test_terminal_dispatch_close(tmp_path, race):
    manager = manager_at(tmp_path)
    trace = []
    case = "close-during-launch" if race else "normal"
    try:
        with tempfile.TemporaryDirectory(prefix="yk-") as folder:
            socket = Path(folder) / "m.sock"
            async with await asyncio.start_unix_server(manager.serve, str(socket)):
                client = SandboxClient(socket)
                queued = await client.execute(
                    "terminal_exec", {"command": "true", "tty": True}, request_id=case
                )
                trace.append({"queued": queued})
                run_id = manager.queue.get_nowait()
                assert queued["run_id"] == run_id and queued["status"] == "queued"

                async def close():
                    return await client.execute(
                        "terminal_control",
                        {"run_id": run_id, "action": "close"},
                        request_id=f"worker-close:{run_id}",
                    )

                async def request(method, path, body=None):
                    trace.append({"method": method, "path": path})
                    if method == "POST":
                        assert path == "/pty"
                        if race:
                            # Close completes before the PTY allocation returns to launch.
                            cancelled = await close()
                            trace.append({"close": cancelled})
                            assert cancelled["status"] == "cancelled"
                            assert cancelled["error"] == "cancelled_before_launch"
                        return {"session_id": "original-pty"}
                    assert (method, path) == ("DELETE", "/pty/original-pty")
                    return {}

                async def connect(session, *, tty):
                    trace.append({"attach": session, "tty": tty})
                    return AsyncMock()

                manager.execd = SimpleNamespace(request=request, connect=connect)
                await manager.launch(run_id)
                await manager.launch(run_id)
                after = manager.get(run_id)
                trace.append({"after_launch": after})
                attached = [item["attach"] for item in trace if "attach" in item]
                deleted = [item["path"] for item in trace if item.get("method") == "DELETE"]
                if race:
                    assert after["status"] == "cancelled"
                    assert not attached and deleted == ["/pty/original-pty"]
                else:
                    assert after["status"] == "running"
                    assert attached == ["original-pty"] and not deleted
                    assert manager.finish(run_id, "succeeded", {"exit_code": 0})

                result = manager.get(run_id)
                assert await close() == result

                async def receipts():
                    page = await client.execute("list_code_completions", {}, request_id="list")
                    trace.append({"outbox": page})
                    return page["events"]

                assert await receipts() == [
                    {"run_id": run_id, "request_id": case, "result": result}
                ]
                await client.execute("ack_code_completion", {"run_id": run_id}, request_id="ack")
                assert await close() == result
                assert await receipts() == []
    finally:
        await manager.close()
        save_trace(case, trace)
