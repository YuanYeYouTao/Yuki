"""Private, write-only credential input and the two name-only management commands."""

from __future__ import annotations

from dataclasses import replace

from yuki.domain.conversations import ScopeType
from yuki.domain.messages import InboundMessage
from yuki.sandbox.command_secrets import CommandSecrets, SecretError
from yuki.services.commands.family import CommandRefused, UsageProblem
from yuki.services.commands.results import Caller
from yuki.services.policies import CommandName, parse_command, parse_message_command


def private_input(message: InboundMessage) -> tuple[InboundMessage, str | None]:
    """Strip both the raw text and platform segments before admission or observation."""
    marker = "/ai secret [内容已隐藏]"
    if message.reply_text and parse_command(message.reply_text, "")[0] == CommandName.SECRET:
        message = replace(message, reply_text=marker, reply_segments=(), reply_mentions=())
    command, argument, _ = parse_message_command(message, "")
    if command is not CommandName.SECRET:
        return message, None
    return replace(message, text=marker, raw_text=marker, segments=(), mentions=()), argument


class SecretCommands:
    def __init__(self, store: CommandSecrets) -> None:
        self.store = store

    async def receive(self, message: InboundMessage, argument: str) -> str:
        reminder = "请撤回平台上的原消息。"
        if message.scope_type is not ScopeType.PRIVATE or not message.person_id:
            return "只接受本人私聊设置密钥，未保存。" + reminder
        parts = argument.split(maxsplit=2)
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
                if caller.actor.trigger_event_id is None:
                    raise CommandRefused("own_message_required", "删除密钥需要本人发消息。")
                if await self.store.remove(person, argument):
                    return "密钥已删除，后续命令不能再用。需要时请重新设置。"
                return "没有这个名称的密钥。"
        except SecretError as exc:
            raise CommandRefused(exc.code, str(exc)) from exc
        raise UsageProblem()
