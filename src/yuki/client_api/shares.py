"""Personal-device view of what is granted to other Persons, both sides: my agent
instances, and separately my computers."""

from __future__ import annotations

from typing import Any

from yuki.client_api.errors import ClientError
from yuki.client_api.identity import ClientPrincipal
from yuki.client_api.works import ClientWorks
from yuki.external_agents.computer_sharing import ComputerGrants
from yuki.external_agents.sharing import AgentShares


class _Granting:
    def __init__(self, works: ClientWorks) -> None:
        if works.external_agents is None:
            raise ClientError("unavailable")
        self.works = works
        self.service = works.external_agents

    async def _person(self, principal: ClientPrincipal) -> str:
        async with self.works.database.read_session() as session:
            current = await self.works.identity.require_principal(session, principal)
        return str(current.person_id)


class ClientComputerAccess(_Granting):
    def __init__(self, works: ClientWorks) -> None:
        super().__init__(works)
        self.grants = ComputerGrants(self.service)

    async def overview(self, principal: ClientPrincipal) -> dict[str, Any]:
        return await self.grants.overview(await self._person(principal))

    async def publish(self, principal: ClientPrincipal, body: Any) -> dict[str, Any]:
        return await self.grants.publish(
            await self._person(principal),
            f"client-computer:{principal.device_id}:{body.request_id}",
            device_id=str(body.device_id),
            grantee=str(body.grantee_person_id),
            label=body.label,
            access=body.access,
        )

    async def revoke(
        self, principal: ClientPrincipal, identity: str, request_id: str
    ) -> dict[str, Any]:
        return await self.grants.revoke(
            await self._person(principal),
            identity,
            f"client-computer-revoke:{principal.device_id}:{request_id}",
        )


class ClientShares(_Granting):
    def __init__(self, works: ClientWorks) -> None:
        super().__init__(works)
        self.shares = AgentShares(self.service)

    async def overview(self, principal: ClientPrincipal) -> dict[str, Any]:
        return await self.shares.overview(await self._person(principal))

    async def publish(self, principal: ClientPrincipal, body: Any) -> dict[str, Any]:
        try:
            return await self.shares.publish(
                await self._person(principal),
                f"client-share:{principal.device_id}:{body.request_id}",
                instance_id=str(body.instance_id),
                grantee=str(body.grantee_person_id),
                label=body.label,
            )
        except ValueError as error:
            raise ClientError("not_found") from error

    async def revoke(
        self, principal: ClientPrincipal, identity: str, request_id: str, stop: bool
    ) -> dict[str, Any]:
        return await self.shares.revoke(
            await self._person(principal),
            identity,
            f"client-share-revoke:{principal.device_id}:{request_id}",
            stop=stop,
        )

    async def stop(
        self, principal: ClientPrincipal, identity: str, request_id: str, operation_id: str | None
    ) -> dict[str, Any]:
        stopped = await self.shares.stop(
            await self._person(principal),
            identity,
            f"client-share-stop:{principal.device_id}:{request_id}",
            operation_id,
        )
        return {"grant_id": identity, "stopped": stopped}

    async def requests(self, principal: ClientPrincipal) -> dict[str, Any]:
        return {"requests": await self.shares.requests(await self._person(principal))}

    async def answer_receipt(
        self, principal: ClientPrincipal, permission_id: str, request_id: str
    ) -> dict[str, str]:
        async with self.works.database.read_session() as reader:
            current = await self.works.identity.require_principal(reader, principal)
            return await self.shares.answer_receipt(
                reader, current.person_id, permission_id, f"{current.device_id}:{request_id}"
            )

    async def answer(
        self,
        principal: ClientPrincipal,
        permission_id: str,
        request_id: str,
        option_id: str | None,
        response: dict[str, Any] | None,
    ) -> dict[str, Any]:
        return await self.shares.answer(
            await self._person(principal),
            permission_id,
            f"{principal.device_id}:{request_id}",
            option_id,
            response,
        )
