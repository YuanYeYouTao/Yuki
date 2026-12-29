"""Parent/child tools shared by every Work execution."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.domain.messages import ChatTool
from yuki.runtime.other_works import owner_required
from yuki.runtime.subagent_repository import SubagentRepository
from yuki.runtime.subagent_schema import (
    PUBLISHED_REVISION,
    RESULT_EVENT,
    children,
    current_result,
)
from yuki.runtime.work_queries import WorkQueries
from yuki.runtime.work_schema_v1 import work


def subagent_tools() -> tuple[ChatTool, ...]:
    string = {"type": "string"}
    strings = {"type": "array", "items": string}
    return (
        ChatTool(
            name="start_subtask",
            description=(
                "把一项独立工作交给后台子任务，立即返回子任务 id；当前任务可继续处理。"
                "goal 写清目标，context 给必要资料，acceptance 写产物要求，files 列出相关文件。"
                "省略 executor 时由你自己的子任务执行；给 executor 时交给本人电脑上的编码 "
                "Agent（agent 用 get_tasks 的 agents 目录中的 ID），session 指定已有会话，"
                "cwd 是新会话的目录。只在用户指定模型时填 executor.model，省略沿用实例默认。"
                "executor.model_scope 默认 main 仅指定主会话，用户要求同时约束所有内部子代理时"
                "填 all。需实例分别声明 model 或 model_all，不能保证时说明限制。"
                "scope 在委派时固定范围：write_paths 可写目录、network "
                '是否联网、commands 无需确认的命令前缀（"*" 为全部命令）。命令按 &&、|| 和 ; '
                "分段（引号内的也算），每段都在范围内整条才算：段去掉首尾空格后，须等于某个前缀或"
                '以“前缀加一个空格”开头（"git log" 匹配 "git log -5"，不匹配 "git logx"、'
                '"git push"，前缀后跟制表符也不算），或正好是 cd 加一个 write_paths 内的绝对目录'
                "（不含 ..、~、通配符）；含 | & < > $ ` ( ) 、换行或回车的段（管道、重定向、"
                '2>&1、命令替换、后台）和空段，只有 "*" 才算范围内。连接器 0.9.9 之前组合命令'
                "一律不算范围内。"
                "命令前缀判断不检查命令会写哪些路径，write_paths 约束不了已批准的命令：Claude "
                "的命令批准后以本人权限运行，连接器不加沙箱；Codex 沙箱内的命令本来不询问，批准"
                "只是同意那一次请求，不保证命令执行或越出沙箱；ACP Agent 自己执行的命令看 Agent "
                "自己的沙箱，连接器代开的终端由连接器以本人权限执行。省略 scope 即完全访问 "
                '{"write_paths": ["/"], "network": true, "commands": ["*"]}，Claude 与 Codex '
                "以原生完全访问模式运行，ACP 保留 Agent 自己的模式；只在用户要求限制时给更小的"
                "范围。范围内的请求通常由连接器自动批准（ACP Agent 没给一次性允许选项时仍作为卡片"
                "回来）；范围外的请求通常作为卡片回到当前任务（委派持有会话时，ACP 连接器代开的"
                "终端和文件写入范围外直接拒绝，不出卡片），由你批准、拒绝或问用户；只批准那一个"
                "请求，不要给会话级或长期授权。"
                "relationship 默认 delegate；observe 只看用户自己的会话：绝不发送输入、绝不"
                "回答或拒绝它的请求，只在需要时提醒用户，不需要当前任务，notify_turn_end "
                "仅在用户说做完告诉他时设为 true；takeover 接手用户已有的会话，只在用户明确"
                "要求时使用。会话在别处活着时会被拒绝（session_live_elsewhere），用户同意后可用 "
                "fork=true 从它分叉出新会话，原会话不动。子任务结果回到当前任务，不会自动发给用户。"
            ),
            result_cacheable=False,
            parameters={
                "type": "object",
                "properties": {
                    "goal": {"type": "string", "minLength": 1},
                    "context": string,
                    "acceptance": string,
                    "files": {
                        **strings,
                        "description": "相关文件的路径。别的电脑上的编码 Agent 读不到你的 "
                        "/workspace 和 /inputs：先用 copy_file 的 to_device 把文件放到它所在的"
                        "电脑，再写返回的 path。要从别人的电脑拿回成品（如图片），让它存进"
                        "那台电脑主目录的 Yuki-Received 并报告路径，再用 copy_file 的 device 取",
                    },
                    "executor": {
                        "type": "object",
                        "properties": {
                            "device": string,
                            "agent": string,
                            "model": {"type": "string", "minLength": 1},
                            "model_scope": {"type": "string", "enum": ["main", "all"]},
                        },
                        "required": ["agent"],
                        "additionalProperties": False,
                    },
                    "session": string,
                    "cwd": string,
                    "relationship": {
                        "type": "string",
                        "enum": ["delegate", "observe", "takeover"],
                    },
                    "scope": {
                        "type": "object",
                        "properties": {
                            "write_paths": strings,
                            "network": {"type": "boolean"},
                            "commands": strings,
                        },
                        "additionalProperties": False,
                    },
                    "notify_turn_end": {"type": "boolean"},
                    "fork": {"type": "boolean"},
                },
                "required": ["goal"],
                "additionalProperties": False,
            },
        ),
        ChatTool(
            name="message_task",
            description=(
                "给子任务补充要求，或在子任务中联系父任务（省略 id）。"
                "ask=true 表示提问并等待父任务回答；reply_to 填所回答问题的 message_id。"
                "对编码 Agent，按 start_subtask 返回的 capabilities 或 get_tasks(id) 卡片的 "
                "executor.capabilities 选择支持的模式。mode 默认 queue，需支持 queue，"
                "原生会话可能并入本轮或排到下一轮。仅本轮有效的要求用 steer，需支持 steer，"
                "错过本轮就拒绝。声明缺失时由执行端判定。结束或断轮后看卡片 can_resume，"
                "能接续时用 manage_task(action=resume, id, text) 在原会话继续。"
                "回答它的权限请求或提问时 reply_to 填卡片"
                "里的 permission_id，answer 填所选选项 ID 或原生回答对象，text 写理由。"
                "观察关系不能发消息或回答。"
            ),
            result_cacheable=False,
            parameters={
                "type": "object",
                "properties": {
                    "id": {**string, "description": "子任务 id；省略时发给父任务"},
                    "text": {"type": "string", "minLength": 1},
                    "ask": {"type": "boolean"},
                    "reply_to": string,
                    "answer": {"type": ["string", "object"]},
                    "mode": {"type": "string", "enum": ["queue", "steer"]},
                },
                "additionalProperties": False,
            },
        ),
    )


def _external(args: dict[str, Any]) -> bool:
    return "executor" in args or args.get("relationship", "delegate") != "delegate"


async def needs_owner(control: Any, args: dict[str, Any]) -> bool:
    """Whether this start only lacks the Work it hangs on; its own refusals are raised."""
    if _external(args):
        from yuki.external_agents.subtasks import prepare_external

        executor, _, _, _ = await prepare_external(control, args)
        return bool(executor["relationship"] != "observe")
    if not control.deployment.subagents_enabled:
        raise ValueError("subagent_admission_disabled")
    return True


async def start_subtask(control: Any, args: dict[str, Any], key: str) -> dict[str, Any]:
    if _external(args):
        from yuki.external_agents.subtasks import start_external

        return await start_external(control, args, key)
    if control.current is None and await needs_owner(control, args):
        raise await owner_required(control)
    brief = {
        name: args[name] for name in ("goal", "context", "acceptance", "files") if name in args
    }
    spawned_id = await SubagentRepository(control.repository).start(
        control.lease,
        control.current["id"],
        key,
        brief,
        admission_enabled=control.deployment.subagents_enabled,
    )
    return {"status": "running", "id": spawned_id}


async def message_task(control: Any, args: dict[str, Any], key: str) -> dict[str, Any]:
    if "id" in args:
        from yuki.external_agents.subtasks import message_external, record_executor

        executor = await record_executor(control, args["id"])
        if executor is not None:
            from yuki.external_agents.subtasks import authorize_record

            await authorize_record(control, args["id"])
            return await message_external(control, args, key, args["id"], executor)
    if "text" not in args:
        raise ValueError("invalid_subagent_message")
    text = args["text"]
    to_parent = "id" not in args
    if to_parent:
        if control.current is None or control.current["parent_work_id"] is None:
            raise ValueError("subtask_parent_unavailable")
        identity = control.current["id"]
        parent_id = control.current["parent_work_id"]
    else:
        identity = args["id"]
        parent_id = await owned_child_parent(control, identity)
    receipt = await SubagentRepository(control.repository).message(
        control.lease,
        parent_id,
        identity,
        key,
        text,
        ask=args.get("ask", False),
        reply_to=args.get("reply_to"),
        to_parent=to_parent,
    )
    if receipt["waiting_parent"]:
        await control._accept("need_input", key, reason=text)
        return {"message_id": receipt["message_id"], "status": "waiting_parent"}
    return {"message_id": receipt["message_id"]}


async def owned_child_parent(control: Any, identity: str) -> str:
    """The parent through which this execution owns child ``identity``."""
    child = await WorkQueries(control.repository).get(
        control.lease, control.source, identity, local=True
    )
    if child is None or child["parent_work_id"] is None:
        raise ValueError("subtask_not_owned")
    return str(control.lease.work_id or child["parent_work_id"])


async def manage_subtask(
    control: Any,
    action: str,
    identity: str,
    key: str,
    text: str | None,
    *,
    revision: int | None = None,
) -> dict[str, Any]:
    """Cancel or resume (optionally with new requirements) an owned child Work.

    Both expect ``revision`` when the caller read one, else act on the current one.
    """
    from yuki.runtime.work_management import WorkManagementError

    parent_id = await owned_child_parent(control, identity)
    repository = SubagentRepository(control.repository)
    try:
        if action == "cancel":
            await repository.cancel(control.lease, parent_id, identity, revision=revision)
        else:
            await repository.resume(
                control.lease, parent_id, identity, key=key, instruction=text, revision=revision
            )
    except WorkManagementError as exc:
        raise ValueError(exc.code) from exc
    row = await repository.related(parent_id, identity)
    return {"id": identity, "status": child_state(row)}


async def subtask_result(control: Any, identity: str) -> dict[str, Any] | None:
    """The committed result of an owned child, as subagent results were read."""
    try:
        parent_id = await owned_child_parent(control, identity)
        row = await SubagentRepository(control.repository).related(
            parent_id, identity, include_checkpoint=True
        )
    except ValueError:
        return None
    return result_view(row["result_json"], row["archived_at"])


async def current_record_result(reader: AsyncSession, identity: str) -> dict[str, Any] | None:
    """A delegation record's current result, for a reader its native access admitted.

    Only the result published for the record's present revision: while a later round
    runs (a resume, a turn its native owner started) there is none yet.
    """
    row = (
        await reader.execute(
            select(children.c.result_json, children.c.archived_at)
            .join(work, work.c.id == children.c.work_id)
            .where(children.c.work_id == identity, current_result)
        )
    ).first()
    return result_view(*row) if row is not None else None


def result_view(result_json: str, archived_at: float | None) -> dict[str, Any] | None:
    """A stored child result as tools show it, without its private bookkeeping."""
    result = {
        k: v
        for k, v in json.loads(result_json).items()
        if k not in {"cache_samples", PUBLISHED_REVISION, RESULT_EVENT}
    }
    if archived_at:
        result["archived"] = True
    return result or None


def child_state(row: dict[str, Any]) -> str:
    if row["archived_at"]:
        return "archived"
    return "waiting_parent" if row["state"] == "waiting_user" else str(row["state"])
