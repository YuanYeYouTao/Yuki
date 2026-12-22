"""Trusted read identity for externalized model research material."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.conversation.observations import privacy_generation
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.work_source import acting_principal

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from yuki.runtime.work_source import WorkSource


async def result_source_is_current(
    session: AsyncSession, *, conversation: tuple[str, int] | None, privacy: int
) -> bool:
    """Check the original result versions in its owner's existing snapshot."""

    if conversation is not None and not await session.scalar(
        select(CanonicalConversationModel.id).where(
            CanonicalConversationModel.id == conversation[0],
            CanonicalConversationModel.generation == conversation[1],
        )
    ):
        return False
    return await privacy_generation(session) == privacy


class ArtifactRead(dict[str, object]):
    """A saved result page with Host provenance outside the model-facing mapping."""

    def __init__(
        self, data: dict[str, object], event_ids: tuple[int, ...], privacy: int | None
    ) -> None:
        super().__init__(data)
        self.source_event_ids = event_ids
        self.source_privacy_generation = privacy


@dataclass(frozen=True, slots=True)
class ArtifactAccess:
    conversation_id: str
    generation: int
    actor_person_id: str
    principal_kind: str = "person"
    read_scope: str = ""

    def __post_init__(self) -> None:
        if (
            not self.conversation_id
            or self.generation < 1
            or self.principal_kind not in {"person", "self"}
            or (self.principal_kind == "person" and not self.actor_person_id)
        ):
            raise ValueError("artifact_source_incomplete")

    def encode(self, privacy_generation: int) -> str:
        return json.dumps(
            {**asdict(self), "privacy_generation": privacy_generation}, sort_keys=True
        )


def access_from_source(conversation_id: str, generation: int, source: WorkSource) -> ArtifactAccess:
    """Only the host's already authenticated source may populate this value."""
    kind, person_id = acting_principal(source.principal_kind, source.actor_person_id)
    return ArtifactAccess(conversation_id, generation, person_id, kind, source.read_scope or "")


def access_from_runtime(runtime: Any, *, generation: int | None = None) -> ArtifactAccess:
    # Only a notification without a recipient runs without an actor; it reads as Yuki.
    actor = (
        None
        if runtime.actor_context is None and runtime.origin is TurnOrigin.PLUGIN_BACKGROUND
        else runtime.require_actor()
    )
    snapshot = runtime.turn_snapshot
    if snapshot is not None:
        generation = snapshot.generation
    if generation is None and runtime.sandbox_source is not None:
        generation = runtime.sandbox_source.generation
    if generation is None:
        raise ValueError("artifact_source_incomplete")
    # This is a description of the authenticated reading contract, never a grant.
    scope = json.dumps(
        {
            "memory": sorted(str(value) for value in (runtime.memory_allowed_scopes or ())),
            "plugin_id": runtime.context_plugin_id,
            "delegation_id": runtime.context_read_contract,
        },
        sort_keys=True,
    )
    kind, person_id = (
        acting_principal(None, None)
        if actor is None
        else (actor.principal_kind, actor.person_id or "")
    )
    return ArtifactAccess(
        str(runtime.effective_conversation_id or ""), generation, person_id, kind, scope
    )
