"""Private, write-only credential input and the two name-only management commands."""

from __future__ import annotations

from dataclasses import replace

from yuki.admin.authority.command_types import ControlCommandError
from yuki.admin.authority.problems import ControlQueryError
from yuki.admin.control_resolution import ControlAccess, ControlPrincipalLookupError
from yuki.admin.operations.models import ModelOperations
from yuki.config import Settings
from yuki.conversation.scope import runtime_conversation_key
from yuki.domain.conversations import ConversationScope, ScopeType
from yuki.domain.messages import InboundMessage
from yuki.sandbox.command_secrets import CommandSecrets, SecretError
from yuki.services.commands.admin import PROBLEM_TEXT
from yuki.services.commands.family import CommandRefused, UsageProblem
from yuki.services.commands.model_secrets import save_model_key
from yuki.services.commands.provider_input import ProviderInput, standalone_key
from yuki.services.commands.results import Caller
from yuki.services.management_tool import admin_actor
from yuki.services.policies import CommandName, parse_message_command, without_bot_mentions


def _secret_text(message: InboundMessage) -> str | None:
    command, argument, _ = parse_message_command(message, "")
    if command is CommandName.SECRET:
        return argument
    text = without_bot_mentions(message).strip()
    return f"auto {text}" if standalone_key(text) else None


def private_input(message: InboundMessage) -> tuple[InboundMessage, str | None]:
    """Strip both the raw text and platform segments before admission or observation."""
    marker = "/ai secret [内容已隐藏]"
    if message.reply_text:
        quoted = replace(message, text=message.reply_text, mentions=message.reply_mentions)
        if _secret_text(quoted) is not None:
            message = replace(message, reply_text=marker, reply_segments=(), reply_mentions=())
    argument = _secret_text(message)
    if argument is None:
        return message, None
    return replace(message, text=marker, raw_text=marker, segments=(), mentions=()), argument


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

    async def _model_key(
        self, message: InboundMessage, identity: ConversationScope, argument: str
    ) -> str:
        try:
            principal = await self.control.principal_for_person(message.person_id)
            actor = admin_actor(
                message,
                runtime_conversation_key(identity=identity, inbound=message),
                person_id=principal.principal_id.text,
                is_superuser="superuser" in principal.roles,
            )
            caller = Caller(actor, principal)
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
