"""Project and cancel an original personal request, without another Agent loop."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, insert, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.admin.authority.json_types import JsonValue
from yuki.client_api.agent_target import stored_target, target_data
from yuki.client_api.errors import ClientError
from yuki.client_api.identity import ClientIdentityService, ClientPrincipal, fingerprint
from yuki.concurrency import ConcurrencyManager
from yuki.conversation.canonical_db_models import ControlCommandReceiptModel
from yuki.conversation.ordinary_admission_db_models import OrdinaryTurnAdmissionModel
from yuki.gateway.providers.app.ingress import AppGateway
from yuki.identity.person_identity import same_person_condition, same_person_id
from yuki.persistence.models import AdminOperationEventModel, ChatEventModel
from yuki.runtime.activation_bindings import ActiveWorkBindings
from yuki.runtime.work_management import manage_work
from yuki.runtime.work_query_schema import user_request_root
from yuki.runtime.work_schema_v1 import inputs, prompt_cancellations, work
from yuki.runtime.work_tree import descendant_work_ids

if TYPE_CHECKING:
    from yuki.services.processor import ProcessResult

_FAILED_OUTCOMES = frozenset(
    {
        "cancelled",
        "processing_failure",
        "llm_not_configured",
        "empty_llm_response",
        "llm_failure",
        "capacity_failure",
        "validation_failure",
        "send_or_storage_failure",
        "internal_failure",
    }
)
_TERMINAL_WORK = frozenset({"completed", "failed", "cancelled"})


def message_payload(event: ChatEventModel) -> dict[str, Any]:
    segments = json.loads(event.segments_json)
    target = stored_target(segments)
    return {
        "text": segments[0]["data"]["text"],
        "attachments": [
            part["data"]["media_id"] for part in segments if part.get("data", {}).get("media_id")
        ],
        **({"agent_target": target_data(target)} if target is not None else {}),
    }


async def request_roots(
    session: AsyncSession, principal: ClientPrincipal, event: ChatEventModel
) -> list[dict[str, Any]]:
    """Only goals created by this event, never the Work that happened to read it."""
    admission = await session.get(OrdinaryTurnAdmissionModel, event.id)
    query = select(work.c.id, work.c.state, work.c.revision, work.c.reason).where(
        func.json_extract(work.c.source_json, literal_column("'$.trigger_event_id'")) == event.id,
        work.c.conversation_id == event.canonical_conversation_id,
        func.json_extract(work.c.source_json, "$.conversation_id")
        == event.canonical_conversation_id,
        user_request_root(),
        same_person_condition(
            func.json_extract(work.c.source_json, "$.actor_person_id"), principal.person_id
        ),
    )
    if admission is not None:
        query = query.where(work.c.generation == admission.generation)
    rows = await session.execute(query.order_by(work.c.created, work.c.id))
    return [dict(row) for row in rows.mappings()]


async def cancel_scoped(
    writer: AsyncSession, principal: ClientPrincipal, event: ChatEventModel
) -> tuple[list[str], bool]:
    from yuki.runtime.foreground import resolve_event

    previous = (
        await writer.execute(
            select(prompt_cancellations).where(prompt_cancellations.c.event_id == event.id)
        )
    ).first()
    if previous is not None:
        return json.loads(previous.affected_json), previous.withdrawn
    linked = await request_roots(writer, principal, event)
    tree: list[str] = []
    for root in linked:
        tree.extend(await descendant_work_ids(writer, root["id"], include_self=True))
    admission = await writer.get(OrdinaryTurnAdmissionModel, event.id)
    withdrawn = False
    if admission is not None and admission.work_id:
        if admission.input_id is not None:
            from yuki.runtime.work_replies import restore_unread_wait

            await restore_unread_wait(writer, admission.work_id, admission.input_id, event.id)
        withdrawn = await resolve_event(writer, admission.work_id, event.id, "withdrawn")
        if not withdrawn and not linked and admission.input_id is not None:
            # An explicitly quoted reply is not an open foreground input.
            # A still-pending one can be withdrawn without revoking its parent.
            from sqlalchemy import update

            withdrawn = bool(
                await writer.scalar(
                    update(inputs)
                    .where(
                        inputs.c.id == admission.input_id,
                        inputs.c.event_id == event.id,
                        inputs.c.state == "pending",
                        inputs.c.disposition.is_(None),
                    )
                    .values(state="cancelled", disposition="withdrawn")
                    .returning(inputs.c.id)
                )
            )
    affected = []
    for identity in tree:
        status = (
            await writer.execute(select(work.c.state, work.c.revision).where(work.c.id == identity))
        ).one()
        if status.state not in _TERMINAL_WORK:
            await manage_work(
                writer, identity, status.revision, "cancel", reason="client_prompt_cancelled"
            )
        if status.state not in {"completed", "failed"}:
            affected.append(identity)
    await writer.execute(
        insert(prompt_cancellations).values(
            event_id=event.id,
            affected_json=json.dumps(affected),
            withdrawn=withdrawn,
        )
    )
    return affected, withdrawn


class ClientPrompts:
    def __init__(
        self,
        identity: ClientIdentityService,
        gateways: Mapping[str, AppGateway],
        active_bindings: ActiveWorkBindings,
        *,
        concurrency: ConcurrencyManager,
    ) -> None:
        self.identity = identity
        self.gateways = dict(gateways)
        self.active_bindings = active_bindings
        self.concurrency = concurrency
        for gateway in self.gateways.values():
            gateway.on_finished = self.finish

    def is_running(self, principal: ClientPrincipal, request_id: str) -> bool:
        task = self.gateways[principal.platform].request_task(principal.conversation_id, request_id)
        return task is not None and not task.done()

    def _work_completions(self, tree: Iterable[str]) -> tuple[asyncio.Future[None], ...]:
        return tuple(
            completed
            for identity in tree
            for completed in self.active_bindings.completions(identity)
        )

    async def finish(
        self,
        principal: ClientPrincipal,
        request_id: str,
        event_id: int,
        result: ProcessResult | None,
        error: BaseException | None,
    ) -> None:
        from yuki.client_api.requests import personal_command

        outcome = (
            "cancelled"
            if isinstance(error, asyncio.CancelledError)
            else "processing_failure"
            if error is not None
            else result.reason
            if result is not None
            else "processing_failure"
        )
        while True:
            async with self.identity.database.read_session() as reader:
                original = await reader.get(ChatEventModel, event_id)
                if original is None:
                    return
                source_segments = original.segments_json
                bound = fingerprint("message", principal.conversation_id, message_payload(original))
            async with self.identity.database.immediate_session() as writer:
                event = await writer.get(ChatEventModel, event_id)
                if (
                    event is None
                    or event.canonical_conversation_id != principal.conversation_id
                    or event.suppression_status != "keeper"
                    or not event.author_person_id
                    or not await same_person_id(writer, event.author_person_id, principal.person_id)
                ):
                    return
                if event.segments_json != source_segments:
                    continue
                previous = await personal_command(
                    writer,
                    principal.request_person_id,
                    request_id,
                    conversation_id=principal.request_conversation_id,
                )
                if previous is not None:
                    return
                state: dict[str, JsonValue] = {
                    "event_id": event.id,
                    "conversation_id": principal.conversation_id,
                    "outcome": outcome,
                    "handled": result.handled if result is not None else False,
                    "sent_messages": result.sent_messages if result is not None else 0,
                    "error_category": type(error).__name__ if error is not None else None,
                }
                await self.identity.receipts.record_personal_command(
                    writer,
                    principal_id=principal.device_id,
                    principal_kind="device",
                    person_id=principal.person_id,
                    request_id=request_id,
                    operation="client.message",
                    operation_ref=principal.conversation_id,
                    payload_hash=bound,
                    resource_id=str(event.id),
                    result=state,
                    problem_code=outcome if outcome in _FAILED_OUTCOMES else None,
                    request_person_id=principal.request_person_id,
                    request_conversation_id=principal.request_conversation_id,
                )
            return

    async def projection(
        self,
        session: AsyncSession,
        principal: ClientPrincipal,
        event: ChatEventModel,
        receipt: ControlCommandReceiptModel | None,
        *,
        running: bool,
    ) -> dict[str, Any]:
        if running:
            turn: dict[str, Any] = {"state": "running", "outcome": None}
        elif receipt is not None and receipt.operation_kind == "client.message":
            if receipt.effective_state_json is not None:
                saved = json.loads(receipt.effective_state_json)
            else:
                audit = await session.get(AdminOperationEventModel, receipt.audit_id)
                assert audit is not None
                saved = json.loads(audit.after_json)
            turn = {
                "state": "ended",
                "outcome": saved["outcome"],
            }
            if saved.get("error_category") is not None:
                turn["error_category"] = saved["error_category"]
        else:
            turn = {"state": "unknown", "outcome": None}
        links = []
        for linked in await request_roots(session, principal, event):
            tree = await descendant_work_ids(session, linked["id"], include_self=True)
            links.append(
                {
                    "work_id": linked["id"],
                    "state": linked["state"],
                    "revision": linked["revision"],
                    "reason": linked["reason"],
                    "active": bool(self._work_completions(tree)),
                }
            )
        projection = {"turn": turn, "work": links[0] if len(links) == 1 else None, "works": links}
        admission = await session.get(OrdinaryTurnAdmissionModel, event.id)
        if admission is not None and admission.input_id is not None:
            disposition = await session.scalar(
                select(inputs.c.disposition).where(
                    inputs.c.id == admission.input_id, inputs.c.event_id == event.id
                )
            )
            if disposition is not None:
                projection["input_disposition"] = disposition
            if disposition == "adopted":
                # An actual supplement participates in A's next response.
                # It did not create A and cannot cancel it via request_roots.
                owner = (
                    await session.execute(
                        select(work.c.id, work.c.state, work.c.reason, work.c.revision).where(
                            work.c.id == admission.work_id,
                            work.c.parent_work_id.is_(None),
                            work.c.conversation_id == event.canonical_conversation_id,
                            work.c.generation == admission.generation,
                            same_person_condition(
                                func.json_extract(work.c.source_json, "$.actor_person_id"),
                                principal.person_id,
                            ),
                        )
                    )
                ).first()
                if owner:
                    projection["adopted_work"] = {
                        "work_id": owner.id,
                        "state": owner.state,
                        "revision": owner.revision,
                        "reason": owner.reason,
                        "active": bool(self._work_completions((owner.id,))),
                    }
        return projection

    async def cancel(self, principal: ClientPrincipal, request_id: str) -> dict[str, Any]:  # noqa: C901
        from yuki.client_api.requests import ClientRequests

        requests = ClientRequests(self.identity, prompts=self)
        async with self.identity.database.read_session() as reader:
            principal = await self.identity.require_principal(reader, principal)
            event = await requests.message(reader, principal, request_id)
            if event is None:
                raise ClientError("not_found")
        captured = self.gateways[principal.platform].request_task(
            principal.conversation_id, request_id
        )

        async def stop_original() -> dict[str, Any]:
            cancelled = False
            completions: tuple[asyncio.Future[None], ...] = ()
            model_tasks: tuple[asyncio.Task[Any], ...] = ()
            if captured is not None and not captured.done():
                if not captured.cancelling():
                    captured.cancel()
                await asyncio.gather(captured, return_exceptions=True)
            # Joining the original task closes the race with manage_task(start).
            async with self.identity.database.immediate_session() as writer:
                current = await self.identity.require_principal(writer, principal)
                original = await requests.message(writer, current, request_id)
                if original is None:
                    raise ClientError("not_found")
                tree, withdrawn = await cancel_scoped(writer, current, original)
                cancelled = bool(tree) or withdrawn
                completions = self._work_completions(tree)
                model_tasks = self.concurrency.request_tasks(self.active_bindings.owners(tree))
            # Provider owners are captured before revocation. Social effects and
            # their activation owners remain alive to settle original receipts.
            for task in model_tasks:
                if not task.done():
                    task.cancel()
            if model_tasks:
                await asyncio.gather(
                    *(asyncio.shield(task) for task in model_tasks), return_exceptions=True
                )
            # Already claimed effects keep their original execution and receipt.
            # Join this Work tree's captured activations, not a conversation batch task.
            if completions:
                await asyncio.gather(*(asyncio.shield(completed) for completed in completions))
            result = await requests.get(principal, request_id)
            cancelled = cancelled or result["turn"].get("outcome") == "cancelled"
            return {**result, "cancelled": cancelled, "cancelled_work_ids": tree}

        operation = asyncio.create_task(stop_original())
        try:
            return await asyncio.shield(operation)
        except asyncio.CancelledError:
            while not operation.done():
                try:
                    await asyncio.shield(operation)
                except asyncio.CancelledError:
                    continue
            operation.result()
            raise
