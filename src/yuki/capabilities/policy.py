"""Metadata-driven capability visibility policy.

Visibility follows the scene: closed tools, the memory capability view and an
available artifact reader. Namespace is not a permission and is never used as a
hard filter here. Actor authority is checked where each tool executes.
"""

from __future__ import annotations

from dataclasses import dataclass

from yuki.capabilities.models import CapabilityDescriptor
from yuki.runtime.contracts import MemoryCapabilityView


@dataclass(frozen=True, slots=True)
class CapabilityPolicyContext:
    tools_closed: bool = False
    memory_view: MemoryCapabilityView | None = None
    artifact_available: bool = False


class CapabilityPolicyEngine:
    """Intersect backend descriptors with the current-turn scene."""

    def visible(
        self,
        descriptors: tuple[CapabilityDescriptor, ...],
        context: CapabilityPolicyContext,
    ) -> tuple[CapabilityDescriptor, ...]:
        if context.tools_closed:
            return ()
        hidden_namespaces = (
            frozenset(context.memory_view.hidden_namespaces)
            if context.memory_view is not None
            else frozenset()
        )
        visible: list[CapabilityDescriptor] = []
        for descriptor in descriptors:
            if descriptor.namespace_id in hidden_namespaces:
                continue
            if descriptor.model_name == "read_result" and not context.artifact_available:
                continue
            visible.append(descriptor)
        return tuple(visible)
