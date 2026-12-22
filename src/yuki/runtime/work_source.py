"""The persisted authority of one Work: who and what it acts for.

``runtime_work.source_json`` holds exactly one of these variants. The entry point that
admits the Work writes it; every reader parses it here once and uses typed fields. An
unknown owner or origin, or a known field of the wrong type, is a parse error.

Recovery (``yuki.services.execution_sources``) checks a parsed source against current
canonical state; these types only describe what was stored.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Discriminator, Tag, TypeAdapter

from yuki.domain.tool_actor import ToolActor
from yuki.runtime.origin import TurnOrigin

if TYPE_CHECKING:
    from yuki.persistence.models import ChatEventModel

# The fields that keep one actor's Work apart from another's in a Conversation.
SOURCE_SCOPE_FIELDS = (
    "actor_person_id",
    "origin",
    "plugin_id",
    "delegation_id",
    "execution_boundary",
    "principal_kind",
    "initiative_run_id",
)


def acting_principal(kind: str | None, person_id: str | None) -> tuple[str, str]:
    """Whose wait, note or result it is: SELF's, or this Person's.

    A source that corresponds to nobody, such as a group notification, is Yuki's own.
    """
    if kind == "self" or not person_id:
        return "self", person_id or ""
    return "person", person_id


class _WorkSourceFields(BaseModel):
    # Rows written by earlier releases carry retired keys. They ride along unread, so a
    # parsed source encodes back to the bytes it was stored with.
    model_config = ConfigDict(extra="allow", frozen=True, strict=True)

    origin: str | None = None
    conversation_id: str | None = None
    generation: int | None = None
    actor_person_id: str | None = None
    actor_user_id: str | None = None
    principal_kind: Literal["person", "self"] | None = None
    actor_is_superuser: bool | None = None
    trigger_event_id: int | None = None
    presence_id: str | None = None
    bot_user_id: str | None = None
    space_id: str | None = None
    instruction: str | None = None
    read_scope: str | None = None
    plugin_id: str | None = None
    initiative_run_id: str | None = None
    delegation_id: str | None = None
    execution_boundary: str | None = None
    parent_execution_id: str | None = None
    delivery_contract: Literal["return_to_caller"] | None = None
    # A worker or delegation record holds its parent's source under its own identity.
    work_id: str | None = None
    parent_work_id: str | None = None
    worker: bool | None = None
    # A notice Work telling the user about an observed delegation record.
    observation_id: str | None = None
    # An explicit caller limit is a total for the root and its workers.
    model_limit: int | None = None
    tool_limit: int | None = None
    # Only original plugin rows carry it; it still belongs to their read contract.
    allowed_tools: list[str] | None = None

    def as_json(self) -> dict[str, Any]:
        """Exactly the keys this source was written or parsed with."""
        return self.model_dump(mode="json", exclude_unset=True)

    def encode(self) -> str:
        return json.dumps(self.as_json(), ensure_ascii=False, sort_keys=True, allow_nan=False)

    def scope(self) -> dict[str, str | None]:
        return {name: getattr(self, name) for name in SOURCE_SCOPE_FIELDS}

    def with_work(self, work_id: str) -> Self:
        """The same authority, naming the Work an execution reports to."""
        return self.model_copy(update={"work_id": work_id})

    def for_notice(self, observation_id: str) -> Self:
        """The record's authority for an ordinary Main that tells the user what happened."""
        kept = self.model_dump(
            mode="json", exclude_unset=True, exclude={"work_id", "parent_work_id"}
        )
        return self.model_validate_json(json.dumps(kept | {"observation_id": observation_id}))

    def for_worker(self, work_id: str, parent_work_id: str | None) -> Self:
        """The same authority, recorded under a child Work's own identity."""
        return self.model_copy(
            update={"work_id": work_id, "parent_work_id": parent_work_id}
            | ({"worker": True} if parent_work_id is not None else {})
        )


class MessageWorkSource(_WorkSourceFields):
    """A person's message admitted the Work; recovery reads that original event."""

    origin: Literal[TurnOrigin.USER_MESSAGE, TurnOrigin.AUTONOMOUS_GROUP]
    direct: bool = False
    principal_kind: Literal["person"] | None = None

    @classmethod
    def of(cls, event: ChatEventModel, *, generation: int, is_superuser: bool) -> Self:
        """A new Work for this person's own message, whichever round hands it over."""
        return cls(
            origin=TurnOrigin.USER_MESSAGE,
            principal_kind="person",
            direct=True,
            actor_person_id=event.author_person_id,
            actor_user_id=event.sender_user_id,
            actor_is_superuser=is_superuser,
            trigger_event_id=event.id,
            bot_user_id=event.bot_user_id,
            generation=generation,
            conversation_id=event.canonical_conversation_id,
            presence_id=event.ingress_presence_id,
        )


class SelfWorkSource(_WorkSourceFields):
    """An accepted SELF initiative run and its original scene; what it makes is SELF's.

    A group wake targets ``group_id``; a wake in a private Conversation targets the
    counterpart account in ``user_id`` and acts with the authority of that Person,
    ``actor_person_id``. A group wake, and a row from before the Person was stored, has none.
    """

    origin: Literal["self_initiative"]
    principal_kind: Literal["self"]
    initiative_run_id: str
    conversation_id: str
    generation: int
    instruction: str
    actor_user_id: Literal[""] | None = None
    trigger_event_id: None = None
    person_id: Literal[""] | None = None
    group_id: str | None = None
    user_id: str | None = None


class AutomationWorkSource(_WorkSourceFields):
    """One scheduled occurrence of an Automation, for its creator or for SELF."""

    owner: Literal["automation"]
    origin: Literal["scheduled_automation"]
    automation_id: int | None = None
    automation_run_id: int | None = None
    script_hash: str | None = None
    step_id: str | None = None
    current_group_id: str | None = None


class PluginBackgroundWorkSource(_WorkSourceFields):
    """A plugin Job's turn on its original event.

    ``actor_person_id`` is the counterpart of the private Conversation it was published to,
    never whoever granted the publication. A group turn, and a row from before the Person
    was stored, has none.
    """

    owner: Literal["plugin_background"]
    origin: TurnOrigin | None = None
    plugin_id: str
    generation: int


class SavedActor(BaseModel):
    """The ToolActor a plugin invocation was admitted for, as it was stored."""

    # Original rows also carry ``platform_message_id``; it is not part of the actor.
    model_config = ConfigDict(extra="allow", frozen=True, strict=True)

    user_id: str
    bot_user_id: str
    group_id: str | None
    origin: TurnOrigin
    instruction: str
    event_id: int | None = None
    execution_id: str = ""
    person_id: str | None = None
    conversation_id: str | None = None
    presence_id: str | None = None
    mentioned_user_ids: tuple[str, ...] = ()
    mentioned_person_ids: tuple[str, ...] = ()
    principal_kind: Literal["person", "self"] = "person"
    initiative_run_id: str | None = None
    automation_run_id: int | None = None
    platform: str = "qq"
    space_id: str | None = None
    proactive_turn_id: str | None = None

    @classmethod
    def of(cls, actor: ToolActor) -> SavedActor:
        return cls(**asdict(actor))

    def actor(self, **scene: str | None) -> ToolActor:
        """The original actor; ``scene`` replaces facts read again from its event."""
        fields = self.model_dump(include=set(ToolActor.__dataclass_fields__))
        return ToolActor(**(fields | scene))


class PluginInvocationWorkSource(_WorkSourceFields):
    """A plugin's Main invocation under the approved revision and permission it used.

    ``execution_source`` is the SELF or scheduled source the plugin was called from;
    without one, the plugin was called from its actor's message.
    """

    owner: Literal["plugin_invocation"]
    origin: TurnOrigin | None = None
    plugin_id: str
    approval_revision: str
    permission: str
    actor_user_id: str
    bot_user_id: str
    conversation_key: str
    context_data: str
    context_profile: str
    # Rows from before the original actor and generation were stored lack both.
    actor_source: SavedActor | None = None
    execution_source: WorkSource | None = None
    person_id: str | None = None

    def message_source(self) -> MessageWorkSource:
        """The actor's message this plugin was called from; any other origin is an error."""
        return MessageWorkSource.model_validate(
            {
                "origin": self.actor_source.origin if self.actor_source is not None else None,
                "generation": self.generation,
                "trigger_event_id": self.trigger_event_id,
                "actor_person_id": self.actor_person_id,
                "presence_id": self.presence_id,
                "bot_user_id": self.bot_user_id,
            }
        )


class RetiredEntrypointWorkSource(_WorkSourceFields):
    """A Main call from before Host ownership was stored (suspended by migration 0060).

    It names no owner the Host could revalidate, so it never resumes.
    """

    origin: Literal["plugin_session", "scheduled_automation"]


class ReleasedWorkSource(_WorkSourceFields):
    """An archived worker's source, released with its recovery material (stored ``{}``).

    It names no one and authorizes nothing: every field reads as absent.
    """


_OWNERS = frozenset({"automation", "plugin_background", "plugin_invocation"})
_ORIGINS = {
    "user_message": "message",
    "autonomous_group": "message",
    "self_initiative": "self",
    "plugin_session": "retired",
    "scheduled_automation": "retired",
}


def takes_messages(source: WorkSource) -> bool:
    """The round's person may speak into it, so it can hand their message over.

    SELF's own round leaves their message to a round of theirs, and a plugin's own
    invocation never opens Work under its actor's full authority.
    """
    return source.origin == TurnOrigin.USER_MESSAGE or (
        bool(source.actor_person_id)
        and source.principal_kind != "self"
        and isinstance(source, (AutomationWorkSource, PluginBackgroundWorkSource))
    )


def source_variant(value: Any) -> str | None:
    """The variant a source's owner or origin selects; None when neither names one.

    Only the archive's exact empty object is a released source.
    """
    if isinstance(value, Mapping):
        if not value:
            return "released"
        owner, origin = value.get("owner"), value.get("origin")
    else:
        owner, origin = getattr(value, "owner", None), getattr(value, "origin", None)
    if owner is not None:
        return owner if isinstance(owner, str) and owner in _OWNERS else None
    return _ORIGINS.get(origin) if isinstance(origin, str) else None


WorkSource = Annotated[
    Annotated[MessageWorkSource, Tag("message")]
    | Annotated[SelfWorkSource, Tag("self")]
    | Annotated[AutomationWorkSource, Tag("automation")]
    | Annotated[PluginBackgroundWorkSource, Tag("plugin_background")]
    | Annotated[PluginInvocationWorkSource, Tag("plugin_invocation")]
    | Annotated[RetiredEntrypointWorkSource, Tag("retired")]
    | Annotated[ReleasedWorkSource, Tag("released")],
    Discriminator(source_variant),
]

PluginInvocationWorkSource.model_rebuild()
_WORK_SOURCE: TypeAdapter[WorkSource] = TypeAdapter(WorkSource)


def parse_work_source(raw: str | bytes) -> WorkSource:
    """Parse stored ``source_json``; raises ``pydantic.ValidationError`` (a ValueError)."""
    return _WORK_SOURCE.validate_json(raw)


def invocation_source(
    requested: WorkSource | None,
    *,
    origin: TurnOrigin,
    actor_user_id: str,
    execution_boundary: str | None,
    parent_execution_id: str | None,
) -> WorkSource:
    """The root of a synchronous invocation, which returns to its original caller.

    The entry point's ``requested`` source, if any, carries the authority; the origin
    decides the variant again, so an origin with no owner variant is a parse error.
    """
    return parse_work_source(
        json.dumps(
            (requested.as_json() if requested is not None else {})
            | {
                "origin": origin.value,
                "actor_user_id": actor_user_id,
                "execution_boundary": execution_boundary,
                "parent_execution_id": parent_execution_id,
                "delivery_contract": "return_to_caller",
            }
        )
    )
