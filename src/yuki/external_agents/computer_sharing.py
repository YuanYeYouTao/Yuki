"""Letting another Person use my computer, one ability at a time (owner decision of 2026-12-25).

Access to a computer is its own grant: it is never derived from a grant of an agent that
runs there, and never opens one. Each ability is granted and revoked by itself:
``receive_files`` lets the other Person put files into one folder of the computer,
``fetch_files`` lets them take files out of that folder. Neither shows anything else on it.
The grant is read again at every use; the owner's own switch on the computer comes before it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sqlalchemy import Select, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.client_api.db_models import ClientDeviceGrantModel, ClientDeviceModel
from yuki.client_api.errors import ClientError
from yuki.external_agents.db_models import AgentGrantModel, AgentInstanceModel
from yuki.external_agents.sharing import candidates, granted_to, iso, person_name
from yuki.identity.person_identity import (
    person_enabled_condition,
    person_family_condition,
    person_root_id,
    same_person_id,
)
from yuki.workspace.store import WorkspaceError

if TYPE_CHECKING:
    from yuki.external_agents.service import ExternalAgentService

RECEIVE_FILES = "receive_files"
FETCH_FILES = "fetch_files"


async def grant_state(session: AsyncSession, grant: ClientDeviceGrantModel) -> str:
    """``active``, or the fact that ended it. Read at every use, never cached."""
    if grant.revoked_at is not None:
        return "revoked"
    device = await session.get(ClientDeviceModel, grant.device_id)
    if (
        device is None
        or device.revoked_at is not None
        or not await same_person_id(session, device.person_id, grant.owner_person_id)
    ):
        return "device_revoked"
    return "active"


def held_by(person: str) -> Select[tuple[ClientDeviceGrantModel]]:
    """The computers a Person may use now (by the grantee index)."""
    return select(ClientDeviceGrantModel).where(
        ClientDeviceGrantModel.revoked_at.is_(None),
        person_family_condition(ClientDeviceGrantModel.grantee_person_id, person),
    )


class ComputerGrants:
    def __init__(self, service: ExternalAgentService) -> None:
        self.service = service
        self.database = service.database

    async def exists(self, identity: str) -> bool:
        """Whether a copy names a grant rather than one of the person's own computers."""
        async with self.database.read_session() as session:
            return await session.get(ClientDeviceGrantModel, identity) is not None

    async def device(self, grant_id: str, actor: str, access: str, *, closing: bool = False) -> str:
        """The computer a grant names, once this Person holds this ability of it.

        Any grant of the Person names their computer; the ability asked for has its own.
        ``closing`` only lets the computer put away a file it opened under that grant.
        """
        async with self.database.read_session() as session:
            named = await session.get(ClientDeviceGrantModel, grant_id)
            if named is None or not await same_person_id(session, named.grantee_person_id, actor):
                raise ClientError("not_found")
            grant = await session.scalar(
                select(ClientDeviceGrantModel)
                .where(
                    ClientDeviceGrantModel.device_id == named.device_id,
                    ClientDeviceGrantModel.access == access,
                    person_family_condition(ClientDeviceGrantModel.grantee_person_id, actor),
                )
                .order_by(
                    ClientDeviceGrantModel.revoked_at.is_not(None),
                    ClientDeviceGrantModel.created_at.desc(),
                )
                .limit(1)
            )
            if grant is None:
                raise WorkspaceError("computer_access_not_granted")
            state = await grant_state(session, grant)
            if state != "active" and not closing:
                raise WorkspaceError(f"computer_access_{state}")
            return grant.device_id

    async def catalog(self, actor: str) -> list[dict[str, Any]]:
        """For the model: which computers, what is allowed there, never the owner's device ID."""
        async with self.database.read_session() as session:
            grants = list(
                await session.scalars(
                    held_by(actor).order_by(
                        ClientDeviceGrantModel.created_at, ClientDeviceGrantModel.id
                    )
                )
            )
            if not grants:
                return []
            # Which of the agents granted to them runs on which of these computers: a fact
            # to choose a computer by. Neither grant depends on the other.
            agents: dict[str, list[str]] = {}
            for agent, device_id in await session.execute(
                granted_to(actor)
                .join(AgentInstanceModel, AgentInstanceModel.id == AgentGrantModel.instance_id)
                .where(AgentInstanceModel.device_id.in_([grant.device_id for grant in grants]))
                .order_by(AgentGrantModel.created_at, AgentGrantModel.id)
                .with_only_columns(AgentGrantModel.id, AgentInstanceModel.device_id)
            ):
                agents.setdefault(device_id, []).append(agent)
            entries: dict[tuple[str, str], dict[str, Any]] = {}
            for grant in grants:
                state = await grant_state(session, grant)
                entry = entries.get((grant.device_id, state))
                if entry is not None:
                    # Another ability of the same computer, not another computer.
                    entry["allowed"].append(grant.access)
                    continue
                entries[grant.device_id, state] = {
                    "device": grant.id,
                    "shared_name": grant.label,
                    "provider": await person_name(session, grant.owner_person_id),
                    "allowed": [grant.access],
                    "state": state,
                    "online": state == "active"
                    and self.service.connections.online(grant.device_id),
                    "agents": agents.get(grant.device_id, []),
                }
            return list(entries.values())

    # ---- owner and grantee views ----------------------------------------------------

    async def overview(self, person: str) -> dict[str, Any]:
        def of(column: Any) -> Select[tuple[ClientDeviceGrantModel]]:
            return (
                select(ClientDeviceGrantModel)
                .where(person_family_condition(column, person))
                .order_by(ClientDeviceGrantModel.created_at.desc(), ClientDeviceGrantModel.id)
            )

        async with self.database.read_session() as session:
            published = list(await session.scalars(of(ClientDeviceGrantModel.owner_person_id)))
            received = list(await session.scalars(of(ClientDeviceGrantModel.grantee_person_id)))
            computers = await session.execute(
                select(ClientDeviceModel.id, ClientDeviceModel.label)
                .where(
                    person_family_condition(ClientDeviceModel.person_id, person),
                    ClientDeviceModel.revoked_at.is_(None),
                    ClientDeviceModel.purpose == "connector",
                )
                .order_by(ClientDeviceModel.created_at, ClientDeviceModel.id)
            )
            return {
                "published": [await self._owner_view(session, grant) for grant in published],
                "received": [
                    {
                        **await self._common(session, grant),
                        "provider": await person_name(session, grant.owner_person_id),
                    }
                    for grant in received
                ],
                "computers": [{"id": identity, "label": label} for identity, label in computers],
                "candidates": await candidates(session, person),
            }

    async def _common(self, session: AsyncSession, grant: ClientDeviceGrantModel) -> dict[str, Any]:
        return {
            "id": grant.id,
            "label": grant.label,
            "access": grant.access,
            "state": await grant_state(session, grant),
            "created_at": iso(grant.created_at),
            "revoked_at": iso(grant.revoked_at),
        }

    async def _owner_view(
        self, session: AsyncSession, grant: ClientDeviceGrantModel
    ) -> dict[str, Any]:
        device = await session.get(ClientDeviceModel, grant.device_id)
        assert device is not None  # The grant goes with its device's row.
        return {
            **await self._common(session, grant),
            "device": {"id": device.id, "label": device.label},
            "grantee": {
                "person_id": grant.grantee_person_id,
                "name": await person_name(session, grant.grantee_person_id),
            },
        }

    # ---- publication and revocation ---------------------------------------------------

    async def publish(
        self, owner: str, request_id: str, *, device_id: str, grantee: str, label: str, access: str
    ) -> dict[str, Any]:
        """The computer's own Person lets one existing Person use one ability of it."""
        if not label.strip():
            raise ClientError("validation_error")
        async with self.database.read_session() as session:
            replay = await session.scalar(
                select(ClientDeviceGrantModel).where(
                    ClientDeviceGrantModel.request_id == request_id
                )
            )
            if replay is not None:
                if (
                    (replay.device_id, replay.access) != (device_id, access)
                    or not await same_person_id(session, replay.grantee_person_id, grantee)
                    or not await same_person_id(session, replay.owner_person_id, owner)
                ):
                    raise ClientError("idempotency_conflict")
                return await self._owner_view(session, replay)
            device = await session.get(ClientDeviceModel, device_id)
            if (
                device is None
                or device.revoked_at is not None
                or device.purpose != "connector"
                or not await same_person_id(session, device.person_id, owner)
            ):
                raise ClientError("not_found")
            # The Person the grantee is now: a merged Person counts as the one it joined.
            current = await session.scalar(
                select(person_root_id(grantee)).where(person_enabled_condition(grantee))
            )
            if current is None:
                raise ClientError("not_found")
            if await same_person_id(session, current, owner):
                raise ClientError("validation_error")
        identity = str(uuid4())
        async with self.database.immediate_session() as writer:
            standing = await writer.scalar(
                held_by(current)
                .where(
                    ClientDeviceGrantModel.device_id == device_id,
                    ClientDeviceGrantModel.access == access,
                )
                .with_only_columns(ClientDeviceGrantModel.id)
            )
            if standing is not None:
                identity = standing
            else:
                writer.add(
                    ClientDeviceGrantModel(
                        id=identity,
                        device_id=device_id,
                        owner_person_id=owner,
                        grantee_person_id=current,
                        access=access,
                        label=label.strip(),
                        request_id=request_id,
                        created_at=datetime.now(UTC),
                    )
                )
        return await self._view(identity)

    async def revoke(self, owner: str, grant_id: str, request_id: str) -> dict[str, Any]:
        """End it now: a file on its way stops at its next part; files that arrived stay."""
        async with self.database.read_session() as session:
            grant = await session.get(ClientDeviceGrantModel, grant_id)
            if grant is None or not await same_person_id(session, grant.owner_person_id, owner):
                raise ClientError("not_found")
        async with self.database.immediate_session() as writer:
            await writer.execute(
                update(ClientDeviceGrantModel)
                .where(
                    ClientDeviceGrantModel.id == grant_id,
                    ClientDeviceGrantModel.revoked_at.is_(None),
                )
                .values(revoked_at=datetime.now(UTC), revoke_request_id=request_id)
            )
        return await self._view(grant_id)

    async def _view(self, identity: str) -> dict[str, Any]:
        async with self.database.read_session() as session:
            grant = await session.get(ClientDeviceGrantModel, identity)
            assert grant is not None
            return await self._owner_view(session, grant)
