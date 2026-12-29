"""What one management command and one family of commands declare."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

# everyone: read-only facts that are nobody's private data. self: what belongs to the
# person asking. superuser: global changes, other people's data, grants, logs, paid checks.
type Who = Literal["everyone", "self", "superuser"]
WHO_MAY: dict[Who, str] = {
    "everyone": "所有人",
    "self": "本人（查看或修改别人的要超级管理员）",
    "superuser": "超级管理员",
}


@dataclass(frozen=True, slots=True)
class Command:
    """One command. ``changes`` marks an administrative change."""

    name: str
    summary: str
    arguments: str = ""
    example: str = ""
    details: str = ""
    who: Who = "superuser"
    changes: bool = False
    # The result holds private chat, memory or account content: private chat only.
    private: bool = False
    # Runs only after the person confirms in a later message of their own.
    irreversible: bool = False
    # A one-off action, or a write for which the current message is the evidence.
    # A direct request suffices; unlike irreversible, this alone never asks twice.
    message_only: bool = False
    # The caller's sample message when the example refers to their original text.
    example_message: str = ""
    # A query can record usage or a control receipt that the next call observes.
    ordered: bool = False

    @property
    def requires_message(self) -> bool:
        return self.message_only or self.irreversible


@dataclass(frozen=True, slots=True)
class Family:
    name: str
    summary: str
    commands: tuple[Command, ...]
    keywords: tuple[str, ...] = ()
    # Commands sharing a first word ("dream plan", "dream start") fold into one help line.
    groups: tuple[tuple[str, str], ...] = ()
    # ``group <target> enable`` keeps the grammar of the pre-ingress recovery adapter.
    target_first: bool = False

    def command(self, name: str) -> Command | None:
        return next((item for item in self.commands if item.name == name), None)


class CommandRefused(Exception):
    """The command did nothing; the text says why and what to do instead."""

    def __init__(self, code: str, message: str) -> None:
        self.code, self.message = code, message
        super().__init__(message)


class UsageProblem(CommandRefused):
    """The words do not fit the command; the reply adds the usage of just that command."""

    def __init__(self, message: str = "") -> None:
        super().__init__("usage", message)
