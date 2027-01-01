"""Commands for a person's memories, preferences, and identity."""

from __future__ import annotations

from yuki.admin.authority.principal import ControlPrincipal
from yuki.admin.control_resolution import ControlAccess, audit_ref_from_actor
from yuki.admin.models import AdminActor, ControlAuditRef
from yuki.domain.conversations import ScopeType
from yuki.domain.messages import InboundMessage
from yuki.domain.profiles import UserProfileSnapshot
from yuki.memory.service import MemoryFactService
from yuki.persistence.repositories import PeopleRepository
from yuki.services.admin.preference_admin import PreferenceAdminService
from yuki.services.commands.catalog import (
    PREFERENCE,
    CommandRefused,
    UsageProblem,
    parse,
    usage,
)
from yuki.services.commands.memory import MemoryCommands, scoped_target


class ProfileCommandHandler:
    """Handle deterministic commands scoped to a canonical Person."""

    def __init__(
        self,
        *,
        people: PeopleRepository,
        memories: MemoryFactService,
        memory: MemoryCommands,
        preference_admin: PreferenceAdminService,
        control: ControlAccess,
    ) -> None:
        self._people = people
        self._memories = memories
        self._preference_admin = preference_admin
        self._control = control
        self._memory_commands = memory

    async def memory(self, *, actor: AdminActor, argument: str) -> str:
        return await self._memory_commands.memory(actor=actor, argument=argument)

    async def preference(self, *, actor: AdminActor, argument: str) -> str:
        """The person's own ``/ai preference``; a refusal is ordinary reply text here."""
        try:
            parsed = parse(f"preference {argument}")
            parsed.check_audience(group=actor.space_id is not None)
            return await self.run_preference(
                actor, parsed.command.name, parsed.argument, admin=False, prefix="/ai "
            )
        except UsageProblem as exc:
            shown = usage(PREFERENCE, parsed.command, prefix="/ai ")
            return "\n".join(part for part in (exc.message, shown) if part)
        except CommandRefused as exc:
            return exc.message

    async def run_preference(
        self, actor: AdminActor, action: str, argument: str, *, admin: bool, prefix: str
    ) -> str:
        """One command of the catalog's preference family."""
        target, rest = scoped_target(argument.split(), actor.person_id, admin)
        try:
            principal, audit = await self._authorized_call(actor)
            context = self._control.context(principal, await self._control.person_target(target))
            saved = {
                row.key: row.value
                for row in await self._preference_admin.list_preferences(context, audit)
            }
            if action == "list":
                if not saved:
                    return f"Person {target} 暂无交互偏好。"
                return "\n".join(f"{key} = {value}" for key, value in saved.items())
            if not rest or (action == "set") != (len(rest) > 1):
                raise UsageProblem()
            key, value = rest[0], " ".join(rest[1:])
            before = saved.get(key)
            grouped = actor.space_id is not None
            other = f"user {target} " if target != actor.person_id else ""
            back = (
                f"撤回：{prefix}preference delete {other}{key}"
                if before is None
                else f"撤回：{prefix}preference set {other}{key} {before}"
            )
            if action == "set":
                await self._preference_admin.set_preference(context, key, value, audit=audit)
                if grouped:
                    return f"偏好 {key} 已设置，已立即生效。原来的值只在私聊里显示。"
                return f"偏好 {key} 已设置：{before or '无'} → {value}，已立即生效。{back}"
            if not await self._preference_admin.delete_preference(context, key, audit=audit):
                return "没有找到该偏好。"
            if grouped:
                return f"偏好 {key} 已删除，已立即生效。原来的值只在私聊里显示。"
            return f"偏好已删除：{key} {before} → 无，已立即生效。{back}"
        except (PermissionError, ValueError) as exc:
            raise CommandRefused("not_done", str(exc)) from None

    async def _authorized_call(self, actor: AdminActor) -> tuple[ControlPrincipal, ControlAuditRef]:
        return await self._control.principal_for_person(actor.person_id), audit_ref_from_actor(
            actor
        )

    async def whoami(
        self,
        message: InboundMessage,
        profile: UserProfileSnapshot,
        argument: str,
    ) -> str:
        if argument:
            return "该命令不接受参数，只能查看发送者本人。"
        lines = [
            f"Person：{message.person_id}",
            f"当前平台：{message.platform}；账号：{profile.user_id}",
            f"当前昵称：{profile.nickname or '未获取'}",
        ]
        if message.scope_type is ScopeType.GROUP:
            lines.extend(
                [
                    f"本群群名片：{profile.group_card or '未设置'}",
                    f"当前群：{profile.group_id}",
                ]
            )
            return "\n".join(lines)
        aliases = await self._people.aliases(person_id=message.person_id)
        memory_count = await self._memories.count_person(person_id=message.person_id)
        membership_count = await self._people.membership_count(person_id=message.person_id)
        lines.extend(
            [
                "当前场景：私聊",
                f"已知别名：{'、'.join(aliases) if aliases else '无'}",
                f"个人记忆数：{memory_count}",
                f"群成员关系数：{membership_count}",
            ]
        )
        return "\n".join(lines)
