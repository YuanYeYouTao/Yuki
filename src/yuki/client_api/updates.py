"""A paired installation advertises what it can update and owns the actual outcome.

Only a successful claim permits dispatch. Sync exposes running selections for recovery
even after a Bot/installer upgrade removed the corresponding offer. Receipt IDs and the
original target are retained independently of device revocation and catalog refreshes.
"""

from datetime import UTC, datetime
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Select, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.admin.audit import add_audit_event
from yuki.admin.models import ControlAuditRef
from yuki.client_api.db_models import ClientDeviceModel as Device
from yuki.client_api.db_models import UpdateOfferModel as Offer
from yuki.client_api.db_models import UpdateOperationModel as Operation
from yuki.client_api.db_models import UpdateSelectionModel as Selection
from yuki.client_api.errors import ClientError
from yuki.client_api.identity import ClientPrincipal
from yuki.identity.authority import person_is_superuser
from yuki.identity.credentials import DeviceCredentials, require_person
from yuki.identity.person_identity import person_enabled_condition, person_family_condition
from yuki.persistence.database import Database


class UpdateTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    scope: Literal["device", "deployment"]
    label: str
    current: str
    available: str | None
    detail: str
    reference: str = Field(min_length=1)


class UpdateCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid")

    targets: list[UpdateTarget]


class UpdateClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    operation_id: str


class UpdateResult(UpdateClaim):
    status: Literal["succeeded", "failed", "unknown"]
    detail: str


class PendingUpdate(UpdateClaim):
    target: UpdateTarget
    status: Literal["pending", "running"]


class UpdateQueue(BaseModel):
    pending: list[PendingUpdate]


class ClaimReceipt(BaseModel):
    claimed: bool


class ResultReceipt(BaseModel):
    recorded: bool


def _batch(person_id: str, request_id: str) -> Select[tuple[Operation]]:
    return (
        select(Operation)
        .join(Selection)
        .where(
            person_family_condition(Selection.person_id, person_id),
            Selection.request_id == request_id,
        )
        .order_by(Selection.id)
    )


def _summary(row: Operation, request_id: str) -> dict[str, Any]:
    return {
        "request_id": request_id,
        "operation_id": row.operation_id,
        "label": row.target.get("label") or row.token,
        "current": row.target.get("current"),
        "available": row.target.get("available"),
        "status": row.status,
        "detail": row.detail,
    }


def _selectable(person_id: str, superuser: bool) -> Select[tuple[Offer, str]]:
    query = (
        select(Offer, Device.label)
        .join(Device, Device.id == Offer.device_id)
        .where(
            person_family_condition(Device.person_id, person_id),
            person_enabled_condition(Device.person_id),
            Device.purpose == "chat",
            Device.revoked_at.is_(None),
        )
    )
    if not superuser:
        query = query.where(Offer.target["scope"].as_string() == "device")
    return query


class ManagedUpdates:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.credentials = DeviceCredentials(database)

    async def inventory(self, person_id: str) -> list[dict[str, Any]]:
        async with self.database.read_session() as reader:
            await require_person(reader, person_id)
            query = _selectable(person_id, await person_is_superuser(reader, person_id))
            rows = await reader.execute(query.order_by(Device.label, Offer.token))
            return [{**item.target, "token": item.token, "host": host} for item, host in rows]

    async def apply(
        self, person_id: str, request_id: str, tokens: list[str], *, audit: ControlAuditRef
    ) -> list[dict[str, Any]]:
        selected = list(dict.fromkeys(tokens))
        if not selected:
            raise ClientError("validation_error")
        async with self.database.immediate_session() as writer:
            await require_person(writer, person_id)
            original = await writer.scalars(_batch(person_id, request_id))
            previous = original.all()
            if previous:
                if [item.token for item in previous] != selected:
                    raise ClientError("idempotency_conflict")
                return [_summary(row, request_id) for row in previous]

            query = _selectable(person_id, await person_is_superuser(writer, person_id))
            eligible = await writer.scalars(query.where(Offer.token.in_(selected)))
            offers = {item.token: item for item in eligible}
            current = await writer.scalars(
                select(Operation).where(
                    Operation.token.in_(list(offers)),
                    Operation.status.in_(("pending", "running")),
                    person_family_condition(Operation.person_id, person_id),
                )
            )
            ongoing = {item.token: item for item in current}
            admitted = []
            for token in selected:
                if token in ongoing:
                    admitted.append(ongoing[token])
                    continue
                offer = offers.get(token)
                active = offer is not None and offer.target["available"] is not None
                row = Operation(
                    operation_id=str(uuid4()),
                    person_id=person_id,
                    device_id=offer.device_id if offer else None,
                    token=token,
                    target=offer.target if offer else {},
                    status="pending" if active else "failed",
                    detail=offer.target["detail"] if offer else "offer_unavailable",
                    updated_at=datetime.now(UTC),
                )
                writer.add(row)
                admitted.append(row)
            await writer.flush()
            writer.add_all(
                Selection(
                    request_id=request_id,
                    person_id=person_id,
                    trigger_event_id=audit.trigger_event_id,
                    operation_id=item.operation_id,
                )
                for item in admitted
            )
            accepted = any(item.status in ("pending", "running") for item in admitted)
            await add_audit_event(
                writer,
                actor=audit,
                capability="update",
                operation="apply",
                target_type="update",
                target_id=request_id,
                before=None,
                after=[
                    {"operation_id": row.operation_id, "status": row.status} for row in admitted
                ],
                success=accepted,
                error_category=None if accepted else "offer_unavailable",
                duration_seconds=0,
            )
            return [_summary(row, request_id) for row in admitted]

    async def status(self, person_id: str, request_id: str | None) -> list[dict[str, Any]]:
        async with self.database.read_session() as reader:
            await require_person(reader, person_id)
            if request_id is None:
                request_id = await reader.scalar(
                    select(Selection.request_id)
                    .where(person_family_condition(Selection.person_id, person_id))
                    .order_by(Selection.id.desc())
                    .limit(1)
                )
                if request_id is None:
                    return []
            rows = await reader.scalars(_batch(person_id, request_id))
            return [_summary(row, request_id) for row in rows]

    async def sync(self, actor: ClientPrincipal, targets: list[UpdateTarget]) -> dict[str, Any]:
        requested = {target.id: target.model_dump() for target in targets}
        if len(requested) != len(targets):
            raise ClientError("validation_error")
        device = actor.device_id
        async with self.database.read_session() as reader:
            desired = await self._allowed(reader, actor, requested)
            existing = await self._catalog(reader, device)
            if {key: item.target for key, item in existing.items()} == desired:
                return await self._queue(reader, device)
        async with self.database.immediate_session() as writer:
            desired = await self._allowed(writer, actor, requested)
            existing = await self._catalog(writer, device)
            withdrawn = []
            for key, item in existing.items():
                target = desired.get(key)
                if target is not None and all(
                    item.target[field] == target[field]
                    for field in ("scope", "current", "available", "reference")
                ):
                    item.target = desired.pop(key)
                    continue
                withdrawn.append(item.token)
                await writer.delete(item)
            if withdrawn:
                await writer.execute(
                    update(Operation)
                    .where(
                        Operation.device_id == device,
                        Operation.status == "pending",
                        Operation.token.in_(withdrawn),
                    )
                    .values(status="failed", detail="offer_withdrawn", updated_at=datetime.now(UTC))
                )
            for target in desired.values():
                writer.add(Offer(token=str(uuid4()), device_id=device, target=target))
            return await self._queue(writer, device)

    async def _allowed(
        self,
        session: AsyncSession,
        actor: ClientPrincipal,
        requested: dict[str, dict[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        device = await self.credentials.require_device(session, actor.device_id, purpose="chat")
        if await person_is_superuser(session, device.source_person_id):
            return requested.copy()
        return {key: target for key, target in requested.items() if target["scope"] == "device"}

    @staticmethod
    async def _catalog(session: AsyncSession, device: str) -> dict[str, Offer]:
        offers = await session.scalars(select(Offer).where(Offer.device_id == device))
        return {str(row.target["id"]): row for row in offers}

    @staticmethod
    async def _queue(session: AsyncSession, device: str) -> dict[str, Any]:
        rows = await session.scalars(
            select(Operation)
            .where(Operation.device_id == device, Operation.status.in_(("pending", "running")))
            .order_by(Operation.id)
        )
        return {
            "pending": [
                {"operation_id": row.operation_id, "target": row.target, "status": row.status}
                for row in rows
            ]
        }

    async def _operation(
        self, writer: AsyncSession, actor: ClientPrincipal, operation_id: str
    ) -> Operation | None:
        device = await self.credentials.require_device(writer, actor.device_id, purpose="chat")
        operation: Operation | None = await writer.scalar(
            select(Operation).where(
                Operation.device_id == device.device_id,
                Operation.operation_id == operation_id,
                person_family_condition(Operation.person_id, device.person_id),
            )
        )
        return operation

    async def claim(self, actor: ClientPrincipal, operation_id: str) -> bool:
        async with self.database.immediate_session() as writer:
            row = await self._operation(writer, actor, operation_id)
            if row is None or row.status != "pending":
                return False
            row.updated_at = datetime.now(UTC)
            if not await writer.scalar(select(person_enabled_condition(row.person_id))) or (
                row.target["scope"] == "deployment"
                and not await person_is_superuser(writer, row.person_id)
            ):
                row.status = "failed"
                row.detail = "permission_revoked"
                return False
            row.status = "running"
            return True

    async def result(self, actor: ClientPrincipal, receipt: UpdateResult) -> bool:
        async with self.database.immediate_session() as writer:
            row = await self._operation(writer, actor, receipt.operation_id)
            if row is None:
                return False
            if row.status == receipt.status:
                return row.detail == receipt.detail
            if row.status not in ("running", "unknown"):
                return False
            row.status = receipt.status
            row.detail = receipt.detail
            row.updated_at = datetime.now(UTC)
            return True
