"""Execution bindings used by all Tool Kernel providers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Protocol

from yuki.capabilities.invocation import ToolInvocationContext
from yuki.capabilities.results import ToolExecutionResult

if TYPE_CHECKING:
    from yuki.capabilities.models import CapabilityDescriptor


class ToolBinding(Protocol):
    async def invoke(
        self,
        arguments: dict[str, object],
        context: ToolInvocationContext,
    ) -> ToolExecutionResult: ...


InProcessHandler = Callable[
    [dict[str, object], ToolInvocationContext],
    Awaitable[ToolExecutionResult],
]


@dataclass(frozen=True, slots=True)
class InProcessToolBinding:
    """Bind an existing in-process handler without exposing its service type."""

    provider_id: str
    tool_name: str
    handler: InProcessHandler
    # What one exact call does, when its arguments decide between reading and changing.
    target_descriptor: Callable[[dict[str, object]], CapabilityDescriptor | None] | None = None

    async def invoke(
        self,
        arguments: dict[str, object],
        context: ToolInvocationContext,
    ) -> ToolExecutionResult:
        value = await self.handler(arguments, context)
        if not isinstance(value, ToolExecutionResult):
            raise TypeError("tool handler must return ToolExecutionResult")
        return replace(value, provider_id=self.provider_id, tool_name=self.tool_name)
