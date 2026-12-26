"""The actual application over a loopback vendor that chats and draws with one key."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

from PIL import Image
from sqlalchemy import make_url
from tests.conftest import MemorySender, make_settings
from tests.integration.test_execution_continuity_e2e import _group, _private
from tests.integration.test_file_copy_e2e import manager_socket
from tests.support.event_seed import seed_scoped_event
from tests.support.one_api_vendor import Answer, OneApiVendor, chat_answer
from tests.support.social_identity_cases import social_env

from yuki.capabilities.invocation import ToolInvocationContext, current_invocation
from yuki.container import ApplicationContainer
from yuki.domain.conversations import ConversationScope
from yuki.domain.messages import AttachmentKind, MessageAttachment
from yuki.model_runtime.models import OPTIONAL_TASKS, ModelTask
from yuki.model_runtime.oauth_accounts import CHATGPT_PLAN_BASE_URL
from yuki.services.agent_tools import ToolRuntime
from yuki.workspace.store import WorkspaceStore

RESULTS = Path(__file__).resolve().parents[2] / "test-results" / "draw-e2e"
KEY = "draw-key-synthetic"
RED, GREEN, BLUE = (200, 30, 30), (30, 160, 60), (30, 60, 200)


def save(case: str, facts: Any) -> None:
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / f"{case}.json").write_text(
        json.dumps(facts, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def picture(color: tuple[int, int, int], *, size: tuple[int, int] = (64, 48), kind="PNG") -> bytes:
    output = io.BytesIO()
    Image.new("RGB", size, color).save(output, format=kind)
    return output.getvalue()


def color_of(data: bytes) -> str:
    """Which of the three test colours fills this picture, also after JPEG."""
    with Image.open(io.BytesIO(data)) as image:
        shade = image.convert("RGB").getpixel((5, 5))
    names = {"red": RED, "green": GREEN, "blue": BLUE}
    return min(names, key=lambda n: sum(abs(a - b) for a, b in zip(names[n], shade, strict=True)))


def drawn(*pictures: bytes, **extra: Any) -> Answer:
    return 200, {
        "created": 1,
        "data": [{"b64_json": base64.b64encode(item).decode()} for item in pictures],
        "usage": {"input_tokens": 20, "output_tokens": 100, "total_tokens": 120},
        **extra,
    }


def failed(status: int, code: str, message: str = "", **extra: Any) -> Answer:
    return status, {"error": {"code": code, "message": message, **extra}}


def disconnect(_body: dict[str, Any]) -> Answer:
    raise ConnectionAbortedError("the vendor dropped the connection")


def call(name: str, arguments: dict[str, Any], identity: str) -> Answer:
    status, payload = chat_answer("")
    payload["choices"][0] = {
        "index": 0,
        "finish_reason": "tool_calls",
        "message": {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": identity,
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": json.dumps(arguments, ensure_ascii=False),
                    },
                }
            ],
        },
    }
    return status, payload


def tool_result(body: dict[str, Any], identity: str) -> dict[str, Any]:
    """What the model was given for one of its own calls."""
    text = next(
        item["content"] for item in body["messages"] if item.get("tool_call_id") == identity
    )
    if isinstance(text, list):
        text = "".join(part.get("text", "") for part in text)
    return json.loads(text)


def pictures_in(value: Any) -> list[bytes]:
    """Every inline picture of a request, in order, whatever the protocol calls it."""
    if isinstance(value, dict):
        if isinstance(value.get("inlineData"), dict):
            return [base64.b64decode(value["inlineData"]["data"])]
        value = list(value.values())
    if isinstance(value, list):
        return [found for item in value for found in pictures_in(item)]
    if isinstance(value, str) and value.startswith("data:image/"):
        return [base64.b64decode(value.partition(",")[2])]
    return []


def profile(base_url: str, provider: str = "openai", **changes: Any) -> dict[str, Any]:
    return {
        "provider": provider,
        "protocol": "chat_completions",
        "model": "vendor-model",
        "base_url": base_url,
        "api_key_env": "YUKI_TEST_DRAW_KEY",
        "timeout_seconds": 20,
        "max_retries": 0,
        "default_temperature": 0.7,
        "default_max_output_tokens": 2048,
        "capabilities": ["tools", "structured_output", "image_input"],
        **changes,
    }


def plan_profile() -> dict[str, Any]:
    """A ChatGPT plan login: it chats, and OpenAI refuses it pictures."""
    return {
        **profile(CHATGPT_PLAN_BASE_URL, protocol="responses", oauth_account="main"),
        "api_key_env": "",
    }


def write_profiles(
    path: Path,
    profiles: dict[str, dict[str, Any]],
    route: list[str] | None = None,
) -> Path:
    """``route`` is an explicit ``image_generation`` chain; None leaves the purpose unset."""
    lines = ["schema_version = 3"]
    for name, values in profiles.items():
        lines.append(f"[profiles.{name}]")
        lines.extend(f"{key} = {json.dumps(value)}" for key, value in values.items())
    main = next(iter(profiles))
    if any("oauth_account" in values for values in profiles.values()):
        lines.append("[oauth_accounts.main]")
    lines.append("[routes]")
    lines.extend(f'{task.value} = "{main}"' for task in ModelTask if task not in OPTIONAL_TASKS)
    if route:
        lines.append(f'image_generation = "{route[0]}"')
        lines.extend(("[fallbacks]", f"image_generation = {json.dumps(route[1:])}"))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class Scene:
    def __init__(self, app: ApplicationContainer, env: Any, manager: Any) -> None:
        self.app, self.env, self.manager = app, env, manager

    async def say(self, text: str, key: str, *, group: bool = False) -> None:
        message = (_group if group else _private)(self.env, text, key)
        sender = MemorySender()
        sender.bot = self.env.bot
        await self.app.processor.handle(message, sender)

    async def post_picture(self, data: bytes) -> int:
        """Somebody posts a picture in the group; returns its internal event number."""
        locator = "data:image/png;base64," + base64.b64encode(data).decode()
        segment = {"type": "image", "data": {"file": locator}}
        event = (
            await seed_scoped_event(
                self.env.service.writer,
                scope=ConversationScope.group("80001", "20001"),
                origin_key="posted-picture",
                sender_user_id="10001",
                direction="inbound",
                content="",
                segments=(segment,),
            )
        ).event
        message = replace(
            _group(self.env, "", "posted-picture"),
            source_event_id=event.id,
            conversation_id=event.canonical_conversation_id,
            segments=(segment,),
            attachments=(
                MessageAttachment(AttachmentKind.IMAGE, "image", segment_index=0, file=locator),
            ),
        )
        media = self.app.conversation_media
        message = media.prepare_message(message, None, source_segments=event.segments)
        await media._cache_event(event.id, None, message)
        return event.id

    async def draw(self, arguments: dict[str, Any], key: str = "call") -> dict[str, Any]:
        """One ``draw`` call at the tool boundary, as the runner makes it."""
        result = await self._tool("draw", arguments, key)
        return {**result.model_payload(), "seen": [color_of(item) for item in _shown(result)]}

    async def tool(self, name: str, arguments: dict[str, Any], key: str) -> dict[str, Any]:
        return (await self._tool(name, arguments, key)).model_payload()

    async def _tool(self, name: str, arguments: dict[str, Any], key: str) -> Any:
        runtime = ToolRuntime(
            inbound=replace(
                _private(self.env, "draw", "direct"),
                conversation_id=self.env.context.conversation_id,
            ),
            execution_id="direct-execution",
            trigger_event_id=1,
        )
        token = current_invocation.set(ToolInvocationContext(runtime, key))
        try:
            return await self.app.agent_tools.execute(
                name, json.dumps(arguments, ensure_ascii=False), runtime
            )
        finally:
            current_invocation.reset(token)

    def file(self, path: str) -> Path:
        return self.manager.files.root / path.removeprefix("/workspace/")

    def sent(self) -> list[Any]:
        """Every message part handed to the platform, in order."""
        return [
            part
            for action, params in self.env.bot.calls
            if action in {"send_private_msg", "send_group_msg"}
            for part in params["message"]
        ]


def _shown(result: Any) -> list[bytes]:
    return [base64.b64decode(item.data_url.partition(",")[2]) for item in result.images]


@asynccontextmanager
async def drawing_scene(
    database: Any,
    tmp_path: Path,
    monkeypatch: Any,
    profiles: dict[str, dict[str, Any]],
    *,
    route: list[str] | None = None,
    auxiliary: dict[str, dict[str, Any]] | None = None,
    started: bool = True,
    env: Any = None,
    **settings: Any,
) -> AsyncIterator[Scene]:
    monkeypatch.setenv("YUKI_TEST_DRAW_KEY", KEY)
    # The vendor's download address is on loopback here.
    settings = {"vision_allow_private_urls": True, **settings}
    env = env or await social_env(database, tmp_path / "social")
    cache = tmp_path / "conversation-media"
    store = WorkspaceStore(tmp_path / "artifacts")
    async with manager_socket(tmp_path, store, cache) as (manager, socket):
        path = write_profiles(tmp_path / "models.toml", profiles, route)
        for role, config in (auxiliary or {}).items():
            with path.open("a") as stream:
                stream.write(f"[{role}]\n")
                for key, value in config.items():
                    stream.write(f"{key} = {json.dumps(value)}\n")
        app = ApplicationContainer(
            make_settings(
                database.url,
                model_profiles_file=path,
                plugin_system_enabled=False,
                plugin_directory=tmp_path / "plugins",
                workspace_directory=tmp_path / "artifacts",
                conversation_media_cache_directory=cache,
                social_transfer_directory=tmp_path / "transfer",
                semantic_participation_state_path=tmp_path / "participation.sqlite3",
                sandbox_socket=socket,
                enabled_groups_csv="20001",
                runtime_work_enabled=True,
                memory_embedding_enabled=False,
                memory_embedding_worker_enabled=False,
                memory_self_reflection_enabled=False,
                memory_dream_enabled=False,
                memory_maintenance_enabled=False,
                conversation_proactive_wakeup_enabled=False,
                conversation_autonomous_enabled=False,
                vision_enabled=False,
                **settings,
            ),
            database=database,
            workspace_store=store,
        )
        await app.character.initialize("Yuki")
        if started:
            await app.start()
        app.gateway_registry.connect(env.bot, provider_id="snowluma", presence_id=env.presence)
        await env.router.cas_takeover_person(env.person)
        try:
            yield Scene(app, env, manager)
        finally:
            await asyncio.wait_for(app.close(), 10)


def usage(database: Any) -> list[dict[str, Any]]:
    """Picture rows of the usage records; closing the application flushed them."""
    with sqlite3.connect(str(make_url(database.url).database)) as saved:
        saved.row_factory = sqlite3.Row
        rows = saved.execute(
            "SELECT profile_id, provider, model, success, prompt_tokens, completion_tokens,"
            " total_tokens, physical_request_count, unknown_usage_request_count, error_category"
            " FROM model_invocations WHERE task='image_generation' ORDER BY id"
        ).fetchall()
    return [dict(row) for row in rows]


def image_requests(vendor: OneApiVendor) -> list[dict[str, Any]]:
    return [
        item
        for item in vendor.requests
        if "/images" in item["path"] or ":generateContent" in item["path"]
        if item["method"] == "POST"
    ]


async def until(condition: Callable[[], Any], seconds: float = 15) -> None:
    async with asyncio.timeout(seconds):
        while not condition():  # noqa: ASYNC110
            await asyncio.sleep(0.02)
