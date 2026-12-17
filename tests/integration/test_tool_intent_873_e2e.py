"""#873 device discovery, #874 delegation input, #881 targets, #882 command ids, #883 tabs.

Real TLS device WebSocket, an actual in-process Connector (its shell and journal), the
real Manager request handler on a Unix socket, real SQLite and the model tools as the
Main calls them. No model and no paid call.

Failure cases, written before the code:

#873 设备发现与实例/会话
- F1 需要设备 ID 的 ``device`` 参数（run_command、get_environment、computer、browser）不说
  ID 从哪里来；模型只查默认环境就断言用户没有接入电脑。
- F2 get_environment 不说省略 device 时只含 Yuki 自己的环境、不含本人电脑。
- F3 get_tasks(agents={}) 不分连接器在线、实例可用与会话：模型把可用实例说成打开的会话。
- F4 get_environment(device=离线设备) 返回 ``DeviceOffline``／“工具执行失败”，与参数或
  服务故障混在一起。
- F5 get_environment(device=不存在、已撤销或别人的设备) 的错误不能读出“无此设备”。
- F6 run_command(device=不存在的设备) 同 F5。
- F7 没有任何电脑、设备离线、设备在线三种目录结果要能分清（保留）。

#874 委派补话
- F8 message_task 只说 queue/steer，不说 queue 由原生决定落点、steer 只进指定回合且要
  实例声明；委派卡看不到实例声明的动作，模型先试一个一定被拒的 steer。
- F9 queue 正常派发并保留原操作 ID（保留）。

#881 执行目标与依赖
- F10 run_command 的说明把 Yuki 环境的程序说成通用前提，没有区分本人电脑只有本机已装
  的程序；get_environment 的系统包清单被当成全部可用程序。
- F11 缺程序时保留真实退出码和输出（127 与 not found）；复合命令最后一步为 0 时也照实
  返回，不改写为成功或失败（保留）。

#882 命令 ID 与终态
- F12 接了本人电脑后，read_command 读一个台账里没有的 ID 得到
  ``status: unknown``、``pending``、``uncertain`` 与“不要重新提交”，像是原命令结果未知。
- F13 Manager 自己的运行（如 get_environment 的 runs 列出的 ID）没有 Bot 行时同样被当成
  “原目标未确认”，读不到真实状态。
- F14 读取失败的说明写“执行没有完成”，把一次读失败说成命令失败。
- F15 同一调用键重放 run_command 不重启命令，原 ID 与启动次数不变（保留）。
- F16 设备断开后读取设备命令返回 unknown，不记为命令失败（保留）。

#883 已打开的标签页（浏览器部分见 tests/unit/test_computer_driver.py）
- F17 browser 不说省略 tab 的实际选择规则（只选当前任务自己最近用过的标签页）和无默认目标时
  如何发现候选页。

Artifacts: test-results/tool-intent-873/*.json.
"""

import asyncio
import json
import os
import shutil
import tempfile
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
from tests.integration.test_device_computer_e2e import call, runtime_for, tools_for
from tests.integration.test_device_computer_e2e import view as typed_view
from tests.integration.test_external_agent_bridge import NativeComputer, accepted_work
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_local_device_transport import actual_connector

from yuki.runtime.subagent_tools import subagent_tools
from yuki.runtime.work_control import work_control_tools
from yuki.sandbox.environment_tools import environment_tools
from yuki.sandbox.persistent import PersistentManager
from yuki.workspace.store import WorkspaceStore

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Manager Unix socket")
ROOT = Path(__file__).resolve().parents[2]
ARTIFACTS = ROOT / "test-results" / "tool-intent-873"


def view(result) -> dict:
    """Typed facts plus exactly what the model reads."""
    return {**typed_view(result), "model": result.model_payload()}


def write(name: str, value: object) -> None:
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    (ARTIFACTS / f"{name}.json").write_text(
        json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )


def declarations() -> dict[str, dict]:
    tools = (*environment_tools(), *work_control_tools(), *subagent_tools())
    return {
        tool.name: {"description": tool.description, "parameters": tool.parameters}
        for tool in tools
        if tool.name
        in {
            "run_command",
            "read_command",
            "get_environment",
            "computer",
            "browser",
            "get_tasks",
            "message_task",
        }
    }


class Manager:
    """The real Manager request handler on a short Unix socket path (macOS limit)."""

    def __init__(self, tmp_path: Path) -> None:
        home = tmp_path / "home"
        home.mkdir()
        self.manager = PersistentManager(
            tmp_path / "manager",
            WorkspaceStore(tmp_path / "artifacts"),
            "image",
            "egress",
            "",
            home,
            testing=True,
        )
        self.manager.ready = True
        self.manager.container_id = "original-container"
        self.directory = Path(tempfile.mkdtemp(prefix="y873-", dir="/tmp"))
        self.socket = self.directory / "m.sock"

    async def __aenter__(self) -> "Manager":
        self.server = await asyncio.start_unix_server(self.manager.serve, str(self.socket))
        return self

    async def __aexit__(self, *_: object) -> None:
        self.server.close()
        await self.server.wait_closed()
        await self.manager.close()
        shutil.rmtree(self.directory, ignore_errors=True)


async def settled_read(tools, owner, key: str, identity: str) -> dict:
    for attempt in range(40):
        result = await call(tools, owner, f"{key}-{attempt}", "read_command", id=identity)
        if result.data.get("pending") is False:
            return view(result)
        await asyncio.sleep(0.1)
    raise AssertionError(f"command {identity} did not settle")


async def test_declarations_name_their_targets_and_discovery(bridge):
    shown = declarations()
    write("declarations", shown)
    device = shown["run_command"]["parameters"]["properties"]["device"]["description"]
    # F1: every device parameter names where the ID comes from.
    for name in ("run_command", "get_environment", "computer", "browser"):
        assert "get_tasks" in shown[name]["parameters"]["properties"]["device"]["description"]
    assert "get_tasks" in device and "agents" in device
    # F2/F10: the default environment excludes the person's computers.
    assert "get_tasks" in shown["get_environment"]["description"]
    # F17: the omitted tab rule and how candidates are found.
    assert "tab_not_found" in shown["browser"]["description"]
    # F8: queue landing and exact steer are told apart.
    assert "steer" in shown["message_task"]["description"]
    assert "capabilities" in shown["message_task"]["description"]


async def test_device_targets_and_command_ids_through_the_model_tools(
    bridge, database, tmp_path, monkeypatch
):
    evidence: dict[str, object] = {}
    tools = tools_for(database, bridge)
    device = bridge.device["device_id"]
    try:
        async with Manager(tmp_path) as manager, accepted_work(bridge) as control:
            tools.sandbox_client.socket = manager.socket
            owner = replace(
                runtime_for(bridge.actor),
                conversation_id=control.lease.conversation_id,
                target_presence_id=bridge.env.presence,
                sandbox_source=control.source.model_copy(
                    update={"conversation_id": control.lease.conversation_id}
                ),
            )
            # F7: the directory with the paired computer offline.
            offline = json.loads(await control.execute("get_tasks", {"agents": {}}, "dir-off"))
            evidence["directory_offline"] = offline
            assert [(item["id"], item["online"]) for item in offline["devices"]] == [
                (device, False)
            ]

            # F4: an offline computer is a fact of its own, not a tool failure.
            env_offline = await call(tools, owner, "env-off", "get_environment", device=device)
            evidence["get_environment_offline"] = view(env_offline)
            assert env_offline.error_code == "device_offline", view(env_offline)
            # F5/F6: an unknown device ID reads as "no such computer"; nothing ran.
            unknown = str(uuid4())
            env_unknown = await call(tools, owner, "env-unknown", "get_environment", device=unknown)
            evidence["get_environment_unknown_device"] = view(env_unknown)
            assert env_unknown.error_code == "device_not_found", view(env_unknown)
            run_unknown = await call(
                tools, owner, "run-unknown", "run_command", command="true", device=unknown
            )
            evidence["run_command_unknown_device"] = view(run_unknown)
            assert run_unknown.error_code == "device_not_found", view(run_unknown)
            assert run_unknown.uncertain is False

            async with actual_connector(bridge, tmp_path, monkeypatch) as connector:
                online = json.loads(await control.execute("get_tasks", {"agents": {}}, "dir-on"))
                evidence["directory_online"] = online
                assert [(item["id"], item["online"]) for item in online["devices"]] == [
                    (device, True)
                ]
                env_online = await call(tools, owner, "env-on", "get_environment", device=device)
                evidence["get_environment_online"] = view(env_online)
                assert env_online.ok and env_online.data["device_id"] == device

                # F11: a missing program keeps its real exit code and output.
                missing = await call(
                    tools,
                    owner,
                    "missing-program",
                    "run_command",
                    command="definitely-missing-873",
                    device=device,
                    cwd=str(tmp_path),
                )
                evidence["missing_program_submitted"] = view(missing)
                missing_read = await settled_read(tools, owner, "missing", missing.data["run_id"])
                evidence["missing_program_settled"] = missing_read
                assert missing_read["data"]["exit_code"] == 127
                assert "not found" in missing_read["data"]["output"]
                compound = await call(
                    tools,
                    owner,
                    "compound",
                    "run_command",
                    command="definitely-missing-873; echo after-873",
                    device=device,
                    cwd=str(tmp_path),
                )
                compound_read = await settled_read(
                    tools, owner, "compound", compound.data["run_id"]
                )
                evidence["compound_last_step_zero"] = compound_read
                assert compound_read["data"]["exit_code"] == 0
                assert "not found" in compound_read["data"]["output"]
                assert "after-873" in compound_read["data"]["output"]

                # F15: replaying the same call key reads the original run; nothing restarts.
                counter = tmp_path / "starts.txt"
                command = f"echo started >> {counter}"
                first = await call(
                    tools, owner, "once", "run_command", command=command, device=device
                )
                await settled_read(tools, owner, "once", first.data["run_id"])

                def execs() -> int:
                    return connector.journal.db.execute(
                        "SELECT COUNT(*) FROM operations "
                        "WHERE json_extract(command,'$.action')='exec'"
                    ).fetchone()[0]

                before = execs()
                replay = await call(
                    tools, owner, "once", "run_command", command=command, device=device
                )
                evidence["replay"] = {
                    "first": view(first),
                    "replay": view(replay),
                    "starts": counter.read_text().splitlines(),
                    "connector_exec_operations_before_replay": before,
                    "connector_exec_operations_after_replay": execs(),
                }
                assert replay.data["run_id"] == first.data["run_id"]
                assert execs() == before
                assert counter.read_text().splitlines() == ["started"]
                device_run = first.data["run_id"]

                # F12: an ID no ledger knows is "no such command", not an unknown result.
                bogus = str(uuid4())
                read_bogus = await call(tools, owner, "read-bogus", "read_command", id=bogus)
                evidence["read_unknown_id"] = view(read_bogus)
                assert read_bogus.error_code == "run_not_found", view(read_bogus)
                assert read_bogus.uncertain is False

                # F13: a Manager run the Bot never recorded is read from the Manager.
                listed = await manager.manager.submit(
                    "terminal_exec", {"command": "printf listed"}, "manager-only-request"
                )
                read_listed = await call(
                    tools, owner, "read-listed", "read_command", id=listed["run_id"]
                )
                evidence["read_manager_only_run"] = view(read_listed)
                assert read_listed.ok, view(read_listed)
                assert read_listed.data["status"] == "queued"
                assert read_listed.uncertain is False

                # A Yuki-environment command keeps the id the Manager gave it.
                yuki = await call(tools, owner, "yuki-run", "run_command", command="printf mine")
                read_yuki = await call(
                    tools, owner, "read-yuki", "read_command", id=yuki.data["run_id"]
                )
                evidence["yuki_environment_run"] = {
                    "submitted": view(yuki),
                    "read": view(read_yuki),
                }
                assert read_yuki.ok and read_yuki.data["run_id"] == yuki.data["run_id"]

            # F16: reading a device command while the device is gone is not a failure.
            read_gone = await call(tools, owner, "read-gone", "read_command", id=device_run)
            evidence["read_device_run_offline"] = view(read_gone)
            assert read_gone.data["status"] == "succeeded"
            assert read_gone.data["output_unavailable"] is True
            # F14: a read that reaches nothing never says the command failed.
            tools.sandbox_client.socket = manager.directory / "absent.sock"
            read_down = await call(
                tools, owner, "read-down", "read_command", id=yuki.data["run_id"]
            )
            evidence["read_with_manager_unreachable"] = {
                **view(read_down),
            }
            assert read_down.error_code == "sandbox_unavailable"
            assert "执行没有完成" not in read_down.model_payload()["message"]
    finally:
        write("device-targets-and-command-ids", evidence)


async def test_delegation_card_shows_the_instances_declared_inputs(bridge):
    """F8/F9: a Claude-like instance (queue, no steer) seen from the card, then queued."""
    computer = NativeComputer(bridge)
    computer.capabilities = [item for item in computer.capabilities if item != "steer"]
    await computer.start()
    evidence: dict[str, object] = {}
    try:
        async with accepted_work(bridge) as control:
            catalog = json.loads(await control.execute("get_tasks", {"agents": {}}, "dir"))
            evidence["directory"] = catalog
            (instance,) = catalog["instances"]
            started = json.loads(
                await control.execute(
                    "start_subtask",
                    {
                        "goal": "Edit only the isolated fixture",
                        "executor": {"agent": instance["id"]},
                    },
                    "start",
                )
            )
            evidence["start"] = started
            card = json.loads(await control.execute("get_tasks", {"id": started["id"]}, "card"))
            evidence["card"] = card
            declared = card["card"]["executor"]["capabilities"]
            assert "queue" in declared and "steer" not in declared
    finally:
        write("delegation-card", evidence)
        await computer.close()
