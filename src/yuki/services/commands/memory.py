"""Memory chat parsing and presentation; the Memory services own operations."""

from __future__ import annotations

import json
from datetime import date

from yuki.admin.models import AdminActor
from yuki.domain.identity import PersonId
from yuki.memory.self_reflection.reporting import format_report
from yuki.services.admin.memory_admin import MemoryAdminService
from yuki.services.commands.catalog import MEMORY, CommandRefused, UsageProblem, parse, usage
from yuki.services.commands.memory_profiles import profile_command
from yuki.services.commands.results import PAGE, others_refused


class MemoryCommands:
    def __init__(self, memory_admin: MemoryAdminService) -> None:
        self._memory_admin = memory_admin

    async def memory(self, *, actor: AdminActor, argument: str, admin: bool = False) -> str:
        """The person's own ``/ai memory``; a refusal is ordinary reply text here."""
        try:
            parsed = parse(f"memory {argument}")
            if not admin and parsed.command.who != "self":
                return f"该操作使用 /ai admin memory {parsed.command.name}。"
            line = f"{parsed.command.name} {parsed.argument}"
            return await self.run(actor, line, admin=admin, prefix="/ai ")
        except UsageProblem as exc:
            return "\n".join(
                part for part in (exc.message, usage(MEMORY, parsed.command, prefix="/ai ")) if part
            )
        except CommandRefused as exc:
            return exc.message

    async def run(self, actor: AdminActor, line: str, *, admin: bool, prefix: str) -> str:
        """One command of the catalog's memory family; ``line`` starts with its name."""
        try:
            return await self._run(actor, line, admin, prefix)
        except PermissionError as exc:
            raise CommandRefused("permission_denied", str(exc)) from None
        except (RuntimeError, ValueError) as exc:
            raise CommandRefused("not_done", str(exc)) from None

    async def _content(self, actor: AdminActor, fact_id: int) -> str:
        """The text before a change; in a group only its number is repeated."""
        fact = await self._memory_admin.show_fact(actor, fact_id)
        return "" if fact is None or actor.space_id is not None else fact.content

    async def _run(  # noqa: C901, PLR0912
        self, actor: AdminActor, argument: str, admin: bool, prefix: str
    ) -> str:
        if argument.startswith(("profile ", "resident ", "episodes ")):
            if actor.space_id is not None:
                raise CommandRefused("private_chat_required", "画像和记忆只在私聊里返回。")
            layer, action, *parts = argument.split()
            target, options = scoped_target(parts, actor.person_id, admin)
            return await profile_command(
                self._memory_admin, actor, layer, action, target, options, prefix
            )
        special = await self._memory_diagnostics(actor, argument, prefix)
        if special is not None:
            return special
        parsed = self._parse_scoped_operation(
            argument,
            actor.person_id,
            admin,
        )
        operation, target, rest = parsed
        if operation == "list":
            return await self._list(actor, target, rest, admin=admin, prefix=prefix)
        if operation == "add":
            content = " ".join(rest).strip()
            if not content:
                raise UsageProblem()
            row = await self._memory_admin.add_memory(
                actor, target, content, target_person_id=target
            )
            return f"已添加人物记忆 {row.id}，已立即生效。撤回：{prefix}memory delete {row.id}"
        if operation == "update":
            if len(rest) < 2 or not rest[0].isdigit():
                raise UsageProblem()
            old, new = await self._content(actor, int(rest[0])), " ".join(rest[1:])
            updated = await self._memory_admin.update_memory(
                actor,
                target,
                int(rest[0]),
                new,
                target_person_id=target,
            )
            if not updated:
                raise CommandRefused("not_found", "没有找到可修改的记忆。")
            moved = f"：{old} → {new}" if old else ""
            return (
                f"记忆已更新{moved}，已立即生效。"
                f"撤回：用 {prefix}memory list 找到新编号，再改回原文。"
            )
        if operation == "delete":
            if len(rest) != 1 or not rest[0].isdigit():
                raise UsageProblem()
            deleted = await self._memory_admin.delete_memory(
                actor,
                target,
                int(rest[0]),
                target_person_id=target,
            )
            if not deleted:
                raise CommandRefused("not_found", "没有找到该记忆。")
            return f"记忆已删除，已立即生效。撤回：{prefix}memory restore {rest[0]}"
        if operation == "evidence":
            if len(rest) != 1 or not rest[0].isdigit():
                raise UsageProblem()
            evidence_rows = await self._memory_admin.list_evidence(
                actor, target, int(rest[0]), target_person_id=target
            )
            if not evidence_rows:
                raise CommandRefused("not_found", "没有找到该记忆的证据。")
            return "\n".join(
                f"事件 {row.event_id} [{row.relation}] {row.excerpt}" for row in evidence_rows
            )
        raise UsageProblem()

    async def _list(
        self, actor: AdminActor, target: str, parts: list[str], *, admin: bool, prefix: str
    ) -> str:
        if actor.space_id is not None:
            raise CommandRefused("private_chat_required", "记忆只在私聊里返回。")
        everyone = parts[:1] == ["all"]
        if everyone and not admin:
            raise others_refused()
        if everyone:
            parts = parts[1:]
        before = None
        if len(parts) >= 2 and parts[-2] == "before" and parts[-1].isdigit():
            before = int(parts[-1])
            parts = parts[:-2]
        if len(parts) > 1:
            raise UsageProblem()
        try:
            day = date.fromisoformat(parts[0]) if parts else None
        except ValueError:
            raise UsageProblem("日期写成 YYYY-MM-DD。") from None
        rows = await self._memory_admin.written_page(
            actor, None if everyone else target, day=day, before=before, limit=PAGE + 1
        )
        if not rows:
            return "没有找到符合条件的记忆。"
        kinds = {"episode": "经历", "preference": "偏好", "fact": "事实"}
        sources = {"automatic": "自己记下", "explicit": "按要求记下", "rebuild": "重建"}
        lines = []
        for fact, at, reason, person, space in rows[:PAGE]:
            origin = (
                "Dream"
                if reason and reason.startswith("memory_dream")
                else sources[fact.source_type]
            )
            subject = (
                "、".join(
                    filter(
                        None,
                        (
                            person or fact.canonical_subject_person_id,
                            space or fact.canonical_subject_space_id,
                        ),
                    )
                )
                or "SELF"
            )
            when = f"{at:%Y-%m-%d %H:%M}" if at else "写入时间未知"
            lines.append(
                f"{fact.id}. {when} [{kinds[fact.kind]}] {subject} · {origin}：{fact.content}"
            )
        if len(rows) > PAGE:
            scope = " all" if everyone else (f" user {target}" if target != actor.person_id else "")
            stamp = f" {day}" if day else ""
            lines.append(f"下一页：{prefix}memory list{scope}{stamp} before {rows[PAGE - 1][0].id}")
        return "\n".join(lines)

    async def _memory_diagnostics(  # noqa: C901, PLR0912
        self, actor: AdminActor, argument: str, prefix: str
    ) -> str | None:
        parts = argument.split()
        diagnostic_operations = {
            "search",
            "index",
            "embedding",
            "show",
            "explain",
            "history",
            "conflicts",
            "correct",
            "invalidate",
            "restore",
            "merge",
            "resolve",
            "maintenance",
            "self-reflection",
            "dream",
            "doctor",
        }
        if not parts or parts[0].casefold() not in diagnostic_operations:
            return None
        operation = parts.pop(0).casefold()
        if operation == "dream":
            return await self._memory_dream_command(actor, parts)
        if operation == "self-reflection":
            if parts == ["run"]:
                return format_report(await self._memory_admin.self_reflection_run(actor))
            if len(parts) == 2 and parts[0] == "retry" and parts[1].isdigit():
                resumed = await self._memory_admin.self_reflection_retry(actor, int(parts[1]))
                return (
                    "原批次已恢复等待，保留预算和回执。实际领取时间待定。"
                    if resumed
                    else "没有可重试的失败批次。"
                )
            if parts and parts[0] == "status" and len(parts) <= 3:
                page = int(parts[2]) if len(parts) > 2 else 1
                if page < 1:
                    raise ValueError("页码必须大于零")
                reflection_status = await self._memory_admin.self_reflection_status(
                    actor, parts[1] if len(parts) > 1 else None, page=page
                )
                return (
                    format_report(reflection_status, page=page)
                    if reflection_status
                    else "没有找到 Self Reflection 运行记录。"
                )
            raise UsageProblem()
        if operation in {"show", "explain", "history"}:
            if len(parts) != 1 or not parts[0].isdigit():
                raise UsageProblem()
            fact_id = int(parts[0])
            if operation == "show":
                fact = await self._memory_admin.show_fact(actor, fact_id)
                if fact is None:
                    raise CommandRefused("not_found", "没有找到该事实。")
                return (
                    f"#{fact.id} [{fact.status.value}/{fact.conflict_state.value}] "
                    f"{fact.content}\n作用域：{fact.scope_type.value}；"
                    f"来源：{fact.authority.value}；证据：{fact.evidence_count} 条"
                )
            if operation == "explain":
                explanation = await self._memory_admin.explain_fact(actor, fact_id)
                if explanation is None:
                    raise CommandRefused("not_found", "没有找到该事实。")
                return json.dumps(explanation, ensure_ascii=False, indent=2)
            history = await self._memory_admin.fact_history(actor, fact_id)
            if not history:
                return "该事实暂无状态历史。"
            return "\n".join(
                f"{row.created_at:%Y-%m-%d %H:%M} {row.action.value} [{row.reason_code}]"
                for row in history
            )
        if operation == "conflicts":
            target: str | None = None
            if parts:
                if len(parts) != 2 or parts[0].casefold() != "user":
                    raise UsageProblem()
                target = PersonId.parse(parts[1]).text
            rows = await self._memory_admin.list_conflicts(
                actor,
                target_user_id=target,
                person_id=target or actor.person_id,
            )
            return (
                "\n".join(
                    f"#{row.id} [{row.status.value}/{row.conflict_state.value}] {row.content}"
                    for row in rows
                )
                if rows
                else "当前没有未解决的记忆冲突。"
            )
        if operation == "correct":
            if len(parts) < 2 or not parts[0].isdigit():
                raise UsageProblem()
            old, new = await self._content(actor, int(parts[0])), " ".join(parts[1:])
            row = await self._memory_admin.correct_fact(actor, int(parts[0]), new)
            if row is None:
                raise CommandRefused("not_found", "没有找到可修正的事实。")
            moved = f"：{old} → {new}" if old else ""
            return (
                f"已创建修正事实 #{row.id}{moved}，已立即生效。"
                f"撤回：{prefix}memory correct {row.id} {old or '<原文>'}"
            )
        if operation == "invalidate":
            if not 1 <= len(parts) <= 2 or not parts[0].isdigit():
                raise UsageProblem()
            changed = await self._memory_admin.invalidate_fact(
                actor,
                int(parts[0]),
                parts[1] if len(parts) == 2 else None,
            )
            if not changed:
                raise CommandRefused("not_found", "事实不存在或已失效。")
            return f"事实已失效，历史和证据仍保留。撤回：{prefix}memory restore {parts[0]}"
        if operation == "restore":
            if len(parts) != 1 or not parts[0].isdigit():
                raise UsageProblem()
            row = await self._memory_admin.restore_fact(actor, int(parts[0]))
            if row is None:
                raise CommandRefused("not_found", "该事实不能恢复。")
            return f"事实已恢复，已立即生效。撤回：{prefix}memory invalidate {parts[0]}"
        if operation == "merge":
            if len(parts) != 2 or not all(item.isdigit() for item in parts):
                raise UsageProblem()
            row = await self._memory_admin.merge_facts(actor, int(parts[0]), int(parts[1]))
            if row is None:
                raise CommandRefused("not_found", "没有找到待合并事实。")
            return f"已合并到事实 #{row.id}。撤回：{prefix}memory restore {parts[0]}"
        if operation == "resolve":
            if len(parts) < 2 or not all(item.isdigit() for item in parts):
                raise UsageProblem()
            count = await self._memory_admin.resolve_conflicts(
                actor,
                int(parts[0]),
                tuple(int(item) for item in parts[1:]),
            )
            return (
                f"已解决冲突并失效 {count} 条争议事实。撤回：逐条 {prefix}memory restore <记忆 ID>"
            )
        if operation == "maintenance":
            if len(parts) != 1 or parts[0].casefold() not in {"status", "run"}:
                raise UsageProblem()
            if parts[0].casefold() == "run":
                count = await self._memory_admin.maintenance_run(actor)
                return f"记忆生命周期维护完成，更新 {count} 条事实。"
            running, health = await self._memory_admin.maintenance_status(actor)
            return (
                f"维护 Worker：{'运行中' if running else '未运行'}；"
                f"过期待处理 {health.expired_active_count}；"
            )
        if operation == "doctor":
            health = await self._memory_admin.consistency_health(actor)
            reflection = await self._memory_admin.self_reflection_health(actor)
            reflection_text = ""
            if reflection:
                backlog = reflection["backlog"]
                groups = "; ".join(
                    f"{name}={backlog[name]['events']}"
                    for name in (
                        "actionable",
                        "waiting_retry",
                        "isolated",
                        "recent_not_due",
                        "processing",
                    )
                )
                reflection_text = (
                    f"\nSelf Reflection：运行 {reflection['running']}；{groups}；"
                    f"今日请求 {backlog['calls_today']}/{backlog['daily_limit']}；"
                    f"最老可执行 {backlog['oldest_actionable_age_seconds']:.0f} 秒；"
                    f"流入/排出每小时 {backlog['ingress_events_per_hour']}/"
                    f"{backlog['drain_events_per_hour']}（None 表示观察不足）。"
                )
            return (
                f"Memory V2 一致性：{'正常' if health.healthy else '异常'}；"
                f"争议 facts {health.contested_fact_count}；"
                f"孤立关系 {health.orphan_relation_count}；"
                f"跨目标关系 {health.cross_target_relation_count}；"
                f"过期 active {health.expired_active_count}。{reflection_text}"
            )
        if operation == "search":
            if len(parts) < 3 or parts[0].casefold() not in {"person", "group"}:
                raise UsageProblem()
            scope = parts.pop(0).casefold()
            target = parts.pop(0)
            target = PersonId.parse(target).text
            query = " ".join(parts).strip()
            if not query:
                return "检索 query 不能为空。"
            result = (
                await self._memory_admin.search_person(actor, target, query, person_id=target)
                if scope == "person"
                else await self._memory_admin.search_group(actor, target, query, space_id=target)
            )
            if not result.hits:
                return "没有检索到相关记忆。"
            return "\n".join(
                f"{hit.fact.id}. [{hit.selection_reason}] {hit.fact.content}" for hit in result.hits
            )
        if operation == "embedding":
            if len(parts) != 1:
                raise UsageProblem()
            action = parts[0].casefold()
            if action == "status":
                embedding_health = await self._memory_admin.embedding_status(actor)
                profile = (
                    embedding_health.current_profile[:12]
                    if embedding_health.current_profile
                    else "无"
                )
                return (
                    f"Embedding 状态：启用 {embedding_health.enabled}，"
                    f"配置 {embedding_health.provider_configured}，"
                    f"Profile {profile}，覆盖 {embedding_health.ready_embedding_count}/"
                    f"{embedding_health.active_fact_count} "
                    f"({embedding_health.coverage_ratio:.1%})，"
                    f"等待 {embedding_health.pending_job_count}，"
                    f"处理中 {embedding_health.processing_job_count}，"
                    f"失败 {embedding_health.failed_job_count}，"
                    f"旧 Profile {embedding_health.old_profile_count}。"
                )
            if action == "doctor":
                dimensions = await self._memory_admin.embedding_doctor(actor)
                return f"Embedding Provider 检查通过：{dimensions} 维 dense vector。"
            if action == "retry":
                count = await self._memory_admin.embedding_retry(actor)
                return f"已重新激活 {count} 个失败任务。"
            if action == "rebuild":
                count = await self._memory_admin.embedding_rebuild(actor)
                return f"已为当前 Profile 重新排队 {count} 条 active facts。"
            count = await self._memory_admin.embedding_purge_old(actor)
            return f"已清理 {count} 个非当前 Embedding Profile。"
        if len(parts) != 1 or parts[0].casefold() not in {"status", "rebuild"}:
            raise UsageProblem()
        index_health = (
            await self._memory_admin.index_status(actor)
            if parts[0].casefold() == "status"
            else await self._memory_admin.rebuild_index(actor)
        )
        prefix = "记忆索引已重建" if parts[0].casefold() == "rebuild" else "记忆索引状态"
        return (
            f"{prefix}：事实 {index_health.fact_count}，索引 {index_health.indexed_row_count}，"
            f"缺失 {index_health.missing_row_count}，"
            f"孤儿 {index_health.orphan_row_count}。"
        )

    async def _memory_dream_command(self, actor: AdminActor, parts: list[str]) -> str:  # noqa: C901, PLR0912
        operation = parts.pop(0).casefold()
        if operation == "plan" and not parts:
            run = await self._memory_admin.dream_plan(actor)
            stats = run.statistics
            return (
                f"Dream 计划 {run.public_id}：正式记忆 {stats.eligible_facts}，"
                f"候选簇 {stats.candidate_clusters}，预计最多调用 "
                f"{stats.estimated_model_calls} 次；使用 start 启动。"
            )
        if operation == "list" and not parts:
            rows = await self._memory_admin.dream_list(actor)
            return (
                "\n".join(
                    f"{row.public_id} [{row.mode.value}/{row.status.value}] "
                    f"clusters={row.statistics.candidate_clusters} calls={row.model_calls}"
                    for row in rows
                )
                or "暂无 Dream 任务。"
            )
        if operation == "show" and len(parts) in {1, 2}:
            page = int(parts[1]) if len(parts) == 2 else 1
            page_result = await self._memory_admin.dream_show(actor, parts[0], page=page)
            lines = [
                f"cluster={row.id} [{row.status.value}] kind={row.kind} "
                f"facts={','.join(map(str, row.fact_ids))} calls={row.model_calls} "
                f"operations={row.operation_count} error={row.error_category or '-'}"
                for row in page_result.clusters
            ]
            lines.extend(
                f"operation={row.public_id} [{row.operation.value}/{row.status.value}] "
                f"cluster={row.cluster_id} sources={','.join(map(str, row.source_fact_ids))} "
                f"outputs={','.join(map(str, row.output_fact_ids)) or row.output_fact_id or '-'}"
                for row in page_result.operations
            )
            return "\n".join(lines) or "该页没有 Dream 簇。"
        if operation == "preview" and len(parts) == 2:
            public_id, raw_cluster_id = parts
            preview = await self._memory_admin.dream_preview(
                actor,
                public_id,
                cluster_id=int(raw_cluster_id),
            )
            lines = [
                f"Dream 只读预览 cluster={preview.cluster_id} "
                f"facts={','.join(map(str, preview.fact_ids))}",
                f"preview={preview.preview_public_id or '-'}; execution will reuse this proposal",
                f"正文 {preview.source_characters} → {preview.output_characters} 字符 "
                f"({preview.compression_ratio:.1%})；尚未写入数据库。",
            ]
            for index, action in enumerate(preview.actions, start=1):
                lines.append(
                    f"[{index}] {action.operation.value} sources={','.join(action.source_refs)}"
                )
                if action.content:
                    lines.append(action.content)
                for output_index, output in enumerate(action.outputs, start=1):
                    lines.append(f"  focus={output.focus}")
                    lines.append(
                        f"  输出 {output_index} sources={','.join(output.source_refs)} "
                        f"importance={output.importance}"
                    )
                    lines.append(output.content)
            return "\n".join(lines)
        if operation in {"start", "status", "cancel", "resume", "retry"}:
            if len(parts) != 1:
                raise UsageProblem()
            public_id = parts[0]
            if operation == "status":
                row = await self._memory_admin.dream_status(actor, public_id)
                return (
                    json.dumps(row.model_dump(mode="json"), ensure_ascii=False, indent=2)
                    if row is not None
                    else "没有找到该 Dream 任务。"
                )
            if operation == "cancel":
                return (
                    "Dream 任务已取消。"
                    if await self._memory_admin.dream_cancel(actor, public_id)
                    else "Dream 任务不存在或当前不能取消。"
                )
            method = getattr(self._memory_admin, f"dream_{operation}")
            row = await method(actor, public_id)
            return f"Dream 任务 {row.public_id} 已进入 {row.status.value}。"
        if operation == "rollback" and len(parts) == 2:
            kind, public_id = parts
            if kind == "operation":
                changed = await self._memory_admin.dream_rollback_operation(actor, public_id)
                return "Dream operation 已回滚。" if changed else "没有可回滚的 operation。"
            if kind == "run":
                count = await self._memory_admin.dream_rollback_run(actor, public_id)
                return f"Dream run 已回滚 {count} 个 operation。"
        raise UsageProblem()

    @staticmethod
    def _parse_scoped_operation(
        argument: str, actor: str | None, allow_target: bool
    ) -> tuple[str, str, list[str]]:
        operation, *parts = argument.split()
        target, rest = scoped_target(parts, actor, allow_target)
        return operation, target, rest


def scoped_target(
    parts: list[str], person_id: str | None, allow_target: bool
) -> tuple[str, list[str]]:
    """``user <Person ID>`` names somebody else; the domain checks who may do that."""
    if person_id is None:
        raise CommandRefused("own_message_required", "没有找到当前 Person。")
    if len(parts) < 2 or parts[0].casefold() != "user":
        return person_id, parts
    if not allow_target:
        raise CommandRefused(
            "superuser_required", "别人的记忆和偏好使用 /ai admin memory 或 /ai admin preference。"
        )
    try:
        return PersonId.parse(parts[1]).text, parts[2:]
    except (TypeError, ValueError):
        raise UsageProblem("目标 Person ID 格式错误。") from None
