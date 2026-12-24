"""What the model reads about a command that is over, and about a read that found nothing.

Failures to reproduce before implementation
- A command stopped at its own timeout, cancelled, or cut off when the environment was
  rebuilt or stopped answers read_command with "这次读取没有结果，不代表原命令失败": the
  model reads on or starts it again, though the run is over and its output is in the result.
- The same fact from run_command or control_command reads as "执行没有完成" or "控制没有执行".
- The opposite mistake: a read whose answer really is unknown (terminal reconnecting, an
  unreachable Manager), or an ID nobody issued, is told as an ended command.
- A command refused before it ran is told as one that ran and ended.

The Manager, its records and its socket are real; only the environment is absent, so each
run is ended here the way the Manager's own code ends it.
Artifact: test-results/command-end-reason.json.
"""

import asyncio
import json
import os
import tempfile
import time
from pathlib import Path
from uuid import uuid4

import pytest
from tests.conftest import make_settings
from tests.integration.test_device_computer_e2e import call, runtime_for
from tests.support.canonical_identity import ensure_person
from tests.support.service_dependencies import tool_dependencies

from yuki.memory.repository import MemoryFactRepository
from yuki.memory.service import MemoryFactService
from yuki.persistence.repositories import EventLedgerRepository
from yuki.sandbox.persistent import PersistentManager
from yuki.services.agent_tools import AgentToolService
from yuki.workspace.store import WorkspaceStore

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Manager uses a Unix socket")
ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "command-end-reason.json"
UNKNOWN = "这次读取没有结果，不代表原命令失败"


@pytest.fixture
async def scene(database, tmp_path):
    manager = PersistentManager(
        tmp_path / "manager",
        WorkspaceStore(tmp_path / "artifacts"),
        "image",
        "egress",
        "",
        tmp_path / "home",
        testing=True,
    )
    settings = make_settings(database.url)
    tools = AgentToolService(
        settings=settings,
        ledger=EventLedgerRepository(database),
        memories=MemoryFactService(MemoryFactRepository(database)),
        **tool_dependencies(database, settings),
    )
    async with database.immediate_session() as writer:
        person = await ensure_person(writer, "10001")
    runtime = runtime_for(person)
    # Short socket paths work on macOS too.
    with tempfile.TemporaryDirectory(prefix="yk-") as folder:
        path = Path(folder) / "m.sock"
        tools.sandbox_client.socket = path
        async with await asyncio.start_unix_server(manager.serve, str(path)):
            yield manager, tools, runtime
        await manager.close()


def running(manager):
    identity = str(uuid4())
    with manager.db:
        manager.db.execute(
            "INSERT INTO jobs VALUES (?,?,?,?,?,?,?)",
            (identity, f"call-{identity}", "digest", "{}", "running", "{}", time.time()),
        )
        manager.db.execute(
            "INSERT INTO environment_jobs VALUES (?,?,?,?,?)",
            (identity, "terminal_exec", "session", "container", 1),
        )
    return identity


async def test_an_ended_command_says_so_and_why(scene):
    manager, tools, runtime = scene
    ends = {
        "timeout": ("failed", "命令已经结束：超过 timeout_seconds 设的时限，被停止"),
        "cancelled": ("cancelled", "命令已经结束：被取消"),
        "environment_restored": ("failed", "命令已经结束：环境还原或重建，运行中断"),
        "environment_stopped": ("failed", "命令已经结束：环境停止，运行中断"),
        # A reason without its own words still says that the command is over.
        "FileNotFoundError": ("failed", "命令已经结束：FileNotFoundError"),
    }
    seen = {}
    for error, (state, message) in ends.items():
        run = running(manager)
        manager.finish(run, state, {"exit_code": -9, "error": error, "output": "half done"})
        for name, options in (("read_command", {}), ("control_command", {"action": "cancel"})):
            result = await call(tools, runtime, f"{name}-{error}", name, id=run, **options)
            shown = result.model_payload()
            assert (shown["message"], shown["error"]) == (message, error), (name, shown)
            assert shown["status"] == state and shown["output"] == "half done"
        seen[error] = shown

    # Cancelled while it was still queued: the control itself did what was asked.
    queued = running(manager)
    with manager.db:
        manager.db.execute("UPDATE environment_jobs SET dispatched=0 WHERE id=?", (queued,))
    shown = (
        await call(tools, runtime, "queued", "control_command", id=queued, action="cancel")
    ).model_payload()
    assert shown["message"] == "命令已经结束：启动前被取消，没有执行"
    seen["cancelled_before_launch"] = shown

    waiting = running(manager)
    shown = (
        await call(
            tools, runtime, "reconnecting", "control_command", id=waiting, action="interrupt"
        )
    ).model_payload()
    assert shown["error"] == "terminal_reconnecting" and shown["message"] == "控制没有执行"
    missing = (
        await call(tools, runtime, "missing", "read_command", id=str(uuid4()))
    ).model_payload()
    assert missing["message"] == "没有这个命令 id；用 run_command 返回的 id"
    tools.sandbox_client.socket = Path("/nonexistent/manager.sock")
    unknown = (await call(tools, runtime, "unknown", "read_command", id=waiting)).model_payload()
    assert unknown["error"] == "sandbox_unavailable" and unknown["message"] == UNKNOWN
    seen.update(reconnecting=shown, missing=missing, unknown=unknown)
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(json.dumps(seen, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
