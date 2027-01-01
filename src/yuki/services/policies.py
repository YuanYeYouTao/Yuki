"""Pure permission, trigger, and command parsing policies."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

from yuki.config import Settings
from yuki.domain.conversations import ScopeType
from yuki.domain.messages import InboundMessage
from yuki.services.commands.group import GROUP_SWITCH, group_bot_argument
from yuki.services.commands.ops_catalog import SESSION


class CommandName(StrEnum):
    """Supported `/ai` commands."""

    HELP = "help"
    NEW = "new"
    COMPACT = "compact"
    STATUS = "status"
    STOP = "stop"
    PING = "ping"
    WHOAMI = "whoami"
    FORGETME = "forgetme"
    MEMORY = "memory"
    PREFERENCE = "preference"
    AUTOMATION = "automation"
    ADMIN = "admin"
    PLUGIN = "plugin"
    CONFIRM = "confirm"
    SECRET = "secret"


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    """Result of deciding whether and how to handle a message."""

    should_respond: bool
    content: str = ""
    command: CommandName | None = None
    reason: str = ""


@dataclass(frozen=True, slots=True)
class EffectiveGroupPolicy:
    """Effective group state after database overrides."""

    enabled: bool
    require_mention: bool = True


@dataclass(frozen=True, slots=True)
class EffectivePrivatePolicy:
    """Effective private-chat state after a database override."""

    enabled: bool


def parse_command(text: str, ai_prefix: str) -> tuple[CommandName | None, str, bool]:
    stripped = text.strip()
    lower = stripped.casefold()
    triggered = False
    remainder = stripped
    if lower == "/ai" or lower.startswith("/ai "):
        triggered = True
        remainder = stripped[3:].strip()
        if not remainder:
            return CommandName.HELP, "", True
        command_parts = remainder.split(maxsplit=1)
        first = command_parts[0].casefold()
        argument = command_parts[1].strip() if len(command_parts) > 1 else ""
        if first in GROUP_SWITCH and not argument:
            return CommandName.ADMIN, GROUP_SWITCH[first], True
        if first == "admin":
            parts = argument.split(maxsplit=2)
            if len(parts) >= 2 and parts[0].casefold() == SESSION.name:
                item = SESSION.command(parts[1].casefold())
                if item and (len(parts) == 2 or item.arguments):
                    return CommandName(item.name), parts[2] if len(parts) > 2 else "", True
        try:
            return CommandName(first), argument, True
        except ValueError:
            return None, remainder, True
    if ai_prefix and (stripped == ai_prefix or stripped.startswith(f"{ai_prefix} ")):
        triggered = True
        remainder = stripped[len(ai_prefix) :].strip()
    return None, remainder, triggered


def without_bot_mentions(message: InboundMessage) -> str:
    """Skip leading native mentions of this bot, never a mention of another person."""
    cursor = 0
    yuki_ids = message.yuki_account_ids | ({message.bot_user_id} if message.bot_user_id else set())
    for mention in message.mentions:
        if message.text[cursor : mention.text_start].strip():
            break
        if mention.kind != "yuki" and mention.target_user_id not in yuki_ids:
            break
        cursor = mention.text_end
    return message.text[cursor:]


def message_command_text(message: InboundMessage, ai_prefix: str = "") -> str:
    """Project command text after native Bot mentions without rewriting the source."""

    remainder = without_bot_mentions(message)
    if remainder != message.text and parse_command(remainder, ai_prefix)[2]:
        return remainder
    return message.text


def pairing_argument(message: InboundMessage) -> str | None:
    """An empty argument requests issuance. None denotes a different message."""
    parts = message_command_text(message).strip().split(maxsplit=2)
    if len(parts) >= 2 and parts[0].casefold() == "/ai" and parts[1].casefold() == "link":
        return parts[2] if len(parts) == 3 else ""
    return None


def parse_message_command(
    message: InboundMessage, ai_prefix: str
) -> tuple[CommandName | None, str, bool]:
    """Read a command after leading native Bot mentions, retaining the original message."""

    command, argument, triggered = parse_command(
        message_command_text(message, ai_prefix), ai_prefix
    )
    if command is CommandName.ADMIN and message.mentions:
        argument = group_bot_argument(message, argument)
    return command, argument, triggered


def replies_to_bot(
    message: InboundMessage,
    *,
    yuki_account_ids: frozenset[str] = frozenset(),
) -> bool:
    """Return whether this inbound message is a platform reply to Yuki."""

    return message.replies_to_yuki(yuki_account_ids=yuki_account_ids)


def _latin(character: str) -> bool:
    return character.isascii() and character.isalnum()


def calls_by_name(
    text: str, mention_spans: Iterable[tuple[int, int]], names: Iterable[str]
) -> bool:
    """Whether the current message text calls one of the role's names outside native mentions.

    A Latin name edge may not touch another ASCII letter or digit; CJK names have no
    word separators. A native mention's text is its target's display name, not a call.
    """

    masked = list(text)
    for start, end in mention_spans:
        masked[start:end] = " " * (end - start)
    folded = "".join(masked).casefold()
    for name in names:
        name = name.strip().casefold()
        if name and re.search(
            ("(?<![0-9a-z])" if _latin(name[0]) else "")
            + re.escape(name)
            + ("(?![0-9a-z])" if _latin(name[-1]) else ""),
            folded,
        ):
            return True
    return False


def evaluate_message(  # noqa: C901
    message: InboundMessage,
    settings: Settings,
    *,
    group_policy: EffectiveGroupPolicy | None = None,
    private_policy: EffectivePrivatePolicy | None = None,
    direct_triggered: bool = False,
    commands_enabled: bool = True,
    yuki_account_ids: frozenset[str] = frozenset(),
    actor_is_superuser: bool = False,
) -> PolicyDecision:
    """Apply self/bot, allowlist, group, mention, reply-to-bot, name, prefix and command rules."""

    if message.is_self_message or message.sender.is_bot:
        return PolicyDecision(False, reason="bot_message")

    command, content, prefix_triggered = (
        parse_message_command(message, settings.ai_prefix)
        if commands_enabled
        else (None, message.text, False)
    )

    if message.scope_type is ScopeType.PRIVATE:
        private_policy_effective = private_policy or EffectivePrivatePolicy(True)
        if not actor_is_superuser and not private_policy_effective.enabled:
            return PolicyDecision(False, reason="private_not_allowed")
        return PolicyDecision(True, content=content, command=command, reason="private_allowed")

    if message.group_id is None:
        return PolicyDecision(False, reason="missing_group_id")
    group_policy_effective = group_policy or EffectiveGroupPolicy(
        message.group_id in settings.enabled_groups
    )

    if not group_policy_effective.enabled:
        return PolicyDecision(False, reason="group_disabled")
    if message.interaction is not None:
        return (
            PolicyDecision(True, reason="group_triggered")
            if message.interaction["to_yuki"]
            else PolicyDecision(False, reason="group_observed")
        )
    if message.mentions_bot or prefix_triggered or direct_triggered:
        reason = "group_triggered"
    elif replies_to_bot(message, yuki_account_ids=yuki_account_ids):
        reason = "group_reply_to_bot"
    elif calls_by_name(
        message.text,
        ((mention.text_start, mention.text_end) for mention in message.mentions),
        settings.character_identity.aliases,
    ):
        reason = "group_name_call"
    else:
        reason = ""
    if reason:
        return PolicyDecision(
            True,
            content=content,
            command=command,
            reason=reason,
        )
    if not group_policy_effective.require_mention:
        return PolicyDecision(
            True,
            content=content,
            command=command,
            reason="group_open",
        )
    return PolicyDecision(False, reason="group_not_triggered")
