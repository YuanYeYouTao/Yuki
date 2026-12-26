"""An irreversible command runs only after its person agrees in a later message of their own.

The request is an ordinary audit row and its ID is the number the person repeats. The Bot
reads the agreement from that message before any model sees it and runs the command itself:
a model can only ask, and an erased or transferred conversation still gets its answer.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import select

from yuki.admin.audit import add_audit_event
from yuki.admin.models import AdminActor, ControlAuditRef
from yuki.domain.messages import InboundMessage
from yuki.persistence.database import Database
from yuki.persistence.models import AdminOperationEventModel, ChatEventModel

CAPABILITY = "confirmation"
_AGREED = re.compile(r"确认\s*(\d{1,18})")


def own_text(event: ChatEventModel) -> str:
    """What the person typed or said; quotes, forwards and mentions are not their words."""
    segments = json.loads(event.segments_json)
    typed = "".join(
        str(item["data"].get("text", "")) for item in segments if item.get("type") == "text"
    )
    return (typed or event.audio_transcript or ("" if segments else event.content)).strip()


def agreed_number(message: InboundMessage) -> int | None:
    """The number of a message that says nothing but 确认 N; a mention beside it is fine."""
    text, cursor = "", 0
    for mention in message.mentions:
        text += message.text[cursor : mention.text_start]
        cursor = mention.text_end
    text += message.text[cursor:]
    match = _AGREED.fullmatch(text.strip(" \n。.!！"))
    return int(match[1]) if match is not None else None


def stable_call_id(*parts: object) -> str:
    """The same call always gets the same UUID4-shaped request ID."""
    digest = hashlib.sha256("\n".join(map(str, parts)).encode()).digest()
    return str(UUID(bytes=digest[:16], version=4))


@dataclass(frozen=True, slots=True)
class Confirmable:
    """What the person reviews, and the command bound to this exact resource/version."""

    description: str
    line: str
    document: str = ""
    artifact_id: str = ""


class Confirmations:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def requested(self, number: int, message: InboundMessage) -> str | None:
        """The command line this person was asked to confirm under this number."""
        async with self._database.read_session() as session:
            row = await session.get(AdminOperationEventModel, number)
        if row is None or row.capability != CAPABILITY or row.actor_user_id != message.person_id:
            return None
        requested = json.loads(row.after_json)
        # Pre-admission routing precedes event allocation. At execution the new
        # internal event must be later than the one that requested confirmation.
        if message.source_event_id is not None and message.source_event_id <= requested["event_id"]:
            return None
        return str(requested["line"])

    async def ask(self, actor: AdminActor, line: str) -> int:
        """Record what was asked for; the row's ID is the number to repeat."""
        assert actor.person_id is not None and actor.trigger_event_id is not None
        key = stable_call_id(CAPABILITY, actor.trigger_event_id, actor.person_id, line)
        async with self._database.immediate_session() as session:
            previous = await session.scalar(
                select(AdminOperationEventModel.id).where(
                    AdminOperationEventModel.control_request_id == key,
                    AdminOperationEventModel.capability == CAPABILITY,
                )
            )
            if previous is not None:
                return previous
            row = await add_audit_event(
                session,
                actor=ControlAuditRef(
                    user_id=actor.person_id,
                    trigger_message_id=actor.trigger_message_id,
                    conversation_key=actor.conversation_key,
                    principal_kind="person",
                    principal_id=actor.person_id,
                    control_request_id=key,
                ),
                capability=CAPABILITY,
                operation="ask",
                target_type="command",
                target_id=" ".join(line.split()[:2]),
                before={},
                after={"line": line, "event_id": actor.trigger_event_id},
                success=True,
                error_category=None,
                duration_seconds=0.0,
            )
            return row.id


def asked_view(impact: Confirmable, number: int) -> dict[str, object]:
    view: dict[str, object] = {
        "status": "confirmation_required",
        "command": impact.line,
        "affects": "\n\n".join(filter(None, (impact.description, impact.document))),
        "undo": "不能撤回",
        "confirm": str(number),
        "next": f"还没有执行。把影响告诉对方，请对方单独回复“确认 {number}”；"
        "收到后由 Bot 直接执行并答复，不用再调用。",
    }
    if impact.artifact_id:
        # The first field in a paged result still delivers the full original via send.
        view["action"] = {
            "send": {
                "file": {"artifact_id": impact.artifact_id},
                "text": f"{impact.description}\n核对附件全文后，如同意请单独回复“确认 {number}”。",
            }
        }
    return view
