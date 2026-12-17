"""A viewed file that later changes no longer ends the turn (#877).

Failure cases, written before the change:

* S1 after ``view_file``, deleting the viewed file (cleanup) makes the next model
  request fail with ``WorkspaceError`` instead of continuing;
* S2 replacing the file under the same name sends the old pixels again, or sends
  the new bytes under the old observation (substitution), or skips the check;
* S3 a permission change or an unavailable Manager is fatal, or its reason is lost;
* S4 an unchanged viewed file stops riding along or is not rechecked;
* S5 a message already sent in the turn is sent again because a later request failed;
* S6 a resumed activation that starts with the old observation (Work wake,
  restart) fails again instead of withholding it;
* S7 a fixed or inbound image whose source fails is silently dropped (it is not a
  tool observation and must keep failing);
* S8 withholding costs a model request: HTTP bodies exceed scripted responses.

The real Runner, the real Chat Completions / Responses / Gemini adapters, the real
WorkspaceService and inspector, and a real testing Manager's file layer run on
this machine; only model replies are scripted at the HTTP boundary and the shell
effect of ``run_command`` is applied to the Manager's workspace directly.
Artifact: ``test-results/stale-observed-media-e2e/<dialect>-<case>.json``.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from PIL import Image
from tests.integration.test_tool_media_long_loop_e2e import (
    DIALECTS,
    executor,
    final_text,
    loop_env,
    tool_call,
    wire_images,
    wire_texts,
)
from tests.support.agent_backend import StubAgentBackend
from tests.support.service_dependencies import workspace_service

from yuki.capabilities.results import ToolExecutionResult
from yuki.concurrency import ConcurrencyManager
from yuki.domain.messages import ChatImage, ChatMessage, ChatTool
from yuki.llm.request_media import MediaSourceUnavailable, tool_media_observation
from yuki.runtime.origin import TurnOrigin
from yuki.sandbox.persistent import PersistentManager
from yuki.services.agent_runner import AgentRunner, AgentRuntime
from yuki.services.image_preprocessor import ImagePreprocessor
from yuki.workspace.inspect import WorkspaceInspector
from yuki.workspace.store import WorkspaceError, WorkspaceStore

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Manager safe FDs require POSIX")

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "stale-observed-media-e2e"
TOOLS = (
    ChatTool("view_file", "view a workspace image", {"type": "object"}),
    ChatTool("run_command", "shell", {"type": "object"}),
    ChatTool("send", "send a message", {"type": "object"}),
)
WITHHELD = "原图像不再随请求发送"


def picture(color: tuple[int, int, int]) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buffer, format="PNG")
    return buffer.getvalue()


class FileBackend(StubAgentBackend):
    """view_file through the real WorkspaceService; run_command's file effects."""

    media_max_bytes = 16_777_216

    def __init__(self, env, owner: PersistentManager):
        self.env = env
        self.owner = owner
        self.workspace = workspace_service(owner.store)
        self.workspace.visual_inspector = WorkspaceInspector(owner.store, ImagePreprocessor())
        self.available = True
        self.workspace.sandbox = SimpleNamespace(execute=self._execute)
        self.sent: list[str] = []
        self.validations: list[dict[str, Any]] = []

    async def _execute(self, method, args, request_id=None):
        if not self.available:
            return {"error": "sandbox_unavailable", "retryable": False}
        return await self.owner.file_request(method, args, request_id)

    def parallel_safe(self, name, runtime):
        return False

    def is_side_effecting(self, name, arguments, runtime):
        return name in {"run_command", "send"}

    def finalize(self, text, runtime):
        return text

    async def validate_images(self, images, runtime):
        workspace = tuple(image for image in images if image.source == "workspace")
        try:
            await self.workspace.validate_images(workspace)
        except MediaSourceUnavailable as exc:
            self.validations.append(
                {
                    "paths": [image.workspace_path for image in workspace],
                    "failed": sorted(
                        (image.workspace_path, reason) for image, reason in exc.failures.items()
                    ),
                }
            )
            raise
        self.validations.append({"paths": [image.workspace_path for image in workspace]})

    async def execute_call(self, invocation):
        call = invocation.call
        arguments = json.loads(call.function.arguments)
        name = call.function.name
        if name == "send":
            self.sent.append(arguments["text"])
            return json.dumps({"status": "delivered"})
        if name == "run_command":
            target = self.owner.files.root / arguments["path"]
            if arguments["op"] == "rm":
                target.unlink()
            elif arguments["op"] == "replace":
                target.write_bytes(picture((250, 10, 10)))
            elif arguments["op"] == "chmod":
                target.chmod(0)
            elif arguments["op"] == "manager_down":
                self.available = False
            return json.dumps({"exit_code": 0})
        try:
            prepared = await self.workspace.execute(
                "view_file", {"path": arguments["path"], "question": "看清画面"}
            )
        except WorkspaceError as exc:
            return json.dumps({"error": str(exc)})
        budgeted = await self.env.budgeter.render(
            ToolExecutionResult(
                ok=True,
                data=dict(prepared),
                images=prepared.images,
                provider_id="core",
                tool_name="view_file",
            )
        )
        return budgeted.text


def runtime(config) -> AgentRuntime:
    return AgentRuntime(
        origin=TurnOrigin.USER_MESSAGE,
        actor_user_id="10001",
        actor_is_superuser=False,
        conversation_key="stale-media",
        current_group_id=None,
        bot_user_id="80001",
        gateway=None,
        runtime_config=config,
        allowed_capabilities=frozenset(),
        fixed_tools=TOOLS,
    )


async def run(env, backend, dialect, steps, messages):
    """``steps`` are (tool, arguments) pairs, then a final text."""
    bodies: list[dict] = []

    def transport(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        index = len(bodies)
        if index <= len(steps):
            name, arguments = steps[index - 1]
            return httpx.Response(
                200, json=tool_call(dialect, f"{name}-{index}", name, arguments, index)
            )
        return httpx.Response(200, json=final_text(dialect))

    kind, protocol = DIALECTS[dialect]
    async with httpx.AsyncClient(
        base_url="https://offline.invalid", transport=httpx.MockTransport(transport)
    ) as client:
        provider = kind(
            base_url="https://offline.invalid",
            api_key="synthetic",
            timeout_seconds=5,
            max_retries=0,
            client=client,
        )
        models = executor(provider, protocol)
        try:
            result = await AgentRunner(models, ConcurrencyManager()).run(
                messages, runtime(env.config), backend
            )
        finally:
            await models.close()
    return result, bodies


def write(dialect: str, case: str, facts: dict[str, Any]) -> None:
    ARTIFACT.mkdir(parents=True, exist_ok=True)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    (ARTIFACT / f"{dialect}-{case}.json").write_text(
        json.dumps({"source_revision": revision, **facts}, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )


def observation_notes(body: dict) -> list[str]:
    return [text for text in wire_texts(body) if WITHHELD in text]


@pytest.fixture
async def setup(database, tmp_path):
    env = await loop_env(database, tmp_path)
    owner = PersistentManager(
        tmp_path / "manager",
        WorkspaceStore(tmp_path / "artifacts"),
        "base-image",
        "egress",
        "",
        tmp_path / "home",
        testing=True,
    )
    owner.files.root.mkdir(parents=True, exist_ok=True)
    (owner.files.root / "a.png").write_bytes(picture((10, 200, 10)))
    try:
        yield env, owner
    finally:
        await owner.close()


CASES = {
    # case: (steps after viewing a.png, expected reason or None)
    "cleanup": ([("run_command", {"op": "rm", "path": "a.png"})], "FileNotFoundError"),
    "replace": (
        [("run_command", {"op": "replace", "path": "a.png"}), ("view_file", {"path": "a.png"})],
        "version_conflict",
    ),
    "permission": ([("run_command", {"op": "chmod", "path": "a.png"})], "PermissionError"),
    "manager_down": (
        [("run_command", {"op": "manager_down", "path": "a.png"})],
        "sandbox_unavailable",
    ),
    "unchanged": ([("run_command", {"op": "noop", "path": "a.png"})], None),
    "sent_then_cleanup": (
        [("send", {"text": "看完了"}), ("run_command", {"op": "rm", "path": "a.png"})],
        "FileNotFoundError",
    ),
}


@pytest.mark.parametrize("dialect", ["chat_completions", "responses", "gemini"])
@pytest.mark.parametrize("case", list(CASES))
async def test_changed_view_source_is_withheld_not_fatal(setup, dialect, case):
    env, owner = setup
    backend = FileBackend(env, owner)
    tail, reason = CASES[case]
    steps = [("view_file", {"path": "a.png"}), *tail]
    facts: dict[str, Any] = {"case": case, "dialect": dialect}
    try:
        result, bodies = await run(
            env, backend, dialect, steps, (ChatMessage("user", "看一下 a.png 再收拾"),)
        )
        last = bodies[-1]
        facts.update(
            result=result.text,
            http_requests=len(bodies),
            validations=backend.validations,
            sent=backend.sent,
            last_images=len(wire_images(dialect, last)),
            last_notes=observation_notes(last),
        )
    finally:
        write(dialect, case, facts)
    # S1/S3: the turn finishes; S8: one HTTP body per scripted response.
    assert result.text == "done"
    assert len(bodies) == len(steps) + 1
    images = wire_images(dialect, last)
    if reason is None:
        # S4: still carried and rechecked.
        assert len(images) == 1 and not observation_notes(last)
        assert all("failed" not in entry for entry in backend.validations)
        return
    # The failure was seen once, with its own reason, then withheld.
    failed = [entry["failed"] for entry in backend.validations if "failed" in entry]
    assert failed == [[("/workspace/a.png", reason)]], backend.validations
    notes = observation_notes(last)
    assert len(notes) == 1 and f"（{reason}）" in notes[0]
    if case == "replace":
        # S2: exactly the re-viewed new pixels, never the old under either observation.
        old = wire_images(dialect, bodies[1])
        assert len(old) == 1 and len(images) == 1 and images != old
        assert "call_id=view_file-3" in json.dumps(last, ensure_ascii=False)
    else:
        assert images == []
    # S5: the earlier message is not sent again.
    assert backend.sent == (["看完了"] if case == "sent_then_cleanup" else [])


@pytest.mark.parametrize("dialect", ["chat_completions", "responses"])
async def test_resumed_activation_withholds_old_observation(setup, dialect):
    """S6: a new activation carrying the earlier observation (as a Work wake does)."""
    env, owner = setup
    backend = FileBackend(env, owner)
    viewed = await backend.workspace.execute("view_file", {"path": "a.png", "question": "看"})
    observation = tool_media_observation("earlier-view", viewed.images)
    (owner.files.root / "a.png").unlink()
    result, bodies = await run(
        env,
        backend,
        dialect,
        [("run_command", {"op": "noop", "path": "a.png"})],
        (ChatMessage("user", "继续刚才的任务"), observation),
    )
    write(
        dialect,
        "resumed",
        {"result": result.text, "validations": backend.validations, "requests": len(bodies)},
    )
    assert result.text == "done" and len(bodies) == 2
    for body in bodies:
        assert wire_images(dialect, body) == []
        assert len(observation_notes(body)) == 1


async def test_failing_inbound_image_keeps_failing(setup):
    """S7: only tool observations are withheld; a fixed workspace input still fails."""
    env, owner = setup
    backend = FileBackend(env, owner)
    viewed = await backend.workspace.execute("view_file", {"path": "a.png", "question": "看"})
    (owner.files.root / "a.png").unlink()
    fixed = ChatMessage("user", "这是附图", images=tuple(viewed.images))
    with pytest.raises(MediaSourceUnavailable) as caught:
        await run(env, backend, "chat_completions", [], (fixed,))
    assert set(caught.value.failures.values()) == {"FileNotFoundError"}
    assert isinstance(viewed.images[0], ChatImage)
