"""An irreversible command runs only after its person agrees in a later message of their own.

The request is an ordinary audit row and its ID is the number the person repeats. Whether
they agreed is read from the stored message, never from what the model says.
"""

from __future__ import annotations

import hashlib
import json
import re
from uuid import UUID

from sqlalchemy import select

from yuki.admin.audit import add_audit_event
from yuki.admin.models import AdminActor, ControlAuditRef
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


def stable_call_id(*parts: object) -> str:
    """The same call always gets the same UUID4-shaped request ID."""
    digest = hashlib.sha256("\n".join(map(str, parts)).encode()).digest()
    return str(UUID(bytes=digest[:16], version=4))


class Confirmations:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def agreed(
        self, actor: AdminActor, line: str, messages: tuple[ChatEventModel, ...]
    ) -> str | None:
        """The call ID of the confirmed request; the same request always yields the same one."""
        for event in messages:
            match = _AGREED.fullmatch(own_text(event).strip(" \n。.!！"))
            if match is None:
                continue
            async with self._database.read_session() as session:
                row = await session.get(AdminOperationEventModel, int(match[1]))
            if row is None or row.capability != CAPABILITY:
                continue
            asked = json.loads(row.after_json)
            if (
                row.actor_user_id == actor.person_id
                and asked["line"] == line
                and asked["conversation"] == event.canonical_conversation_id
                and asked["event"] < event.id
            ):
                return stable_call_id("confirmed", row.id, line)
        return None

    async def ask(self, actor: AdminActor, line: str) -> int:
        """Record what was asked for; repeating it within one message keeps the number."""
        assert actor.person_id is not None
        wanted = {
            "line": line,
            "event": actor.trigger_event_id,
            "conversation": actor.canonical_conversation_id,
        }
        async with self._database.immediate_session() as session:
            latest = await session.scalar(
                select(AdminOperationEventModel)
                .where(
                    AdminOperationEventModel.actor_user_id == actor.person_id,
                    AdminOperationEventModel.capability == CAPABILITY,
                )
                .order_by(AdminOperationEventModel.id.desc())
                .limit(1)
            )
            if latest is not None and json.loads(latest.after_json) == wanted:
                return latest.id
            row = await add_audit_event(
                session,
                actor=ControlAuditRef(
                    user_id=actor.person_id,
                    trigger_message_id=actor.trigger_message_id,
                    conversation_key=actor.conversation_key,
                    principal_kind="person",
                    principal_id=actor.person_id,
                ),
                capability=CAPABILITY,
                operation="ask",
                target_type="command",
                target_id=" ".join(line.split()[:2]),
                before={},
                after=wanted,
                success=True,
                error_category=None,
                duration_seconds=0.0,
            )
            return row.id


def asked_view(line: str, affects: str, number: int) -> dict[str, object]:
    return {
        "status": "confirmation_required",
        "command": line,
        "affects": affects,
        "undo": "不能撤回",
        "confirm": str(number),
        "next": f"还没有执行。把影响告诉对方；对方要在下一条消息里只回复“确认 {number}”，"
        "然后你再调用同一条命令。",
    }
