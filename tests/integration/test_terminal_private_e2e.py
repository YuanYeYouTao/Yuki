"""#959: pass synthetic values to just one command and keep them off disk and out of output.

Failure cases before implementation:
- A value reaches the Manager job, its spec, the execd launch command, the websocket output,
  a segment, response, status or completion; stderr, a split at a read boundary, overlapping
  matches or the final bytes escape masking. A partial value leaks in a live terminal read.
- A stalled interactive program sees its own secrets as stdin or hangs waiting for a prompt
  that has no newline. The outer PTY echoes a value, or the requested inner PTY is missing.
- A missing, empty or mismatched value starts a command, including via the normal endpoint.
- A malformed map of names and values gets written as part of an ordinary job payload.
- A timeout leaves a running receipt, loses the exit status, or writes unmasked error output.
- Cancellation or loss of the Manager before launch runs a queued job without its values.
- A repeated request runs twice, changes an already queued job, or loses its original receipt.
- A Manager restart after dispatch loses the masked output or executes the command again.
- A container with an older Supervisor forwards the secret handoff to an ordinary program.
- An ordinary command no longer works, or receives the last command's environment.

Real Unix socket, Manager database, isolated Supervisor and child processes. Only the execd
HTTP/websocket bridge is replaced. Reproduce with pytest on this file. Evidence goes to
test-results/terminal-private-e2e.json.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shlex
import sys
import tempfile
from pathlib import Path

import pytest

from yuki.sandbox.client import SandboxClient
from yuki.sandbox.persistent import PersistentManager
from yuki.workspace.store import WorkspaceStore

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Manager requires POSIX")
ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "src/yuki/sandbox/environment_supervisor.py"
ARTIFACT = ROOT / "test-results/terminal-private-e2e.json"
RESULTS = {}
FAKES = {"ONE": "example-alpha", "TWO": "alpha-beta", "THREE": "example-alpha-omega"}
PUBLIC = "[密钥:ONE]"


@pytest.fixture(scope="module", autouse=True)
def evidence():
    yield
    ARTIFACT.parent.mkdir(exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "suite": "tests/integration/test_terminal_private_e2e.py",
                "sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                "cases": RESULTS,
            },
            indent=2,
            sort_keys=True,
            ensure_ascii=False,
        )
        + "\n"
    )


def clean(data: bytes):
    for value in FAKES.values():
        assert value.encode() not in data


class Channel:
    def __init__(self, process):
        self.process = process
        self.received = bytearray()

    async def send(self, data):
        frame = json.loads(data)
        assert frame["type"] == "stdin"
        self.process.stdin.write(frame["data"].encode())
        await self.process.stdin.drain()

    async def __aiter__(self):
        while part := await self.process.stdout.read(8192):
            self.received += part
            yield part

    async def close(self):
        self.process.stdin.close()


class LocalExecd:
    """Run the Manager's actual launch command with the mounted paths relocated."""

    def __init__(self, root, script):
        self.root, self.script = root, script
        self.launches = []
        self.channels = []

    async def request(self, method, path, data=None):
        if method == "POST":
            clean(json.dumps(data).encode())
            self.launches.append(data["command"])
            return {"session_id": str(len(self.launches))}
        assert method == "DELETE"
        return {}

    async def connect(self, session, *, tty):
        assert not tty, "the transport, unlike the inner terminal, must not echo input"
        line = self.launches[int(session) - 1].replace(
            "/opt/yuki-runtime/supervisor.py", str(self.script)
        )
        line = line.replace("/var/lib/yuki-runtime", str(self.root))
        cmd = shlex.split(line)
        assert cmd[:2] == ["exec", "/usr/local/bin/python"]
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            *cmd[2:],
            cwd=self.script.parent,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env={"PATH": os.defpath, "HOME": str(self.root), "LC_ALL": "C"},
        )
        channel = Channel(proc)
        self.channels.append(channel)
        return channel


class Scene:
    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        self.script = tmp_path / "supervisor.py"
        runtime = tmp_path / "manager/environment-jobs"
        self.script.write_text(SCRIPT.read_text().replace("/var/lib/yuki-runtime", str(runtime)))
        self.bridge = LocalExecd(runtime, self.script)
        self.open()

    def open(self):
        self.manager = PersistentManager(
            self.tmp / "manager",
            WorkspaceStore(self.tmp / "artifacts"),
            "image",
            "egress",
            "",
            self.tmp / "home",
            testing=True,
        )
        self.manager.execd = self.bridge
        self.manager.ready = True
        self.manager.container_id = "same"
        self.manager.wait_result = self.immediate

    async def immediate(self, run_id):
        return self.manager.get(run_id)

    async def call(self, method, args, request_id="request", **extra):
        with tempfile.TemporaryDirectory(prefix="yk-") as folder:
            path = str(Path(folder) / "m.sock")
            async with await asyncio.start_unix_server(self.manager.serve, path):
                reader, writer = await asyncio.open_unix_connection(path)
                data = dict(method=method, args=args, request_id=request_id, **extra)
                writer.write(json.dumps(data).encode() + b"\n")
                await writer.drain()
                result = await reader.readline()
                writer.close()
                await writer.wait_closed()
                clean(result)
                return json.loads(result)

    def args(self, code, tty=False):
        return dict(
            command="exec " + shlex.join([sys.executable, "-I", "-c", code]),
            tty=tty,
            secrets=list(FAKES),
            cwd=str(self.tmp),
        )

    async def start(self, args, **kwargs):
        return await self.call(
            "terminal_exec_private", args, secret_env=kwargs.pop("values", FAKES), **kwargs
        )

    async def launch(self):
        run = self.manager.queue.get_nowait()
        await self.manager.launch(run)
        self.manager.queue.task_done()
        return run

    async def ended(self):
        channel = self.bridge.channels[-1]
        async with asyncio.timeout(10):
            await channel.process.wait()
            await asyncio.gather(*self.manager.pumps.values())
        clean(channel.received)
        await self.manager.reconcile(self.manager.active()[0])

    def verify(self):
        for path in self.manager.root.rglob("*"):
            if path.is_file():
                clean(path.read_bytes())
        clean(json.dumps(self.manager.completions.pending()).encode())


@pytest.fixture
async def scene(tmp_path):
    item = Scene(tmp_path)
    try:
        yield item
    finally:
        for channel in item.bridge.channels:
            if channel.process.returncode is None:
                channel.process.terminate()
                await channel.process.wait()
        await item.manager.close()


@pytest.mark.parametrize("private", [False, True])
async def test_only_initial_observation_is_optional(scene, private):
    observed = []

    async def observe(run_id):
        observed.append(run_id)
        return scene.manager.get(run_id)

    class Values:
        async def for_command(self, source, names):
            return FAKES

    scene.manager.wait_result = observe
    args = scene.args("print('finished')")
    if not private:
        del args["secrets"]
    with tempfile.TemporaryDirectory(prefix="yk-") as folder:
        socket = Path(folder) / "m.sock"
        client = SandboxClient(socket)
        client.command_secrets = Values()
        async with await asyncio.start_unix_server(scene.manager.serve, str(socket)):

            async def start(key, **options):
                return await client.execute("terminal_exec", args | options, request_id=key)

            first = await start("first", wait_for_result=False)
            assert first.get("status") == "queued", first
            assert await start("first", wait_for_result=False) == first
            second = await start("second")
            assert observed == [second["run_id"]]
            assert second["run_id"] != first["run_id"]
            for receipt in (first, second):
                run = await scene.launch()
                assert run == receipt["run_id"]
                await scene.ended()
                result = await client.execute(
                    "terminal_read", {"run_id": run}, request_id="read-" + run
                )
                assert result["status"] == "succeeded" and "finished" in result["output"]
            assert scene.manager.queue.empty()
            scene.verify()


async def test_a_split_then_background_output_never_records_the_values(scene):
    startup = """import os, time
first, second, third = map(os.environ.get, ('ONE','TWO','THREE'))
os.write(1, b'ready ' + first[:9].encode())
time.sleep(1.2)
os.write(2, (first[9:]+' '+third+' '+first+second[5:]+' end').encode())
raise SystemExit(7)
"""
    args = scene.args(startup)
    prior = await scene.start(args)
    assert prior["status"] == "queued"
    scene.verify()
    # A retry sees its original queue entry, even after credentials rotate.
    assert await scene.start(args, values=dict.fromkeys(FAKES, "changed-value")) == prior
    assert (await scene.start(scene.args("pass")))["error"] == "idempotency_conflict"
    run = await scene.launch()
    assert run == prior["run_id"] and scene.manager.queue.empty()
    async with asyncio.timeout(8):
        while not (read := await scene.call("terminal_read", {"run_id": run})).get("output"):  # noqa: ASYNC110
            await asyncio.sleep(0.04)
    assert read["output"] == "ready "
    scene.verify()
    await scene.ended()
    result = await scene.call("terminal_read", {"run_id": run})
    text = result["output"]
    assert result["status"] == "failed" and result["exit_code"] == 7
    assert PUBLIC in text and "[密钥:THREE]" in text and text.endswith(" end")
    assert "beta" not in text and "omega" not in text
    scene.verify()
    await scene.manager.close()
    scene.open()
    assert (await scene.start(args))["output"] == text
    assert len(scene.bridge.launches) == 1 and scene.manager.queue.empty()
    scene.verify()
    RESULTS["split_background"] = {"output": text, "restarted": True, "launches": 1}


async def test_inner_terminal_gets_user_input_and_ordinary_runs_get_no_secrets(scene):
    args = scene.args(
        "import os; assert os.isatty(0); print('prompt>',end='',flush=True); "
        "print(input(),os.environ['ONE'])",
        tty=True,
    )
    queued = await scene.start(args)
    run = await scene.launch()
    assert run == queued["run_id"]
    async with asyncio.timeout(6):
        while "prompt>" not in scene.manager.output(run)["output"]:  # noqa: ASYNC110
            await asyncio.sleep(0.05)
    await scene.call("terminal_control", {"run_id": run, "action": "input", "text": "hello\n"})
    await scene.ended()
    result = scene.manager.get(run)
    assert "hello" in result["output"] and PUBLIC in result["output"] and result["exit_code"] == 0
    plain = scene.args("import os; print('ONE' in os.environ)")
    del plain["secrets"]
    await scene.call("terminal_exec", plain, "ordinary")
    ordinary = await scene.launch()
    await scene.ended()
    assert scene.manager.get(ordinary)["output"].strip() == "False"
    scene.verify()
    RESULTS["tty"] = {"inner_tty": True, "input": "hello", "inherited": False}


async def test_missing_or_cancelled_keys_cannot_run_and_an_old_supervisor_cannot_read_them(scene):
    args = scene.args("from pathlib import Path; Path('ran').touch()")
    for values in ({}, {"ONE": "unmatched"}, {**FAKES, "ONE": ""}):
        assert "error" in await scene.start(args, values=values)
    assert "error" in await scene.call("terminal_exec", args)
    assert "error" in await scene.start({**args, "secrets": FAKES})
    assert scene.manager.queue.empty()
    cancelled = await scene.start(args, request_id="cancel")
    await scene.call("terminal_control", {"run_id": cancelled["run_id"], "action": "cancel"})
    await scene.launch()
    assert not scene.bridge.launches
    queued = await scene.start(args, request_id="lost")
    await scene.manager.close()
    scene.open()
    await scene.manager.launch(queued["run_id"])
    lost = scene.manager.get(queued["run_id"])
    assert lost["status"] == "failed" and lost["error"] == "secrets_unavailable"
    assert not scene.bridge.launches
    scene.script.write_text(
        scene.script.read_text()
        + """
def main():  # old entry point
    Path('ran').touch()
globals().pop('private_main', None)
"""
    )
    await scene.start(args, request_id="old-image")
    old = await scene.launch()
    await scene.ended()
    assert scene.manager.get(old)["status"] == "failed"
    assert not (scene.tmp / "ran").exists()
    scene.verify()
    RESULTS["not_started"] = {"lost": lost["error"], "cancelled": True, "older_image": "refused"}


async def test_private_timeout_reports_actual_exit_and_keeps_masked_output(scene):
    args = scene.args("import os,time; print(os.environ['ONE'],flush=True); time.sleep(5)")
    args["timeout_seconds"] = 1
    await scene.start(args)
    run = await scene.launch()
    await scene.ended()
    result = scene.manager.get(run)
    assert result["status"] == "failed" and result["error"] == "timeout"
    assert result["exit_code"] != 0 and PUBLIC in result["output"]
    scene.verify()
    RESULTS["timeout"] = {"exit": result["exit_code"], "output": result["output"]}
