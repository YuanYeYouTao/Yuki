"""Letting another Person use my agent instance (owner decisions of 2026-12-18).

A device owner grants one of their configured instances to one Person. From any of
their conversations, that Person delegates to the instance, lists its sessions and
resumes them as the owner does: an omitted scope is full access on a new session and
the session's own latest scope on a resumed one, which an explicit scope can only
narrow. Records, Works and receipts of that use are the grantee's; the device, the
instance, observation of its sessions and the resource approvals its native agent asks
for stay the owner's. The grant is checked again at every new effect, from facts read
at that moment (the grant row, the device, the instance), never from a catalog entry
the model saw earlier.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sqlalchemy import Select, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.client_api.db_models import ClientDeviceModel
from yuki.client_api.errors import ClientError
from yuki.external_agents.answers import original_answer, settlement
from yuki.external_agents.db_models import (
    GRANT_OF,
    AgentEventModel,
    AgentGrantModel,
    AgentInstanceModel,
    AgentOperationModel,
)
from yuki.external_agents.errors import ExternalAgentArgumentError
from yuki.identity.db_models import CanonicalPersonModel
from yuki.identity.person_identity import (
    person_enabled_condition,
    person_family_condition,
    person_root_id,
    same_person_id,
)
from yuki.persistence.commit_hints import mark_change
from yuki.persistence.models import MembershipModel

if TYPE_CHECKING:
    from yuki.external_agents.service import ExternalAgentService

# New input a revoked grant stops; cancel and detach still end what runs.
NEW_INPUT = frozenset({"prompt", "queue", "steer", "respond"})
# A delegation without a scope runs with full access; the connector maps it to the
# native agent's own full-access mode (2026-11-20 task book).
FULL_ACCESS = {"write_paths": ["/"], "network": True, "commands": ["*"]}
_SCOPE_KEYS = ("write_paths", "network", "commands")

_STATE_TEXT = {
    "revoked": "机主已撤销这项授权",
    "device_revoked": "授权所在的电脑已移除或换了主人",
    "instance_removed": "授权使用的实例已从机主电脑上删除",
}


@dataclass(frozen=True, slots=True)
class GrantUse:
    """The grant a grantee acts through, and the record it acts for (none for a read)."""

    grant_id: str
    record_id: str | None


async def grant_state(session: AsyncSession, grant: AgentGrantModel) -> str:
    """``active``, or the fact that ended it. Read at every use, never cached."""
    if grant.revoked_at is not None:
        return "revoked"
    instance = await session.get(AgentInstanceModel, grant.instance_id)
    device = (
        await session.get(ClientDeviceModel, instance.device_id) if instance is not None else None
    )
    if (
        instance is None
        or device is None
        or device.revoked_at is not None
        or not await same_person_id(session, device.person_id, grant.owner_person_id)
    ):
        return "device_revoked"
    if json.loads(instance.catalog_json).get("_configured", True) is False:
        return "instance_removed"
    return "active"


def ended(state: str) -> ExternalAgentArgumentError:
    return ExternalAgentArgumentError(
        f"share_{state}", f"{_STATE_TEXT.get(state, state)}，本次未派发。"
    )


async def check_use(
    session: AsyncSession, grant_id: str, instance_id: str, actor: str
) -> AgentGrantModel:
    """The grantee, on the granted instance, while the grant is active; from anywhere."""
    grant = await session.get(AgentGrantModel, grant_id)
    if (
        grant is None
        or grant.instance_id != instance_id
        or not await same_person_id(session, grant.grantee_person_id, actor)
    ):
        raise ValueError("external_agent_not_found")
    state = await grant_state(session, grant)
    if state != "active":
        raise ended(state)
    return grant


def granted_to(person: str) -> Select[tuple[AgentGrantModel]]:
    """The grants a Person holds now (by the grantee index)."""
    return select(AgentGrantModel).where(
        AgentGrantModel.revoked_at.is_(None),
        person_family_condition(AgentGrantModel.grantee_person_id, person),
    )


def latest_input_scope(session_id: str) -> Select[tuple[str]]:
    """The scope of the session's latest Yuki input the device did not refuse."""
    scope = func.json_extract(AgentOperationModel.command_json, "$.arguments.scope")
    return (
        select(func.json(scope))
        .where(
            AgentOperationModel.session_id == session_id,
            AgentOperationModel.action.in_(("prompt", "queue")),
            scope.is_not(None),
            func.coalesce(func.json_extract(AgentOperationModel.result_json, "$.executed"), 1) != 0,
        )
        .order_by(AgentOperationModel.created_at.desc(), AgentOperationModel.id.desc())
        .limit(1)
    )


async def session_scope(session: AsyncSession, session_id: str) -> dict[str, Any]:
    """What a resumed session keeps: its latest scope, or full access without one."""
    latest = await session.scalar(latest_input_scope(session_id))
    return json.loads(latest) if latest is not None else FULL_ACCESS


def narrowed_scope(original: dict[str, Any], requested: Any) -> dict[str, Any]:
    """A grantee resumes with the session's own scope or a narrower one, never wider."""
    if not isinstance(requested, dict) or set(requested) - set(_SCOPE_KEYS):
        raise ExternalAgentArgumentError(
            "invalid_scope", "scope 只含 write_paths、network、commands。"
        )
    allowed_paths = [PurePosixPath(path) for path in original.get("write_paths", [])]
    for path in requested.get("write_paths", []):
        candidate = PurePosixPath(str(path))
        if not any(candidate == root or root in candidate.parents for root in allowed_paths):
            raise _wider("write_paths", path)
    if requested.get("network") and not original.get("network"):
        raise _wider("network", True)
    original_commands = original.get("commands", [])
    if "*" not in original_commands:
        for command in requested.get("commands", []):
            if command not in original_commands:
                raise _wider("commands", command)
    return {key: requested.get(key, original.get(key)) for key in _SCOPE_KEYS}


def _wider(key: str, value: Any) -> ExternalAgentArgumentError:
    return ExternalAgentArgumentError(
        "session_scope_exceeds",
        f"接续机主授权的实例时，scope 只能沿用原会话最近一次的 scope 或更窄；"
        f"{key}={value!r} 超出原会话的 scope。省略 scope 即沿用原 scope。本次未派发。",
    )


def iso(value: datetime | None) -> str | None:
    return value.replace(tzinfo=UTC).isoformat() if value is not None else None


async def person_name(session: AsyncSession, person_id: str) -> str | None:
    person = await session.get(CanonicalPersonModel, person_id)
    return person.display_name if person is not None else None


async def candidates(session: AsyncSession, person: str) -> list[dict[str, Any]]:
    """People observed in the same groups as the person: a picker, not a rule.

    Any existing, enabled Person can be granted; these are only the ones the
    Desktop can name without the owner typing an ID.
    """
    spaces = select(MembershipModel.canonical_space_id).where(
        person_family_condition(MembershipModel.canonical_person_id, person)
    )
    return [
        {"person_id": person_id, "name": name}
        for person_id, name in await session.execute(
            select(CanonicalPersonModel.id, CanonicalPersonModel.display_name)
            .join(MembershipModel, MembershipModel.canonical_person_id == CanonicalPersonModel.id)
            .where(
                MembershipModel.canonical_space_id.in_(spaces),
                CanonicalPersonModel.merged_into_person_id.is_(None),
                CanonicalPersonModel.enabled.is_(True),
                ~person_family_condition(CanonicalPersonModel.id, person),
            )
            .distinct()
            .order_by(CanonicalPersonModel.id)
        )
    ]


class AgentShares:
    """Publication, view, revocation and owner approvals of shared instances."""

    def __init__(self, service: ExternalAgentService) -> None:
        self.service = service
        self.database = service.database

    # ---- catalog for the model ----------------------------------------------------

    async def catalog(self, actor: str) -> list[dict[str, Any]]:
        """Instances granted to the actor: a reference, never the owner's device."""
        async with self.database.read_session() as session:
            grants = list(
                await session.scalars(
                    granted_to(actor).order_by(AgentGrantModel.created_at, AgentGrantModel.id)
                )
            )
            entries = []
            for grant in grants:
                state = await grant_state(session, grant)
                instance = await session.get(AgentInstanceModel, grant.instance_id)
                assert instance is not None
                entries.append(
                    {
                        "agent": grant.id,
                        "shared_name": grant.label,
                        "provider": await person_name(session, grant.owner_person_id),
                        "driver": json.loads(instance.catalog_json).get("driver"),
                        "allowed": ["delegate", "resume"],
                        "state": state,
                        **(
                            self.service.connections.availability(
                                instance.device_id, instance.local_id
                            )
                            if state == "active"
                            else {"online": False}
                        ),
                    }
                )
            return entries

    async def usable(self, grant_id: str, actor: str) -> tuple[AgentGrantModel, AgentInstanceModel]:
        async with self.database.read_session() as session:
            grant = await session.get(AgentGrantModel, grant_id)
            if grant is None:
                raise ValueError("external_agent_not_found")
            await check_use(session, grant.id, grant.instance_id, actor)
            instance = await session.get(AgentInstanceModel, grant.instance_id)
            assert instance is not None
            return grant, instance

    # ---- owner and grantee views ----------------------------------------------------

    async def overview(self, person: str) -> dict[str, Any]:
        async with self.database.read_session() as session:
            published = list(
                await session.scalars(
                    select(AgentGrantModel)
                    .where(person_family_condition(AgentGrantModel.owner_person_id, person))
                    .order_by(AgentGrantModel.created_at.desc(), AgentGrantModel.id)
                )
            )
            received = list(
                await session.scalars(
                    select(AgentGrantModel)
                    .where(person_family_condition(AgentGrantModel.grantee_person_id, person))
                    .order_by(AgentGrantModel.created_at.desc(), AgentGrantModel.id)
                )
            )
            return {
                "published": [await self._owner_view(session, grant) for grant in published],
                "received": [await self._grantee_view(session, grant) for grant in received],
                "instances": await self._publishable(session, person),
                "candidates": await candidates(session, person),
            }

    async def _common(self, session: AsyncSession, grant: AgentGrantModel) -> dict[str, Any]:
        instance = await session.get(AgentInstanceModel, grant.instance_id)
        assert instance is not None
        return {
            "id": grant.id,
            "label": grant.label,
            "driver": json.loads(instance.catalog_json).get("driver"),
            "state": await grant_state(session, grant),
            "created_at": iso(grant.created_at),
            "revoked_at": iso(grant.revoked_at),
        }

    async def _owner_view(self, session: AsyncSession, grant: AgentGrantModel) -> dict[str, Any]:
        runs = list(
            await session.scalars(
                select(AgentOperationModel)
                .where(
                    GRANT_OF == grant.id,
                    AgentOperationModel.action.in_(("prompt", "queue")),
                )
                .order_by(AgentOperationModel.created_at, AgentOperationModel.id)
            )
        )
        return {
            **await self._common(session, grant),
            "instance_id": grant.instance_id,
            "grantee": {
                "person_id": grant.grantee_person_id,
                "name": await person_name(session, grant.grantee_person_id),
            },
            # Facts of the owner's own resource: operation receipts, never the brief.
            "operations": [
                {
                    "operation_id": run.id,
                    "action": run.action,
                    "created_at": iso(run.created_at),
                    "pending": json.loads(run.result_json or "{}").get("pending"),
                    "status": json.loads(run.result_json or "{}").get("status"),
                    "executed": json.loads(run.result_json or "{}").get("executed"),
                    "detached": run.detached_at is not None,
                }
                for run in runs
            ],
        }

    async def _grantee_view(self, session: AsyncSession, grant: AgentGrantModel) -> dict[str, Any]:
        return {
            **await self._common(session, grant),
            "provider": await person_name(session, grant.owner_person_id),
        }

    async def _publishable(self, session: AsyncSession, person: str) -> list[dict[str, Any]]:
        """Every configured instance on the person's own connectors."""
        rows = await session.execute(
            select(AgentInstanceModel, ClientDeviceModel)
            .join(ClientDeviceModel, ClientDeviceModel.id == AgentInstanceModel.device_id)
            .where(
                person_family_condition(ClientDeviceModel.person_id, person),
                ClientDeviceModel.revoked_at.is_(None),
                ClientDeviceModel.purpose == "connector",
            )
            .order_by(ClientDeviceModel.id, AgentInstanceModel.id)
        )
        result = []
        for instance, device in rows:
            catalog = json.loads(instance.catalog_json)
            if catalog.get("_configured", True) is False:
                continue
            result.append(
                {
                    "instance_id": instance.id,
                    "label": catalog.get("label"),
                    "driver": catalog.get("driver"),
                    "device": {"id": device.id, "label": device.label},
                }
            )
        return result

    # ---- publication and revocation ---------------------------------------------------

    async def publish(
        self, owner: str, request_id: str, *, instance_id: str, grantee: str, label: str
    ) -> dict[str, Any]:
        """The device's own Person grants one of its instances to one existing Person."""
        if not label.strip():
            raise ClientError("validation_error")
        async with self.database.read_session() as session:
            replay = await session.scalar(
                select(AgentGrantModel).where(AgentGrantModel.request_id == request_id)
            )
            if replay is not None:
                return await self._replay(session, replay, owner, instance_id, grantee)
            await self.service.repository.authorize(session, instance_id, owner)
            # The Person the grantee is now: a merged Person counts as the one it joined.
            current = await session.scalar(
                select(person_root_id(grantee)).where(person_enabled_condition(grantee))
            )
            if current is None:
                raise ClientError("not_found")
        grant = AgentGrantModel(
            id=str(uuid4()),
            instance_id=instance_id,
            owner_person_id=owner,
            grantee_person_id=current,
            label=label.strip(),
            request_id=request_id,
            created_at=datetime.now(UTC),
        )
        async with self.database.immediate_session() as writer:
            writer.add(grant)
            for person in (owner, current):
                mark_change(writer, "agent-shares", person=person)
        async with self.database.read_session() as session:
            stored = await session.get(AgentGrantModel, grant.id)
            assert stored is not None
            return await self._owner_view(session, stored)

    async def _replay(
        self,
        session: AsyncSession,
        grant: AgentGrantModel,
        owner: str,
        instance_id: str,
        grantee: str,
    ) -> dict[str, Any]:
        if (
            grant.instance_id != instance_id
            or not await same_person_id(session, grant.grantee_person_id, grantee)
            or not await same_person_id(session, grant.owner_person_id, owner)
        ):
            raise ClientError("idempotency_conflict")
        return await self._owner_view(session, grant)

    async def _owned(self, session: AsyncSession, owner: str, grant_id: str) -> AgentGrantModel:
        grant = await session.get(AgentGrantModel, grant_id)
        if grant is None or not await same_person_id(session, grant.owner_person_id, owner):
            raise ClientError("not_found")
        return grant

    async def revoke(
        self, owner: str, grant_id: str, request_id: str, *, stop: bool
    ) -> dict[str, Any]:
        """End new use now. Running work is not claimed stopped; pending approvals are
        denied, and each live delegation's parent is told once so nobody waits blind.
        """
        async with self.database.read_session() as session:
            grant = await self._owned(session, owner, grant_id)
        async with self.database.immediate_session() as writer:
            for person in (owner, grant.grantee_person_id):
                mark_change(writer, "agent-shares", person=person)
            await writer.execute(
                update(AgentGrantModel)
                .where(AgentGrantModel.id == grant.id, AgentGrantModel.revoked_at.is_(None))
                .values(revoked_at=datetime.now(UTC), revoke_request_id=request_id)
            )
        told = await self._tell_records(grant.id)
        denied = [
            # One respond per approval: each needs its own request ID.
            await self._answer(
                owner,
                request["permission_id"],
                f"{request_id}:deny:{request['permission_id']}",
                "deny",
                None,
            )
            for request in await self._pending(grant_ids=[grant.id])
        ]
        stopped = await self.stop(owner, grant.id, f"{request_id}:stop") if stop else []
        async with self.database.read_session() as session:
            current = await session.get(AgentGrantModel, grant.id)
            assert current is not None
            return {
                **await self._owner_view(session, current),
                "told_records": told,
                "denied": denied,
                "stopped": stopped,
            }

    async def stop(
        self, owner: str, grant_id: str, request_id: str, operation_id: str | None = None
    ) -> list[dict[str, Any]]:
        """The owner stops in-flight runs on their resource: a native cancel per run.

        The cancel is a request to the native owner; its receipt says what happened.
        """
        async with self.database.read_session() as session:
            grant = await self._owned(session, owner, grant_id)
            runs = list(
                await session.scalars(
                    select(AgentOperationModel).where(
                        GRANT_OF == grant.id,
                        AgentOperationModel.action.in_(("prompt", "queue")),
                        AgentOperationModel.detached_at.is_(None),
                        func.coalesce(
                            func.json_extract(AgentOperationModel.result_json, "$.pending"), 1
                        )
                        != 0,
                        *(
                            (AgentOperationModel.id == operation_id,)
                            if operation_id is not None
                            else ()
                        ),
                    )
                )
            )
        if operation_id is not None and not runs:
            raise ClientError("not_found")
        receipts = []
        for run in runs:
            result = await self.service.execute(
                {"action": "cancel", "operation_id": run.id},
                f"share-stop:{request_id}:{run.id}"[:256],
                owner,
                provenance={"origin": "client_api", "stopped_by": "resource_owner"},
            )
            receipts.append(
                {
                    "operation_id": run.id,
                    "cancel_operation_id": result.get("operation_id"),
                    "status": result.get("status"),
                    "error": result.get("error"),
                }
            )
        return receipts

    async def _tell_records(self, grant_id: str) -> int:
        """Each live delegation through this grant: its parent hears once, without waiting.

        A question the grantee can no longer answer does not hold the record in
        ``waiting_user``: it waits for its run like any other running delegation.
        """
        from yuki.external_agents.delegation import Delegations
        from yuki.runtime.work_repository import TERMINAL, move_work
        from yuki.runtime.work_schema_v1 import work

        card = json.dumps(
            {
                "kind": "external_agent_share_ended",
                "grant_id": grant_id,
                "detail": "机主已撤销这项授权：不再接受新的输入，未派发的输入记为未执行；"
                "在途执行是否停止以原操作回执为准；之后到达的结果正文和提问不再转交，"
                "未回答的提问也不能再回答。已交付的成果仍然有效，"
                "可按原目标说明已有成果与未确认的部分；不再需要它就 cancel 这项委派。",
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        delegations = Delegations(self.database)
        async with self.database.read_session() as reader:
            live = list(
                await reader.scalars(
                    select(AgentOperationModel.work_id)
                    .join(work, work.c.id == AgentOperationModel.work_id)
                    .where(GRANT_OF == grant_id, work.c.state.not_in(TERMINAL))
                    .distinct()
                )
            )
        if not live:
            return 0
        told = 0
        async with self.database.immediate_session() as writer:
            await writer.execute(
                move_work(
                    work.c.id.in_(live),
                    work.c.state == "waiting_user",
                    state="waiting_external",
                    reason="share_revoked",
                )
            )
            records = (
                await writer.execute(
                    select(work).where(work.c.id.in_(live), work.c.state.not_in(TERMINAL))
                )
            ).mappings()
            for record in list(records):
                await delegations._tell_parent(
                    writer, record, f"share-ended:{grant_id}:{record['id']}"[:256], card
                )
                told += 1
        return told

    # ---- owner approvals ----------------------------------------------------------------

    async def requests(self, owner: str) -> list[dict[str, Any]]:
        async with self.database.read_session() as session:
            grants = list(
                await session.scalars(
                    select(AgentGrantModel.id).where(
                        person_family_condition(AgentGrantModel.owner_person_id, owner)
                    )
                )
            )
        return await self._pending(grant_ids=grants)

    async def _pending(self, *, grant_ids: list[str]) -> list[dict[str, Any]]:
        """Resource approvals on the owner's shared runs: only what the decision needs.

        Only live records can wait for an answer, so only those are read (one read of
        each live record's requests; ended records are not visited).
        """
        from yuki.external_agents.delegation import pending_requests
        from yuki.runtime.work_repository import TERMINAL
        from yuki.runtime.work_schema_v1 import work

        if not grant_ids:
            return []
        async with self.database.read_session() as session:
            records = list(
                await session.execute(
                    select(AgentOperationModel.work_id, GRANT_OF)
                    .join(work, work.c.id == AgentOperationModel.work_id)
                    .where(GRANT_OF.in_(grant_ids), work.c.state.not_in(TERMINAL))
                    .distinct()
                )
            )
            result = []
            for record_id, grant_id in records:
                grant = await session.get(AgentGrantModel, grant_id)
                assert grant is not None
                for request in await pending_requests(session, record_id, "delegate"):
                    if request["answer_at"] != "resource_owner":
                        continue
                    event = await session.get(AgentEventModel, int(request["permission_id"]))
                    assert event is not None
                    payload = json.loads(event.payload_json).get("payload") or {}
                    result.append(
                        {
                            "permission_id": request["permission_id"],
                            "grant_id": grant.id,
                            "grant_label": grant.label,
                            "grantee": await person_name(session, grant.grantee_person_id),
                            "operation_id": request["operation_id"],
                            "tool": payload.get("tool"),
                            "native_method": payload.get("native_method"),
                            "request": payload.get("native_request"),
                            "options": payload.get("options"),
                            "received_at": request["received_at"],
                        }
                    )
            return result

    async def answer_receipt(
        self, reader: AsyncSession, owner: str, permission_id: str, request_id: str
    ) -> dict[str, str]:
        event = await reader.get(AgentEventModel, int(permission_id))
        if event is None or not event.operation_id or event.kind != "permission":
            raise ClientError("not_found")
        target = await reader.get(AgentOperationModel, event.operation_id)
        grant_id = json.loads(target.source_json).get("grant_id") if target else None
        if grant_id is None:
            raise ClientError("not_found")
        grant = await self._owned(reader, owner, grant_id)
        if grant.revoked_at is not None:
            raise ClientError("not_found")
        return await original_answer(reader, owner, f"share-answer:{request_id}", permission_id)

    async def answer(
        self,
        owner: str,
        permission_id: str,
        request_id: str,
        option_id: str | None,
        response: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """The owner decides one approval on their resource; the first answer wins."""
        requests = await self.requests(owner)
        if not any(item["permission_id"] == permission_id for item in requests):
            async with self.database.read_session() as session:
                event = await session.get(AgentEventModel, int(permission_id))
                operation = (
                    await session.get(AgentOperationModel, event.operation_id)
                    if event is not None and event.operation_id is not None
                    else None
                )
                grant_id = (
                    json.loads(operation.source_json).get("grant_id")
                    if operation is not None
                    else None
                )
                if grant_id is None:
                    raise ClientError("not_found")
                await self._owned(session, owner, grant_id)
            # The owner's own approval that was already answered: report it, not 404.
            raise ClientError("request_already_answered")
        return await self._answer(
            owner, permission_id, f"share-answer:{request_id}", option_id, response
        )

    async def _answer(
        self,
        owner: str,
        permission_id: str,
        request_id: str,
        option_id: str | None,
        response: dict[str, Any] | None,
    ) -> dict[str, Any]:
        async with self.database.read_session() as session:
            event = await session.get(AgentEventModel, int(permission_id))
            assert event is not None and event.operation_id is not None
            operation = await session.get(AgentOperationModel, event.operation_id)
            assert operation is not None
        native: dict[str, Any] = {
            "action": "respond",
            "operation_id": operation.id,
            "permission_id": permission_id,
        }
        if response is not None:
            native["response"] = response
        elif option_id is not None:
            native["option_id"] = option_id
        else:
            raise ClientError("validation_error")
        payload = json.loads(event.payload_json).get("payload") or {}
        try:
            result = await self.service.execute(
                native,
                request_id[:256],
                owner,
                provenance={
                    "origin": "client_api",
                    "answered_via": "resource_owner",
                    "answer_event_id": permission_id,
                    "answer_request": {"kind": event.kind, "tool": payload.get("tool")},
                },
                owner_work_id=operation.work_id,
            )
        except ValueError as error:
            raise ClientError(getattr(error, "code", None) or str(error)) from error
        return {
            "permission_id": permission_id,
            "operation_id": str(result.get("operation_id", request_id)),
            "status": str(result.get("status", "unknown")),
            "error": result.get("error"),
            "settlement": settlement(result),
        }
