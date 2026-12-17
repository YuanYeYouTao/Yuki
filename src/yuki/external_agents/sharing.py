"""One owner's dedicated agent instance, used by one Person from one group (#864-#866).

A grant gives its grantee only the right to open new delegations on the instance from
the granted group. Everything else stays with the device owner: the device, the
instance, other sessions, the owner's own records, and the resource approvals its
native agent asks for. The grant is checked again at every new effect, from facts
read at that moment (the grant row, the device, the instance's published environment,
the record's conversation), never from a catalog entry the model saw earlier.

Sharing needs a real isolation boundary: a connector running inside a dedicated
container or VM declares that, and the owner marks the environment dedicated. A
working directory, scope, profile or command prefix on the owner's own computer is
not a boundary, so such an instance is never offered for sharing.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.client_api.db_models import ClientDeviceModel
from yuki.client_api.errors import ClientError
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.external_agents.db_models import (
    GRANT_OF,
    AgentEventModel,
    AgentGrantModel,
    AgentInstanceModel,
    AgentOperationModel,
)
from yuki.external_agents.errors import ExternalAgentArgumentError
from yuki.identity.db_models import CanonicalPersonModel, SpaceBindingModel
from yuki.identity.person_identity import person_family_condition, same_person_id
from yuki.persistence.models import MembershipModel

if TYPE_CHECKING:
    from yuki.external_agents.service import ExternalAgentService

# New input a revoked or changed grant stops; cancel and detach still end what runs.
NEW_INPUT = frozenset({"prompt", "queue", "steer", "respond"})
ISOLATED = frozenset({"container", "vm"})
_SCOPE_KEYS = ("write_paths", "network", "commands")

_STATE_TEXT = {
    "revoked": "机主已撤销这项共享",
    "device_revoked": "提供共享的电脑已移除或换了主人",
    "instance_removed": "共享的实例已从电脑上删除",
    "environment_changed": "共享实例的运行环境已变更，需机主重新发布",
}


@dataclass(frozen=True, slots=True)
class GrantUse:
    """The record a grantee acts through: its grant and its original conversation."""

    grant_id: str
    record_id: str
    conversation_id: str


def shared_environment(catalog_json: str) -> dict[str, Any] | None:
    """What a connector declared about an instance's isolation, when it can be shared."""
    environment = json.loads(catalog_json).get("environment")
    if (
        isinstance(environment, dict)
        and environment.get("dedicated") is True
        and environment.get("isolation") in ISOLATED
        and isinstance(environment.get("fingerprint"), str)
    ):
        return {
            "isolation": environment["isolation"],
            "fingerprint": environment["fingerprint"],
        }
    return None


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
    if shared_environment(instance.catalog_json) != json.loads(grant.environment_json):
        return "environment_changed"
    return "active"


def ended(state: str) -> ExternalAgentArgumentError:
    return ExternalAgentArgumentError(
        f"share_{state}", f"{_STATE_TEXT.get(state, state)}，本次未派发。"
    )


async def check_use(
    session: AsyncSession, grant_id: str, instance_id: str, actor: str, conversation_id: str
) -> AgentGrantModel:
    """The grantee, from the granted group, on the granted instance, while it is active."""
    grant = await session.get(AgentGrantModel, grant_id)
    conversation = await session.get(CanonicalConversationModel, conversation_id)
    if (
        grant is None
        or grant.instance_id != instance_id
        or conversation is None
        or conversation.space_binding_id != grant.space_binding_id
        or not await same_person_id(session, grant.grantee_person_id, actor)
    ):
        raise ValueError("external_agent_not_found")
    state = await grant_state(session, grant)
    if state != "active":
        raise ended(state)
    return grant


async def record_session(session: AsyncSession, record_id: str, session_id: str) -> bool:
    """A grantee addresses only a native session its own delegation opened."""
    return (
        await session.scalar(
            select(AgentOperationModel.id)
            .where(
                AgentOperationModel.work_id == record_id,
                AgentOperationModel.session_id == session_id,
            )
            .limit(1)
        )
        is not None
    )


def narrowed_scope(published: dict[str, Any], requested: Any) -> dict[str, Any]:
    """A delegation runs with the published scope or a narrower one, never wider."""
    if requested is None:
        return published
    if not isinstance(requested, dict) or set(requested) - set(_SCOPE_KEYS):
        raise ExternalAgentArgumentError(
            "invalid_scope", "scope 只含 write_paths、network、commands。"
        )
    allowed_paths = [PurePosixPath(path) for path in published.get("write_paths", [])]
    for path in requested.get("write_paths", []):
        candidate = PurePosixPath(str(path))
        if not any(candidate == root or root in candidate.parents for root in allowed_paths):
            raise _wider("write_paths", path)
    if requested.get("network") and not published.get("network"):
        raise _wider("network", True)
    published_commands = published.get("commands", [])
    if "*" not in published_commands:
        for command in requested.get("commands", []):
            if command not in published_commands:
                raise _wider("commands", command)
    return {key: requested.get(key, published.get(key)) for key in _SCOPE_KEYS}


def _wider(key: str, value: Any) -> ExternalAgentArgumentError:
    return ExternalAgentArgumentError(
        "share_scope_exceeds",
        f"共享只允许发布范围内或更窄的 scope；{key}={value!r} 超出机主发布的范围。本次未派发。",
    )


def _published_scope(value: Any) -> dict[str, Any]:
    if (
        not isinstance(value, dict)
        or set(value) != set(_SCOPE_KEYS)
        or not isinstance(value["write_paths"], list)
        or not all(isinstance(path, str) and path.startswith("/") for path in value["write_paths"])
        or not isinstance(value["network"], bool)
        or not isinstance(value["commands"], list)
        or not all(isinstance(command, str) and command for command in value["commands"])
    ):
        raise ClientError("validation_error")
    return {key: value[key] for key in _SCOPE_KEYS}


def _iso(value: datetime | None) -> str | None:
    return value.replace(tzinfo=UTC).isoformat() if value is not None else None


async def _name(session: AsyncSession, person_id: str) -> str | None:
    person = await session.get(CanonicalPersonModel, person_id)
    return person.display_name if person is not None else None


class AgentShares:
    """Publication, view, revocation and owner approvals of shared instances."""

    def __init__(self, service: ExternalAgentService) -> None:
        self.service = service
        self.database = service.database

    # ---- catalog for the model ----------------------------------------------------

    async def catalog(self, actor: str, conversation_id: str) -> list[dict[str, Any]]:
        """Shares the actor may use from this conversation: a reference, never the device."""
        async with self.database.read_session() as session:
            conversation = await session.get(CanonicalConversationModel, conversation_id)
            if conversation is None or conversation.space_binding_id is None:
                return []
            grants = list(
                await session.scalars(
                    select(AgentGrantModel)
                    .where(
                        AgentGrantModel.space_binding_id == conversation.space_binding_id,
                        AgentGrantModel.revoked_at.is_(None),
                        person_family_condition(AgentGrantModel.grantee_person_id, actor),
                    )
                    .order_by(AgentGrantModel.created_at, AgentGrantModel.id)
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
                        "provider": await _name(session, grant.owner_person_id),
                        "driver": json.loads(instance.catalog_json).get("driver"),
                        "allowed": ["delegate"],
                        "scope": json.loads(grant.scope_json),
                        "state": state,
                        "online": state == "active" and self._online(instance),
                    }
                )
            return entries

    def _online(self, instance: AgentInstanceModel) -> bool:
        connections = self.service.connections
        return bool(
            connections.online(instance.device_id)
            and instance.local_id in connections.get(instance.device_id).instances
        )

    async def usable(
        self, grant_id: str, actor: str, conversation_id: str
    ) -> tuple[AgentGrantModel, AgentInstanceModel]:
        async with self.database.read_session() as session:
            grant = await session.get(AgentGrantModel, grant_id)
            if grant is None:
                raise ValueError("external_agent_not_found")
            await check_use(session, grant.id, grant.instance_id, actor, conversation_id)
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
                "groups": await self._groups(session, person),
            }

    async def _common(self, session: AsyncSession, grant: AgentGrantModel) -> dict[str, Any]:
        binding = await session.get(SpaceBindingModel, grant.space_binding_id)
        return {
            "id": grant.id,
            "label": grant.label,
            "state": await grant_state(session, grant),
            "scope": json.loads(grant.scope_json),
            "environment": json.loads(grant.environment_json),
            "group": {
                "space_binding_id": grant.space_binding_id,
                "platform": binding.platform if binding is not None else None,
                "external_id": binding.external_space_id if binding is not None else None,
            },
            "created_at": _iso(grant.created_at),
            "revoked_at": _iso(grant.revoked_at),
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
                "name": await _name(session, grant.grantee_person_id),
            },
            # Facts of the owner's own resource: operation receipts, never the brief.
            "operations": [
                {
                    "operation_id": run.id,
                    "action": run.action,
                    "created_at": _iso(run.created_at),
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
            "provider": await _name(session, grant.owner_person_id),
        }

    async def _publishable(self, session: AsyncSession, person: str) -> list[dict[str, Any]]:
        """The person's instances with the isolation each connector declared."""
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
            declared = catalog.get("environment")
            result.append(
                {
                    "instance_id": instance.id,
                    "label": catalog.get("label"),
                    "driver": catalog.get("driver"),
                    "device": {"id": device.id, "label": device.label},
                    "environment": declared if isinstance(declared, dict) else None,
                    "shareable": shared_environment(instance.catalog_json) is not None,
                }
            )
        return result

    async def _groups(self, session: AsyncSession, person: str) -> list[dict[str, Any]]:
        """Groups the person was observed in, with the members observed there."""
        spaces = list(
            await session.scalars(
                select(MembershipModel.canonical_space_id)
                .where(person_family_condition(MembershipModel.canonical_person_id, person))
                .distinct()
            )
        )
        groups = []
        for space in spaces:
            members = [
                {"person_id": person_id, "name": name}
                for person_id, name in await session.execute(
                    select(MembershipModel.canonical_person_id, CanonicalPersonModel.display_name)
                    .join(
                        CanonicalPersonModel,
                        CanonicalPersonModel.id == MembershipModel.canonical_person_id,
                    )
                    .where(
                        MembershipModel.canonical_space_id == space,
                        CanonicalPersonModel.merged_into_person_id.is_(None),
                        CanonicalPersonModel.enabled.is_(True),
                    )
                    .order_by(MembershipModel.canonical_person_id)
                )
            ]
            for binding in await session.scalars(
                select(SpaceBindingModel).where(
                    SpaceBindingModel.space_id == space, SpaceBindingModel.status == "active"
                )
            ):
                groups.append(
                    {
                        "space_binding_id": binding.id,
                        "platform": binding.platform,
                        "external_id": binding.external_space_id,
                        "members": members,
                    }
                )
        return groups

    # ---- publication and revocation ---------------------------------------------------

    async def publish(
        self,
        owner: str,
        request_id: str,
        *,
        instance_id: str,
        space_binding_id: str,
        grantee: str,
        label: str,
        scope: Any,
    ) -> dict[str, Any]:
        published = _published_scope(scope)
        if not label.strip():
            raise ClientError("validation_error")
        async with self.database.read_session() as session:
            replay = await session.scalar(
                select(AgentGrantModel).where(AgentGrantModel.request_id == request_id)
            )
            if replay is not None:
                return await self._replay(session, replay, owner, instance_id, grantee)
            instance = await self.service.repository.authorize(session, instance_id, owner)
            environment = shared_environment(instance.catalog_json)
            if environment is None:
                raise ClientError("share_environment_not_isolated")
            binding = await session.get(SpaceBindingModel, space_binding_id)
            if binding is None or binding.status != "active":
                raise ClientError("not_found")
            for person in (owner, grantee):
                # Both were really observed in this group; a name or number proves nothing.
                member = await session.scalar(
                    select(MembershipModel.canonical_person_id).where(
                        MembershipModel.canonical_space_id == binding.space_id,
                        person_family_condition(MembershipModel.canonical_person_id, person),
                    )
                )
                if member is None:
                    raise ClientError("share_not_group_member")
        now = datetime.now(UTC)
        grant = AgentGrantModel(
            id=str(uuid4()),
            instance_id=instance_id,
            owner_person_id=owner,
            grantee_person_id=grantee,
            space_binding_id=space_binding_id,
            label=label.strip(),
            scope_json=json.dumps(published, sort_keys=True),
            environment_json=json.dumps(environment, sort_keys=True),
            request_id=request_id,
            created_at=now,
        )
        async with self.database.immediate_session() as writer:
            current = await writer.get(AgentInstanceModel, instance_id)
            if current is None or shared_environment(current.catalog_json) != environment:
                raise ClientError("share_environment_changed")
            writer.add(grant)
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
            or grant.grantee_person_id != grantee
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
                "detail": "机主已撤销这项共享：不再接受新的输入，未派发的输入记为未执行；"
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
                            "grantee": await _name(session, grant.grantee_person_id),
                            "operation_id": request["operation_id"],
                            "tool": payload.get("tool"),
                            "request": payload.get("native_request"),
                            "options": payload.get("options"),
                            "received_at": request["received_at"],
                        }
                    )
            return result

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
        }
