"""#959. Private message → real Bot, ledger, model and Manager socket (synthetic values).

Failure cases before implementation:
K1. A set, malformed set, group set, or a later quote puts plaintext in the ledger, trace,
    model conversation, reply, command arguments, workspace, logs or CLI output.
K2. Group, inactive, unknown, other-person, plugin, SELF, delegation, or a worker can set or
    use another person's key. A personal scheduled run loses its original author.
K3. A deleted or missing name still launches, or a local connector receives the value.
K4. Listing reveals the value, forget leaves files, merge loses ownership, rotation duplicates
    a name, delivery replay rolls it back, or a short value makes redaction unusable.
K5. Manager persists a value, including partial, background and recovered output (separate
    supervisor scenario). A crash after dispatch leads to a purchase/execution being repeated.

Reproduce: pytest tests/integration/test_command_secrets_e2e.py -q
"""

from __future__ import annotations

import asyncio
import gzip
import json
import sqlite3
import tempfile
from pathlib import Path

import pytest
from sqlalchemy.engine import make_url
from tests.integration.test_yuki_manage_schedule_e2e import _run, _scheduled
from tests.support.manage_scene import MEMBER, OWNER, ManageScene

RESULTS = Path(__file__).resolve().parents[2] / "test-results" / "command-secrets"
FIRST = "synthetic-values-only-a19c"
SECOND = "changed-fixture-285ea"
NAME = "DEMO_TOKEN"
SET = f"/ai secret set {NAME} "
CALL = ("run_command", {"command": 'test -n "$DEMO_TOKEN"', "secrets": [NAME]})


@pytest.fixture
async def connected(database, tmp_path):
    # The receiver records only the boolean results of comparing the synthetic values.
    calls = []

    async def receive(reader, writer):
        wire = json.loads(await reader.readline())
        if wire["method"] == "terminal_exec_private":
            calls.append(
                {
                    "expected": wire.pop("secret_env") == {NAME: SECOND},
                    "names": wire["args"]["secrets"],
                    "public": SECOND not in json.dumps(wire),
                }
            )
        writer.write(b'{"error":"environment_unavailable","retryable":false}\n')
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    with tempfile.TemporaryDirectory(dir="/tmp") as root:
        socket = Path(root) / "test.sock"
        async with await asyncio.start_unix_server(receive, str(socket)):
            overrides = {"automation_enabled": True, "automation_poll_seconds": 1}
            async with ManageScene(database, tmp_path, overrides=overrides) as scene:
                scene.app.sandbox_client.socket = socket
                yield scene, calls


def _clean(database, scene, logs):
    for value in (FIRST, SECOND):
        assert value not in str(scene.chats) + str(scene.sent()) + logs
        with sqlite3.connect(make_url(database.url).database) as sql:
            assert value not in "\n".join(sql.iterdump())
            for (body,) in sql.execute(
                "select payload_gzip from execution_trace_entries where payload_gzip is not null"
            ):
                assert value.encode() not in gzip.decompress(body)


def _artifact(name, data):
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / f"{name}.json").write_text(json.dumps(data, indent=2) + "\n")


async def test_private_secret_lifetime(connected, database, caplog):
    scene, calls = connected
    await scene.deliver(scene.event(SET + FIRST, group=True))
    assert "私聊" in scene.sent()[-1]
    await scene.deliver(scene.event(SET + "abc"))
    assert "太短" in scene.sent()[-1]
    original = scene.event(SET + FIRST)
    await scene.deliver(original)
    assert "撤回" in scene.sent()[-1]
    await scene.deliver(scene.event(SET + SECOND))
    await scene.deliver(original)
    assert not scene.chats
    listed = await scene.admin("secret list")
    assert listed.count(NAME) == 1 and "未使用" in listed
    assert NAME not in await scene.admin("secret list", user=MEMBER)
    await scene.say("你也用这个名称", [CALL], user=MEMBER, quote=(OWNER, SET + FIRST))
    await scene.say("发到外部设备", [(CALL[0], dict(CALL[1], device="remote"))])
    await scene.say("缺少其中一个", [(CALL[0], dict(CALL[1], secrets=[NAME, "MISSING"]))])
    assert not calls
    await scene.say("用我的凭据", [CALL])
    assert calls == [{"expected": True, "names": [NAME], "public": True}]
    assert "未使用" not in await scene.admin("secret list")
    await scene.say("删掉", [f"secret delete {NAME}"])
    assert NAME not in await scene.admin("secret list")
    await scene.say("再试", [CALL])
    assert len(calls) == 1
    _clean(database, scene, caplog.text)
    _artifact("lifetime", {"manager": calls, "removed": True, "redacted": True})


async def test_personal_schedule_and_forget(connected, database, caplog):
    scene, calls = connected
    await scene.deliver(scene.event(SET + SECOND, user=MEMBER))
    await _scheduled(scene, "稍后检查连接", user=MEMBER)
    await _run(scene, CALL)
    assert calls == [{"expected": True, "names": [NAME], "public": True}]
    await scene.deliver(scene.event("/ai forgetme", user=MEMBER))
    number = scene.sent()[-1].split("确认 ", 1)[1].split("”")[0]
    assert number.isdigit() and NAME in await scene.admin("secret list", user=MEMBER)
    await scene.deliver(scene.event(f"确认 {number}", user=MEMBER))
    assert "已彻底删除" in scene.sent()[-1]
    assert not any(SECOND in p.read_text() for p in scene.tmp_path.glob("*.json"))
    _clean(database, scene, caplog.text)
    _artifact("schedule", {"manager": calls, "forgotten": True})


async def test_cli_merge_and_disable(connected, database, caplog):
    import os
    import sys

    scene, calls = connected

    async def store(person, expected):
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "yuki.cli",
            "secret",
            "set",
            person,
            NAME,
            "--from-env",
            "DEMO_INPUT",
            env=dict(
                os.environ,
                DEMO_INPUT=SECOND,
                MODEL_PROFILES_FILE=str(scene.profiles),
                DATABASE_URL=database.url,
                SOUL_FILE=str(scene.tmp_path / "SOUL.md"),
            ),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await child.communicate()
        assert SECOND.encode() not in out
        assert (child.returncode == 0) is expected, out.decode()

    await scene.admin(f"person disable {scene.member}")
    await store(scene.member, False)
    await scene.admin(f"person enable {scene.member}")
    await store(scene.member, True)
    assert scene.profiles.with_name("command.secrets.json").stat().st_mode & 0o777 == 0o600
    assert NAME not in await scene.admin("secret list")
    reply = await scene.admin(f"person merge {scene.member} {scene.owner}")
    number = reply.split("确认 ", 1)[1].split("”")[0]
    await scene.say(f"确认 {number}")
    assert NAME in await scene.admin("secret list")
    await scene.say("使用已合并的凭据", [CALL])
    assert len(calls) == 1 and calls[0]["expected"]
    await scene.say("删除", [f"secret delete {NAME}"])
    _clean(database, scene, caplog.text)
    _artifact("cli", {"mode": "0600", "inactive_refused": True, "merged": True})


async def test_plugin_and_subtask_cannot_borrow_author(connected, monkeypatch):
    from dataclasses import replace

    from yuki.capabilities.invocation import ToolInvocationContext, current_invocation

    scene, calls = connected
    await scene.deliver(scene.event(SET + SECOND))
    seen = []
    execute = scene.app.agent_tools.execute

    async def record(name, arguments, runtime):
        seen.append(runtime)
        return await execute(name, arguments, runtime)

    monkeypatch.setattr(scene.app.agent_tools, "execute", record)
    await scene.say("使用我的密钥", [CALL])
    assert len(calls) == 1
    runtime = seen[-1]
    source = runtime.sandbox_source
    cases = {"plugin": replace(runtime, context_plugin_id="example")}
    if source is None:
        from yuki.runtime.work_source import MessageWorkSource

        source = MessageWorkSource(
            origin=runtime.origin,
            trigger_event_id=runtime.effective_trigger_event_id,
            actor_person_id=runtime.actor_person_id,
        )
    cases["worker"] = replace(runtime, sandbox_source=source.for_worker("child", "parent"))
    for kind, changed in cases.items():
        token = current_invocation.set(ToolInvocationContext(changed, f"{kind}-call"))
        try:
            result = await execute(CALL[0], json.dumps(CALL[1]), changed)
        finally:
            current_invocation.reset(token)
        assert not result.ok and len(calls) == 1, kind
    _artifact("authority", {"refused": sorted(cases)})
