"""Authenticated execution source shared by chat and scheduled work.

This is not an incoming message. A scheduled source has an execution ID and
no invented event, message ID, mentions, or reply author.
"""

from dataclasses import dataclass
from typing import Literal

from yuki.domain.messages import InboundMessage
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.principal import SELF, PrincipalRef


@dataclass(frozen=True, slots=True)
class ToolActor:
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

    def __post_init__(self) -> None:
        if self.principal_kind == "self" and self.origin is TurnOrigin.PROACTIVE_PRIVATE:
            # Yuki opening a private turn: anchored on its own turn row, no group,
            # no borrowed person, event or other run.
            if (
                not self.proactive_turn_id
                or not self.execution_id
                or self.initiative_run_id is not None
                or self.automation_run_id is not None
                or not self.conversation_id
                or not self.presence_id
                or self.group_id is not None
                or not self.bot_user_id
                or self.user_id
                or self.person_id
                or self.event_id is not None
                or self.mentioned_user_ids
                or self.mentioned_person_ids
            ):
                raise ValueError("invalid_self_tool_actor")
        elif self.principal_kind == "self":
            if (
                self.origin not in {TurnOrigin.SELF_INITIATIVE, TurnOrigin.SCHEDULED_AUTOMATION}
                or (self.origin is TurnOrigin.SELF_INITIATIVE and not self.initiative_run_id)
                or (
                    self.origin is TurnOrigin.SELF_INITIATIVE and self.automation_run_id is not None
                )
                or (
                    self.origin is TurnOrigin.SCHEDULED_AUTOMATION
                    and (
                        self.initiative_run_id is not None
                        or not self.execution_id
                        or not self.automation_run_id
                    )
                )
                or not self.conversation_id
                or not self.presence_id
                or not self.bot_user_id
                or self.user_id
                # In a private Conversation SELF uses its counterpart's authority.
                or (self.person_id and self.group_id is not None)
                or self.event_id is not None
                or self.mentioned_user_ids
                or self.mentioned_person_ids
                or self.proactive_turn_id is not None
            ):
                raise ValueError("invalid_self_tool_actor")
        elif (
            self.principal_kind != "person"
            or self.initiative_run_id is not None
            or self.automation_run_id is not None
            or self.proactive_turn_id is not None
            or self.origin in {TurnOrigin.SELF_INITIATIVE, TurnOrigin.PROACTIVE_PRIVATE}
        ):
            raise ValueError("invalid_tool_actor_principal")

    @property
    def source_key(self) -> str:
        if self.principal_kind == "self":
            if self.initiative_run_id is not None:
                return f"initiative:{self.initiative_run_id}"
            if self.proactive_turn_id is not None:
                return f"proactive:{self.proactive_turn_id}"
            return f"execution:{self.execution_id}"
        if self.event_id is not None:
            return f"event:{self.event_id}"
        if self.execution_id:
            return f"execution:{self.execution_id}"
        raise ValueError("missing_internal_source_anchor")

    @property
    def principal(self) -> PrincipalRef:
        if self.principal_kind == "self":
            return SELF
        if self.person_id is None:
            raise ValueError("person_principal_unresolved")
        return PrincipalRef("person", self.person_id)

    @classmethod
    def from_inbound(cls, inbound: InboundMessage) -> "ToolActor":
        return cls(
            user_id=inbound.sender.user_id,
            bot_user_id=inbound.bot_user_id,
            group_id=inbound.group_id,
            origin=TurnOrigin.USER_MESSAGE,
            instruction=inbound.text,
            event_id=inbound.source_event_id,
            execution_id=inbound.source_execution_id or "",
            person_id=inbound.person_id,
            conversation_id=inbound.conversation_id,
            presence_id=inbound.presence_id,
            mentioned_user_ids=inbound.mentioned_user_ids,
            mentioned_person_ids=inbound.mentioned_person_ids,
            platform=inbound.platform,
            space_id=inbound.space_id,
        )


def notification_actor(
    *,
    person_id: str | None,
    user_id: str,
    bot_user_id: str,
    instruction: str,
    execution_id: str,
    conversation_id: str,
    presence_id: str | None,
    platform: str,
) -> ToolActor | None:
    """The recipient a private notification acts for; a group notification has nobody.

    The notification is not this person's message: the actor names no event.
    """
    if person_id is None:
        return None
    return ToolActor(
        user_id=user_id,
        bot_user_id=bot_user_id,
        group_id=None,
        origin=TurnOrigin.PLUGIN_BACKGROUND,
        instruction=instruction,
        execution_id=execution_id,
        person_id=person_id,
        conversation_id=conversation_id,
        presence_id=presence_id,
        platform=platform,
    )
