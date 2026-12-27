"""What a management command hands back, and who is asking."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

from yuki.admin.authority.commands import ControlResult
from yuki.admin.authority.json_types import thaw_json_value
from yuki.admin.authority.principal import ControlPrincipal
from yuki.admin.models import AdminActor
from yuki.domain.identity import IdentityBindingId, PersonId, PresenceId
from yuki.services.commands.catalog import CommandRefused, UsageProblem

# One page of a list, for a chat message or a tool result.
PAGE = 20


@dataclass(frozen=True, slots=True)
class Caller:
    """The person whose own message asks, or nobody: then only open reads run."""

    actor: AdminActor
    principal: ControlPrincipal | None
    # Commands named in a reply are written the way this caller types them.
    prefix: str = ""

    @property
    def superuser(self) -> bool:
        return self.principal is not None and "superuser" in self.principal.roles

    @property
    def person(self) -> ControlPrincipal:
        """The asking person; the dispatcher has already refused a caller without one."""
        assert self.principal is not None
        return self.principal


def changed(
    what: str, before: object, after: object, *, undo: str, effective: str = "已立即生效"
) -> dict[str, object]:
    """The facts every change reports: from, to, whether it is effective, how to undo it."""
    return {"what": what, "from": before, "to": after, "effective": effective, "undo": undo}


def result_view(value: Any, change: Mapping[str, object] | None = None) -> Any:
    """The JSON shape of a management result; ``change`` leads because it is what matters."""
    if isinstance(value, ControlResult):
        reference = value.operation
        operation = asdict(reference) if reference is not None else None
        if reference is not None and operation is not None:
            operation["created_at"] = reference.created_at.isoformat()
            operation["updated_at"] = reference.updated_at.isoformat()
        if change is None and value.resource_id == "model_profiles":
            detail = value.effective_state.get("change")
            if isinstance(detail, Mapping) and "consumers" in detail:
                change = {k: thaw_json_value(v) for k, v in detail.items()}
        value = {
            "success": value.success,
            "resource_id": value.resource_id,
            "revision": value.revision,
            "effective_state": thaw_json_value(value.effective_state),
            "operation": operation,
        }
    if change is None or not isinstance(value, dict) or value.get("success") is False:
        return value
    return {"change": dict(change), **value}


def render_result(value: Any) -> str:
    return (
        value
        if isinstance(value, str)
        else json.dumps(result_view(value), ensure_ascii=False, indent=2)
    )


def identifier(
    kind: type[PersonId] | type[IdentityBindingId] | type[PresenceId], text: str, name: str
) -> str:
    try:
        return kind.parse(text).text
    except (TypeError, ValueError):
        raise UsageProblem(f"{name}格式不对。" if text else f"缺少{name}。") from None


OTHERS_REFUSED = "只能看或改自己的；别人的只限超级管理员。"


def others_refused() -> CommandRefused:
    return CommandRefused("superuser_required", OTHERS_REFUSED)
