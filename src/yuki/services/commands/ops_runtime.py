"""Commands over the running scheduler, external agents and environment Manager."""

from __future__ import annotations

import json
from datetime import datetime, tzinfo
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from yuki.admin.audit import add_audit_event
from yuki.admin.models import ControlAuditRef
from yuki.automation.models import AutomationStatus
from yuki.client_api.updates import ManagedUpdates
from yuki.client_api.works import work_access
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.domain.tool_actor import ToolActor
from yuki.external_agents.sharing import AgentShares
from yuki.external_agents.transport import DeviceOffline
from yuki.identity.authority import person_is_superuser
from yuki.persistence.models import AdminOperationEventModel as Audit
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.subagent_schema import children
from yuki.runtime.work_management import WorkManagementError, manage_work
from yuki.runtime.work_query_schema import OPEN_WORK
from yuki.runtime.work_schema_v1 import work
from yuki.services.commands.confirmation import stable_call_id
from yuki.services.commands.family import CommandRefused, UsageProblem
from yuki.services.commands.ops_facts import latest_release, page_number
from yuki.services.commands.results import PAGE, Caller, others_refused
from yuki.tool_results.redaction import redact_sensitive_text
from yuki.workspace.store import WorkspaceError

if TYPE_CHECKING:
    from yuki.container import ApplicationContainer


def request_id(caller: Caller) -> str:
    actor = caller.actor
    return actor.call_id or stable_call_id("admin", actor.trigger_event_id)


def schedule_actor(caller: Caller) -> ToolActor:
    actor = caller.actor
    return ToolActor(
        user_id=actor.user_id,
        bot_user_id=actor.bot_user_id,
        group_id=actor.current_group_id,
        platform=actor.platform,
        space_id=actor.space_id,
        event_id=actor.trigger_event_id,
        person_id=actor.person_id,
        conversation_id=actor.canonical_conversation_id,
        presence_id=actor.ingress_presence_id,
        origin=TurnOrigin.USER_MESSAGE
        if actor.trigger_event_id
        else TurnOrigin.SCHEDULED_AUTOMATION,
        instruction="",
        execution_id=actor.call_id or "",
    )


def manager_result(result: dict[str, Any]) -> dict[str, Any]:
    if result.get("uncertain"):
        raise CommandRefused(
            "operation_unconfirmed", "环境未返回执行回执，先查看状态，不要重复发起。"
        )
    if result.get("error"):
        raise CommandRefused(str(result["error"]), "环境没有完成请求，请用 environment 查看状态。")
    return result


def _limit_window(item: dict[str, int], zone: tzinfo) -> str:
    duration = ""
    if minutes := item.get("windowDurationMins"):
        hours, rest = divmod(minutes, 60)
        days, part = divmod(hours, 24)
        duration = f" {minutes} 分钟" if rest else f" {hours} 小时" if part else f" {days} 天"
    # Codex rounds usage to integer percent. A reported limit has its own field.
    used = item.get("usedPercent")
    remaining = f"{100 - used}%" if used is not None and 0 <= used <= 100 else "未知"
    reset = "未知"
    if "resetsAt" in item:
        try:
            reset = datetime.fromtimestamp(item["resetsAt"], zone).isoformat()
        except (ValueError, OverflowError, OSError):
            pass  # Unix i64 outside the platform's date range.
    return f"{duration} · 剩余 {remaining} · 重置 {reset}"


def _limit_report(instance: str, result: dict[str, Any], zone: tzinfo) -> str:
    fetched = datetime.fromtimestamp(result["fetched_at"], zone)
    lines = [f"Codex 实例 {instance} · 获取于 {fetched.isoformat(timespec='seconds')}"]
    lines.append(
        "仅反映本机 Codex，百分比取整。"
        "Yuki 的订阅用量见 /ai admin model plan 的本地统计和官方链接。"
    )
    if (allowed := result.get("ordinary_allowed")) is not None:
        lines.append("普通用量可用" if allowed else "普通用量不可用")
    for bucket, facts in (result["buckets"] or {"Codex": {}}).items():
        if reached := facts.get("reached"):
            lines.append(f"{bucket} · 服务端报告已达限制（{reached}）")
        for field, title in (("primary", "主窗口"), ("secondary", "次窗口")):
            if field in facts:
                lines.append(f"{bucket} · {title}{_limit_window(facts[field], zone)}")
        if not facts:
            lines.append(f"{bucket} 未提供额度窗口，余量未知。")
    return "\n".join(lines)


def audit_ref(caller: Caller) -> ControlAuditRef:
    return ControlAuditRef(
        user_id=caller.actor.user_id,
        principal_kind="person",
        principal_id=caller.person.principal_id.text,
        control_request_id=request_id(caller),
        conversation_key=caller.actor.conversation_key,
        trigger_event_id=caller.actor.trigger_event_id,
    )


class RuntimeCommands:
    def __init__(self, app: ApplicationContainer) -> None:
        self.app = app

    async def update(self, caller: Caller, action: str, argument: str) -> str | dict[str, object]:
        if action in {"", "inventory"} and argument:
            raise UsageProblem()
        if not action:
            return await latest_release()
        updates = ManagedUpdates(self.app.database)
        person_id = caller.person.principal_id.text
        if action == "inventory":
            targets = await updates.inventory(person_id)
            return {
                "targets": targets,
                "message": (
                    "按安装端最近的报告列出。只提交选中的项目，完成情况看 update status。"
                    if targets
                    else "还没有安装端为你提供更新。请在管理这套安装的桌面端开启私聊更新。"
                ),
            }
        if action == "status":
            return {"operations": await updates.status(person_id, argument or None)}
        if not argument:
            raise UsageProblem("先用 update inventory 查看本人可更新的项目。")
        result = await updates.apply(
            person_id, request_id(caller), argument.split(), audit=audit_ref(caller)
        )
        return {
            "operations": result,
            "message": "用 update status 查原请求。等待中或结果未知时不重复安装。",
        }

    async def _tasks(self, caller: Caller, action: str, argument: str) -> str:
        words = argument.split()
        page = page_number(words.pop()) if words and words[-1].isdecimal() else 1
        name = f"{caller.prefix}automation {action}"
        person = caller.person.principal_id.text
        offset = PAGE * (page - 1)
        if words:
            if words != ["all"] or action != "list":
                raise UsageProblem()
            if not caller.superuser:
                raise others_refused()
            name += " all"
            entries = await self.app.automation_repository.list_directory(
                statuses=(AutomationStatus.ACTIVE, AutomationStatus.PAUSED),
                limit=PAGE + 1,
                offset=offset,
            )
            records = [entry.record for entry in entries]
        else:
            repository = self.app.automation_repository
            read = (
                repository.list_current_for_creator
                if action == "list"
                else repository.list_terminal_for_creator
            )
            records = list(await read(person, limit=PAGE + 1, offset=offset))
        lines = [
            f"{r.id} {r.name} · {r.status.value} · 下次 {r.next_run_at or '无'}"
            for r in records[:PAGE]
        ]
        if len(records) > PAGE:
            lines.append(f"下一页：{name} {page + 1}")
        return "\n".join(lines) or "没有定时任务。"

    async def automation(self, caller: Caller, action: str, argument: str) -> str:
        if action in {"list", "completed"}:
            return await self._tasks(caller, action, argument)
        parts = argument.split()
        if (
            not parts
            or len(parts) > (2 if action == "history" else 1)
            or not parts[0].isdecimal()
            or int(parts[0]) >= 2**63
        ):
            raise UsageProblem()
        number = int(parts[0])
        service = self.app.automation
        actor = schedule_actor(caller)
        if action == "show":
            task = await service.require_manageable(number, actor)
            definition = {
                "编号": task.id,
                "名称": task.name,
                "状态": task.status.value,
                "时区": task.timezone,
                "时间": task.schedule.model_dump(mode="json"),
                "定义": task.script,
            }
            return redact_sensitive_text(json.dumps(definition, ensure_ascii=False, default=str))
        if action == "history":
            page = page_number(parts[1]) if len(parts) == 2 else 1
            _, runs = await service.history(
                number, actor=actor, limit=PAGE + 1, offset=(page - 1) * PAGE
            )
            lines = [
                f"{run.id} {run.actual_started_at} · {run.status.value}"
                f" · 发出 {run.messages_sent} 条"
                for run in runs[:PAGE]
            ]
            if len(runs) > PAGE:
                lines.append(f"下一页：{caller.prefix}automation history {number} {page + 1}")
            return "\n".join(lines) or "没有执行记录。"
        changed = await service.transition_status(
            number,
            "run_now" if action == "run" else action,
            actor=actor,
            conversation_key=caller.actor.conversation_key,
            request_id=request_id(caller),
        )
        if not changed:
            raise CommandRefused("state_mismatch", "当前状态不允许这次修改，没有改动。")
        label = {
            "pause": "已暂停，可用 resume 恢复",
            "resume": "已恢复，可用 pause 暂停",
            "cancel": "已取消，不能撤回",
            "run": "已排入立即执行队列，可用 history 查看结果",
        }[action]
        return f"定时任务 {number} {label}。"

    async def agent(self, caller: Caller, action: str, argument: str) -> str:
        person = caller.person.principal_id.text
        service = self.app.external_agents
        if action == "limits":
            return await self._limits(caller, argument)
        own = await service.catalog(person)
        shared = await AgentShares(service).catalog(person)
        lines = []
        names = {item["id"]: item["label"] for item in own["devices"]}
        for row in [*own["devices"], *own["instances"], *shared]:
            name = row.get("shared_name") or row.get("label") or row.get("local_id")
            device = names.get(row.get("device_id"))
            label = " · ".join(
                str(s) for s in (device, name, row.get("driver"), row.get("provider")) if s
            )
            if argument and argument.casefold() not in label.casefold():
                continue
            online = "在线" if row["online"] else "离线"
            info = row.get("device_capabilities", {})
            if row.get("id") in names:
                extra = f"系统 {info.get('platform', '未知')}，连接器 {info.get('version', '未知')}"
            else:
                extra = "模型 " + ("、".join(row.get("models", ())) or "未报告")
                if device is not None:
                    extra += f" · 实例 {row['id']}"
            lines.append(f"{label} · {online} · {extra}")
        return "\n".join(lines) or "没有找到自己的电脑或获授权的 Agent。"

    async def _limits(self, caller: Caller, argument: str) -> str:
        if len(argument.split()) != 1:
            raise UsageProblem("先用 agent 查看自己的实例编号。")
        try:
            result = await self.app.external_agents.rate_limits(
                argument, caller.person.principal_id.text, request_id(caller)
            )
        except DeviceOffline as exc:
            raise CommandRefused("device_offline", "电脑离线或实例不可用，未查到额度。") from exc
        except ValueError as exc:
            raise CommandRefused("not_found", "没有找到本人的这个实例。") from exc
        if result.get("error") == "not_declared":
            raise CommandRefused("not_declared", "实例未声明额度查询。使用 Codex 请先更新连接器。")
        if result.get("error") == "unsupported":
            raise CommandRefused("unsupported", "当前 Codex 或所选连接不支持额度查询。")
        if result.get("error") == "refused":
            raise CommandRefused("refused", "Codex 拒绝额度查询，请核对本机 ChatGPT 登录和配置。")
        if "buckets" not in result:
            raise CommandRefused("query_failed", "额度查询失败，请检查本机登录和连接。")
        return _limit_report(argument, result, self.app.management_facts.zone)

    async def delegation(self, caller: Caller, action: str, argument: str) -> str:
        person = caller.person.principal_id.text
        query = (
            select(work.c.id, work.c.revision, work.c.state, work.c.goal)
            .select_from(work)
            .join(children, children.c.work_id == work.c.id)
            .join(
                CanonicalConversationModel, CanonicalConversationModel.id == work.c.conversation_id
            )
            .where(children.c.executor_json.is_not(None))
        )
        if action == "list":
            page = page_number(argument or "1")
            if not caller.superuser:
                query = query.where(work_access(person))
            async with self.app.database.read_session() as reader:
                rows = (
                    await reader.execute(
                        query.where(OPEN_WORK)
                        .order_by(work.c.updated.desc(), work.c.id)
                        .offset((page - 1) * PAGE)
                        .limit(PAGE + 1)
                    )
                ).all()
            lines = [
                f"{row.id} {row.state} {redact_sensitive_text(row.goal)}" for row in rows[:PAGE]
            ]
            if len(rows) > PAGE:
                lines.append(f"下一页：{caller.prefix}delegation list {page + 1}")
            return "\n".join(lines) or "没有正在执行的委派。"
        if not argument:
            raise UsageProblem()
        key = request_id(caller)
        async with self.app.database.immediate_session() as writer:
            if not await person_is_superuser(writer, person):
                query = query.where(work_access(person))
            row = (await writer.execute(query.where(work.c.id == argument))).first()
            if not row:
                raise CommandRefused("not_found", "没有找到你能停止的委派。")
            previous = await writer.scalar(
                select(Audit.id).where(
                    Audit.control_request_id == key,
                    Audit.actor_principal_id == person,
                    Audit.capability == "delegation",
                    Audit.target_id == argument,
                )
            )
            if not previous:
                try:
                    _, state = await manage_work(
                        writer, argument, row.revision, "cancel", reason="person_cancelled"
                    )
                except WorkManagementError as exc:
                    raise CommandRefused(exc.code, "当前状态无法停止。") from exc
                await add_audit_event(
                    writer,
                    actor=audit_ref(caller),
                    capability="delegation",
                    operation="stop",
                    target_type="delegation",
                    target_id=argument,
                    before=row.state,
                    after=state,
                    success=True,
                    error_category=None,
                    duration_seconds=0,
                )
        return f"委派 {argument} 已取消，电脑端是否停下以回执为准。已有改动保留。"

    async def _accepted(
        self, caller: Caller, domain: str, action: str, target: str, state: str
    ) -> None:
        """The Manager owns the outcome. Changes records just the acknowledged state."""
        ref = audit_ref(caller)
        async with self.app.database.immediate_session() as writer:
            existing = await writer.scalar(
                select(Audit.id).where(
                    Audit.control_request_id == ref.control_request_id,
                    Audit.actor_principal_id == ref.principal_id,
                    Audit.capability == domain,
                )
            )
            if not existing:
                await add_audit_event(
                    writer,
                    actor=ref,
                    capability=domain,
                    operation=action,
                    target_type=domain,
                    target_id=target,
                    before=None,
                    after=state,
                    success=True,
                    error_category=None,
                    duration_seconds=0,
                )

    async def _environment(self, caller: Caller) -> dict[str, Any]:
        return manager_result(
            await self.app.sandbox_client.execute(
                "environment_status", {}, request_id=request_id(caller)
            )
        )

    async def restore_impact(self, caller: Caller, action: str, argument: str) -> str:
        if not argument:
            raise UsageProblem()
        status = await self._environment(caller)
        if not any(
            s["id"] == argument and s.get("state", "ready") == "ready" for s in status["snapshots"]
        ):
            raise CommandRefused("not_found", "没有找到这份可还原的快照。")
        return f"还原到快照 {argument}，快照之后的文件改动会丢，正在运行的命令会中断。"

    async def environment(self, caller: Caller, action: str, argument: str) -> str:
        if action in {"snapshot", "restore"}:
            args = {
                "actor": {"person_id": caller.person.principal_id.text},
                "snapshot_id" if action == "restore" else "note": argument,
            }
            result = manager_result(
                await self.app.sandbox_client.execute(
                    f"environment_{action}", args, request_id=request_id(caller)
                )
            )
            item = result[action]
            target = item["snapshot_id"] if action == "restore" else item["id"]
            if item["state"] == "failed":
                raise CommandRefused(
                    "not_done", f"环境操作未完成，请用 environment 查看 {target} 的状态。"
                )
            await self._accepted(caller, "environment", action, target, item["state"])
            label = "还原" if action == "restore" else "快照"
            return f"{label} {target} · {item['state']}，用 environment 查看进度。"
        if argument:
            raise UsageProblem()
        status = await self._environment(caller)
        if action == "snapshots":
            return (
                "\n".join(f"{s['id']} · {s.get('state', '未知')}" for s in status["snapshots"])
                or "没有快照。"
            )
        limits = status.get("limits", {})
        last = status.get("last_restore")
        restore = f"{last['snapshot_id']} {last['state']}" if last else "无"
        return (
            f"环境{'可用' if status['ready'] else '未就绪'}，"
            f"运行中 {len(status.get('active_runs', []))} 条命令。"
            f"限额 CPU {limits.get('cpus', '未知')}，内存 {limits.get('memory_mib', '未知')} MiB。"
            f"上次还原 {restore}。"
        )

    async def sticker(self, caller: Caller, action: str, argument: str) -> str:
        if action == "rebuild":
            try:
                result = manager_result(
                    await self.app.emoji_library.rebuild(platform=argument or None)
                )
            except WorkspaceError as exc:
                raise CommandRefused("unavailable", "表情索引重建失败，请检查运行环境。") from exc
            await self._accepted(
                caller,
                "sticker",
                action,
                argument or "全部平台",
                f"{result['assets']} 个表情，{result['errors']} 个错误",
            )
            return (
                f"表情索引重建：{result['files']} 个文件，"
                f"{result['assets']} 个表情，{result['errors']} 个错误。"
            )
        if argument:
            raise UsageProblem()
        status = manager_result(
            await self.app.sandbox_client.execute(
                "sticker_index", {"command": "status"}, request_id=request_id(caller)
            )
        )
        return (
            "\n".join(
                f"{s['platform']} · {s['count']} 个表情 · "
                f"索引{'已建立' if s['ready'] else '未建立'}"
                for s in status["platforms"]
            )
            or "没有表情。"
        )
