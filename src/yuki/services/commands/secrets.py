"""Private, write-only credential input and the two name-only management commands."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace

from pydantic import SecretStr

from yuki.admin.authority.command_types import ControlCommandError
from yuki.admin.authority.problems import ControlQueryError
from yuki.admin.control_resolution import ControlAccess, ControlPrincipalLookupError
from yuki.admin.operations.models import ModelOperations
from yuki.config import Settings
from yuki.conversation.scope import runtime_conversation_key
from yuki.domain.conversations import ConversationScope, ScopeType
from yuki.domain.messages import InboundMessage, sanitize_input
from yuki.sandbox.command_secrets import CommandSecrets, SecretError
from yuki.services.commands.admin import PROBLEM_TEXT
from yuki.services.commands.family import CommandRefused, UsageProblem
from yuki.services.commands.model_secrets import save_model_key
from yuki.services.commands.provider_input import KEY_STARTS, ProviderInput, standalone_key
from yuki.services.commands.results import Caller
from yuki.services.management_tool import admin_actor
from yuki.services.policies import CommandName, parse_message_command, without_bot_mentions

_MARKER = "/ai secret [内容已隐藏]"
_INLINE_MARKER = (
    "[已隐藏模型密钥。按本人要求用 yuki 的 model onboard 接入。"
    "保留主会话切换其他用途时加 --secondary。服务商不明先问本人，提醒撤回原消息。]"
)

_PREFIX = "|".join(map(re.escape, KEY_STARTS))
_INLINE = re.compile(
    rf"""
    (?:
        (?<![a-zA-Z0-9_]) (?=(?:{_PREFIX}))     # a recognized prefix
      |
        (?i: (?<![a-z0-9_]) (?:api[\s_-]*)?key (?![a-z0-9_]) | [密秘]钥 )
        ["'`”’」]?
        (?:
            \s* (?: [:：=] | [是为]\s*[:：=]? ) \s*
          | # A space before an ordinary word ("API key to ...") is not a credential.
            \s+ (?:(?i:is)\s+)? (?=[a-zA-Z]*(?:[0-9]|[_.~+/-][a-zA-Z0-9]))
        )
        ["'`“‘「<]?
    )
    (?P<key> (?!(?i:https?://)) [A-Za-z0-9_~+/@#$%&*^!?-] [A-Za-z0-9._~+/=@#$%&*^|:!?-]* )
    """,
    re.VERBOSE,
)


@dataclass(frozen=True, slots=True)
class InlineKey:
    value: SecretStr
    redacted: str = "[已隐藏模型密钥]"


def _inline_values(text: str) -> set[str]:
    return {match["key"].rstrip(".") for match in _INLINE.finditer(text)}


def _secret_text(message: InboundMessage) -> str | InlineKey | None:
    command, argument, _ = parse_message_command(message, "")
    if command is CommandName.SECRET:
        return argument
    text = without_bot_mentions(message).strip()
    if standalone_key(text):
        return f"auto {text}"
    values = _inline_values(text)
    if not values and not message.mentions:
        return None
    # Only the person's typed words can authorize a target. Mentions, cards and
    # filenames can affect the rendered text but must not become a request.
    typed = text
    if message.segments:
        typed = sanitize_input(
            "".join(
                str(data.get("text", ""))
                for part in message.segments
                if part.get("type") == "text" and isinstance(data := part.get("data"), dict)
            )
        )
    own_values = _inline_values(typed) if typed != text else values
    if not (values or own_values):
        return None
    # Multiple values or a key interrupted by a mention are not a single input.
    if len(values) != 1 or own_values != values:
        return InlineKey(SecretStr(""))
    value = values.pop()
    return InlineKey(SecretStr(value), typed.replace(value, _INLINE_MARKER))


def private_input(
    message: InboundMessage, *, edit: bool = False
) -> tuple[InboundMessage, str | InlineKey | None]:
    """Remove originals before admission. Quotes and edits never stage a key."""
    if message.reply_text:
        quoted = replace(
            message,
            text=message.reply_text,
            mentions=message.reply_mentions,
            segments=message.reply_segments,
        )
        if _secret_text(quoted) is not None:
            message = replace(
                message,
                reply_text=_MARKER,
                reply_segments=(),
                reply_mentions=(),
                reply_attachments=(),
            )
    argument = _secret_text(message)
    if argument is None:
        return message, None
    text = _MARKER
    segments: tuple[dict[str, object], ...] = ()
    if not edit and isinstance(argument, InlineKey):
        text = argument.redacted
        segments = ({"type": "text", "data": {"text": text}},)
    return replace(
        message, text=text, raw_text=text, segments=segments, mentions=(), attachments=()
    ), None if edit else argument


class SecretCommands:
    def __init__(
        self,
        store: CommandSecrets,
        control: ControlAccess,
        models: ModelOperations,
        settings: Settings,
    ) -> None:
        self.provider = ProviderInput(models, settings)
        self.control = control
        self.models = models
        self.store = store

    async def _caller(self, message: InboundMessage, identity: ConversationScope) -> Caller:
        principal = await self.control.principal_for_person(message.person_id)
        actor = admin_actor(
            message,
            runtime_conversation_key(identity=identity, inbound=message),
            person_id=principal.principal_id.text,
            is_superuser="superuser" in principal.roles,
        )
        return Caller(actor, principal)

    async def stage_inline(
        self, message: InboundMessage, identity: ConversationScope, secret: InlineKey
    ) -> str | None:
        """The model gets the request, never the key. Only private owners can stage it."""
        if message.scope_type is not ScopeType.PRIVATE or not message.person_id:
            return "只接受本人私聊设置密钥，未保存。请撤回平台上的原消息。"
        try:
            caller = await self._caller(message, identity)
        except ControlPrincipalLookupError:
            return "身份不可用，未保存。请撤回平台上的原消息。"
        if not caller.superuser:
            return "配置模型密钥只限超级管理员本人私聊。请撤回平台上的原消息。"
        if not secret.value.get_secret_value():
            return "请一次只发一把完整的模型密钥，未保存。请撤回平台上的原消息。"
        self.provider.stage(caller, secret.value, message.text)
        return None

    async def _model_key(
        self, message: InboundMessage, identity: ConversationScope, argument: str
    ) -> str:
        try:
            caller = await self._caller(message, identity)
            action, *args = argument.split()
            if action.casefold() in {"auto", "use", "cancel"}:
                return await self.provider.receive(caller, action.casefold(), args)
            return await save_model_key(self.models, caller, argument)
        except ControlPrincipalLookupError:
            return "身份不可用，未保存。"
        except (ControlCommandError, ControlQueryError) as exc:
            return PROBLEM_TEXT.get(exc.problem.code, "密钥保存失败。")
        except UsageProblem as exc:
            return exc.message

    async def receive(
        self, message: InboundMessage, identity: ConversationScope, argument: str
    ) -> str:
        reminder = "请撤回平台上的原消息。"
        if message.scope_type is not ScopeType.PRIVATE or not message.person_id:
            return "只接受本人私聊设置密钥，未保存。" + reminder
        parts = argument.split(maxsplit=2)
        if parts and parts[0].casefold() in {
            "auto",
            "use",
            "cancel",
            "model",
            "provider",
            "connection",
            "semantic",
            "embedding",
        }:
            return await self._model_key(message, identity, argument) + reminder
        if len(parts) != 3 or parts[0].casefold() != "set":
            return "用法：/ai secret set 名称 值。" + reminder
        try:
            await self.store.store(message.person_id, parts[1], parts[2])
        except SecretError as exc:
            return str(exc) + reminder
        return "密钥已保存。" + reminder

    async def run(self, caller: Caller, action: str, argument: str) -> str:
        person = caller.person.principal_id.text
        try:
            if action == "list" and not argument:
                names = await self.store.names(person)
                lines = [f"{key}  最近使用 {when}" for key, when in names.items()]
                return "\n".join(lines) or "没有密钥。"
            if action == "delete" and argument:
                if await self.store.remove(person, argument):
                    return "密钥已删除，后续命令不能再用。需要时请重新设置。"
                return "没有这个名称的密钥。"
        except SecretError as exc:
            raise CommandRefused(exc.code, str(exc)) from exc
        raise UsageProblem()
