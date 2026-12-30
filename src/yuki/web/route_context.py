"""Bind local web-tool execution to the invoking model task."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from weakref import WeakValueDictionary

from yuki.model_runtime.models import ModelTask

current_web_model_task: ContextVar[ModelTask | None] = ContextVar(
    "current_web_model_task", default=None
)


current_web_profile: ContextVar[str | None] = ContextVar("current_web_profile", default=None)


# Sibling tool calls inherit the same active locks only for the life of their runner.
current_search_locks: ContextVar[WeakValueDictionary[str, asyncio.Lock] | None] = ContextVar(
    "current_search_locks", default=None
)


@contextmanager
def web_model_task(task: ModelTask | None, profile_id: str | None = None) -> Iterator[None]:
    token = current_web_model_task.set(task)
    profile = current_web_profile.set(profile_id)
    locks = current_search_locks.set(WeakValueDictionary() if task is not None else None)
    try:
        yield
    finally:
        current_search_locks.reset(locks)
        current_web_profile.reset(profile)
        current_web_model_task.reset(token)
