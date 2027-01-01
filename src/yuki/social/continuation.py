"""Continue only original accepted Social plans. Readers never dispatch."""

from __future__ import annotations

import asyncio
import json
from contextlib import ExitStack
from dataclasses import asdict, dataclass, replace
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from yuki.domain.tool_actor import ToolActor
from yuki.gateway.social import (
    TransportEffectError,
    TransportMedia,
    TransportMessage,
    TransportReceipt,
    prepared_transport,
)
from yuki.identity.routing import ResolvedSend, RouteSendError
from yuki.media.io import media_io
from yuki.persistence.scoped_event_uow import prepare_append
from yuki.runtime.origin import TurnOrigin
from yuki.social.confirmed_content import content_sources_retained
from yuki.social.db_models import SocialOperationModel as Operation
from yuki.social.models import OperationStatus, SocialError, SocialReceipt, SocialTarget
from yuki.social.repository import sequence_prefix
from yuki.workspace.store import WorkspaceError

if TYPE_CHECKING:
    from yuki.social.service import SocialContext, SocialService


@dataclass(frozen=True, slots=True)
class OriginalEntry:
    """Already-attempted transport. A late ACK does not require a live connection."""

    sender_account_id: str
    external_target_id: str
    presence_id: str
    binding_id: str
    conversation_id: str | None
    platform: str
    thread_id: str | None


def original_context(source: dict[str, Any]) -> SocialContext:
    from yuki.social.service import SocialContext

    values = dict(source["context"])
    if actor := values.pop("actor", None):
        values["actor"] = ToolActor(**{**actor, "origin": TurnOrigin(actor["origin"])})
    return SocialContext(**values, dispatch_source=source)


def delivery_body(
    part: TransportMessage, platform: str, artifact: dict[str, Any] | None
) -> tuple[str, tuple[dict[str, Any], ...]]:
    """Reconstruct only the physical part whose attempt is being settled."""
    content = part.text
    segments: list[dict[str, Any]] = []
    if part.text:
        segments.append({"type": "text", "data": {"text": part.text}})
    if artifact is not None:
        data = dict(artifact)
        kind = data.pop("attachment_kind")
        segments.append({"type": kind, "data": data})
        if not content and kind == "file":
            content = f"[文件: {data['filename']}]"
    for item in part.mentions:
        segments.append(
            {
                "type": "mention",
                "data": {
                    **asdict(item),
                    "source": {"platform": platform, "external_account_id": item.external_id},
                },
            }
        )
    return content, tuple(segments)


async def resume_deliveries(service: SocialService, *, operation_id: str | None = None) -> None:
    """Indexed keyset discovery of ready successors; unrelated history is never read."""
    after = ""
    while True:
        statement = (
            select(Operation.id)
            .where(Operation.next_part.is_not(None), Operation.id > after)
            .order_by(Operation.id)
            .limit(64)
        )
        if operation_id is not None:
            statement = statement.where(Operation.id == operation_id)
        async with service.database.read_session() as reader:
            page = list(await reader.scalars(statement))
        if not page:
            return
        for identity in page:
            if identity in service._dispatching:
                if operation_id is not None:
                    service._dispatching[identity] = True
                continue
            try:
                while True:
                    service._dispatching[identity] = False
                    with ExitStack() as resources:
                        await _resume(service, identity, resources)
                    if not service._dispatching[identity]:
                        break
            finally:
                del service._dispatching[identity]
                service.emoji_delivery.wake()
        if operation_id is not None:
            return
        after = page[-1]


async def _media(
    service: SocialService,
    plan: dict[str, Any],
    layout: dict[str, Any],
    resources: ExitStack,
) -> tuple[dict[str, Any] | None, TransportMedia | None]:
    if not layout["media"]:
        return None, None
    artifact = plan["artifact"]
    if not artifact:
        raise SocialError("delivery_attachment_missing")
    _, media = await media_io(
        lambda: service._open_attachment(resources, artifact["artifact_id"], original=artifact)
    )
    return artifact, media


async def _original_route(
    service: SocialService, target: SocialTarget, route_facts: dict[str, Any]
) -> ResolvedSend:
    from yuki.gateway.registry import RegistryClosed, require_capability

    # Refresh only the connection. Selecting a binding here would turn a
    # default route into an explicit one and lose its revocation generation.
    connected = await service.router.resolve_presence(route_facts["presence_id"])
    try:
        require_capability(
            connected.connection, "send_private" if target.kind == "person" else "send_group"
        )
    except RegistryClosed as exc:
        raise RouteSendError(exc.category) from exc
    route = replace(
        connected,
        kind=route_facts["kind"],
        route_generation=route_facts["route_generation"],
        binding_id=route_facts["binding_id"],
        conversation_id=route_facts["conversation_id"],
        thread_id=route_facts["thread_id"],
        external_target_id=route_facts["external_target_id"],
        source_event_id=route_facts["source_event_id"],
    )
    if service._route_payload(route) != route_facts:
        raise SocialError("prepared_route_changed")
    return route


async def _resume(service: SocialService, identity: str, resources: ExitStack) -> None:
    async with service.database.read_session() as reader:
        parent = await reader.get(Operation, identity)
        if (
            parent is None
            or parent.next_part is None
            or not parent.dispatch_source_json
            or parent.status != "prepared"
            or not parent.prepared_json
            or not parent.planned_parts
        ):
            return
        plan = json.loads(parent.prepared_json)
        source = json.loads(parent.dispatch_source_json)
        receipt = service.receipts._receipt(parent, include_prepared=False)
    route_facts = plan["route"]
    context = original_context(source)
    target = receipt.target
    index = parent.next_part
    route = None
    try:
        route = await _original_route(service, target, route_facts)
        prefix = sequence_prefix(parent.tool_call_id)
        snapshot = await service.runtime_config.snapshot()
        if parent.planned_parts != len(plan["parts"]):
            raise SocialError("delivery_plan_incomplete")
        for index in range(parent.next_part, parent.planned_parts):
            call = f"{prefix}{index}"
            physical = await service.receipts.find(parent.source_turn_id, call)
            if physical is None:
                raise SocialError("delivery_part_missing")
            if physical.status != OperationStatus.PREPARED:
                return
            layout = plan["parts"][index]
            artifact, media = await _media(service, plan, layout, resources)
            part = prepared_transport(layout, media)
            args: dict[str, Any] = {}
            content, segments = delivery_body(part, route.platform, artifact)
            await service._part_delay(snapshot)
            result = await service._effect(
                "send_message",
                args,
                replace(
                    context,
                    call_id=call,
                    parent_operation_id=identity,
                    sequence_part_index=index,
                    original_part=physical,
                ),
                target,
                route,
                "send",
                {"message": part},
                content=content,
                ledger_segments=segments,
            )
            if result.get("status") != "succeeded":
                return
    except (RouteSendError, SocialError, WorkspaceError, FileNotFoundError) as exc:
        if (
            isinstance(exc, RouteSendError)
            and route is not None
            and service._connection_changed(route)
        ):
            # A lost connection during the inter-part delay is not a change
            # of recipient. Re-resolve the same entry, including a replacement
            # connection which became ready before this owner could yield.
            service._dispatching[identity] = True
            return
        if isinstance(exc, RouteSendError) and exc.category in {
            "disconnected",
            "no_connection",
            "original_presence_unavailable",
            "paused",
        }:
            return
        await service.receipts.stop_sequence(
            identity, getattr(exc, "category", type(exc).__name__), index=index
        )


async def settle_delivery(
    service: SocialService, operation_id: str, proof: TransportReceipt | TransportEffectError
) -> SocialReceipt:
    """Reconcile a host-correlated physical ACK, including after cold recovery."""
    async with service.database.read_session() as reader:
        row = await reader.get(Operation, operation_id)
        if row is None or row.action != "send_message":
            raise SocialError("operation_not_found")
        if row.status != "uncertain":
            return service.receipts._receipt(row)
        parent = (
            await reader.get(Operation, row.parent_operation_id) if row.parent_operation_id else row
        )
        if parent is None or not parent.dispatch_source_json:
            raise SocialError("delivery_evidence_unavailable")
        index = int(row.tool_call_id.rpartition(":")[2]) if row.parent_operation_id else 0
        source = json.loads(parent.dispatch_source_json)
        plan = json.loads(parent.prepared_json) if parent.prepared_json is not None else None
        target = service.receipts._receipt(parent, include_prepared=False).target
    context = original_context(source)
    # Erasure can remove the body while the physical outcome is unknown.
    # The original ACK still settles that operation without a new chat event.
    if plan is not None:
        entry = OriginalEntry(**{key: plan["route"][key] for key in OriginalEntry.__annotations__})
        layout = plan["parts"][index]
        message = prepared_transport(layout)
        reply = source.get("reply_to_event_id") if index == 0 else None
        artifact = plan.get("artifact") if layout["media"] else None
        if artifact is not None and isinstance(proof, TransportReceipt) and proof.file_id:
            artifact = {**artifact, "file_id": proof.file_id}
        content, segments = delivery_body(message, entry.platform, artifact)
        prepared = await prepare_append(content, segments=segments)
    async with service.database.immediate_session() as session:
        current = await session.get(Operation, operation_id)
        if current is None:
            raise SocialError("operation_not_found")
        if current.status != "uncertain":
            return service.receipts._receipt(current, include_prepared=False)
        appended = None
        if (
            plan is not None
            and isinstance(proof, TransportReceipt)
            and await content_sources_retained(
                session,
                plan_id=parent.id,
                conversation_id=context.conversation_id,
                target=target,
                event_ids=(context.trigger_event_id, context.caused_by_event_id, reply),
                person_id=source.get("actor_person_id")
                or getattr(context.actor, "person_id", None),
            )
        ):
            appended = await service._append_delivery(
                session,
                entry,
                target,
                context,
                {"message": message},
                content=content,
                segments=segments,
                reference=proof.reference,
                reply_to_event_id=reply,
                prepared=prepared,
            )
        settled = await service.receipts.reconcile(
            operation_id,
            session=session,
            proof=proof,
            event_id=appended.event.id if appended is not None else None,
        )
        await service._record_work_delivery(settled.receipt, session=session, source=source)
    service.emoji_delivery.wake()
    if row.parent_operation_id and settled.receipt.status == OperationStatus.SUCCEEDED:
        import contextvars

        await asyncio.create_task(
            resume_deliveries(service, operation_id=row.parent_operation_id),
            context=contextvars.Context(),
        )
    return settled.result()
