"""One view of original change records. No second write history."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, select
from sqlalchemy.orm import aliased

from yuki.admin.authority.command_types import CommandOperation
from yuki.admin.operations.base import chat_request_id
from yuki.admin.operations.models import ChatRoute
from yuki.client_api.db_models import ClientDeviceGrantModel as FileGrant
from yuki.client_api.routes import route_view
from yuki.conversation.canonical_db_models import ControlCommandReceiptModel as Receipt
from yuki.external_agents.db_models import AgentGrantModel as AgentGrant
from yuki.identity.db_models import CanonicalPersonModel
from yuki.identity.person_identity import person_family_condition
from yuki.memory.dream.repository import DreamRepository
from yuki.memory.mutation.service import _fingerprint
from yuki.memory.profiles import ProfileStore
from yuki.persistence.models import AdminOperationEventModel as Audit
from yuki.persistence.models import ChatEventModel as Event
from yuki.persistence.models import MemoryFactModel as Fact
from yuki.persistence.models import MemoryMutationReceiptModel as Mutation
from yuki.persistence.unit_of_work import state_revision
from yuki.services.commands.confirmation import CAPABILITY
from yuki.services.commands.family import CommandRefused, UsageProblem
from yuki.services.commands.ops_facts import page_number
from yuki.services.commands.results import PAGE, Caller, others_refused, render_result
from yuki.tool_results.redaction import redact_sensitive_text

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from yuki.services.commands.admin import AdminChatCommands

_NAMES = {
    "model": "模型",
    "config": "配置",
    "group": "群",
    "person": "人物",
    "character": "角色",
    "route": "主动联系",
    "binding": "账号绑定",
    "presence": "机器人账号",
    "device": "设备",
    "platform": "平台",
    "operation": "操作",
    "memory": "记忆",
    "preference": "偏好",
    "automation": "定时任务",
    "skill": "技能",
    "plugin": "插件",
    "work": "任务",
    "environment": "电脑快照",
    "sticker": "表情索引",
    "session": "会话",
    "delegation": "委派",
    "share": "Agent 授权",
    "computer": "文件授权",
}


# Personal receipts target a Person, and model/platform edits target a config file.
# Project their original operations before applying the page limit.
_DOMAIN = case(
    {
        "client.character_update": "character",
        "client.character_soul": "character",
        "client.character_avatar": "character",
        "client.proactive_route": "route",
        "client.binding_link": "binding",
        "identity.binding.transfer": "binding",
        CommandOperation.PRESENCE_TRANSFER: "presence",
        "client.revoke": "device",
        "client.delete": "device",
        "client.link_code": "device",
        "client.pair": "device",
        "connector.pair": "device",
        "client.acp_session_new": "session",
        "client.automation": "automation",
        "client.memory_correction": "memory",
        "memory.profile": "memory",
        "client.work_move": "work",
        "client.work_cancel": "work",
        CommandOperation.CONFIG_FILE_SAVE: case(
            {"platforms": "platform", "model_profiles": "model"},
            value=Audit.target_id,
            else_=Audit.target_type,
        ),
    },
    value=Audit.operation,
    else_=case(
        (Audit.target_type == "identity_binding", "binding"),
        (Audit.operation.startswith("client.computer."), "computer"),
        else_=Audit.target_type,
    ),
)


@dataclass(frozen=True, slots=True)
class Change:
    number: str
    at: datetime
    actor: str
    domain: str
    text: str
    source: Audit | Mutation | FileGrant | AgentGrant

    def line(self, zone: ZoneInfo) -> str:
        when = self.at.replace(tzinfo=UTC).astimezone(zone)
        domain = _NAMES.get(self.domain, self.domain)
        return f"{self.number} {when:%m-%d %H:%M} {self.actor} {domain} {self.text}"


def _value(value: Any) -> str:
    if isinstance(value, dict):
        if "week_starts_on" in value:
            return f"{value['week_starts_on']} {value['week_starts_at']} {value['timezone']}"
        if "credit_rates" in value:
            return f"{value['model']} {_value(value['credit_rates'])}"
        if {"input", "cached_input", "output"} <= value.keys():
            return f"{value['input']} / {value['cached_input']} / {value['output']}"
        if "profile" in value:
            return f"{value['profile']}（备用 {'、'.join(value.get('fallbacks', [])) or '无'}）"
        value = value.get("status", value.get("value", value.get("revision")))
    return "无记录" if value is None else str(value)


_PROFILE_FIELDS = {"audience", "previous", "was_locked", "version", "locked"}


def _profile(version: int, locked: bool) -> str:
    return f"v{version}（{'锁定' if locked else '解锁'}）"


def _new_binding(before: dict[str, Any], state: dict[str, Any]) -> bool | None:
    # Only a newly attached binding advanced the owner's revision in this operation.
    if "revision" not in before or "owner_revision" not in state:
        return None
    return bool(state["owner_revision"] > before["revision"])


def _audit(row: Audit, name: str | None, domain: str) -> Change:
    state = json.loads(row.after_json)
    change = state.get("change") if isinstance(state, dict) else None
    if isinstance(change, dict) and {"before", "after"} <= change.keys():
        target = change.get("key", row.target_id)
        before, after = change["before"], change["after"]
    elif isinstance(change, dict) and {"from", "to"} <= change.keys():
        target = change.get("name", change.get("what", row.target_id))
        before, after = change["from"], change["to"]
    elif row.operation == "identity.binding.transfer":
        target = f"转给 {row.target_id}"
        before, after = state.get("old_binding_id"), state.get("binding_id")
    elif row.operation == "memory.profile" and _PROFILE_FIELDS <= state.keys():
        target = f"{state['audience']} 画像 {row.target_id}"
        before = _profile(state["previous"], state["was_locked"])
        after = _profile(state["version"], state["locked"])
    else:
        target = f"{row.operation} {row.target_id}"
        before, after = json.loads(row.before_json), state
        if (
            row.operation == CommandOperation.PERSON_DISABLE
            and "enabled" in before
            and "enabled" in state
        ):
            before = "启用" if before["enabled"] else "停用"
            after = "启用" if state["enabled"] else "停用"
        elif row.operation == CommandOperation.BINDING_ATTACH:
            added = _new_binding(before, state)
            after = state.get("person_id")
            before = None if added is None else ("未绑定" if added else after)
    text = f"{target} {_value(before)} → {_value(after)}"
    return Change(
        str(row.id),
        row.created_at,
        name or row.actor_principal_id or "来源未记录",
        domain,
        text,
        row,
    )


_GRANTS = (("a", "share", AgentGrant), ("c", "computer", FileGrant))


async def _grant_history(
    reader: AsyncSession, person: str | None, domain: str, number: str, limit: int
) -> list[Change]:
    """A grant and its revocation have one UUID but distinct occurrences."""
    items = []
    for letter, family, table in _GRANTS:
        if domain and domain != family:
            continue
        query = select(table, CanonicalPersonModel.display_name).outerjoin(
            CanonicalPersonModel, CanonicalPersonModel.id == table.owner_person_id
        )
        if person:
            query = query.where(person_family_condition(table.owner_person_id, person))
        if number:
            query = query.where(table.id == number[2:])
        for sign, column, description in (
            ("+", table.created_at, "未授权 → 已授权"),
            ("-", table.revoked_at, "已授权 → 已收回"),
        ):
            prefix = letter + sign
            if number and not number.startswith(prefix):
                continue
            rows = await reader.execute(
                query.where(column.is_not(None)).order_by(column.desc(), table.id).limit(limit)
            )
            for grant, who in rows:
                at = grant.created_at if sign == "+" else grant.revoked_at
                items.append(
                    Change(
                        prefix + grant.id,
                        at,
                        who or grant.owner_person_id,
                        family,
                        f"{grant.label} {description}",
                        grant,
                    )
                )
    return items


async def _previous_effect(reader: AsyncSession, caller: Caller, key: str) -> str:
    actor = caller.actor
    if actor.trigger_event_id is not None:
        operation = f"memory-admin:event:{actor.trigger_event_id}"
        if actor.call_id:
            operation += f":call:{actor.call_id}"
        memory = await reader.scalar(
            select(Mutation).where(
                Mutation.idempotency_key == _fingerprint({"operation_id": operation})
            )
        )
        if memory:
            return f"该请求已有记忆变更回执 0{memory.id}（{memory.outcome}），没有重复执行。"
    for _, _, table in _GRANTS:
        prior = await reader.scalar(
            select(table.id).where(
                person_family_condition(table.owner_person_id, caller.person.principal_id.text),
                (table.request_id == key) | (table.revoke_request_id == key),
            )
        )
        if prior:
            return "该请求已有授权回执，没有重复执行。"
    return ""


class ChangeCommands:
    def __init__(self, commands: AdminChatCommands, zone: ZoneInfo) -> None:
        self.commands = commands
        self.db = commands.operations.executor.database
        self.zone = zone

    async def recent(
        self, caller: Caller, limit: int, domain: str = "", number: str = "", *, own: bool = False
    ) -> list[Change]:
        user = caller.person.principal_id.text
        personal = user if own or not caller.superuser else None
        if number and not number.isdecimal():
            async with self.db.read_session() as reader:
                return await _grant_history(reader, personal, domain, number, limit)
        actor = case(
            (Audit.actor_principal_kind == "device", Audit.actor_user_id),
            else_=Audit.actor_principal_id,
        )
        audit = (
            select(Audit, CanonicalPersonModel.display_name, _DOMAIN)
            .outerjoin(CanonicalPersonModel, CanonicalPersonModel.id == actor)
            .where(
                Audit.success.is_(True),
                Audit.capability.not_in((CAPABILITY, "runtime_config")),
                Audit.operation.not_in(("client.message", "client.upload", "client.work_input")),
                func.json_extract(Audit.after_json, "$.changed").is_not(False),
            )
        )
        old, new = aliased(Fact), aliased(Fact)
        memory = (
            select(Mutation, Event.sender_nickname, old, new)
            .join(Event, Event.id == Mutation.trigger_event_id)
            .outerjoin(old, old.id == Mutation.old_fact_id)
            .outerjoin(new, new.id == Mutation.new_fact_id)
            .where(
                Mutation.decision_actor_type.in_(("command", "admin")),
                Mutation.outcome.in_(("committed", "committed_as_contested")),
                Mutation.applied_operation != "noop",
            )
        )
        if personal:
            audit = audit.where(person_family_condition(actor, user))
            memory = memory.where(person_family_condition(Event.author_person_id, user))
        if domain:
            audit = audit.where(_DOMAIN == domain)
            kind = func.coalesce(new.kind, old.kind)
            memory = memory.where(
                kind == "preference" if domain == "preference" else kind != "preference"
            )
        if number:
            audit = audit.where(Audit.id == int(number))
            memory = memory.where(Mutation.id == int(number))
        records: list[Change] = []
        async with self.db.read_session() as reader:
            if not number:
                records.extend(await _grant_history(reader, personal, domain, number, limit))
            if not number.startswith("0"):
                rows = await reader.execute(audit.order_by(Audit.id.desc()).limit(limit))
                records.extend(_audit(row, name, family) for row, name, family in rows)
            # Memory has its own receipts, with a separate numbering space. Keep the
            # leading zero in the command so a memory ID cannot select a control audit.
            if domain in {"", "memory", "preference"} and (not number or number.startswith("0")):
                memories = await reader.execute(memory.order_by(Mutation.id.desc()).limit(limit))
                for record, author, prior, current in memories:
                    fact = current or prior
                    if fact is None:
                        continue
                    label = "preference" if fact.kind == "preference" else "memory"
                    key = fact.memory_key if label == "preference" else str(fact.id)
                    before = (
                        prior.content if prior and record.applied_operation != "restore" else "无"
                    )
                    text = f"{key} {before} → {current.content if current else '无'}"
                    records.append(
                        Change(
                            f"0{record.id}",
                            record.created_at,
                            author,
                            label,
                            redact_sensitive_text(text.replace("\n", " ")),
                            record,
                        )
                    )
        return sorted(records, key=lambda item: item.at, reverse=True)[:limit]

    async def changes(self, caller: Caller, action: str, argument: str) -> str:
        args = argument.split()
        page = page_number(args.pop()) if args and args[-1].isdecimal() else 1
        if len(args) > 1:
            raise UsageProblem()
        domain = args[0] if args else ""
        records = await self.recent(caller, page * PAGE + 1, domain)
        lines = [item.line(self.zone) for item in records[(page - 1) * PAGE : page * PAGE]]
        if len(records) > page * PAGE:
            lines.append(f"下一页：{caller.prefix}changes {domain} {page + 1}")
        return "\n".join(lines) or "没有找到修改记录。"

    async def _original(self, caller: Caller, number: str) -> tuple[str, str]:
        actor = caller.actor
        async with self.db.read_session() as reader:
            # A replay cannot choose the new most recent change, including its own undo.
            key = (await chat_request_id(reader, actor)).text
            old = await reader.scalar(
                select(Receipt).where(
                    Receipt.principal_id == caller.person.principal_id.text,
                    Receipt.request_id == key,
                )
            )
            if old:
                if old.status != "succeeded":
                    raise CommandRefused("not_done", f"原请求状态为 {old.status}，没有重复执行。")
                state = json.loads(old.effective_state_json or "{}").get("change", {})
                if "before" not in state and "from" not in state:
                    return number, "原请求已有成功回执，没有重复执行。"
                key = state.get("key", state.get("what", old.result_resource_id))
                before = _value(state.get("before", state.get("from")))
                after = _value(state.get("after", state.get("to")))
                return number, f"已撤回 {key}：{before} → {after}。没有重复执行。"
            prior = await reader.scalar(
                select(Audit).where(
                    Audit.actor_principal_id == caller.person.principal_id.text,
                    Audit.control_request_id == key,
                    Audit.capability == "automation",
                )
            )
            if prior:
                return (
                    number,
                    f"原定时任务 {prior.target_id} 的 {prior.operation} 有回执，没有重复执行。",
                )
            if previous := await _previous_effect(reader, caller, key):
                return number, previous
            if number and number.isdecimal() and not number.startswith("0"):
                raw = await reader.get(Audit, int(number))
                if raw is not None and raw.capability == "runtime_config":
                    control = await reader.scalar(
                        select(Audit.id).where(
                            Audit.operation == CommandOperation.CONFIG_MUTATE,
                            Audit.success.is_(True),
                            func.json_extract(Audit.after_json, "$.change.change_id") == raw.id,
                        )
                    )
                    if control:
                        number = str(control)
        return number, ""

    async def _undo_route(self, caller: Caller, row: Audit, state: dict[str, Any]) -> str:
        if not caller.superuser:
            raise others_refused()
        before = state["change"]["before"]

        async def revision() -> int:
            return int(state["revision"])

        operations = self.commands.operations
        command = await operations.executor.prepare_chat_command(
            caller.person,
            caller.actor,
            payload={"action": "rollback", "change_id": row.id},
            revision=revision,
        )
        restored = await operations.model.set_chat_route(
            caller.person,
            command,
            ChatRoute(before["profile"], tuple(before["fallbacks"])),
            check=(),
            tools=self.commands.models._tools,
        )
        return self.commands.models._changed(caller, restored, ())

    async def _profile_inverse(self, caller: Caller, row: Audit, state: dict[str, Any]) -> str:
        audience = state["audience"]
        profile = await ProfileStore(self.db).load(row.target_id, audience)
        if not profile or (profile.current_version, profile.locked) != (
            state["version"],
            state["locked"],
        ):
            raise CommandRefused("version_conflict", "画像已经更新，没有覆盖。")
        scope = "" if row.target_id == caller.actor.person_id else f"user {row.target_id} "
        suffix = f"{scope}{audience}"
        if state["previous"] != state["version"]:
            restore = f"memory profile rollback {suffix} {state['previous']}"
            if not state["was_locked"]:
                raise CommandRefused(
                    "not_reversible",
                    "回滚会锁定画像，不能一步恢复原来的解锁状态。请私聊依次执行 "
                    f"{caller.prefix}{restore} 和 {caller.prefix}memory profile unlock {suffix}。",
                )
            return restore
        if state["was_locked"] == state["locked"]:
            raise CommandRefused("not_reversible", "画像版本和锁定状态没有改变，无需撤回。")
        action = "lock" if state["was_locked"] else "unlock"
        return f"memory profile {action} {suffix}"

    async def _identity_inverse(self, caller: Caller, row: Audit, state: dict[str, Any]) -> str:
        before = json.loads(row.before_json)
        if row.operation == CommandOperation.PERSON_DISABLE:
            if not before.get("enabled") or state.get("enabled") is not False:
                raise CommandRefused("not_reversible", "没有从启用转为停用的记录，不能撤回。")
            person = await self.commands.queries.person(caller.person, row.target_id)
            if person["id"] != row.target_id or person["revision"] != state.get("revision"):
                raise CommandRefused("version_conflict", "人物归属或状态已变化，没有覆盖。")
            return f"person enable {row.target_id}"
        if not _new_binding(before, state):
            raise CommandRefused("not_reversible", "没有新增绑定的记录，不能解除已有绑定。")
        binding = await self.commands.queries.binding(caller.person, row.target_id)
        if binding["current_person_id"] != state.get("person_id") or binding[
            "revision"
        ] != state.get("revision"):
            raise CommandRefused("version_conflict", "账号归属或状态已变化，没有覆盖。")
        return f"binding unbind {row.target_id}"

    async def _inverse(self, caller: Caller, row: Audit, state: dict[str, Any]) -> str:
        if row.operation == "memory.profile" and _PROFILE_FIELDS <= state.keys():
            return await self._profile_inverse(caller, row, state)
        if row.operation == "client.proactive_route":
            previous = (state.get("change") or {}).get("from")
            if not previous or previous == state.get("binding_id"):
                raise CommandRefused("not_reversible", "没有可恢复的原联系账号，不能撤回。")
            async with self.db.read_session() as reader:
                route = await route_view(reader, row.target_id)
            if route["revision"] != state.get("revision"):
                raise CommandRefused("version_conflict", "主动联系账号已更新，没有覆盖。")
            return f"route set {previous} {row.target_id}"
        if row.operation in {CommandOperation.PERSON_DISABLE, CommandOperation.BINDING_ATTACH}:
            return await self._identity_inverse(caller, row, state)
        if row.operation == CommandOperation.DREAM_OPERATION:
            run = await DreamRepository(self.db).get_run(row.target_id.removeprefix("dream:"))
            if not run or state_revision(run.updated_at) != state.get("revision"):
                raise CommandRefused("version_conflict", "这项整理任务的状态已经变化。")
        if row.operation in {CommandOperation.DREAM_OPERATION, CommandOperation.SKILL_MUTATE}:
            return str((state.get("change") or {}).get("undo") or "")
        if row.capability == "automation" and row.operation in {"pause", "resume"}:
            action = {
                ("pause", "active", "paused"): "resume",
                ("resume", "paused", "active"): "pause",
            }.get((row.operation, json.loads(row.before_json), state.get("status", "")))
            return f"automation {action} {row.target_id}" if action else ""
        return ""

    async def _undo_control(self, caller: Caller, row: Audit) -> str:
        state = json.loads(row.after_json)
        change = state.get("change") or {} if isinstance(state, dict) else {}
        if row.operation == CommandOperation.CONFIG_MUTATE and "change_id" in change:
            return str(
                await self.commands.answer(
                    f"config rollback {state['change']['change_id']}", caller
                )
            )
        if row.operation == CommandOperation.MODEL_PROFILE:
            if not caller.superuser:
                raise others_refused()
            return render_result(await self.commands.models.undo_profile(caller, row.id, state))
        if row.operation == CommandOperation.MODEL_ROUTE and "before" in change:
            return await self._undo_route(caller, row, state)
        reverse = await self._inverse(caller, row, state) if isinstance(state, dict) else ""
        if not reverse:
            reason = {
                CommandOperation.PERSON_CREATE: "删除人物需本人另行确认",
                CommandOperation.PERSON_SUPERUSER: "管理员授权需另行确认，不能按现状推断原资格",
                "identity.person.merge": "人物已经合并，历史归属不能拆分",
                "identity.person.forget": "人物资料已经删除",
                "identity.binding.transfer": "转回账号需要重新确认归属",
                CommandOperation.PRESENCE_TRANSFER: "转移前的机器人账号归属已结束",
                "client.revoke": "已撤销的设备需要重新配对",
            }.get(row.operation, "原回执没有可恢复的原值或反向操作")
            raise CommandRefused("not_reversible", f"第 {row.id} 项{reason}，不能撤回。")
        # Skills, task pauses and profile locks may change without a new content version.
        if (
            row.operation in {CommandOperation.SKILL_MUTATE, "memory.profile"}
            or row.capability == "automation"
        ):
            await self._check_history(row, state)
        return render_result(await self.commands.answer(reverse, caller))

    async def _check_history(self, row: Audit, state: dict[str, Any]) -> None:
        query = select(Audit.id).where(
            Audit.target_type == row.target_type,
            Audit.target_id == row.target_id,
            Audit.success.is_(True),
            Audit.id > row.id,
            func.json_extract(Audit.after_json, "$.changed").is_not(False),
        )
        if row.operation == "memory.profile":
            query = query.where(
                Audit.operation == row.operation,
                func.json_extract(Audit.after_json, "$.audience") == state["audience"],
            )
        async with self.db.read_session() as reader:
            newer = await reader.scalar(query.limit(1))
        if newer:
            raise CommandRefused("version_conflict", "这项后来又改过，没有覆盖。")

    async def _undo_grant(self, caller: Caller, item: Change, grant: AgentGrant | FileGrant) -> str:
        if item.number[1] == "+":
            if grant.revoked_at:
                raise CommandRefused("version_conflict", "这份授权已收回。")
            line = f"{item.domain} revoke {grant.id}"
        else:
            assert grant.revoked_at is not None
            if isinstance(grant, AgentGrant):
                resource = grant.instance_id
                target = AgentGrant.instance_id == resource
            else:
                resource = grant.device_id
                target = (FileGrant.device_id == resource) & (FileGrant.access == grant.access)
            table = type(grant)
            async with self.db.read_session() as reader:
                newer = await reader.scalar(
                    select(table.id)
                    .where(
                        target,
                        table.grantee_person_id == grant.grantee_person_id,
                        table.created_at > grant.revoked_at,
                    )
                    .limit(1)
                )
            if newer:
                raise CommandRefused("version_conflict", "这项后来已有新的授权，没有重复授权。")
            line = f"{item.domain} grant {resource} {grant.grantee_person_id} {grant.label}"
        result = await self.commands.answer(line, caller)
        return f"{grant.label} · {result['state']}，原授权的使用记录保留。"

    async def _preference_line(
        self, row: Mutation, target: Fact, prior: Fact | None, other: str
    ) -> str:
        if row.applied_operation == "invalidate":
            async with self.db.read_session() as reader:
                replacement = await reader.scalar(
                    select(Fact.id)
                    .where(
                        Fact.canonical_subject_person_id == target.canonical_subject_person_id,
                        Fact.kind == target.kind,
                        Fact.memory_key == target.memory_key,
                        Fact.status == "active",
                    )
                    .limit(1)
                )
            if replacement:
                raise CommandRefused("version_conflict", "这项偏好已有新值，没有覆盖。")
        if prior and row.applied_operation in {"invalidate", "correct"}:
            return f"preference set {other}{target.memory_key} {prior.content}"
        else:
            return f"preference delete {other}{target.memory_key}"

    async def _undo_memory(self, caller: Caller, row: Mutation) -> str:
        fact_id = row.new_fact_id or row.old_fact_id
        if not fact_id or row.applied_operation not in {
            "create",
            "invalidate",
            "restore",
            "correct",
        }:
            raise CommandRefused("not_reversible", "这条记忆没有可用的原始回滚。")
        async with self.db.read_session() as reader:
            target = await reader.get(Fact, fact_id)
            prior = await reader.get(Fact, row.old_fact_id) if row.old_fact_id else None
            newer = await reader.scalar(
                select(Mutation.id)
                .where(
                    Mutation.id > row.id,
                    (Mutation.old_fact_id == fact_id) | (Mutation.new_fact_id == fact_id),
                    Mutation.outcome.in_(("committed", "committed_as_contested")),
                )
                .limit(1)
            )
        expected = "invalidated" if row.applied_operation == "invalidate" else "active"
        if not target or target.status != expected or newer:
            raise CommandRefused("version_conflict", "记忆已被修改，没有覆盖。")
        subject = target.canonical_subject_person_id
        other = f"user {subject} " if subject and subject != caller.actor.person_id else ""
        if target.kind == "preference":
            line = await self._preference_line(row, target, prior, other)
        elif row.applied_operation == "correct" and prior:
            if caller.actor.space_id:
                raise CommandRefused("private_chat_required", "恢复旧内容只在私聊里操作。")
            line = f"memory correct {target.id} {prior.content}"
        elif row.applied_operation == "invalidate":
            line = f"memory restore {target.id}"
        else:
            line = f"memory delete {other}{target.id}"
        return str(await self.commands.answer(line, caller))

    async def undo(self, caller: Caller, action: str, number: str) -> str:
        if number and not re.fullmatch(r"[ac][+-][\da-f-]{36}", number):
            if not number.isdecimal() or len(number) > 19 or int(number) >= 2**63:
                raise UsageProblem()
        number, replay = await self._original(caller, number)
        if replay:
            return replay
        choices = await self.recent(caller, 1, number=number, own=not number)
        if not choices:
            if number and not caller.superuser:
                raise others_refused()
            raise CommandRefused("not_found", "没有找到可撤回的修改。")
        selected = choices[0]
        row = selected.source
        if isinstance(row, Audit):
            return await self._undo_control(caller, row)
        if isinstance(row, Mutation):
            return await self._undo_memory(caller, row)
        return await self._undo_grant(caller, selected, row)
