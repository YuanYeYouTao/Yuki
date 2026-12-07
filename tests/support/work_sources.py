"""Typed Work sources for tests that admit a Work without its real entry point."""

from typing import Any

from yuki.runtime.origin import TurnOrigin
from yuki.runtime.work_source import MessageWorkSource


def message_source(**fields: Any) -> MessageWorkSource:
    """A person's message admitted the Work; a test names only the facts it uses."""
    return MessageWorkSource(origin=TurnOrigin.USER_MESSAGE, **fields)
