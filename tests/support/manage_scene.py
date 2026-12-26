"""The owner talks to a running Yuki whose model is a loopback vendor calling ``yuki``.

QQ events enter through the production normalizer and processor; the model is a real
HTTP endpoint, so tool declarations, tool results and fallbacks cross the real adapters.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import count
from pathlib import Path
from typing import Any

from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.adapters.onebot.v11.event import Reply, Sender
from sqlalchemy import select
from tests.conftest import make_settings
from tests.support.canonical_identity import ensure_presence, ensure_space
from tests.support.one_api_vendor import Answer, OneApiVendor, chat_answer, refusal
from tests.support.social_identity_cases import Bot
from tests.unit.test_normalizer import group_event, private_event

from yuki.adapters.onebot.normalizer import normalize_event
from yuki.adapters.onebot.sender import OneBotSender
from yuki.container import ApplicationContainer
from yuki.conversation.canonical_db_models import ControlCommandReceiptModel
from yuki.identity.canonical_repository import find_identity_binding
from yuki.identity.db_models import CanonicalPersonModel
from yuki.model_runtime.models import ModelTask
from yuki.persistence.models import AdminOperationEventModel

OWNER, MEMBER, YUKI, GROUP = 9000, 1001, 8000, 2001
PROBE = "Reply OK."


class SendingBot(Bot):
    async def send(self, event: Any, message: Any) -> Any:
        """What the real OneBot adapter does with a reply to its own event."""
        group = getattr(event, "group_id", None)
        target = {"group_id": group} if group is not None else {"user_id": event.user_id}
        return await self.call_api("send_msg", message=Message(message), **target)


def tool_calls(*calls: tuple[str, dict[str, Any]], prefix: str) -> Answer:
    status, body = chat_answer("")
    choice = body["choices"][0]
    choice["finish_reason"] = "tool_calls"
    choice["message"]["tool_calls"] = [
        {
            "id": f"{prefix}-{number}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
        }
        for number, (name, arguments) in enumerate(calls)
    ]
    return status, body


def write_profiles(path: Path, base_url: str, *names: str, extra: str = "") -> Path:
    """Profiles of one loopback vendor; the first is the main model of every purpose."""
    sections = "".join(
        f'[profiles.{name}]\nprovider = "openai_compatible"\nprotocol = "chat_completions"\n'
        f'model = "{name}-model"\nbase_url = "{base_url}"\napi_key_env = ""\n'
        "timeout_seconds = 5\nmax_retries = 0\ndefault_temperature = 0.7\n"
        'default_max_output_tokens = 2048\ncapabilities = ["tools", "structured_output"]\n'
        for name in names
    )
    routes = "".join(f'{task.value} = "{names[0]}"\n' for task in ModelTask)
    path.write_text(f"schema_version = 3\n{sections}{extra}[routes]\n{routes}", encoding="utf-8")
    return path


@dataclass
class ManageScene:
    database: Any
    tmp_path: Path
    names: tuple[str, ...] = ("main",)
    extra: str = ""
    overrides: dict[str, Any] = field(default_factory=dict)
    # One model response each: a ``yuki`` command line, or another tool with its arguments.
    batches: list[list[Any]] = field(default_factory=list)
    # A model name -> its answer; a model without one follows the scripted commands.
    models: dict[str, Callable[[dict[str, Any]], Answer]] = field(default_factory=dict)
    probes: list[dict[str, Any]] = field(default_factory=list)
    chats: list[dict[str, Any]] = field(default_factory=list)
    transcript: list[dict[str, Any]] = field(default_factory=list)
    answers: dict[str, Callable[[dict[str, Any]], Answer]] = field(init=False)

    async def __aenter__(self) -> ManageScene:
        self._numbers = count(1)
        self._batches = count(1)
        self.answers = {"/chat/completions": self._answer}
        self.vendor = OneApiVendor(self.answers)
        self.vendor.__enter__()
        self.profiles = self.tmp_path / "models.toml"
        if not self.profiles.exists():
            write_profiles(self.profiles, self.vendor.base_url, *self.names, extra=self.extra)
        await self.start()
        return self

    async def start(self) -> None:
        soul = self.tmp_path / "SOUL.md"
        if not soul.exists():
            soul.write_text("你是 {{name}}。", encoding="utf-8")
        settings = make_settings(
            self.database.url,
            **{
                "model_profiles_file": self.profiles,
                "soul_file": soul,
                "platforms_file": self.tmp_path / "platforms.toml",
                "onebot_access_token": "",
                "enabled_groups_csv": str(GROUP),
                "plugin_directory": self.tmp_path / "plugins",
                "workspace_directory": self.tmp_path / "workspace",
                "conversation_media_cache_directory": self.tmp_path / "media",
                "social_transfer_directory": self.tmp_path / "transfer",
                "semantic_participation_state_path": self.tmp_path / "participation.sqlite3",
                "memory_embedding_enabled": False,
                "memory_embedding_worker_enabled": False,
                "conversation_proactive_wakeup_enabled": False,
                "conversation_autonomous_enabled": False,
                "conversation_auto_reply_enabled": False,
                "per_user_requests_per_minute": 1000,
                "per_group_requests_per_minute": 1000,
                **self.overrides,
            },
        )
        self.app = ApplicationContainer(settings, database=self.database)
        await self.app.character.initialize("Yuki")
        async with self.database.immediate_session() as session:
            self.presence = await ensure_presence(session, str(YUKI))
            self.owner = (await find_identity_binding(session, str(OWNER))).person_id
            self.member = (await find_identity_binding(session, str(MEMBER))).person_id
            self.space = await ensure_space(session, str(GROUP))
        self.bot = SendingBot(str(YUKI))
        self.app.gateway_registry.connect(
            self.bot, provider_id="snowluma", presence_id=self.presence
        )
        await self.app.route_monitor.on_connection_change()
        await self.app.model_invocations.writer.start()

    async def close(self) -> None:
        # Only the model runtime and its diagnostic writer were started in this fixture.
        await self.app.models.close()
        await self.app.model_invocations.writer.close()
        await self.app.close()

    async def __aexit__(self, *_exc: object) -> None:
        await self.close()
        self.vendor.__exit__()

    def _answer(self, body: dict[str, Any]) -> Answer:
        if body["messages"][-1].get("content") == PROBE:
            self.probes.append(body)
            special = self.models.get(body["model"])
            return special(body) if special is not None else chat_answer("OK")
        self.chats.append(body)
        special = self.models.get(body["model"])
        if special is not None:
            return special(body)
        if self.batches:
            commands = self.batches.pop(0)
            return tool_calls(
                *(
                    ("yuki", {"command": call}) if isinstance(call, str) else call
                    for call in commands
                ),
                prefix=f"batch{next(self._batches)}",
            )
        return chat_answer("好了")

    def event(
        self,
        text: str,
        *,
        user: int = OWNER,
        group: bool = False,
        quote: tuple[int, str] | None = None,
        forward: bool = False,
    ) -> Any:
        parts = [MessageSegment.at(YUKI)] if group else []
        if forward:
            parts.append(MessageSegment("forward", {"id": "forwarded-1"}))
        if text:
            parts.append(MessageSegment.text(text))
        number = next(self._numbers)
        make = group_event if group else private_event
        raw = make(Message(parts), message_id=number)
        raw.self_id, raw.user_id = YUKI, user
        raw.sender = Sender(user_id=user, nickname=f"用户{user}")
        if group:
            raw.group_id = GROUP
        if quote is not None:
            author, body = quote
            raw.reply = Reply(
                time=raw.time - 2,
                message_type="group" if group else "private",
                message_id=100000 + number,
                real_id=100000 + number,
                sender=Sender(user_id=author),
                message=Message(body),
            )
        return raw

    async def say(self, text: str, *batches: list[Any], **event: Any) -> list[dict[str, Any]]:
        """One real message; every batch is one model response calling ``yuki``."""
        self.batches = [list(batch) for batch in batches]
        before = len(self.chats)
        raw = self.event(text, **event)
        result = await self.deliver(raw)
        commands = [command for batch in batches for command in batch]
        shown = self.results(before)
        self.transcript.append(
            {
                "from": "主人" if raw.user_id == OWNER else "其他人",
                "where": "群聊" if event.get("group") else "私聊",
                "text": text,
                "calls": [
                    {"yuki": command, "result": output}
                    for command, output in zip(commands, shown, strict=False)
                ],
                "handled": result.reason,
            }
        )
        return shown

    async def deliver(self, raw: Any) -> Any:
        return await self.app.processor.handle(normalize_event(raw), OneBotSender(self.bot, raw))

    def results(self, since: int = 0) -> list[dict[str, Any]]:
        """What the model read back for its calls, in the order it made them."""
        shown: dict[str, dict[str, Any]] = {}
        for body in self.chats[since:]:
            for item in body["messages"]:
                if item["role"] == "tool" and item["tool_call_id"] not in shown:
                    try:
                        value = json.loads(item["content"])
                    except ValueError:
                        value = {"text": item["content"]}
                    shown[item["tool_call_id"]] = value
        known = {
            call["id"]
            for body in self.chats[:since]
            for item in body["messages"]
            for call in item.get("tool_calls") or ()
        }
        return [value for key, value in shown.items() if key not in known]

    async def admin(self, argument: str, **event: Any) -> str:
        """The typed command, which never reaches a model."""
        before, chats = len(self.bot.calls), len(self.chats)
        raw = self.event("/ai admin " + argument, **event)
        await self.app.processor.handle(normalize_event(raw), OneBotSender(self.bot, raw))
        assert len(self.chats) == chats
        return "\n".join(self.sent(before))

    def sent(self, since: int = 0) -> list[str]:
        texts = []
        for action, params in self.bot.calls[since:]:
            if action not in {"send_private_msg", "send_group_msg", "send_msg"}:
                continue
            message = params["message"]
            texts.append(Message(message).extract_plain_text())
        return texts

    async def set_owner(self, value: bool) -> None:
        async with self.database.immediate_session() as session:
            person = await session.get(CanonicalPersonModel, self.owner)
            person.is_superuser = value

    async def rows(self, model: type) -> list[Any]:
        async with self.database.read_session() as session:
            return list(await session.scalars(select(model)))

    async def receipts(self) -> list[ControlCommandReceiptModel]:
        return await self.rows(ControlCommandReceiptModel)

    async def audits(self) -> list[AdminOperationEventModel]:
        return await self.rows(AdminOperationEventModel)


__all__ = ["GROUP", "MEMBER", "OWNER", "PROBE", "ManageScene", "chat_answer", "refusal"]
