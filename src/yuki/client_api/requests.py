"""Authorized projections of original event and command receipts across devices."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import Select, and_, func, literal_column, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.client_api.db_models import ClientDeviceModel
from yuki.client_api.errors import ClientError
from yuki.client_api.identity import ClientIdentityService, ClientPrincipal, fingerprint
from yuki.client_api.prompts import message_payload
from yuki.client_api.works import input_result, personal_work
from yuki.conversation.canonical_db_models import (
    CanonicalConversationModel,
    ControlCommandReceiptModel,
)
from yuki.conversation.ordinary_admission_db_models import OrdinaryTurnAdmissionModel
from yuki.domain.conversations import ConversationScope
from yuki.identity.db_models import IdentityBindingModel, PresenceModel
from yuki.identity.person_identity import person_family_condition, same_person_id
from yuki.identity.receipt_compat import transport_receipt
from yuki.persistence.models import AdminOperationEventModel, ChatEventModel
from yuki.runtime.work_recovery_schema import deliveries
from yuki.runtime.work_reply_receipts import sends_while_shown, temporary_answers
from yuki.runtime.work_schema_v1 import effects
from yuki.social.db_models import SocialOperationModel

if TYPE_CHECKING:
    from yuki.client_api.prompts import ClientPrompts


async def personal_command(
    session: AsyncSession,
    person_id: str,
    request_id: str,
    *,
    conversation_id: str | None = None,
) -> ControlCommandReceiptModel | None:
    scope = (
        ControlCommandReceiptModel.request_conversation_id == conversation_id
        if conversation_id is not None
        else and_(
            ControlCommandReceiptModel.request_conversation_id.is_(None),
            or_(
                ControlCommandReceiptModel.request_person_id == person_id,
                and_(
                    ControlCommandReceiptModel.request_person_id.is_(None),
                    ClientDeviceModel.person_id == person_id,
                ),
            ),
        )
    )
    return cast(
        ControlCommandReceiptModel | None,
        await session.scalar(
            select(ControlCommandReceiptModel)
            .outerjoin(
                ClientDeviceModel, ClientDeviceModel.id == ControlCommandReceiptModel.principal_id
            )
            .where(
                scope,
                ControlCommandReceiptModel.request_id == request_id,
            )
        ),
    )


class ClientRequests:
    def __init__(
        self, identity: ClientIdentityService, *, prompts: ClientPrompts | None = None
    ) -> None:
        self.identity = identity
        self.prompts = prompts

    async def message(
        self, session: AsyncSession, principal: ClientPrincipal, request_id: str
    ) -> ChatEventModel | None:
        conversation = await session.get(CanonicalConversationModel, principal.conversation_id)
        if conversation is None:
            return None
        presence = await session.get(PresenceModel, conversation.entry_presence_id)
        binding = await session.get(IdentityBindingModel, conversation.identity_binding_id)
        assert presence is not None and binding is not None
        scope = ConversationScope.private(
            presence.external_account_id,
            binding.external_account_id,
            platform=presence.platform,
            presence_id=presence.id,
            conversation_id=conversation.id,
            thread_id=conversation.thread_id,
        )
        receipt = await transport_receipt(
            session,
            presence_id=presence.id,
            scope=scope,
            event_type=f"message:{principal.platform}",
            ingress_key=principal.message_key(request_id),
        )
        if receipt is None:
            return None
        event = await session.scalar(
            select(ChatEventModel).where(
                ChatEventModel.canonical_event_id == receipt.canonical_event_id
            )
        )
        if (
            event is None
            or not event.author_person_id
            or not await same_person_id(session, event.author_person_id, principal.person_id)
            or event.canonical_conversation_id != principal.conversation_id
            or event.direction != "inbound"
            or event.suppression_status != "keeper"
        ):
            raise ClientError("not_found")
        return event

    async def get(self, principal: ClientPrincipal, request_id: str) -> dict[str, Any]:
        # Observe the live owner before reading receipts: it may commit its
        # final receipt and exit while this query still holds an earlier view.
        running = (
            self.prompts.is_running(principal, request_id) if self.prompts is not None else False
        )
        async with self.identity.database.read_session() as session:
            principal = await self.identity.require_principal(session, principal)
            command = await personal_command(
                session,
                principal.request_person_id,
                request_id,
                conversation_id=principal.request_conversation_id,
            )
            if command is not None and command.operation_kind != "client.message":
                result = (
                    json.loads(command.effective_state_json)
                    if command.effective_state_json
                    else None
                )
                if command.operation_kind in {
                    "client.work_input",
                    "client.work_cancel",
                    "client.work_move",
                }:
                    assert command.operation_ref is not None
                    await personal_work(session, principal.person_id, command.operation_ref)
                    if command.operation_kind == "client.work_input" and result is not None:
                        await input_result(
                            session,
                            principal,
                            command.operation_ref,
                            result,
                            request_id,
                            command.payload_hash,
                        )
                problem = None
                if command.problem_code:
                    audit = await session.get(AdminOperationEventModel, command.audit_id)
                    assert audit is not None
                    problem = {"code": command.problem_code, **json.loads(audit.after_json)}
                return {
                    "found": True,
                    "operation_kind": command.operation_kind,
                    "target": command.operation_ref,
                    "status": command.status,
                    "result": result,
                    "problem_code": command.problem_code,
                    "payload_hash": command.payload_hash,
                    "problem": problem,
                }
            event = await self.message(session, principal, request_id)
            if event is None:
                return {"found": False}
            if event.origin == "memory_correction":
                # Admission records the actual user action, not its completed mutation.
                # Retry the original UUID to finish preparation and the atomic domain receipt.
                return {"found": False}
            if event.origin == "work_input":
                raise ClientError("not_found")

            status: dict[str, Any] = (
                await self.prompts.projection(session, principal, event, command, running=running)
                if self.prompts is not None
                else {"turn": {"state": "unknown", "outcome": None}, "work": None}
            )
            work_ids = [item["work_id"] for item in status.get("works", ())]
            problem = None
            if command is not None and command.problem_code:
                audit = await session.get(AdminOperationEventModel, command.audit_id)
                assert audit is not None
                problem = {"code": command.problem_code, **json.loads(audit.after_json)}
            facts = {
                "found": True,
                "operation_kind": "message",
                "event_id": event.id,
                "conversation_id": event.canonical_conversation_id,
                "target": principal.conversation_id,
                "problem_code": command.problem_code if command is not None else None,
                "problem": problem,
                "payload_hash": fingerprint(
                    "message",
                    principal.conversation_id,
                    message_payload(event),
                ),
                **status,
            }
        # A live activation can finish after the first SQLite snapshot began.
        # Read its confirmed sends in a fresh snapshot after observing its exit.
        async with self.identity.database.read_session() as reader:
            result_ids = await _confirmed_results(reader, principal, event.id, request_id, work_ids)
        return {**facts, "result_event_ids": result_ids}


async def _confirmed_results(
    session: AsyncSession,
    principal: ClientPrincipal,
    event_id: int,
    request_id: str,
    work_ids: list[str],
) -> list[int]:
    """Follow original sends only. Temporary answers belong to their own request."""
    conversation = principal.conversation_id
    admission = await session.get(OrdinaryTurnAdmissionModel, event_id)
    answers = await temporary_answers(
        session, work_ids, input_id=admission.input_id if admission else None
    )
    turns = (
        f"{conversation}:event:{event_id}",
        f"{principal.platform}:{principal.binding_id}:"
        + (f"{conversation}:" if principal.platform == "acp" else "")
        + request_id,
    )
    social = SocialOperationModel
    sources: list[Select[Any]] = [select(social.id).where(social.source_turn_id.in_(turns))]
    if work_ids:
        domain = func.json_extract(
            effects.c.receipt_json, literal_column("'$.invocation.original_domain_ref'")
        )
        sources.extend(
            (
                select(deliveries.c.id).where(deliveries.c.work_id.in_(work_ids)),
                select(func.substr(domain, 8)).where(
                    effects.c.work_id.in_(work_ids), domain.like("social:%")
                ),
            )
        )
    direct = {outbound for outbound, request in answers.items() if request == event_id}
    if admission is not None and admission.work_id and admission.input_id is not None:
        direct |= await sends_while_shown(session, admission.work_id, admission.input_id)
    if direct:
        sources.append(select(social.id).where(social.event_id.in_(direct)))
    query = (
        select(ChatEventModel.id)
        .join(social, social.event_id == ChatEventModel.id)
        .join(
            CanonicalConversationModel,
            CanonicalConversationModel.id == ChatEventModel.canonical_conversation_id,
        )
        .where(
            social.id.in_(union_all(*sources)),
            social.source_conversation_id == conversation,
            social.status == "succeeded",
            ChatEventModel.direction == "outbound",
            ChatEventModel.suppression_status == "keeper",
            CanonicalConversationModel.kind == "private",
            person_family_condition(CanonicalConversationModel.person_id, principal.person_id),
        )
        .order_by(ChatEventModel.id)
    )
    if principal.platform == "acp":
        query = query.where(ChatEventModel.canonical_conversation_id == conversation)
    return [
        outbound
        for outbound in await session.scalars(query)
        if answers.get(outbound, event_id) == event_id
    ]
