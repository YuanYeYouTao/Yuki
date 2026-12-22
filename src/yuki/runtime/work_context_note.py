"""Optional sourced observations; never task authority or execution receipts."""

from __future__ import annotations

import json
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field
from sqlalchemy import select

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.execution_trace.db_models import ExecutionTraceStateModel
from yuki.identity.person_identity import same_person_id
from yuki.persistence.models import ChatEventModel, ToolArtifactModel
from yuki.runtime.work_replies import question_owner
from yuki.runtime.work_schema_v1 import effects, inputs, work
from yuki.runtime.work_source import acting_principal, parse_work_source
from yuki.time.formatting import view_moment
from yuki.tool_results.access import ArtifactAccess, access_from_source
from yuki.tool_results.artifacts import ToolArtifactRepository

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from yuki.runtime.work_control import WorkControl


class SourcedFact(BaseModel):
    text: str
    refs: list[str] = Field(min_length=1)


class ContextNote(BaseModel):
    version: int = 1
    facts: list[SourcedFact] = Field(default_factory=list)
    unresolved: list[SourcedFact] = Field(default_factory=list)
    next_steps: list[SourcedFact] = Field(default_factory=list)


async def validate_note(  # noqa: C901, PLR0912
    control: WorkControl, value: Any, *, goal: str | None = None
) -> tuple[dict[str, Any], tuple[str, ...], int, int, ArtifactAccess | None]:
    note = ContextNote.model_validate(value).model_dump()
    refs: set[str] = set()
    for section in ("facts", "unresolved", "next_steps"):
        for fact in note[section]:
            refs.update(fact["refs"])
    if control.current is None:
        raise ValueError("no_active_work")
    # The note is saved under the read identity its readers are checked against.
    access = reader_access(control)

    identity = control.current["id"]
    source = parse_work_source(control.current["source_json"])
    stored_kind, stored_actor = acting_principal(source.principal_kind, source.actor_person_id)
    selected_events = {
        source.trigger_event_id,
        *(control.session.event_ids if control.session is not None else ()),
        *(getattr(control.session, "public_event_ids", ()) if control.session is not None else ()),
    }
    handles = []
    async with control.repository.database.read_session() as reader:
        if control.context_access is not None and (
            stored_kind != control.context_access.principal_kind
            or (
                stored_actor != control.context_access.actor_person_id
                and not await same_person_id(
                    reader, stored_actor, control.context_access.actor_person_id
                )
            )
        ):
            raise ValueError("work_context_note_actor_mismatch")
        conversation = await reader.get(CanonicalConversationModel, control.lease.conversation_id)
        if conversation is None or conversation.generation != control.lease.generation:
            raise ValueError("work_context_note_source_changed")
        source_revision = conversation.prompt_source_revision
        privacy = int(
            await reader.scalar(
                select(ExecutionTraceStateModel.privacy_generation).where(
                    ExecutionTraceStateModel.id == 1
                )
            )
            or 0
        )
        for ref in sorted(refs):
            if ref == "goal" and (goal or control.current["goal"]):
                continue
            kind, _, key = ref.partition(":")
            valid: Any = None
            if kind == "input" and key.isdecimal():
                valid = await reader.scalar(
                    select(inputs.c.id).where(
                        inputs.c.id == int(key),
                        inputs.c.work_id == identity,
                        inputs.c.generation == control.lease.generation,
                        inputs.c.state.in_(("staged", "consumed")),
                    )
                )
            elif kind == "event" and key.isdecimal() and int(key) in selected_events:
                valid = await reader.scalar(
                    select(ChatEventModel.id).where(
                        ChatEventModel.id == int(key),
                        ChatEventModel.canonical_conversation_id == control.lease.conversation_id,
                    )
                )
            elif kind == "event" and key.isdecimal():
                # What this Work itself delivered, by its original send receipt.
                sent = await question_owner(reader, int(key))
                valid = sent is not None and sent.owner == identity
            elif kind == "effect" and key:
                valid = await reader.scalar(
                    select(effects.c.effect_key).where(
                        effects.c.effect_key == key,
                        effects.c.work_id == identity,
                        effects.c.state != "prepared",
                    )
                )
            elif kind == "child" and key:
                valid = await reader.scalar(
                    select(work.c.id).where(
                        work.c.id == key,
                        work.c.parent_work_id == identity,
                    )
                )
            elif kind == "artifact" and key:
                row = await reader.get(ToolArtifactModel, key)
                if (
                    row is not None
                    and not row.deleting
                    and await ToolArtifactRepository._authorized(
                        reader,
                        row,
                        control.context_access
                        or access_from_source(
                            control.lease.conversation_id, control.lease.generation, source
                        ),
                    )
                ):
                    valid = key
                    handles.append(key)
            if not valid:
                raise ValueError("work_context_note_invalid_reference")
    return note, tuple(handles), source_revision, privacy, access


def reader_access(control: WorkControl) -> ArtifactAccess | None:
    """The current caller's trusted read identity; None when it cannot read notes."""
    try:
        return control.context_access or access_from_source(
            control.lease.conversation_id, control.lease.generation, control.source
        )
    except ValueError:
        return None


async def visible_context_note(
    control: WorkControl, *, include_saved_at: bool = False
) -> dict[str, Any] | None:
    """Select optional semantic payload using the current trusted read identity."""
    if control.current is None:
        return None
    saved = json.loads(control.current["checkpoint_json"]).get("context_note")
    access = reader_access(control)
    if not isinstance(saved, dict) or access is None:
        return None
    async with control.repository.database.read_session() as reader:
        payload = await readable_note(reader, saved, control.current["source_json"], access)
    if include_saved_at and payload is not None and "saved_at" in saved:
        payload["saved_at"] = view_moment(saved["saved_at"])
    return payload


async def readable_note(
    reader: AsyncSession, saved: Any, source_json: str, access: ArtifactAccess
) -> dict[str, Any] | None:
    """A Work's saved note payload if this reader may see it now, inside the caller's snapshot.

    ``source_json`` is the Work that owns the note; ``access`` is the current caller.
    """
    if not isinstance(saved, dict):
        return None
    source = parse_work_source(source_json)
    try:
        payload = ContextNote.model_validate(saved.get("payload")).model_dump()
    except ValueError:
        return None
    kind, actor_person_id = acting_principal(source.principal_kind, source.actor_person_id)
    if kind != access.principal_kind or any(
        saved.get("access", {}).get(key) != value
        for key, value in asdict(access).items()
        if key != "actor_person_id"
    ):
        return None
    for person_id in (
        actor_person_id,
        saved.get("access", {}).get("actor_person_id", ""),
    ):
        if person_id != access.actor_person_id and not await same_person_id(
            reader, person_id, access.actor_person_id
        ):
            return None
    conversation = await reader.get(CanonicalConversationModel, access.conversation_id)
    privacy = int(
        await reader.scalar(
            select(ExecutionTraceStateModel.privacy_generation).where(
                ExecutionTraceStateModel.id == 1
            )
        )
        or 0
    )
    if (
        conversation is None
        or conversation.generation != access.generation
        or saved.get("privacy_generation") != privacy
        # Notes saved before every writer encoded its read identity carry only the
        # top-level generation; a recorded nested one must agree as well.
        or saved.get("access", {}).get("privacy_generation", privacy) != privacy
    ):
        return None
    return payload
