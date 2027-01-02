"""Provider-neutral lifecycle controls; host callbacks retain delivery authority."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from pydantic import ValidationError
from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.sqlite import insert

from yuki.client_api.errors import ClientError
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.domain.audio import transcript_context
from yuki.domain.messages import (
    ChatImage,
    ChatMessage,
    ChatTool,
    ToolCall,
    frame_prompt_json,
    prompt_json,
)
from yuki.execution_trace.phases import turn_detail
from yuki.identity.authority import person_is_superuser
from yuki.identity.person_identity import same_person_condition, same_person_id
from yuki.persistence import commit_hints
from yuki.persistence.database import (
    write_failure_committed,
    write_failure_phase,
    write_failure_retryable,
)
from yuki.persistence.models import ChatEventModel
from yuki.runtime.activation_outcome import (
    ActivationOutcome,
    ExitReason,
    RuntimeFailure,
    WorkRecoveryDeferred,
)
from yuki.runtime.subagent_repository import SubagentRepository
from yuki.runtime.subagent_schema import children
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_management import WorkManagementError, manage_work
from yuki.runtime.work_notifications import admission_people, mark_works, work_readers
from yuki.runtime.work_query_schema import user_request_root
from yuki.runtime.work_repository import WorkConflict, WorkLease, WorkRepository, move_work
from yuki.runtime.work_schema_v1 import effects, inputs, work
from yuki.runtime.work_source import (
    MessageWorkSource,
    WorkSource,
    parse_work_source,
    takes_messages,
)
from yuki.runtime.work_tree import ancestors, budget_root_id
from yuki.runtime.work_wait import WorkWaitRepository, normalize_conditions
from yuki.runtime.work_wait_schema import waits
from yuki.sandbox.db_models import SandboxTaskRunModel
from yuki.tool_results.access import ArtifactAccess

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from yuki.admin.models import WorkStorageRuntimeConfig
    from yuki.capabilities.invocation import Invocation
    from yuki.capabilities.results import ToolExecutionResult
    from yuki.external_agents.service import ExternalAgentService
    from yuki.runtime.context_preparation import ProtocolRecoveryPreparation
    from yuki.runtime.work_queries import WorkQueries
    from yuki.runtime.work_session import WorkSession


WORK_CONTROL_NAMES = frozenset(
    {"get_tasks", "manage_task", "start_subtask", "message_task", "wait"}
)
# Lifecycle controls that only read Work facts.
READ_ONLY_CONTROLS = frozenset({"get_tasks"})
# Controls that read, wait, or resolve an aside themselves. Other calls started
# while an aside is shown and open are recorded on their own receipt for whoever
# later handles that aside (#898).
ATTRIBUTION_EXEMPT = frozenset({"get_tasks", "manage_task", "wait"})


# Accepted lifecycle actions and the Work state each one proposes to the writer.
# These are the durable checkpoint names (accepted_control.action), not tool actions.
ACCEPTED_ENDINGS = {
    "complete": "completed",
    "fail": "failed",
    "cancel": "cancelled",
    "pause": "suspended",
    "need_input": "waiting_user",
    "wait": "waiting_external",
}

_ERROR_MESSAGES = {
    "no_active_work": "当前没有任务；先用 manage_task(action=start, goal=…) 登记。",
    "work_not_found_or_not_authorized": "id 对应的任务不存在或无权操作；先用 get_tasks 查看。",
    "work_target_not_current": "update 和 finish 只作用于当前任务。给另一任务交回要求请用 resume。",
    "work_goal_required": "goal 不能为空。",
    "worker_already_registered": "子任务已经登记，直接推进；修改目标用 update。",
    "resume_requires_neutral_foreground": "当前目标的补充用 update，恢复另一工作请指定其 id。",
    "resume_work_not_authorized": "该任务已结束或无权恢复。",
    "work_route_requires_paired_failure": (
        "切换后续模型只适用于调用已结清的失败根任务。待配对调用和协议暂停须按原链处理。"
    ),
    "work_input_event_required": "有多个候选输入，请用 event_id 指明实际交办的那一条。",
    "work_already_active_use_update": "当前已有任务；同一目标用 update 修改，不重复 start。",
    "independent_work_requires_new_user_input": "只有新的用户消息才能另起一项独立任务。",
    "independent_work_source_invalid": "找不到能另起任务的新用户消息。",
    "waiting_requires_owned_execution": (
        "for 中的 run 必须是自己的子任务、自己运行的命令，或本会话里可以续接的编码 Agent 委派 id。"
    ),
    "wait_time_requires_timezone": "at 和 deadline 必须是带时区的 ISO-8601 时间。",
    "invalid_wait_time": "at 和 deadline 必须是带时区的 ISO-8601 时间。",
    "plugin_wait_target_not_granted": "此插件当前不能向本会话发布事件，请改用可用来源。",
    "wait_space_unavailable": "请在有管理权限的本人私聊中，使用已确认的 Space ID。",
    "wait_question_unavailable": "请用当前任务已送达的问题事件 ID 登记等待。",
    "invalid_wait_delay": "seconds 必须是有限数字。",
    "subtask_requires_current_task": (
        "start_subtask 需要当前任务；先用 manage_task(action=start) 登记。"
    ),
    "subtask_parent_unavailable": "当前不是子任务，没有父任务可联系；给子任务发消息请填 id。",
    "subtask_not_owned": "id 不是当前任务的子任务。",
    "subagent_not_owned": "id 不是当前任务的子任务。",
    "subagent_archived": "该子任务已归档，不能再发送或恢复。",
    "subagent_not_resumable": "该子任务已取消，不能恢复。",
    "subagent_message_target_terminal": "该子任务已取消，不能再发消息。",
    "invalid_subagent_message": "text 不能为空。",
    "invalid_note": "note 的 facts、unresolved、next_steps 每项须含 text 与非空 refs。",
    "invalid_work_query_cursor": "cursor 只能使用上次返回的 next_cursor。",
    "invalid_work_progress_cursor": "cursor 只能使用上次返回的 next_cursor。",
    "work_activation_obsolete": "本次执行已失效，操作未执行。",
    "version_conflict": "该任务在你查看后状态已变化，操作未执行；先用 get_tasks 重新查看再决定。",
    "superuser_abandon_private_only": (
        "替别人或 SELF 放弃已失败的任务，只能在你本人的私聊（含 Desktop、ACP）里由你直接要求；"
        "也可以用 /ai admin work cancel <id>。"
    ),
    "superuser_abandon_direct_only": (
        "任务执行中不能替别人或 SELF 放弃已失败的任务；请另起一句直接说"
        "（在本人私聊、Desktop 或 ACP 里），也可以用 /ai admin work cancel <id>。"
    ),
    "superuser_abandon_failed_only": (
        "只能放弃已失败的任务；它现在不是 failed，先用 get_tasks 查看。"
    ),
    "release_requires_agent_subtask": "release 只用于编码 Agent 子任务或观察；其他任务用 cancel。",
    "external_agent_person_source_required": (
        "本人电脑和编码 Agent 按人授权；这次 SELF 自主执行没有对应的人，"
        "不能查看或委派，没有产生效果。"
    ),
    "subagent_message_target_terminal_or_missing": "该子任务已结束，不能再发消息。",
}


def control_failure_message(code: str) -> str:
    return _ERROR_MESSAGES.get(code, f"任务操作未完成（{code}）；检查参数后再试。")


def control_result_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Model projection of an accepted lifecycle control; its receipt stores the same text."""
    return {key: value for key, value in data.items() if value is not None}


_VIEW_ZONE = timezone(timedelta(hours=8))


def _iso(stamp: Any) -> str | None:
    if not isinstance(stamp, (int, float)) or isinstance(stamp, bool):
        return None
    return datetime.fromtimestamp(stamp, _VIEW_ZONE).isoformat(timespec="seconds")


def _condition_view(condition: dict[str, Any]) -> dict[str, Any]:
    """A time_due keeps its stored ``due`` and adds the same instant as a ``wait`` ``at``."""
    if condition["kind"] != "time_due":
        return condition
    try:
        # Microseconds kept, so copying ``at`` back into ``wait`` re-registers this instant.
        at = datetime.fromtimestamp(condition["due"], _VIEW_ZONE).isoformat()
    except (OverflowError, ValueError, OSError):
        # A finite ``seconds`` may land beyond datetime; ``due`` alone still shows it.
        return condition
    return {**condition, "at": at}


def _messages_view(detail: dict[str, Any], identity: str, messages: bool) -> dict[str, Any]:
    # The ordinary steps cursor and the timeline cursor already have meanings.
    # Give a directly callable continuation, so the first reports need no replay.
    if not messages and (older := detail.pop("next_cursor", None)):
        detail["more_messages"] = {"id": identity, "view": "messages", "cursor": older}
    return detail


def task_view(row: dict[str, Any]) -> dict[str, Any]:
    """Model view of one Work row: no platform accounts or generations.

    Row times are ISO-8601 with zone. Wait conditions are shown as stored, epoch times
    included; each representable time_due also carries an ``at``.
    """
    view: dict[str, Any] = {
        "id": row["work_id"],
        "goal": row["goal"],
        **({"request": row["request"]} if row.get("request") else {}),
        "status": "waiting_parent"
        if row["state"] == "waiting_user" and row.get("parent_work_id")
        else row["state"],
        "parent": row.get("parent_work_id"),
        "completion_text": row.get("completion_text"),
        "reason": row.get("reason") or None,
        "creator": row.get("creator_display_name"),
        "creator_person_id": row.get("creator_person_id"),
        "created_at": _iso(row.get("created_at")),
        "updated_at": _iso(row.get("updated_at")),
    }
    if row.get("failure"):
        view["failure"] = row["failure"]
    if row.get("has_children"):
        view["children"] = {"parent": row["work_id"], "status": "all"}
    if row.get("model_requests") or row.get("tool_calls"):
        view["usage"] = {
            "model_requests": row.get("model_requests", 0),
            "tool_calls": row.get("tool_calls", 0),
        }
    if row.get("progress_available") is False:
        view["progress_available"] = False
    if isinstance(row.get("steps"), list):
        view["steps"] = [
            {
                key: value
                for key, value in {
                    **{
                        name: step.get(name)
                        for name in (
                            "effect_key",
                            "tool",
                            "action",
                            "ok",
                            "status",
                            "pending",
                            "uncertain",
                            "run_id",
                            "error_code",
                            "artifacts",
                        )
                    },
                    "at": _iso(step.get("updated_at")),
                    "result": step.get("result"),
                }.items()
                if value not in (None, [], False) or key == "ok"
            }
            for step in row["steps"]
        ]
    note = row.get("context_note")
    if isinstance(note, dict) and isinstance(note.get("payload"), dict):
        view["note"] = {
            key: note["payload"][key]
            for key in ("facts", "unresolved", "next_steps")
            if note["payload"].get(key)
        }
    wait = row.get("wait")
    if isinstance(wait, dict):
        view["wait"] = {
            "status": wait.get("status"),
            "all": wait.get("mode") == "all",
            "since": _iso(wait.get("registered_at")),
            "deadline": _iso(wait.get("deadline")),
            "for": [_condition_view(condition) for condition in wait["conditions"]],
        }
    if row.get("next_cursor"):
        view["next_cursor"] = row["next_cursor"]
    return {key: value for key, value in view.items() if value is not None}


def _wait_conditions(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Translate the schema-checked single-key ``for`` items into stored wait conditions."""
    conditions: list[dict[str, Any]] = []
    for item in items:
        ((key, value),) = item.items()
        if key == "run":
            conditions.append({"kind": "owned_run", "run_id": value})
        elif key == "message":
            conditions.append({"kind": "conversation"})
        elif key == "question_event_id":
            conditions.append({"kind": "question", "question_event_id": value})
        elif key == "space":
            conditions.append(
                {"kind": "space", "space_id": value["id"], "enabled": value["enabled"]}
            )
        elif key == "seconds":
            conditions.append({"kind": "time_due", "after_seconds": value})
        elif key == "at":
            conditions.append({"kind": "time_due", "at": value})
        else:
            condition = {
                "kind": "plugin_event",
                "plugin_id": value["plugin_id"],
                "event_type": value["event_type"],
            }
            if "source" in value:
                condition["external_source"] = value["source"]
            conditions.append(condition)
    return conditions


class WorkInputsPreparing(RuntimeError):
    """Input is durable but its admitted attachment preparation is unfinished."""


def work_control_tools() -> tuple[ChatTool, ...]:
    from yuki.runtime.work_context_note import ContextNote

    note_schema = ContextNote.model_json_schema()
    note_definitions = note_schema.pop("$defs", {})
    # ``version`` is an internal storage field, never model input.
    note_schema["properties"].pop("version", None)
    note_schema.update(additionalProperties=False)
    note_schema.pop("title", None)
    string = {"type": "string"}
    timestamp = {"type": "string", "description": "带时区 ISO-8601 时间"}
    # Plugin ids and published event types are 1–128 characters (SDK contract).
    name = {"type": "string", "minLength": 1, "maxLength": 128}
    return (
        ChatTool(
            name="get_tasks",
            result_cacheable=False,
            description=(
                "查看任务和子任务。给 id 读取该任务的完整目标、状态、等待条件、最近步骤与结果。"
                "子项另列 latest_activity 和 recent_messages（最近三条公开发言，可跨轮，"
                "看时间与来源）。latest_preview 是本轮公开片段，可能不完整。"
                "view=messages 只翻发言。编码 Agent 的 "
                "view=timeline 查原始事件、操作和用量，用 timeline.next_cursor 翻页。"
                "more_messages 可直接续读更早发言。翻页保留 view，传 next_cursor 到 cursor。"
                "编码 Agent 卡片区分指定、接受与实报模型。"
                "给根任务 id 和 native_usage=true 可查本人委派中能归属到请求的分项小计，"
                "与原生汇总、子项快照不可相加。"
                '不给 id 列任务，默认 status="active"。'
                "parent 列直属子项与最近发言，status=all 含结束项。"
                "agents 浏览本人的电脑和其上的编码 Agent：{} 列出本人已配对的电脑"
                "（devices[].id 即其他工具的 device；online 只表示连接器在线）、可委派的 Agent 实例"
                "（含声明的能力；实例不是会话，不代表有打开的会话）和各电脑正在运行的委派，"
                "给 agent 列出它的会话，给 session 查状态，history=true 向支持的执行者请求历史。"
                "shared 和 shared_computers 是别人授权给本人的 Agent 与可传文件的电脑。"
                "查 ACP 委派进展用子项 id。发言、预览和空闲状态都不证明完成，"
                "核对结果与交付回执。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "id": {"type": "string", "maxLength": 36},
                    "status": {"type": "string", "enum": ["active", "done", "all"]},
                    "parent": {"type": "string", "maxLength": 36},
                    "view": {"type": "string", "enum": ["summary", "messages", "timeline"]},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                    "cursor": string,
                    "agents": {
                        "type": "object",
                        "properties": {"device": string, "agent": string, "session": string},
                        "additionalProperties": False,
                    },
                    "history": {"type": "boolean"},
                    "native_usage": {"type": "boolean"},
                },
                "additionalProperties": False,
            },
        ),
        ChatTool(
            name="manage_task",
            result_cacheable=False,
            description=(
                "start 逐项登记可单独交付的目标，一句可派生多项。"
                "新消息交办独立事项时用 event_id 指明那条输入。"
                "update 改当前任务的要求或名称。finish 结束当前任务，可在 result 给出内部结果。"
                "临时问答不结束原目标，也不把其他工作的要求写进原目标。"
                "普通根交回要求用 resume 和 event_id，详情见持续工作。"
                "用户要换地方跟进时查 get_tasks(id)，用 move 指定原 id 和真实 conversation_id。"
                "fail、cancel 终止 id 指定的任务"
                "（默认当前任务，text 写原因；对编码 Agent 子任务即取消原生回合并结束关系）；"
                "pause 暂停指定任务及其 Yuki 工作者的自主推进，保留在途运行和等待；"
                "resume 恢复 id 指定的任务，子任务可在 text 附新要求；"
                "queued 只表示已接纳，already_transferred 是原转交回执。"
                "release 只结束对编码 Agent 子任务的拥有，在回合结束后交还会话，不取消原生"
                "工作。对观察，cancel 与 release 都只是停止观察。"
            ),
            parameters={
                "type": "object",
                "$defs": note_definitions,
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "start",
                            "update",
                            "move",
                            "finish",
                            "fail",
                            "cancel",
                            "pause",
                            "resume",
                            "release",
                        ],
                    },
                    "id": {"type": "string", "maxLength": 36},
                    "goal": string,
                    "model_route": {
                        "type": "string",
                        "enum": ["current"],
                        "description": (
                            "仅 resume。失败根任务原模型不可用时，current 让后续请求使用"
                            "当前主备链，保留原工作与回执。省略沿原链。只唤醒时无需旧 event_id。"
                        ),
                    },
                    "conversation_id": {"type": "string", "description": "move 选定本人私聊入口"},
                    "previous_id": {
                        "type": "string",
                        "description": "从 get_tasks 读到的上次 move.id，首次省略",
                    },
                    "event_id": {
                        "type": "integer",
                        "description": "本次已看到的内部用户事件 ID。多条输入时选实际委托的那条。",
                    },
                    "note": {
                        **note_schema,
                        "description": (
                            "跨轮线索：facts、unresolved、next_steps 每项含 text 与 refs"
                            "（goal、input:ID、event:ID、effect:键、artifact:handle、child:ID）"
                        ),
                    },
                    "result": string,
                    "text": string,
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        ),
        ChatTool(
            name="wait",
            result_cacheable=False,
            description=(
                "登记当前任务的等待条件。for 可组合 run 等子任务或命令、message 观察本会话来信、"
                "question_event_id 等被问的人引用已送达的问题作答，没引用不算"
                "（问题里 @ 的人或私聊对象，没点名就是本人）、"
                "space 等指定群达到启用或关闭状态（超管私聊，id 用 group list 查明的 Space ID），"
                "seconds 或 at 等时间、plugin_event 等插件事件。"
                "默认任一命中即结束整组等待，all=true 等全部。"
                "deadline 到期检查时条件仍未满足才超时唤醒，不会再提醒一次。"
                "正常聊天无需加 message。"
            ),
            parameters={
                "type": "object",
                "properties": {
                    "for": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "oneOf": [
                                {
                                    "type": "object",
                                    "properties": {"run": {"type": "string", "minLength": 1}},
                                    "required": ["run"],
                                    "additionalProperties": False,
                                },
                                {
                                    "type": "object",
                                    "properties": {"message": {"const": True}},
                                    "required": ["message"],
                                    "additionalProperties": False,
                                },
                                {
                                    "type": "object",
                                    "properties": {
                                        "question_event_id": {"type": "integer", "minimum": 1}
                                    },
                                    "required": ["question_event_id"],
                                    "additionalProperties": False,
                                },
                                {
                                    "type": "object",
                                    "properties": {
                                        "space": {
                                            "type": "object",
                                            "properties": {
                                                "id": {"type": "string", "minLength": 1},
                                                "enabled": {"type": "boolean"},
                                            },
                                            "required": ["id", "enabled"],
                                            "additionalProperties": False,
                                        }
                                    },
                                    "required": ["space"],
                                    "additionalProperties": False,
                                },
                                {
                                    "type": "object",
                                    "properties": {"seconds": {"type": "number"}},
                                    "required": ["seconds"],
                                    "additionalProperties": False,
                                },
                                {
                                    "type": "object",
                                    "properties": {"at": timestamp},
                                    "required": ["at"],
                                    "additionalProperties": False,
                                },
                                {
                                    "type": "object",
                                    "properties": {
                                        "plugin_event": {
                                            "type": "object",
                                            "properties": {
                                                "plugin_id": name,
                                                "event_type": name,
                                                "source": {"type": "string", "maxLength": 128},
                                            },
                                            "required": ["plugin_id", "event_type"],
                                            "additionalProperties": False,
                                        }
                                    },
                                    "required": ["plugin_event"],
                                    "additionalProperties": False,
                                },
                            ]
                        },
                    },
                    "all": {"type": "boolean"},
                    "deadline": timestamp,
                },
                "required": ["for"],
                "additionalProperties": False,
            },
        ),
    )


@dataclass(slots=True)
class WorkDeployment:
    """What the deployment gives an activation: native agents, worker admission, storage."""

    external_agents: ExternalAgentService | None = None
    subagents_enabled: bool = False
    storage_policy: Callable[[], Awaitable[WorkStorageRuntimeConfig]] | None = None


@dataclass(slots=True)
class WorkControl:
    repository: WorkRepository
    lease: WorkLease
    source_key: str
    source: WorkSource
    # Callbacks are installed by the trusted entrypoint, never by model arguments.
    validate: Callable[[], Awaitable[None]]
    resolve_child: Callable[[str], Awaitable[dict[str, Any] | None]] | None = None
    deployment: WorkDeployment = field(kw_only=True)
    session: WorkSession | None = None
    current_message: ChatMessage | None = None
    current: dict[str, Any] | None = None
    ending: str | None = None
    known_effects: list[dict[str, Any]] = field(default_factory=list)
    requests_started: int = 0
    # A predecessor's failure this recovery may commit only on an unchanged Work.
    deferred_failure: WorkRecoveryDeferred | None = None
    # Exact recovery chosen by context preparation; the next session restore takes it.
    protocol_recovery_preparation: ProtocolRecoveryPreparation | None = None
    # The journal binds only profile IDs and the revision of their provider contract.
    model_route: dict[str, Any] | None = None
    tools_started: int = 0
    handoff_work_id: str | None = None
    admission_calls: tuple[ToolCall, ...] = ()
    # Events actually presented in this activation. Replaying a response also
    # restores its source IDs from the durable journal.
    presented_events: set[int] = field(default_factory=set)
    # A private first decision that never returned is not a Work interjection.
    interrupted_events: set[int] = field(default_factory=set)
    # A scheduled wake reuses the original Work source, but has no new speaker.
    foreground_event_id: int | None = None
    recovery_deferred: bool = False
    # Written only by record_exit, together with the row and ending it reports.
    outcome: ActivationOutcome | None = None
    staged_attempt: str | None = None
    # Text elided because the public projection already carries it. Kept
    # only until the first Main response, never published to shared history.
    staged_public_inputs: dict[int, ChatMessage] = field(default_factory=dict)
    context_access: ArtifactAccess | None = None
    # Revisions of Works this activation read as failed with get_tasks(id). A failed
    # Work does not run, so only a manager moves its revision: every manage_task path
    # on it (Work, subtask, delegation record, neutral resume) expects the read one,
    # and a move by another entry in between is a version_conflict instead of acting
    # on a Work the reader never saw. Only a successful call or a new read ends it,
    # so a retry after a conflict conflicts again until Yuki reads the Work anew.
    observed_revisions: dict[str, int] = field(default_factory=dict)

    def bind_context_access(self, access: ArtifactAccess) -> None:
        """Bind the authenticated entrypoint; model arguments cannot call this."""
        if access.conversation_id != self.lease.conversation_id or (
            access.generation != self.lease.generation
        ):
            raise ValueError("artifact_source_changed")
        self.context_access = access
        self.source = self.source.model_copy(
            update={"read_scope": access.read_scope}
            | (
                {
                    "actor_person_id": access.actor_person_id,
                    "principal_kind": access.principal_kind,
                }
                if access.actor_person_id
                else {}
            )
        )

    def bind_validation(self, validate: Callable[[], Awaitable[None]]) -> None:
        """Install the check the entrypoint rebuilt inside this activation; never model input."""
        self.validate = validate

    def begin_run(self, messages: tuple[ChatMessage, ...]) -> None:
        """A Main run answers the last of ``messages``; a restored chain lacking it appends it."""
        self.current_message = messages[-1] if messages else None

    def open_session(self, contract: str) -> WorkSession:
        """Open this run's journal session under ``contract``, replacing any earlier one."""
        from yuki.runtime.work_session import WorkSession

        self.session = WorkSession(self, contract)
        return self.session

    def hold_protocol_recovery(self, recovery: ProtocolRecoveryPreparation | None) -> None:
        """Context preparation hands its exact recovery choice to the next session restore."""
        self.protocol_recovery_preparation = recovery

    def take_protocol_recovery(self) -> ProtocolRecoveryPreparation | None:
        """A session restore consumes the held recovery exactly once."""
        recovery, self.protocol_recovery_preparation = self.protocol_recovery_preparation, None
        return recovery

    def adopt(self, row: dict[str, Any]) -> None:
        """Own a Work that its entrypoint selected or admitted outside this control."""
        self.current = row

    async def pending(self) -> list[dict[str, Any]]:
        if self.current is None:
            return []
        return await self.repository.pending(self.lease, work_id=self.current["id"])

    def response_key(self) -> str | None:
        if self.session is None or self.session.transcript is None:
            return None
        return f"{self.session.transcript.chain_id}:{self.session.sequence}"

    async def pending_foreground_events(self) -> list[int]:
        from yuki.runtime.foreground import pending_events

        if self.current is None:
            return []
        async with self.repository.database.read_session() as reader:
            return await pending_events(reader, self.current["id"])

    async def has_interrupting_inputs(self) -> bool:
        if self.current is None:
            return False
        return await self.repository.has_pending_business_inputs(
            self.lease, self.current["id"], include_foreground=True
        )

    async def has_pending_business_inputs(self, *, completing: bool = False) -> bool:
        if self.current is None:
            return False
        return await self.repository.has_pending_business_inputs(
            self.lease, self.current["id"], completing=completing
        )

    async def has_owned_execution(self) -> bool:
        if self.current is None:
            return False
        return await self.repository.has_owned_execution(self.lease, self.current["id"])

    @property
    def settled(self) -> bool:
        """The Work writer committed this activation's exit; nothing settles it again."""
        return self.outcome is not None

    def record_exit(
        self,
        row: dict[str, Any],
        reason: ExitReason,
        failure: RuntimeFailure | None = None,
    ) -> ActivationOutcome:
        """Adopt the row the writer committed for this exit; its state is the ending."""
        session = self.session
        self.current, self.ending = row, row["state"]
        self.outcome = ActivationOutcome(
            reason,
            row["id"],
            failure,
            activation_id=self.lease.owner,
            checkpoint_id=(
                session.call_key("checkpoint") if session and session.transcript else None
            ),
            pending_execution_ids=tuple(
                str(e["run_id"]) for e in self.known_effects if e.get("pending") and e.get("run_id")
            ),
            model_requests=self.requests_started,
            tool_calls=self.tools_started,
        )
        return self.outcome

    async def recover_failure(self, exc: BaseException) -> ActivationOutcome:
        from yuki.runtime.work_supervisor import recover_failure

        try:
            return await recover_failure(self, exc)
        except BaseException as secondary:  # noqa: BLE001
            self.recovery_deferred = True
            exc.add_note(f"recovery persistence failed: {type(secondary).__name__}")
            raise WorkRecoveryDeferred(type(exc).__name__) from exc

    async def recover_interrupted(self) -> ActivationOutcome:
        """Fail the Work of an owner that vanished mid-activation, only while unchanged."""
        self.deferred_failure = WorkRecoveryDeferred(
            "work_activation_interrupted", work=self.current
        )
        return await self.recover_failure(WorkConflict("work_activation_interrupted"))

    async def background_state(self) -> str | None:
        """Project background work while no lifecycle decision has been accepted."""
        if self.current is None or self.lease.work_id:
            return None

        unfinished = await SubagentRepository(self.repository).unfinished(self.current["id"])
        if any(r["state"] in {"queued", "running", "waiting_external"} for r in unfinished):
            return "waiting_external"
        if unfinished:
            return "suspended"
        return None

    @property
    def accepted(self) -> dict[str, Any] | None:
        """The committed lifecycle decision; WorkControl.ending only projects it."""
        if self.current is None:
            return None
        value = json.loads(self.current["checkpoint_json"]).get("accepted_control")
        return value if isinstance(value, dict) else None

    def accepted_ending(self, call_key: str | None = None) -> str | None:
        accepted = self.accepted
        if accepted is None or (call_key is not None and accepted.get("call_key") != call_key):
            return None
        return ACCEPTED_ENDINGS.get(str(accepted.get("action")))

    async def _accept(self, action: str, call_key: str, **payload: Any) -> None:
        assert self.current is not None
        self.current = await self.repository.accept_control(
            self.lease, self.current["id"], self._decision(action, call_key, **payload)
        )
        self.ending = ACCEPTED_ENDINGS[action]

    def _decision(self, action: str, call_key: str, **payload: Any) -> dict[str, Any]:
        """The decision carries the direct requests it was made after seeing.

        Settlement closes exactly those, also when another process settles it.
        """
        seen = {"seen": sorted(self.presented_events)} if self.presented_events else {}
        return {"action": action, "call_key": call_key, **seen, **payload}

    async def retire_fulfilled_wait(self) -> bool:
        accepted = self.accepted
        if accepted is None or "wait_id" not in accepted:
            return False

        assert self.current is not None
        async with self.repository.database.read_session() as reader:
            status = await reader.scalar(
                select(waits.c.status).where(
                    waits.c.id == accepted.get("wait_id"),
                    waits.c.work_id == self.current["id"],
                    waits.c.conversation_id == self.lease.conversation_id,
                    waits.c.generation == self.lease.generation,
                )
            )
        if status in {"delivered", "expired"}:
            await self.retire_accepted()
            return True
        return False

    async def retire_accepted(self) -> None:
        """Legal new input or an explicit revision withdraws the accepted decision."""
        self.ending = None
        if self.accepted is not None:
            assert self.current is not None
            self.current = await self.repository.accept_control(
                self.lease, self.current["id"], None
            )

    @property
    def interjection_guidance(self) -> str:
        guidance = (
            "补充或更正直接按最新要求继续，不用登记归属。"
            "单独回答它用 send(reply_to=该事件 ID)，不指定引用的发送归原任务。"
            "独立的新目标用 manage_task(action=start, event_id=该事件 ID)。"
            "展示过的消息由你负责，本轮结束后不再另行提醒。"
            "两件事都办完时可用 manage_task(action=finish)，可与最后一次发送同批。"
        )
        if self.session and self.session.progress.get("interrupted_dispatch"):
            return guidance + "有调用被新消息拦下，按最新要求判断还需做什么。"
        if self.current and self.current["goal"]:
            return guidance + "只答新消息不会结束原目标。"
        return guidance + "新消息都答完后，选择普通结束就表示原请求也办完了。"

    async def complete_final(self, text: str, call_key: str) -> None:
        """A final after answering every aside can end an ordinary tool turn."""
        from yuki.runtime.foreground import close_seen

        await self.validate()
        interrupted = self.session is not None and self.session.progress.pop(
            "interrupted_dispatch", False
        )
        dispositions: set[str | None] = set()
        if self.presented_events and self.current is not None:
            async with self.repository.database.immediate_session() as writer:
                await self.repository._assert_lease(writer, self.lease)
                await close_seen(writer, self.current["id"], self.presented_events)
                dispositions.update(
                    await writer.scalars(
                        select(inputs.c.disposition).where(
                            inputs.c.work_id == self.current["id"],
                            inputs.c.event_id.in_(self.presented_events),
                            inputs.c.disposition.is_not(None),
                        )
                    )
                )
        if self.accepted_ending() is not None:
            return  # An earlier wait still stands; this round only visited it.
        if (
            dispositions
            and self.current is not None
            and (self.current["goal"] or interrupted or dispositions != {"answered"})
        ):
            self.ending = "foreground_yield"
            return
        await self._accept("complete", call_key, result=text)

    async def effect_evidence(self) -> list[dict[str, Any]]:
        if self.current is None:
            return []
        return await self.repository.effect_evidence(self.lease, self.current["id"])

    async def refresh_effects(self) -> None:
        if self.current is None:
            self.known_effects = []
        else:
            self.known_effects, _ = await self.repository.effect_window(
                self.lease, self.current["id"], limit=64
            )

    async def reconcile_completed_children(self) -> None:  # noqa: C901
        if self.current is None:
            return
        # Run receipts resolve original effects; no result is copied from a child
        # checkpoint into a second authority list.
        from yuki.capabilities.executions import is_execution
        from yuki.capabilities.results import normalize_legacy_result
        from yuki.runtime.effect_outcomes import execution_evidence, recorded_tool

        evidence = await self.repository.effect_evidence(
            self.lease,
            self.current["id"],
            only_unresolved=True,
        )
        owners: dict[str, list[str]] = {}
        requests: dict[str, dict[str, str]] = {}
        for effect in evidence:
            # A worker reads its subtree, but its lease can settle only its own calls.
            if self.lease.work_id is not None and effect["work_id"] != self.lease.work_id:
                continue
            # Effects keep their recorded name; read it through the history map.
            name = recorded_tool(effect.get("tool", ""))
            execution = is_execution(name, {"action": effect.get("action")})
            if name in {"use_coding_agent", "get_coding_agents"} and not execution:
                continue
            identity = effect.get("run_id")
            if isinstance(identity, str) and (effect.get("pending") or effect.get("uncertain")):
                owners.setdefault(effect["work_id"], []).append(identity)
            elif (
                (execution or name in {"environment_packages", "run_python"})
                and isinstance(effect.get("request_id"), str)
                and effect.get("uncertain")
            ):
                requests.setdefault(effect["work_id"], {})[effect["request_id"]] = effect[
                    "effect_key"
                ]

        async def resolve(
            owner: str, result: dict[str, Any], effect_key: str | None = None
        ) -> None:
            # Activation and receipt delivery can race. Both must preserve the
            # same terminal details, including exit code and output loss.
            if "terminal_on_finish" in result:
                await self.repository.resolve_terminal_receipt(result["run_id"])
                return
            receipt = normalize_legacy_result(
                {"ok": True, "data": result}, provider_id="core", tool_name="sandbox_completion"
            )
            await self.repository.resolve_run_effects(
                self.lease,
                owner,
                result["run_id"],
                execution_evidence(receipt, tool="sandbox_completion", side_effecting=False),
                effect_key=effect_key,
                request_id=result["request_id"],
            )

        for owner, ids in owners.items():
            ids = list(dict.fromkeys(ids))
            for offset in range(0, len(ids), 32):
                for result in await self.repository.completed_children(
                    self.lease,
                    owner,
                    ids[offset : offset + 32],
                ):
                    await resolve(owner, result)
        for owner, original in requests.items():
            ids = list(original)
            for offset in range(0, len(ids), 32):
                for result in await self.repository.completed_children(
                    self.lease, owner, [], request_ids=ids[offset : offset + 32]
                ):
                    await resolve(owner, result, original[result["request_id"]])
        await self.refresh_effects()

    async def take_inputs(  # noqa: C901, PLR0912
        self,
        attempt: str,
        *,
        observed_event_ids: frozenset[int] = frozenset(),
        input_budget: Callable[[], Awaitable[Callable[[ChatMessage], bool]]] | None = None,
        image_input: bool = True,
    ) -> tuple[ChatMessage, ...]:
        pending = await self.pending()
        if pending and not pending[0]["ready"]:
            self.ending = "work_input_preparing"
            raise WorkInputsPreparing("work_input_preparing")
        selected: list[int] = []
        elided: dict[int, ChatMessage] = {}
        explained_interjection = False
        messages = []
        present_images: tuple[ChatImage, ...] | None = None
        # Only a choice between inputs needs a budget. Keep a single input
        # whole, including when it needs the normal request compaction path.
        fits = (
            await input_budget()
            if input_budget and len(pending) > 1 and pending[1]["ready"]
            else None
        )
        for item in pending:
            if not item["ready"]:
                break
            signal_events: list[int] = []
            presented: list[int] = []
            payload = json.loads(item["payload_json"])
            text = str(payload.get("text", ""))
            if payload.get("signal"):
                # Wait metadata references the event ledger. Never resurrect the
                # obsolete text embedded by older wait writers after deletion.
                try:
                    signal = json.loads(text)
                except (TypeError, ValueError):
                    signal = None
                if isinstance(signal, dict) and signal.get("kind") == "work_signal":
                    ids = []
                    questions = []
                    replies = []
                    requests: list[int] = []
                    signal["conditions"] = [_condition_view(c) for c in signal["conditions"]]
                    for condition in signal["conditions"]:
                        matched = condition.get("matched")
                        if isinstance(matched, dict):
                            matched.pop("text", None)
                            event_id = matched.get("event_id")
                            if matched.get("kind") == "direct_request":
                                if isinstance(event_id, int) and event_id not in requests:
                                    requests.append(event_id)
                                continue
                            if isinstance(event_id, int):
                                if matched.get("kind") == "question":
                                    questions.append(event_id)
                                elif matched.get("kind") == "answer":
                                    replies.append(matched)
                                elif event_id not in ids:
                                    ids.append(event_id)

                    hidden = [
                        identity
                        for identity in requests
                        if identity not in observed_event_ids
                        and (self.session is None or identity not in self.session.public_event_ids)
                    ]
                    handled: dict[int, list[dict[str, Any]]] = {}
                    async with self.repository.database.read_session() as reader:
                        if requests:
                            from yuki.runtime.work_queries import WorkQueries

                            handled = await WorkQueries(self.repository).handling(
                                reader, self.lease, self.source, item["work_id"], requests
                            )
                            signal["observation"] = (
                                "requests 是对方直接发来的消息，由 handling 所列的工作处理，"
                                "不要重复执行或答复，细节用 get_tasks(id=work_id) 查。"
                                "它正是你在等的内容时，按它继续你自己的工作。"
                            )
                        if questions:
                            from yuki.runtime.work_replies import transferred_answers

                            answers = await transferred_answers(
                                reader, self.repository, item["work_id"], questions
                            )
                            if answers:
                                signal["answers"] = answers
                                signal["observation"] = (
                                    "直接请求另行处理。answers 仅供核对原问题的回答，"
                                    "不要重复执行或答复整条请求。"
                                )
                                signal_events.extend(answers)
                        if replies:
                            from yuki.runtime.work_replies import asked_answers

                            said = await asked_answers(reader, [r["event_id"] for r in replies])
                            for reply in replies:
                                if (event := said.get(reply["event_id"])) is not None:
                                    reply["from"] = event.sender_group_card or event.sender_nickname
                            signal["answers"] = signal.get("answers", {}) | {
                                reply["event_id"]: event.evidence_content
                                if (event := said.get(reply["event_id"])) is not None
                                else "原事件正文不可读"
                                for reply in replies
                            }
                            signal["observation"] = (
                                "answers 是被问到的人对你原问题的回答，据此继续你的工作。"
                                "那条消息在它自己的对话里另行处理，不要重复答复。"
                            )
                            signal_events.extend(said)
                        scope = await reader.get(
                            CanonicalConversationModel, self.lease.conversation_id
                        )
                        events = (
                            (
                                await reader.scalars(
                                    select(ChatEventModel).where(
                                        ChatEventModel.id.in_([*ids, *hidden]),
                                        ChatEventModel.canonical_conversation_id
                                        == self.lease.conversation_id,
                                        ChatEventModel.suppression_status == "keeper",
                                        ChatEventModel.id
                                        > (scope.starts_after_event_id if scope else 0),
                                    )
                                )
                            ).all()
                            if scope and scope.generation == self.lease.generation
                            else []
                        )

                    bodies = {
                        event.id: (
                            f"{event.content}\n{transcript_context(event.audio_transcript)}"
                            if event.audio_transcript
                            else event.content
                        )
                        for event in events
                    }
                    signal["events"] = [
                        {"event_id": identity, "text": bodies.get(identity, "原事件正文不可读")}
                        for identity in ids
                    ]
                    if requests:
                        # Read once, for this wake only. Nothing here is kept as
                        # material, so a handler's progress never changes a prefix.
                        signal["requests"] = [
                            {
                                "event_id": identity,
                                **(
                                    {"text": bodies.get(identity, "原事件正文不可读")}
                                    if identity in hidden
                                    else {}
                                ),
                                "handling": handled.get(identity)
                                or "由它自己的对话处理，尚未登记任务",
                            }
                            for identity in requests
                        ]
                    text = prompt_json(signal, separators=None)
                    presented = [identity for identity in ids if identity in bodies]
                    signal_events.extend(presented)
                    signal_events.extend(identity for identity in hidden if identity in bodies)

            # A signal carries its own wait/conditions; a shown anchor is no
            # reason to drop it. Only an ordinary message is deduplicated.
            signal_like = item["kind"] == "completion" or bool(payload.get("signal"))
            already_visible = (
                not signal_like
                and not (
                    payload.get("origin") == "work_reply" and text != payload.get("source_text")
                )
                and item["event_id"] is not None
                and (
                    item["event_id"] in observed_event_ids
                    or (
                        self.session is not None
                        and item["event_id"] in self.session.public_event_ids
                    )
                )
            )
            # Render only the extra input (or its fallback after compaction);
            # comparison with its source above uses the original text.
            if item["kind"] in ("subagent", "completion"):
                # The child/receipt writer already serialized the whole card.
                text = frame_prompt_json(text)
            elif not signal_like and text:
                text = prompt_json(text)
            if item["disposition"] == "open":
                guidance = "" if explained_interjection else self.interjection_guidance
                content = f"[工作中收到本人新消息 event_id={item['event_id']}。{guidance}]\n" + (
                    "" if already_visible else text
                )
                explained_interjection = True
            elif signal_like:
                content = f"[Work 信号 event_id={item['event_id']}；续原任务]\n{text}"
            elif item["kind"] == "message":
                content = (
                    f"[Work input_id={item['id']} event_id={item['event_id']} "
                    "已归入当前任务"
                    + ("，原文已在当前聊天展示]" if already_visible else f"]\n{text}")
                )
            elif already_visible:
                content = (
                    f"[Work input_id={item['id']} event_id={item['event_id']} 已在当前聊天展示；"
                    "关联原输入并按需回答，不重复原文]"
                )
            else:
                content = (
                    f"[新增输入 event_id={item['event_id']}；"
                    "结合原目标吸收补充并继续处理，按实际需要答复或更新进展]\n"
                    f"{text}"
                )
            images = await self.repository.input_images(item) if payload.get("images") else ()
            if images and already_visible and self.session and self.session.transcript:
                if present_images is None:
                    present_images = tuple(
                        image
                        for message in self.session.transcript.request().messages
                        for image in message.images
                    )
                images = tuple(image for image in images if image not in present_images)
            if images and not image_input:
                content += "\n[本次输入的图片或视频帧未读取：当前模型连接不支持图片输入。]"
                images = ()
            message = ChatMessage(role="user", content=content, images=images)
            within_budget = fits is None or fits(message)
            if not within_budget and selected:
                break
            # Resolving a signal for sizing does not present its events.
            messages.append(message)
            selected.append(item["id"])
            if already_visible and text:
                elided[item["event_id"]] = ChatMessage(
                    "user", f"[Work input_id={item['id']} event_id={item['event_id']} 原文]\n{text}"
                )
            if self.session is not None:
                self.session.event_ids.extend(signal_events)
                self.presented_events.update(presented)
                self.session.input_ids.append(item["id"])
                if item["kind"] in ("subagent", "completion"):
                    # Delivery to this Work and a model seeing the receipt are
                    # separate facts. Carry only the inbox reference until response.
                    self.session.progress.setdefault("unobserved_receipts", []).append(item["id"])
                if item["event_id"] is not None:
                    self.presented_events.add(item["event_id"])
                    self.session.event_ids.append(item["event_id"])
                    self.session.public_event_ids.add(item["event_id"])
            if not within_budget:
                break
        if selected:
            assert self.current is not None
            business_inputs = await self.repository.has_pending_business_inputs(
                self.lease, self.current["id"], input_ids=tuple(selected)
            )
            await self.reconcile_completed_children()
            await self.repository.stage(self.lease, selected, attempt)
            self.staged_attempt = attempt
            self.staged_public_inputs = elided
            if business_inputs:
                await self.retire_accepted()
        return tuple(messages)

    async def confirm_inputs(self) -> None:
        if self.staged_attempt is not None:
            await self.repository.consume(self.lease, self.staged_attempt)
            self.staged_attempt = None
            self.staged_public_inputs = {}

    async def restore_handoff(self, acknowledged: str | None) -> None:
        """A committed independent acceptance ends the old activation, even after a crash."""
        if self.current is None or self.lease.work_id:
            return
        identity = json.loads(self.current["checkpoint_json"]).get("handoff_work_id")
        if not isinstance(identity, str) or identity == acknowledged:
            return
        target = await self.repository.get(identity)
        if (
            target is not None
            and target["conversation_id"] == self.lease.conversation_id
            and target["generation"] == self.lease.generation
        ):
            self.handoff_work_id = identity

    async def remaining_tools(self) -> int | None:
        """Calls left under an explicit root tool limit; None when unlimited.

        A pre-dispatch view for refusing batch overflow cleanly; T2 still
        charges the root budget atomically.
        """
        if self.current is None:
            return None

        with turn_detail("tool_budget_read"):
            async with self.repository.database.read_session() as reader:
                root = self.current["id"]
                if self.current["parent_work_id"] is not None:
                    root = await budget_root_id(reader, root)
                row = (
                    await reader.execute(
                        select(budgets.c.tools, budgets.c.tool_limit).where(
                            budgets.c.root_id == root
                        )
                    )
                ).first()
        if row is None or row.tool_limit is None:
            return None
        return max(0, int(row.tool_limit) - int(row.tools))

    async def reserve_request(self, *, auxiliary: bool = False) -> None:
        if self.current is not None:
            await self.repository.checkpoint(self.lease, self.current["id"], None, models=1)
            self.current["model_requests"] += 1
        self.requests_started += 1
        if self.session is not None and not auxiliary:
            self.session.sequence += 1

    async def admit_dispatch(self, key: str, *, charge: bool, call: ToolCall | None = None) -> bool:
        """Admit one tool dispatch; a charged one also counts toward this activation."""
        assert self.current is not None
        answer = None
        if call is not None and call.function.name == "send":
            try:
                arguments = json.loads(call.function.arguments)
            except ValueError:
                arguments = None
            if isinstance(arguments, dict):
                answer = arguments
        check = call is not None and (
            call.function.name == "wait" or call.function.name not in WORK_CONTROL_NAMES
        )
        admitted = await self.repository.admit_dispatch(
            self.lease,
            self.current["id"],
            key,
            charge=charge,
            response_key=self.response_key() if check else None,
            answer=answer,
            presented=tuple(self.presented_events),
            arguments=(
                call.function.arguments
                if call is not None and call.function.name not in ATTRIBUTION_EXEMPT
                else None
            ),
        )
        if admitted and charge:
            self.current["tool_calls"] += 1
            self.tools_started += 1
        return admitted

    def observe_sent_messages(self, total: int) -> None:
        """Mirror the delivery total the writer committed for the current Work."""
        assert self.current is not None
        self.current["sent_messages"] = total

    def observe_evidence(self, evidence: dict[str, Any]) -> None:
        """Bounded view of already accepted typed facts, never a result-text decoder."""
        from yuki.runtime.effect_outcomes import recorded_tool

        if (
            self.session is not None
            and evidence.get("executed") is False
            and evidence.get("error_code") == "new_input_before_execution"
        ):
            # Only this paid response's unpaired refusal can invalidate
            # its finish. A prior interruption may still guide an aside.
            self.session.interrupted_batch = True
        if recorded_tool(str(evidence.get("tool", ""))) in WORK_CONTROL_NAMES or not evidence.get(
            "executed"
        ):
            return
        entry = dict(evidence)
        side_effecting = entry.get("side_effecting") is True
        identity = entry.get("run_id")
        if identity:
            previous = [item for item in self.known_effects if item.get("run_id") == identity]
            entry["side_effecting"] = side_effecting or any(
                item.get("side_effecting") for item in previous
            )
            self.known_effects[:] = [
                item for item in self.known_effects if item.get("run_id") != identity
            ]
        self.known_effects.append(entry)
        self.known_effects[:] = self.known_effects[-64:]

    async def execute(
        self,
        name: str,
        args: dict[str, Any],
        call_key: str,
        *,
        invocation: Invocation | None = None,
    ) -> str:
        """Unbudgeted domain text; the Main renders ``tool_outcome`` under its result budget."""
        from yuki.runtime.effect_outcomes import current_result_capture

        outcome = await self.tool_outcome(name, args, call_key, invocation=invocation)
        capture = current_result_capture.get()
        if capture is not None:
            capture.outcome = outcome
        return json.dumps(outcome.model_payload(), ensure_ascii=False)

    async def tool_outcome(
        self,
        name: str,
        args: dict[str, Any],
        call_key: str,
        *,
        invocation: Invocation | None = None,
    ) -> ToolExecutionResult:
        from yuki.capabilities.results import ToolExecutionResult

        try:
            await self.validate()
            if not await self.repository.valid(self.lease):
                raise WorkConflict("work_activation_obsolete")
            if name == "get_tasks":
                result = await self._get_tasks(args)
            elif name == "manage_task":
                result = await self._manage(args, call_key, invocation=invocation)
            elif name == "wait":
                result = await self._wait(args, call_key)
            elif name == "start_subtask":
                from yuki.runtime.subagent_tools import start_subtask

                result = await start_subtask(self, args, call_key)
            elif name == "message_task":
                from yuki.runtime.subagent_tools import message_task

                result = await message_task(self, args, call_key)
            else:
                raise ValueError("unknown_work_control")
            return ToolExecutionResult(
                ok=True,
                data=self._control_facts(name, args, result),
                view=control_result_payload(result),
                tool_name=name,
                provider_id="work_control",
            )
        except Exception as exc:
            phase, committed = write_failure_phase(exc), write_failure_committed(exc)
            if phase is not None and committed is not False:
                return ToolExecutionResult(
                    ok=False,
                    error_code="database_failure",
                    uncertain=committed is None,
                    mutation_committed=committed,
                    retryable=write_failure_retryable(exc),
                    metadata={"database_write_phase": phase},
                    tool_name=name,
                    provider_id="work_control",
                )
            # A refused identity/target (ClientError) is the call's own failure, as for
            # business tools; it never fails the Work.
            if isinstance(exc, (ValueError, WorkConflict, ClientError)):
                code = "invalid_note" if isinstance(exc, ValidationError) else str(exc)
                return ToolExecutionResult(
                    ok=False,
                    error_code=code,
                    public_message=getattr(exc, "detail", None) or control_failure_message(code),
                    tool_name=name,
                    provider_id="work_control",
                )
            raise

    async def update_context_note(self, value: Any, call_key: str) -> None:
        await self._update_task(None, call_key, note=value)

    async def _prepare_note(self, value: Any, call_key: str) -> tuple[dict[str, Any], str] | None:
        """Resolve cited artifacts and read identity before opening the writer."""
        from yuki.runtime.work_context_note import validate_note
        from yuki.runtime.work_repository import encode_json

        assert self.current is not None
        refreshed = await self.repository.get(self.current["id"])
        if refreshed is None:
            raise WorkConflict("work_context_note_obsolete")
        previous = json.loads(refreshed["checkpoint_json"]).get("context_note", {})
        payload, handles, source_revision, privacy, access = await validate_note(self, value)
        if previous.get("call_key") == call_key:
            if previous["payload"] != payload:
                raise ValueError("work_context_note_intent_changed")
            return None
        await self.validate()
        note = {
            "revision": previous.get("revision", 0) + 1,
            "call_key": call_key,
            "payload": payload,
            "artifact_handles": list(handles),
            "source_revision": source_revision,
            "privacy_generation": privacy,
            "access": json.loads(access.encode(privacy)) if access is not None else {},
        }
        return note, encode_json(note)

    async def _destinations(self, identity: str) -> dict[str, Any]:
        from yuki.runtime.work_moves import current_move, move_tool_result, personal_destinations

        if (
            not self.source.actor_person_id
            or self.source.origin != "user_message"
            or self.lease.work_id
        ):
            return {}
        async with self.repository.database.read_session() as reader:
            choices = await personal_destinations(reader, self.source.actor_person_id)
            entries = {choice["conversation_id"] for choice in choices}
            if self.lease.conversation_id not in entries:
                return {}
            allowed = await reader.scalar(
                select(work.c.id).where(
                    work.c.id == identity,
                    work.c.conversation_id.in_(entries),
                    user_request_root(),
                    same_person_condition(
                        func.json_extract(work.c.source_json, "$.actor_person_id"),
                        self.source.actor_person_id,
                    ),
                )
            )
            if not allowed:
                return {}
            location = await current_move(reader, identity)
            move = await move_tool_result(reader, location) if location else None
        return {"move": move, "destinations": choices}

    async def _native_record(
        self, queries: WorkQueries, identity: str, args: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        """Read a delegation under one access check and snapshot. A bare cursor
        from a previously issued timeline retains its original meaning.
        """
        from yuki.external_agents.delegation import Delegations
        from yuki.external_agents.progress import progress
        from yuki.runtime.subagent_tools import current_record_result

        delegations = Delegations(self.repository.database)
        accessible = queries.native_access(self.source).where(work.c.id == identity)
        cursor = args.get("cursor")
        mode = args.get("view", "timeline" if cursor else "summary")
        limit = args.get("limit", 3 if mode == "summary" else 8)
        async with self.repository.database.read_session() as reader:
            if not await reader.scalar(accessible):
                return None, {}
            row = await queries.directory_entry(reader, self.lease, self.source, identity)
            if cursor and (not cursor.isdecimal() or not 0 < int(cursor) < 2**63):
                raise ValueError("invalid_work_progress_cursor")
            if mode == "timeline":
                timeline = await delegations.timeline(
                    reader, identity, int(cursor) if cursor else None, limit
                )
                native: dict[str, Any] = {"timeline": timeline}
                shown = cursor or any(event.get("result") for event in timeline["events"])
            else:
                pages = await progress(
                    reader, accessible, limit=limit, cursor=cursor, finals=mode == "messages"
                )
                native = pages[identity]
                if mode == "messages":
                    return row, native
                shown = False
            service = self.deployment.external_agents
            native["card"] = await delegations.card(
                reader,
                identity,
                held_owners=service.held_owners if service else None,
                declared=service.declared_capabilities if service else None,
            )
            if not shown:
                result = await current_record_result(reader, identity)
                if result is not None:
                    native["result"] = result
            return row, native

    def _control_facts(
        self, name: str, args: dict[str, Any], result: dict[str, Any]
    ) -> dict[str, Any]:
        # A lifecycle state is distinct from the execution status of this call.
        typed = {"state" if key == "status" else key: value for key, value in result.items()}
        if name in {"get_tasks", "manage_task"} and (target := args.get("id")):
            # A successful write or a new non-failed read can also end a prior observation.
            typed["target_revision"] = {
                "id": target,
                "revision": self.observed_revisions.get(target),
            }
        return typed

    def observe_target_revision(self, identity: str, revision: int | None) -> None:
        if revision is None:
            self.observed_revisions.pop(identity, None)
        else:
            self.observed_revisions[identity] = revision

    def observe_pending_result(
        self, fact: dict[str, Any], restored_reads: set[str], *, reused: bool, paired: bool
    ) -> None:
        """Keep inherited reads for this decision, fresh reads for the activation."""
        if observation := fact.get("target_revision"):
            target = observation["id"]
            if reused:
                self.observe_target_revision(target, observation["revision"])
                restored_reads.add(target)
            elif fact["tool"] in READ_ONLY_CONTROLS:
                restored_reads.discard(target)
        if not paired:
            self.observe_evidence(fact)

    async def _task_detail(
        self, queries: WorkQueries, identity: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        from yuki.runtime.work_context_note import reader_access

        row, native = await self._native_record(queries, identity, args)
        cursor = args.get("cursor")
        messages = args.get("view") == "messages"
        if row is None:
            row = await queries.get(
                self.lease,
                self.source,
                identity,
                include_progress=not messages,
                note_access=reader_access(self),
                limit=args.get("limit", 8),
                cursor=None if messages else cursor,
            )
        if row is None:
            raise ValueError("work_not_found_or_not_authorized")
        view = task_view(row)
        if not native and row["parent_work_id"] is not None:
            async with self.repository.database.read_session() as reader:
                reports = await queries.worker_progress(
                    reader,
                    self.lease,
                    self.source,
                    [identity],
                    limit=args.get("limit", 8 if messages else 3),
                    cursor=cursor if messages else None,
                )
            view.update(_messages_view(reports.get(identity, {}), identity, messages))
        if messages or native:
            view.update(_messages_view(native, identity, messages))
        elif not row["parent_work_id"]:
            view.update(await self._destinations(identity))
            if args.get("native_usage"):
                from yuki.external_agents.model_usage import root_usage

                async with self.repository.database.read_session() as reader:
                    view["native_usage"] = await root_usage(
                        reader, identity, queries.native_access(self.source)
                    )
        else:
            from yuki.runtime.subagent_tools import subtask_result

            result = await subtask_result(self, identity)
            if result is not None:
                view["result"] = result
        # Only a successful detail read replaces the last observed revision.
        self.observe_target_revision(
            identity, row["revision"] if row["state"] == "failed" else None
        )
        return view

    async def _get_tasks(self, args: dict[str, Any]) -> dict[str, Any]:
        from yuki.runtime.work_queries import WorkQueries

        queries = WorkQueries(self.repository)
        limit = args.get("limit", 8)
        cursor = args.get("cursor")
        identity = args.get("id")
        if "agents" in args:
            from yuki.external_agents.subtasks import browse

            return await browse(self, args["agents"], args)
        if identity is not None:
            return await self._task_detail(queries, identity, args)
        status = {"active": "active", "done": "terminal", "all": "all"}[
            args.get("status", "active")
        ]
        page = await queries.list(
            self.lease,
            self.source,
            limit=limit,
            status=status,
            cursor=cursor,
            parent_work_id=args.get("parent"),
        )
        return {
            "tasks": [
                task_view(row)
                | row.get("progress", {})
                | ({"result_ref": row["result_ref"]} if "result_ref" in row else {})
                for row in page["works"]
            ],
            "next_cursor": page["next_cursor"],
        }

    async def _manage(  # noqa: C901, PLR0912
        self, args: dict[str, Any], call_key: str, *, invocation: Invocation | None = None
    ) -> dict[str, Any]:
        action = args["action"]
        target = args.get("id")
        text = args.get("text")
        change_route = None
        if "model_route" in args:
            from yuki.runtime.work_journal import WorkJournal

            if action != "resume" or not target or self.source.origin != "user_message":
                raise ValueError("work_route_requires_paired_failure")
            change_route = await WorkJournal.prepare_current_route(self, target)
        if action == "move":
            return await self._move(args, call_key, invocation)
        if action == "resume" and target and args.get("event_id") is not None:
            from yuki.runtime.work_replies import forward_input

            return await forward_input(
                self, target, args["event_id"], text, call_key, change_route=change_route
            )
        if target is not None and action in {"cancel", "resume", "release", "pause"}:
            from yuki.external_agents.subtasks import manage_external, record_executor

            executor = await record_executor(self, target)
            if executor is not None:
                from yuki.external_agents.subtasks import authorize_record

                try:
                    await authorize_record(self, target)
                except ValueError as exc:
                    if action != "cancel":
                        raise
                    return await self._superuser_abandon(target, exc)
                managed = await manage_external(
                    self,
                    action,
                    target,
                    call_key,
                    text,
                    executor,
                    revision=self.observed_revisions.get(target),
                )
                self.observed_revisions.pop(target, None)
                return managed
        if action == "release":
            raise ValueError("release_requires_agent_subtask")
        if (
            action in {"cancel", "resume"}
            and target is not None
            and (self.current is None or target != self.current["id"])
        ):
            from yuki.runtime.work_queries import WorkQueries

            candidate = await WorkQueries(self.repository).get(
                self.lease, self.source, target, local=True
            )
            if candidate is not None and await self._is_subtask(target):
                # An owned child keeps its own lease, inputs and resumption path.
                from yuki.runtime.subagent_tools import manage_subtask

                managed = await manage_subtask(
                    self,
                    action,
                    target,
                    call_key,
                    text,
                    revision=self.observed_revisions.get(target),
                )
                self.observed_revisions.pop(target, None)
                return managed
        if action in {"cancel", "fail", "resume", "pause"} and target is not None:
            wake = action == "resume" and self.source.origin == "user_message"
            if (self.current is not None and target != self.current["id"]) or (
                self.current is None and (action != "resume" or wake)
            ):
                from yuki.runtime.work_queries import WorkQueries

                candidate = await WorkQueries(self.repository).get(
                    self.lease, self.source, target, local=True
                )
                if candidate is None:
                    if wake:
                        raise ValueError("resume_work_not_authorized")
                    denied = ValueError("work_not_found_or_not_authorized")
                    if action != "cancel":
                        raise denied
                    return await self._superuser_abandon(target, denied)
                revision = self.observed_revisions.get(target, candidate["revision"])
                if wake and candidate["state"] == "queued" and revision == candidate["revision"]:
                    # Already scheduled. There is no new message or transition to commit.
                    return {"id": target, "status": "queued", "input_delivered": False}
                try:
                    async with self.repository.database.immediate_session() as writer:
                        await self.repository._assert_lease(writer, self.lease)
                        if change_route:
                            await change_route(writer)
                        _revision, state = await manage_work(
                            writer,
                            target,
                            revision,
                            action,
                            reason=text,
                        )
                except WorkManagementError as exc:
                    raise ValueError(exc.code) from exc
                # Its own write ends what this activation read.
                self.observed_revisions.pop(target, None)
                if wake:
                    return {
                        "id": target,
                        "status": state,
                        "input_delivered": False,
                        **({"model_route": "current"} if change_route else {}),
                    }
                return {"id": target, "status": state}
        if self.lease.work_id and action == "start":
            raise ValueError("worker_already_registered")
        if action == "resume":
            if self.current is not None or self.lease.work_id:
                raise ValueError("resume_requires_neutral_foreground")
            from yuki.runtime.work_queries import WorkQueries

            candidate = (
                await WorkQueries(self.repository).get(self.lease, self.source, target, local=True)
                if target is not None
                else None
            )
            if candidate is None or candidate["state"] in {"completed", "cancelled"}:
                raise ValueError("resume_work_not_authorized")
            read = self.observed_revisions.get(candidate["work_id"])
            if read is not None and read != candidate["revision"]:
                raise ValueError("version_conflict")
            await self.repository.enqueue(
                self.lease.conversation_id,
                self.lease.generation,
                self.source_key,
                kind="message",
                event_id=self.source.trigger_event_id,
                work_id=target,
                ready=True,
                resume=(
                    self.lease,
                    {
                        "text": self.current_message.content
                        if self.current_message
                        else "继续原目标"
                    },
                ),
                # Checked again in the writer that queues it.
                resume_revision=read,
            )
            self.handoff_work_id = target
            self.observed_revisions.pop(candidate["work_id"], None)
            # The original execution chain continues it after this round.
            return {"id": target, "status": "queued"}
        if action == "start":
            if self.current is not None:
                return await self._queue_work(args, call_key, invocation)
            self.current = await self._admit_goal(args.get("goal"), call_key, invocation)
        elif target is not None and (self.current is None or target != self.current["id"]):
            raise ValueError("work_target_not_current")
        elif self.current is None:
            raise ValueError("no_active_work")
        elif action == "update":
            await self._update_task(
                args.get("goal"), call_key, invocation=invocation, note=args.get("note")
            )
        elif action in {"fail", "cancel", "pause"}:
            await self._accept(action, call_key, reason=text)
        else:
            await self._accept("complete", call_key, result=args.get("result") or "")
        return {
            "id": self.current["id"],
            "status": self.current["state"],
            "ending": self.ending,
        }

    async def _move(
        self, args: dict[str, Any], key: str, invocation: Invocation | None
    ) -> dict[str, Any]:
        from yuki.runtime.work_moves import commit_move, move_tool_result, prepare_move

        actor = self.source.actor_person_id
        target = args.get("id")
        destination = args.get("conversation_id")
        if (
            not (target and destination and actor and self.source.origin == "user_message")
            or self.lease.work_id
        ):
            raise ValueError("work_move_requires_personal_request")
        async with self.repository.database.read_session() as reader:
            origin = await reader.get(CanonicalConversationModel, self.lease.conversation_id)
            if (
                origin is None
                or origin.kind != "private"
                or not origin.person_id
                or not await same_person_id(reader, actor, origin.person_id)
            ):
                raise ValueError("work_move_requires_personal_request")
            plan = await prepare_move(
                reader,
                identity=target,
                actor=actor,
                destination=destination,
                previous=args.get("previous_id"),
                command_key=key,
            )
        try:
            async with self.repository.database.immediate_session() as writer:
                await self.repository._assert_lease(writer, self.lease)
                result = await commit_move(writer, plan)
                if self.current is not None and invocation is not None:
                    await self.repository.bind_domain_receipt(
                        writer, self.current["id"], key, "move:" + result["id"]
                    )
        except ClientError as exc:
            raise ValueError(exc.code) from exc
        async with self.repository.database.read_session() as reader:
            return await move_tool_result(reader, result)

    async def _update_task(
        self,
        goal: str | None,
        key: str,
        *,
        invocation: Invocation | None = None,
        note: Any = None,
    ) -> None:
        if self.current is None:
            raise ValueError("no_active_work")
        if goal is not None and not goal.strip():
            raise ValueError("work_goal_required")
        prepared = await self._prepare_note(note, key) if note is not None else None
        if prepared is None and goal is None:
            return
        async with self.repository.database.immediate_session() as writer:
            await self.repository._assert_lease(writer, self.lease)
            row = self.current
            naming = goal is not None and not row["goal"]
            if naming:
                assert goal is not None
                row = await self._name_execution(writer, goal, key, invocation)
            elif goal is not None:
                row = await self.repository.commit_state(
                    writer,
                    self.lease,
                    row["id"],
                    "running",
                    revision=row["revision"],
                    goal=goal,
                )
            # One control call has one outcome. A failed note CAS also rolls
            # back the name and its domain receipt.
            if prepared is not None:
                row = await self.repository.patch_context_note(
                    writer, self.lease, row["id"], *prepared
                )
        self.current = row
        if goal is not None and not naming:
            await self.retire_accepted()

    async def _name_execution(
        self,
        writer: AsyncSession,
        goal: str,
        key: str,
        invocation: Invocation | None,
    ) -> dict[str, Any]:
        """Supply the first goal without cancelling an existing wait or decision."""
        assert self.current is not None
        checkpoint = func.json_set(work.c.checkpoint_json, "$.admission_call", key)
        updated = await writer.execute(
            move_work(
                work.c.id == self.current["id"],
                work.c.revision == self.current["revision"],
                state=self.current["state"],
                goal=goal,
                checkpoint_json=checkpoint,
            ).returning(work)
        )
        named = updated.mappings().one_or_none()
        if named is None:
            raise WorkConflict("work_revision_conflict")
        if invocation is not None:
            await self.repository.bind_domain_receipt(
                writer, named["id"], key, "goal:" + named["id"]
            )
        return dict(named)

    async def _superuser_abandon(self, target: str, denied: ValueError) -> dict[str, Any]:
        """A current superuser gives up recovery of a failed Work outside this scope.

        Only failed -> cancelled, only from the superuser's own direct input in their
        private conversation (QQ/platform private, Desktop App or ACP, all
        ``user_message``) on Main outside any Work. The target keeps its owner, source,
        conversation and generation; its reason is a fixed code, never the model's text.
        """
        actor = self.source.actor_person_id
        async with self.repository.database.read_session() as reader:
            if actor is None or not await person_is_superuser(reader, actor):
                raise denied
            # Inside a Work (its own, a worker's, or a later activation) the source
            # is no longer this person's message: ask for a new direct one.
            if self.current is not None or self.lease.work_id is not None:
                raise ValueError("superuser_abandon_direct_only")
            conversation = await reader.get(CanonicalConversationModel, self.lease.conversation_id)
            if (
                self.source.principal_kind != "person"
                or self.source.origin != "user_message"
                or self.source.trigger_event_id is None
                or conversation is None
                or conversation.kind != "private"
                or conversation.person_id is None
                or not await same_person_id(reader, conversation.person_id, actor)
            ):
                raise ValueError("superuser_abandon_private_only")
        async with self.repository.database.immediate_session() as writer:
            await self.repository._assert_lease(writer, self.lease)
            if not await person_is_superuser(writer, actor):
                raise denied
            row = (
                await writer.execute(
                    select(work.c.state, work.c.revision).where(work.c.id == target)
                )
            ).first()
            if row is None:
                raise denied
            # What get_tasks read is what the person agreed to give up.
            expected = self.observed_revisions.get(target, row.revision)
            if expected != row.revision:
                raise ValueError("version_conflict")
            if row.state != "failed":
                raise ValueError("superuser_abandon_failed_only")
            try:
                _revision, state = await manage_work(
                    writer,
                    target,
                    expected,
                    "cancel",
                    reason="superuser_abandoned",
                )
            except WorkManagementError as exc:
                raise ValueError(exc.code) from exc
        self.observed_revisions.pop(target, None)
        return {"id": target, "status": state}

    async def _is_subtask(self, identity: str) -> bool:
        async with self.repository.database.read_session() as reader:
            found = await reader.scalar(
                select(children.c.work_id).where(children.c.work_id == identity)
            )
        return found is not None

    async def _refuse_waiting_on_self(
        self, conditions: list[dict[str, Any]], *, every: bool
    ) -> None:
        """Refuse only when this parent's answer is necessary for every way out."""
        from yuki.external_agents.delegation import waiting_on_parent
        from yuki.external_agents.errors import ExternalAgentArgumentError

        assert self.current is not None
        blocked = []
        async with self.repository.database.read_session() as reader:
            for condition in conditions:
                if condition["kind"] != "owned_run":
                    continue
                requests = await waiting_on_parent(
                    reader, condition["run_id"], parent_id=self.current["id"]
                )
                if requests:
                    blocked.append((condition["run_id"], requests))
        if not blocked or (not every and len(blocked) < len(conditions)):
            return
        lines = [
            f"子任务 {run} 正在等你回答："
            + "；".join(
                f"permission_id={item['permission_id']}（"
                + "，".join(
                    part
                    for part in (
                        item["kind"],
                        item["tool"],
                        f"收到 {item['received_at']}",
                        "只能 deny" if item["answer_at"] == "deny_only" else None,
                    )
                    if part
                )
                + "）"
                for item in requests
            )
            for run, requests in blocked
        ]
        raise ExternalAgentArgumentError(
            "run_waiting_for_you",
            "\n".join(lines)
            + "\n先逐个用 message_task(id, reply_to=permission_id, answer) 回答，再等待。"
            "本次未登记等待。",
        )

    async def _may_wait(self, identity: str) -> bool:
        """A Work waits for its own tree's Works and runs, and for a delegation it may resume.

        ``identity`` names a Work, or a run by the Work it belongs to.
        """
        from yuki.runtime.work_queries import WorkQueries

        assert self.current is not None
        run_work = (
            select(func.json_extract(SandboxTaskRunModel.source_json, "$.work_id"))
            .where(SandboxTaskRunModel.run_id == identity)
            .scalar_subquery()
        )
        target = func.coalesce(run_work, identity)
        # Walk from the named Work (or command owner), independent of past siblings.
        lineage = ancestors(target, include_self=True).order_by(None)
        async with self.repository.database.read_session() as reader:
            return bool(
                await reader.scalar(
                    select(
                        or_(
                            lineage.where(
                                lineage.selected_columns.id == self.current["id"]
                            ).exists(),
                            WorkQueries.native_access(self.source)
                            .where(
                                work.c.id == target,
                                work.c.conversation_id == self.lease.conversation_id,
                                work.c.generation == self.lease.generation,
                            )
                            .exists(),
                        )
                    )
                )
            )

    async def _wait(self, args: dict[str, Any], call_key: str) -> dict[str, Any]:
        if self.current is None:
            raise ValueError("no_active_work")
        every = args.get("all", False)
        deadline = args.get("deadline")
        conditions = _wait_conditions(args["for"])
        normalized = normalize_conditions(conditions, time.time())
        for condition in normalized:
            if condition["kind"] != "owned_run":
                continue
            identity = condition["run_id"]
            owned = (
                self.resolve_child is not None and await self.resolve_child(identity) is not None
            )
            if not owned and identity != self.current["id"]:
                owned = await self._may_wait(identity)
            if not owned:
                raise ValueError("waiting_requires_owned_execution")
        if deadline is None:
            await self._refuse_waiting_on_self(normalized, every=every)
        # A root task waiting only for the next message is waiting for its user:
        # entries that end a turn on a question (ACP, Client) read waiting_user.
        action = (
            "need_input"
            if len(conditions) == 1
            and conditions[0]["kind"] in {"conversation", "question"}
            and self.current["parent_work_id"] is None
            else "wait"
        )
        await WorkWaitRepository(self.repository).register(
            self.lease,
            work_id=self.current["id"],
            source=self.source,
            call_key=f"wait:{self.current['id']}:{hashlib.sha256(call_key.encode()).hexdigest()}",
            mode="all" if every else "any",
            conditions=conditions,
            deadline_at=deadline,
            accepted=self._decision(action, call_key),
            # Only any waits for a read record's next result; in all an ended record's
            # terminal is its evidence and running batches are collected as before.
            followups=(
                self.deployment.external_agents.held_owners
                if self.deployment.external_agents is not None and not every
                else None
            ),
        )
        self.current = await self.repository.get(self.current["id"]) or self.current
        self.ending = ACCEPTED_ENDINGS[action]
        return {"id": self.current["id"], "status": "waiting"}

    async def admit_goal(self, goal: str) -> None:
        """Host admission of an invocation's own goal, without a model control call.

        Same writer, budget charge and checks as a model ``accept``; no result
        text is produced and no effect receipt is written.
        """
        await self.validate()
        if not await self.repository.valid(self.lease):
            raise WorkConflict("work_activation_obsolete")
        self.current = await self._admit_goal(goal, "", None)

    async def _admit_goal(
        self, goal: Any, call_key: str, invocation: Invocation | None
    ) -> dict[str, Any]:
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("work_goal_required")

        from yuki.capabilities.results import ToolExecutionResult
        from yuki.runtime.effect_outcomes import effect_evidence

        metadata = invocation.durable_metadata() if invocation is not None else {}
        source_json = self.source.encode()
        admitted: dict[str, Any] = {}
        identity = str(uuid4())

        async def publish(writer: AsyncSession) -> None:
            admitted.update(
                await self._admit_in_session(
                    writer,
                    goal,
                    source_json,
                    identity=identity,
                    checkpoint={"admission_call": call_key} if invocation is not None else None,
                )
            )
            if invocation is not None:
                admission_result = {
                    "id": admitted["id"],
                    "status": admitted["state"],
                    "ending": self.ending,
                }
                outcome = ToolExecutionResult(
                    ok=True,
                    data={"id": admitted["id"], "state": admitted["state"]},
                    tool_name="manage_task",
                    provider_id="work_control",
                )
                await writer.execute(
                    insert(effects).values(
                        effect_key=call_key,
                        work_id=admitted["id"],
                        kind="tool",
                        state="accepted",
                        receipt_json=json.dumps(
                            {
                                # The same projection the live control call returns.
                                "result": json.dumps(
                                    control_result_payload(admission_result),
                                    ensure_ascii=False,
                                ),
                                "outcome": effect_evidence(
                                    outcome,
                                    tool="manage_task",
                                    side_effecting=True,
                                    arguments="{}",
                                ),
                                "invocation": {
                                    **metadata,
                                    "owner_execution_id": admitted["id"],
                                    "dispatch_started": True,
                                    "budget_admitted": False,
                                    "revision": 1,
                                },
                            },
                            ensure_ascii=False,
                        ),
                        created=admitted["created"],
                        updated=admitted["updated"],
                    )
                )

        if invocation is not None and self.session is not None and self.admission_calls:
            await self.session.save(
                "response", self.admission_calls, work_id=identity, publication=publish
            )
        else:
            async with self.repository.database.immediate_session() as writer:
                await publish(writer)
        return admitted

    async def _admit_in_session(
        self,
        writer: AsyncSession,
        goal: str | None,
        source_json: str,
        *,
        identity: str | None = None,
        checkpoint: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """First admission of this source: paid requests and explicit root limits."""
        from yuki.runtime.work_budget import charge, limit

        identity = identity or str(uuid4())
        people = await admission_people(
            writer, self.lease.conversation_id, self.source.actor_person_id
        )
        admitted = await self.repository.accept_in_session(
            writer,
            self.lease,
            source_key=self.source_key,
            source=self.source,
            prepared_source_json=source_json,
            goal=goal,
            identity=identity,
            checkpoint=checkpoint,
        )
        if self.requests_started and admitted["model_requests"] == 0:
            await charge(writer, admitted["id"], models=self.requests_started, tools=0)
            await writer.execute(
                update(work)
                .where(work.c.id == admitted["id"])
                .values(model_requests=self.requests_started)
            )
            admitted["model_requests"] = self.requests_started
        models, tools = self.source.model_limit, self.source.tool_limit
        if admitted["id"] == identity and (models is not None or tools is not None):
            # An explicit caller limit is a total for this root and its workers.
            await limit(writer, identity, models=models, tools=tools)
        commit_hints.mark_work_change(
            writer,
            admitted["id"],
            people=people,
            conversations={self.lease.conversation_id},
        )
        commit_hints.scope_commit(writer)
        return admitted

    async def admit_business_segment(
        self, tools: Any, runtime: Any, calls: tuple[ToolCall, ...]
    ) -> bool:
        if self.current is not None or self.handoff_work_id is not None:
            return False
        if runtime.current_group_id is not None and not getattr(self.source, "direct", False):
            return False
        await self._admit_dispatch(tools, runtime, calls)
        return True

    async def admit_subtask(
        self, tools: Any, runtime: Any, args: dict[str, Any], calls: tuple[ToolCall, ...]
    ) -> bool:
        """Host admission before a first delegation, as before a first business tool.

        Nothing is registered for a delegation that is refused itself, nor while it may
        belong to another open task here: the call then says which, and nobody guesses.
        """
        from yuki.runtime.other_works import other_works
        from yuki.runtime.subagent_tools import needs_owner

        try:
            if not await needs_owner(self, args) or await other_works(self, resumable=True):
                return False
        except (ValueError, WorkConflict, ClientError):
            return False
        await self._admit_dispatch(tools, runtime, calls)
        return True

    async def _admit_dispatch(self, tools: Any, runtime: Any, calls: tuple[ToolCall, ...]) -> None:
        protect = getattr(tools, "protect_dispatch", None)
        if callable(protect):
            await protect(runtime)
        await self.admit_execution(calls)

    async def admit_execution(self, calls: tuple[ToolCall, ...]) -> None:
        """Host admission before a direct execution's first tool batch.

        The Work, the requests already paid by this activation and the first
        ``phase=response`` journal commit in one writer. The trigger belongs
        to the source. Only an explicit decision supplies a goal.
        """
        assert self.current is None and self.session is not None
        await self.validate()
        identity = str(uuid4())
        source_json = self.source.encode()
        admitted: dict[str, Any] = {}

        async def admit(writer: AsyncSession) -> None:
            row = await self._admit_in_session(
                writer,
                None,
                source_json,
                identity=identity,
                checkpoint={"admission": "host_execution"},
            )
            if row["id"] != identity:
                raise WorkConflict("work_admission_source_conflict")
            admitted.update(row)

        await self.session.save("response", calls, work_id=identity, publication=admit)
        self.current = admitted

    async def _selected_event(self, requested: int | None, invocation: Invocation | None) -> int:
        from yuki.runtime.work_replies import transferred_question_ids

        assert self.current is not None
        original = parse_work_source(self.current["source_json"]).trigger_event_id
        origin = self.source.trigger_event_id
        seen = set(self.session.event_ids if self.session else ())
        if origin is not None:
            seen.add(origin)
        # A transferred answer is a read dependency, not another assignment.
        answered = await transferred_question_ids(
            self.repository, self.current["id"], (seen | self.presented_events) - {original}
        )
        seen.difference_update(answered)
        if requested is not None:
            if requested not in seen:
                raise ValueError("independent_work_source_invalid")
            return requested
        candidates = (self.presented_events - answered) or (seen - {original})
        if origin is not None and origin != original and origin in seen:
            candidates = candidates | {origin}
        if len(candidates) > 1:
            raise ValueError("work_input_event_required")
        if candidates:
            return next(iter(candidates))
        # An unnamed host still has the original request. Two explicit starts
        # in the same paid response have distinct operation keys. Compare the
        # durable invocation, even when the provider call IDs are hashed.
        if origin is not None and not self.current["goal"]:
            return origin
        first = json.loads(self.current["checkpoint_json"]).get("admission_call")
        if first and origin is not None and invocation is not None:
            request = invocation.identity
            async with self.repository.database.read_session() as reader:
                same_response = await reader.scalar(
                    select(effects.c.effect_key).where(
                        effects.c.effect_key == first,
                        effects.c.work_id == self.current["id"],
                        func.json_extract(effects.c.receipt_json, "$.invocation.chain_id")
                        == request.chain_id,
                        func.json_extract(effects.c.receipt_json, "$.invocation.request_sequence")
                        == request.request_sequence,
                    )
                )
            if same_response:
                return origin
        raise ValueError("work_already_active_use_update")

    async def _queue_work(
        self, args: dict[str, Any], call_key: str, invocation: Invocation | None
    ) -> dict[str, Any]:
        from yuki.runtime.foreground import is_withdrawn, resolve_event
        from yuki.runtime.work_schema_v1 import prompt_cancellations

        assert self.current is not None
        if not takes_messages(self.source):
            raise ValueError("independent_work_requires_new_user_input")
        goal = args.get("goal")
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("work_goal_required")
        event_id = await self._selected_event(args.get("event_id"), invocation)
        if (
            not self.current["goal"]
            and event_id == parse_work_source(self.current["source_json"]).trigger_event_id
        ):
            await self._update_task(goal, call_key, invocation=invocation)
            return {
                "id": self.current["id"],
                "status": self.current["state"],
                "ending": self.ending,
            }
        parent = self.current["id"]
        async with self.repository.database.read_session() as reader:
            event = await reader.scalar(
                select(ChatEventModel)
                .join(
                    CanonicalConversationModel,
                    CanonicalConversationModel.id == ChatEventModel.canonical_conversation_id,
                )
                .where(
                    ChatEventModel.id == event_id,
                    ChatEventModel.canonical_conversation_id == self.lease.conversation_id,
                    CanonicalConversationModel.generation == self.lease.generation,
                    ChatEventModel.id > CanonicalConversationModel.starts_after_event_id,
                    ChatEventModel.direction == "inbound",
                    ChatEventModel.event_kind == "message",
                    ChatEventModel.suppression_status == "keeper",
                    ChatEventModel.author_kind == "person",
                    same_person_condition(
                        ChatEventModel.author_person_id, self.source.actor_person_id
                    ),
                )
            )
            superuser = event is not None and await person_is_superuser(
                reader, event.author_person_id
            )
        if event is None:
            raise ValueError("independent_work_source_invalid")
        source: WorkSource = (
            self.source.model_copy(
                update={
                    "actor_person_id": event.author_person_id,
                    "actor_user_id": event.sender_user_id,
                    "trigger_event_id": event.id,
                    "bot_user_id": event.bot_user_id,
                    "presence_id": event.ingress_presence_id,
                }
            )
            if self.source.origin == "user_message"
            else MessageWorkSource.of(
                event, generation=self.lease.generation, is_superuser=superuser
            )
        )
        source_json = source.encode()
        source_key = "handoff:" + hashlib.sha256(f"{parent}:{call_key}".encode()).hexdigest()
        async with self.repository.database.immediate_session() as writer:
            if await is_withdrawn(writer, parent, event_id) or await writer.scalar(
                select(prompt_cancellations.c.event_id).where(
                    prompt_cancellations.c.event_id == event_id
                )
            ):
                raise ValueError("work_input_withdrawn")
            people = await admission_people(
                writer, self.lease.conversation_id, source.actor_person_id
            )
            previous = await work_readers(writer, parent)
            queued = await self.repository.accept_in_session(
                writer,
                self.lease,
                source_key=source_key,
                source=source,
                prepared_source_json=source_json,
                goal=goal,
                handoff_from=parent,
                checkpoint={"assigned_by": parent, "assignment_key": call_key},
            )
            if invocation is not None:
                await self.repository.bind_domain_receipt(
                    writer, parent, call_key, "assignment:" + queued["id"]
                )
            await resolve_event(writer, parent, event_id, "transferred", effect_key=call_key)
            mark_works(writer, previous)
            commit_hints.mark_work_change(
                writer, queued["id"], people=people, conversations={self.lease.conversation_id}
            )
            commit_hints.scope_commit(writer)
        self.handoff_work_id = queued["id"]
        return {
            "id": queued["id"],
            "status": queued["state"],
            "current_task": parent,
            "event_id": event_id,
            "note": "新目标由对应任务执行和交付。当前任务仍负责原目标。",
        }

    def activation_state(self) -> dict[str, Any]:
        """The current owner only, without a second directory read."""
        active = self.current
        state: dict[str, Any] = {
            "state": active["state"] if active else "no_active_work",
            "state_scope": "current_activation",
        }
        if active is not None:
            state.update(work_id=active["id"], goal=active["goal"])
        return state

    async def runtime_state(self, *, private: bool = False) -> dict[str, Any]:
        """Append fresh scoped facts without replacing any submitted request prefix."""
        state = self.activation_state()
        active = self.current
        if active is not None and active["parent_work_id"] is not None:
            # A subtask works from what its parent asked, not from the Conversation.
            return state

        from yuki.runtime.other_works import HEADING, other_works
        from yuki.runtime.work_queries import WorkQueries

        async with self.repository.database.read_session() as reader:
            if others := await other_works(self, session=reader):
                state[HEADING] = others
            if active is None:
                queries = WorkQueries(self.repository)
                state.update(await queries.recent(reader, self.lease, self.source))
                actor, trigger = self.source.actor_person_id, self.source.trigger_event_id
                if private and actor and trigger and takes_messages(self.source):
                    from yuki.conversation.ordinary_admission import OrdinaryAdmissionRepository

                    interrupted = await OrdinaryAdmissionRepository(
                        self.repository.database
                    ).interrupted_private(
                        reader, self.lease.conversation_id, self.lease.generation, actor, trigger
                    )
                    self.interrupted_events = set(interrupted)
                    if interrupted:
                        state["interrupted_private_inputs"] = [
                            {"event_id": event_id, "failure": reason}
                            for event_id, reason in interrupted.items()
                        ]
                        state["interrupted_private_inputs_note"] = (
                            "本人这些消息的首轮模型请求未返回决定。按原事件核对，"
                            "可用 manage_task(action=resume, id, event_id) 交回原工作。"
                        )
        return state

    async def settle(self, *, pending_inputs: bool) -> None:
        from yuki.runtime.work_supervisor import settle

        await settle(self, pending_inputs=pending_inputs)
