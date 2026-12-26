"""Adapt existing desktop operations. The chat issuer remains the original Person."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.admin.operations.base import authorize_current, chat_request_id
from yuki.client_api.db_models import ClientDeviceModel
from yuki.client_api.errors import ClientError
from yuki.client_api.identity import fingerprint
from yuki.client_api.routes import apply_route, route_view
from yuki.domain.identity import IdentityBindingId, PersonId
from yuki.external_agents.computer_sharing import RECEIVE_FILES, ComputerGrants
from yuki.external_agents.sharing import AgentShares
from yuki.identity.authority import person_is_superuser
from yuki.identity.person_identity import (
    current_person_id,
    person_enabled_condition,
    person_family_condition,
)
from yuki.services.commands import personal_catalog as catalog
from yuki.services.commands.family import UsageProblem
from yuki.services.commands.results import Caller, changed, identifier, others_refused, result_view

if TYPE_CHECKING:
    from yuki.container import ApplicationContainer
    from yuki.services.commands.admin import AdminChatCommands


async def _target(session: AsyncSession, caller: Caller, argument: str) -> str:
    source = caller.person.principal_id.text
    if not await session.scalar(select(person_enabled_condition(source))):
        raise ClientError("unauthenticated")
    own = await current_person_id(session, source)
    if not argument:
        return own
    target = identifier(PersonId, argument, "Person ID")
    if target not in (own, source) and (
        not caller.superuser or not await person_is_superuser(session, source)
    ):
        raise others_refused()
    return await current_person_id(session, target)


class PersonalCommands:
    def __init__(self, app: ApplicationContainer) -> None:
        self.app = app
        self.shares = AgentShares(app.external_agents)
        self.computers = ComputerGrants(app.external_agents)

    async def share(self, caller: Caller, action: str, argument: str) -> Any:
        return await self._grant(caller, action, argument, self.shares)

    async def computer(self, caller: Caller, action: str, argument: str) -> Any:
        return await self._grant(caller, action, argument, self.computers)

    async def _grant(
        self, caller: Caller, action: str, argument: str, service: AgentShares | ComputerGrants
    ) -> Any:
        owner = caller.person.principal_id.text
        if action == "list":
            if argument:
                raise UsageProblem()
            if not caller.superuser:
                return {"received": await service.catalog(owner)}
            overview = await service.overview(owner)
            overview.pop("candidates")
            return overview
        async with self.app.database.read_session() as reader:
            request = (await chat_request_id(reader, caller.actor)).text
            if not await person_is_superuser(reader, owner):
                raise ClientError("capability_denied")

        family = "share" if isinstance(service, AgentShares) else "computer"
        words = argument.split(maxsplit=2)
        if action == "grant" and len(words) == 3:
            resource, person, label = words
            grantee = identifier(PersonId, person, "Person ID")
            if isinstance(service, AgentShares):
                result = await service.publish(
                    owner, request, instance_id=resource, grantee=grantee, label=label
                )
            else:
                result = await service.publish(
                    owner,
                    request,
                    device_id=resource,
                    grantee=grantee,
                    label=label,
                    access=RECEIVE_FILES,
                )
            return result_view(
                result,
                changed(
                    label,
                    "申请授权",
                    result["state"],
                    undo=f"{caller.prefix}{family} revoke {result['id']}",
                ),
            )
        if action == "revoke" and len(words) == 1:
            if isinstance(service, AgentShares):
                result = await service.revoke(owner, argument, request, stop=False)
                resource = result["instance_id"]
            else:
                result = await service.revoke(owner, argument, request)
                resource = result["device"]["id"]
            person, label = result["grantee"]["person_id"], result["label"]
            return result_view(
                result,
                changed(
                    label,
                    argument,
                    result["state"],
                    undo=f"{caller.prefix}{family} grant {resource} {person} {label}",
                ),
            )
        if action == "stop" and isinstance(service, AgentShares) and 1 <= len(words) <= 2:
            stopped = await service.stop(
                owner, words[0], request, words[1] if len(words) == 2 else None
            )
            return {
                "stopped": stopped,
                "change": changed(
                    "停止请求",
                    words[0],
                    f"{len(stopped)} 条回执",
                    effective="是否停止以每条回执为准",
                    undo="需要时重新发起委派",
                ),
            }
        raise UsageProblem()

    async def device(self, caller: Caller, action: str, argument: str) -> Any:
        async with self.app.database.read_session() as reader:
            if action == "list":
                person = await _target(reader, caller, argument)
                rows = await reader.execute(
                    select(ClientDeviceModel.id, ClientDeviceModel.label, ClientDeviceModel.purpose)
                    .where(
                        person_family_condition(ClientDeviceModel.person_id, person),
                        ClientDeviceModel.revoked_at.is_(None),
                    )
                    .order_by(ClientDeviceModel.created_at, ClientDeviceModel.id)
                )
                return {"devices": [dict(row) for row in rows.mappings()]}
            if len(argument.split()) != 1:
                raise UsageProblem()
            request = await chat_request_id(reader, caller.actor)
            await authorize_current(
                self.app.database, caller.person, "identity.client.revoke", session=reader
            )
        result = await self.app.client_identity.revoke_for_operator(
            argument, caller.person.principal_id.text, request.text
        )
        return result_view(
            result, changed("设备配对", argument, "已撤销", undo="用新的配对码重新连接")
        )

    async def character(self, caller: Caller, action: str, argument: str) -> Any:
        if action in {"show", "soul"} and argument:
            raise UsageProblem()
        if action == "show":
            profile = await self.app.character.get()
            return {key: profile[key] for key in ("display_name", "bio", "revision")}
        source = caller.person.principal_id.text
        if action == "soul":
            await authorize_current(self.app.database, caller.person, "control.character.read")
            return await self.app.soul.read(operator_id=source)
        if not argument:
            raise UsageProblem()
        async with self.app.database.read_session() as reader:
            request = (await chat_request_id(reader, caller.actor)).text
        if action == "soul set":
            doc = await self.app.soul.read(operator_id=source)
            await authorize_current(self.app.database, caller.person, "control.character.mutate")
            result = await self.app.soul.save(
                request, doc["revision"], argument, operator_id=source
            )
            change = changed(
                "性格",
                doc["content"],
                argument,
                effective="下次对话生效",
                undo=f"用 {caller.prefix}character soul set 写回原文",
            )
        else:
            profile = await self.app.character.get()
            field = "display_name" if action == "name" else "bio"
            value = "" if action == "bio" and argument == "-" else argument
            await authorize_current(self.app.database, caller.person, "control.character.mutate")
            result = await self.app.character.update(
                request, profile["revision"], {field: value}, operator_id=source
            )
            change = changed(
                field,
                profile[field],
                result[field],
                effective="下次对话生效",
                undo=f"{caller.prefix}character {action} {profile[field] or '-'}",
            )
        return result_view(result, change)

    async def route(self, caller: Caller, action: str, argument: str) -> Any:
        identity = self.app.client_identity
        async with self.app.database.read_session() as reader:
            if action == "show":
                return await route_view(reader, await _target(reader, caller, argument))
            text, _, target = argument.partition(" ")
            binding = identifier(IdentityBindingId, text, "绑定 ID")
            person = await _target(reader, caller, target.strip())
            before = await route_view(reader, person)
            request = (await chat_request_id(reader, caller.actor)).text
        operation, source = "client.proactive_route", caller.person.principal_id.text
        bound = fingerprint(operation, person, {"binding_id": binding})
        async with self.app.database.immediate_session() as writer:
            if person != await _target(writer, caller, target.strip()):
                raise ClientError("version_conflict")
            replay = await identity.replay(writer, source, request, bound)
            if replay:
                return replay
            result = await apply_route(writer, person, before["revision"], binding)
            previous = before["binding_id"]
            undo = (
                f"{caller.prefix}route set {previous} {person}"
                if previous
                else "用 route set 选择其他已绑定的账号"
            )
            result["change"] = changed("主动联系", previous, binding, undo=undo)
            await identity.receipts.record_personal_command(
                writer,
                principal_id=source,
                principal_kind="control",
                person_id=person,
                request_id=request,
                operation=operation,
                operation_ref=person,
                payload_hash=bound,
                resource_id=binding,
                result=result,
            )
        return result


def attach_personal(app: ApplicationContainer, commands: AdminChatCommands) -> None:
    personal = PersonalCommands(app)
    commands.attach(catalog.SHARE, personal.share)
    commands.attach(catalog.COMPUTER, personal.computer)
    commands.attach(catalog.DEVICE, personal.device)
    commands.attach(catalog.CHARACTER, personal.character)
    commands.attach(catalog.ROUTE, personal.route)
