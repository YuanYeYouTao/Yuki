"""Person, account and Presence commands over shared application operations."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from yuki.admin.authority.commands import ControlCommand
from yuki.domain.identity import IdentityBindingId, PersonId, PresenceId
from yuki.services.commands.catalog import UsageProblem
from yuki.services.commands.results import (
    PAGE,
    Caller,
    changed,
    identifier,
    others_refused,
    result_view,
)

if TYPE_CHECKING:
    from yuki.admin.operations import AdminOperations
    from yuki.admin.queries import AdminQueries

IRREVERSIBLE = "不能撤回"
# Confirmed, this is /ai forgetme: the person's own data under its own conversation guards.
OWN_ERASURE = "person forget"
STATE = {True: "启用", False: "停用"}


class IdentityAdminCommands:
    def __init__(self, operations: AdminOperations, queries: AdminQueries) -> None:
        self.operations, self.queries = operations, queries

    async def _prepare(
        self,
        caller: Caller,
        payload: dict[str, Any],
        read: Callable[[], Awaitable[dict[str, Any]]] | None,
        *,
        field: str = "revision",
    ) -> tuple[ControlCommand, dict[str, Any]]:
        """The command and the state it changes; a replay reads neither again."""
        before: dict[str, Any] = {}

        async def revision() -> int:
            if read is None:
                return 0
            before.update(await read())
            return int(before[field])

        command = await self.operations.executor.prepare_chat_command(
            caller.person, caller.actor, payload=payload, revision=revision
        )
        return command, before

    async def person(self, caller: Caller, action: str, rest: str) -> Any:  # noqa: C901
        queries, identity_ops = self.queries, self.operations.identity
        if action == "list":
            return await queries.persons(caller.person, after=rest, limit=PAGE)
        if action == "show":
            own = caller.person.principal_id.text
            wanted = identifier(PersonId, rest, " Person ID ") if rest else own
            return await queries.person(caller.person, wanted)
        if action == "create":
            command, _ = await self._prepare(caller, {"display_name": rest} if rest else {}, None)
            return result_view(
                await identity_ops.create_person(caller.person, command),
                changed("人物", "无", rest or "未命名", undo="person forget <resource_id>"),
            )
        first, _, value = rest.partition(" ")
        if action == "forget" and not first:
            raise UsageProblem("删除自己的全部数据请发 /ai forgetme。")
        person = identifier(PersonId, first, " Person ID ")
        prefix = caller.prefix

        async def read() -> dict[str, Any]:
            return await queries.person(caller.person, person)

        if action in {"enable", "disable"}:
            enabled = action == "enable"
            command, before = await self._prepare(
                caller, {}, read, field="source_revision" if enabled else "revision"
            )
            back = "disable" if enabled else "enable"
            return result_view(
                await identity_ops.person_state(caller.person, person, command, enabled=enabled),
                changed(
                    "人物状态",
                    STATE.get(before.get("source_enabled", not enabled)),
                    STATE[enabled],
                    undo=f"{prefix}person {back} {person}",
                ),
            )
        if action in {"grant", "revoke"}:
            grant = action == "grant"
            command, before = await self._prepare(caller, {"is_superuser": grant}, read)
            back = "revoke" if grant else "grant"
            return result_view(
                await identity_ops.person_state(caller.person, person, command, is_superuser=grant),
                changed(
                    "管理员资格",
                    "有" if before.get("is_superuser", not grant) else "无",
                    "有" if grant else "无",
                    undo=f"{prefix}person {back} {person}",
                ),
            )
        if action == "rename":
            if not value.strip():
                raise UsageProblem("缺少新名称。")
            command, before = await self._prepare(caller, {"display_name": value.strip()}, read)
            old = before.get("display_name", "原名称")
            result = await identity_ops.change_person(
                caller.person, person, command.request_id.text, display_name=value.strip()
            )
            return result_view(
                result,
                changed("名称", old, value.strip(), undo=f"{prefix}person rename {person} {old}"),
            )
        if action == "merge":
            target = identifier(PersonId, value.strip(), "目标 Person ID ")
            command, _ = await self._prepare(caller, {"to_person": target}, None)
            result = await identity_ops.change_person(
                caller.person, person, command.request_id.text, to_person=target
            )
            return result_view(result, changed("人物归属", person, target, undo=IRREVERSIBLE))
        command, _ = await self._prepare(caller, {}, None)
        result = await identity_ops.forget_person(caller.person, person, command.request_id.text)
        return result_view(
            result,
            changed("人物数据及关联任务", "保留", "已删除，群内无关任务保留", undo=IRREVERSIBLE),
        )

    async def _named(self, caller: Caller, person: str) -> str:
        row = await self.queries.person(caller.person, person)
        accounts = [
            f"{item['platform']} {item['external_account_id']}"
            for item in row["bindings"]
            if item["status"] != "ended"
        ]
        # A group sees how many accounts there are, never which.
        shown = f"{len(accounts)} 个账号" if caller.actor.space_id else "、".join(accounts)
        return (
            f"{row['display_name'] or '未命名'}（{row['id']}，{shown or '没有账号'}"
            f"{'，超级管理员' if row['is_superuser'] else ''}）"
        )

    async def person_impact(self, caller: Caller, action: str, rest: str) -> str:
        if action == "forget" and not rest:
            assert caller.actor.person_id is not None
            return await self._erased("你", caller, caller.actor.person_id)
        first, _, value = rest.partition(" ")
        person = identifier(PersonId, first, " Person ID ")
        if action == "forget" and not caller.superuser:
            raise others_refused()
        who = await self._named(caller, person)
        if action == "grant":
            return f"{who} 会得到超级管理员资格，可以修改全部设置、查看和删除别人的数据。"
        if action == "merge":
            target = identifier(PersonId, value.strip(), "目标 Person ID ")
            into = await self._named(caller, target)
            return f"{who} 并入 {into}：账号、记忆、任务和权限都归后者，两人的历史不能再分开。"
        return await self._erased(f"{who} ", caller, person)

    async def _erased(self, who: str, caller: Caller, person: str) -> str:
        counts = await self.queries.person_data(caller.person, person)
        return (
            f"{who}的数据会全部删除：聊天消息 {counts['messages']} 条、"
            f"记忆 {counts['memories']} 条，"
            "以及人物资料、账号绑定、群成员关系、偏好和任务。"
            "范围包括合并过的人物。直接使用这些消息的任务及其父子任务也会删除，"
            "群内无关任务会保留。"
        )

    @staticmethod
    def _account(caller: Caller, row: dict[str, Any], reference: str) -> str:
        shown = reference if caller.actor.space_id else row["external_account_id"]
        return f"{row['platform']} 账号 {shown}"

    async def binding_impact(self, caller: Caller, action: str, rest: str) -> str:
        del action
        first, _, value = rest.partition(" ")
        binding = identifier(IdentityBindingId, first, " Binding ID ")
        target = identifier(PersonId, value.strip(), " Person ID ")
        row = await self.queries.binding(caller.person, binding)
        return (
            f"{self._account(caller, row, binding)} 从 "
            f"{await self._named(caller, row['current_person_id'])} 转给 "
            f"{await self._named(caller, target)}；以后这个账号的消息都算后者的，"
            "历史仍归原来的人。"
        )

    async def presence_impact(self, caller: Caller, action: str, rest: str) -> str:
        del action
        first, _, value = rest.partition(" ")
        presence = identifier(PresenceId, first, " Presence ID ")
        target = identifier(PersonId, value.strip(), " Person ID ")
        row = await self.queries.presence(caller.person, presence)
        return (
            f"Yuki 不再使用 {self._account(caller, row, presence)}，"
            f"它改归 {await self._named(caller, target)}。"
        )

    async def binding(self, caller: Caller, action: str, rest: str) -> Any:
        queries, identity_ops = self.queries, self.operations.identity
        own = caller.person.principal_id.text
        words = rest.split(maxsplit=3)
        if action == "list":
            wanted = words[0] if words else "all"
            after = words[1] if len(words) > 1 else ""
            if not caller.superuser:
                if wanted not in {"all", own}:
                    raise others_refused()
                wanted = own
            return await queries.bindings(
                caller.person,
                person_id=None if wanted == "all" else identifier(PersonId, wanted, " Person ID "),
                after=after,
                limit=PAGE,
            )
        if action == "attach":
            person = identifier(PersonId, words[0] if words else "", " Person ID ")
            if len(words) < 3:
                raise UsageProblem("缺少平台或账号。")
            command, _ = await self._prepare(
                caller,
                {
                    "platform": words[1],
                    "external_account_id": words[2],
                    "display_name": words[3] if len(words) > 3 else "",
                },
                lambda: queries.person(caller.person, person),
            )
            return result_view(
                await identity_ops.attach_binding(caller.person, person, command),
                changed(
                    f"{words[1]} 账号绑定",
                    "无",
                    person,
                    undo=f"{caller.prefix}binding unbind <resource_id>",
                ),
            )
        binding = identifier(IdentityBindingId, words[0] if words else "", " Binding ID ")
        if action == "show":
            return await queries.binding(caller.person, binding)

        async def read() -> dict[str, Any]:
            return await queries.binding(caller.person, binding)

        if action == "transfer":
            target = identifier(PersonId, words[1] if len(words) > 1 else "", " Person ID ")
            command, _ = await self._prepare(caller, {"to_person": target}, None)
            result = await identity_ops.transfer_binding(
                caller.person, binding, target, command.request_id.text
            )
            return result_view(result, changed("账号归属", binding, target, undo=IRREVERSIBLE))
        command, before = await self._prepare(caller, {}, read)
        if action == "unbind":
            return result_view(
                await identity_ops.unbind_assignment(
                    caller.person, binding, command, kind="person"
                ),
                changed(
                    "账号绑定",
                    before.get("current_person_id"),
                    "已解除",
                    undo=f"{caller.prefix}binding attach <Person ID> <平台> <账号>",
                ),
            )
        enabled = action == "enable"
        return result_view(
            await identity_ops.binding_state(caller.person, binding, command, enabled=enabled),
            changed(
                "绑定状态",
                before.get("status"),
                STATE[enabled],
                undo=f"{caller.prefix}binding {'disable' if enabled else 'enable'} {binding}",
            ),
        )

    async def presence(self, caller: Caller, action: str, rest: str) -> Any:
        queries, identity_ops = self.queries, self.operations.identity
        if action == "list":
            return await queries.presences(caller.person, after=rest, limit=PAGE)
        words = rest.split()
        if action == "register":
            if len(words) not in {2, 4} or (len(words) == 4 and not words[3].isdigit()):
                raise UsageProblem()
            assignment = (
                identifier(IdentityBindingId, words[2], " Assignment ID ")
                if len(words) == 4
                else None
            )

            async def assigned() -> dict[str, Any]:
                return {"revision": int(words[3]) if len(words) == 4 else 0}

            command, _ = await self._prepare(
                caller,
                {
                    "platform": words[0],
                    "external_account_id": words[1],
                    "display_name": "",
                    "expected_assignment_id": assignment,
                },
                assigned,
            )
            return result_view(
                await identity_ops.register_presence(caller.person, command),
                changed(
                    f"{words[0]} 账号",
                    "未登记",
                    "已登记",
                    undo=f"{caller.prefix}presence unregister <resource_id>",
                ),
            )
        presence = identifier(PresenceId, words[0] if words else "", " Presence ID ")
        if action == "show":
            return await queries.presence(caller.person, presence)

        async def read() -> dict[str, Any]:
            return await queries.presence(caller.person, presence)

        if action == "transfer":
            target = identifier(PersonId, words[1] if len(words) > 1 else "", " Person ID ")
            command, _ = await self._prepare(caller, {"to_person": target}, read)
            return result_view(
                await identity_ops.transfer_presence(caller.person, presence, target, command),
                changed("账号归属", presence, target, undo=IRREVERSIBLE),
            )
        if action == "unregister":
            command, _ = await self._prepare(caller, {}, read)
            return result_view(
                await identity_ops.unbind_assignment(caller.person, presence, command, kind="yuki"),
                changed(
                    "账号登记",
                    "已登记",
                    "已结束",
                    undo=f"{caller.prefix}presence register <平台> <账号>",
                ),
            )
        ingest = action.startswith("ingest-")
        enabled = action.endswith("enable")
        fields = {"ingest_eligible" if ingest else "enabled": enabled}
        command, before = await self._prepare(caller, dict(fields), read)
        back = ("ingest-" if ingest else "") + ("disable" if enabled else "enable")
        previous = before.get("ingest_eligible" if ingest else "enabled", not enabled)
        return result_view(
            await identity_ops.presence_state(caller.person, presence, command, **fields),
            changed(
                "接收消息" if ingest else "账号状态",
                STATE[bool(previous)],
                STATE[enabled],
                undo=f"{caller.prefix}presence {back} {presence}",
            ),
        )
