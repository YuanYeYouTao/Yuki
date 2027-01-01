"""One line per other running Work of a Conversation, for the activation that starts now.

A fact for the model, not a grant: resuming and editing keep their own checks. It lives in
the runtime context only, so it never enters the public history or the cached prefix.
"""

from __future__ import annotations

import json
import time
from typing import TYPE_CHECKING, Any

from sqlalchemy import RowMapping, and_, case, func, literal, literal_column, or_, select

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.execution_trace.db_models import ExecutionTraceStateModel
from yuki.identity.db_models import CanonicalPersonModel
from yuki.identity.person_identity import person_root_id, same_person_condition
from yuki.persistence.models import ChatEventModel
from yuki.persistence.unit_of_work import optional_session
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.subagent_schema import children
from yuki.runtime.work_context_note import next_step
from yuki.runtime.work_queries import PROMPT_GOAL_CHARACTERS, WorkQueries
from yuki.runtime.work_query_schema import OPEN_WORK, source_scope_column, user_request_root
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_source import PluginInvocationWorkSource
from yuki.runtime.work_wait_schema import waits
from yuki.time.formatting import view_clock

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from yuki.runtime.work_control import WorkControl

HEADING = "进行中的其他工作（只供了解，不代表要你接手）"
LIMIT = 16
_NAME_CHARACTERS = 64
_STATES = {
    "queued": "排队中",
    "running": "进行中",
    "waiting_external": "等外部结果",
    "waiting_user": "等对方回复",
    "suspended": "已暂停",
}
# ``resume`` by ID alone queues a Work of the caller's own scope from these states.
_RESUMED_BY_ID = {"waiting_external", "waiting_user", "suspended"}
_ORIGINS = {"self_initiative": "自主唤醒", "scheduled_automation": "定时任务"}


async def other_works(
    control: WorkControl, *, resumable: bool = False, session: AsyncSession | None = None
) -> list[str]:
    """Newest first: ``ID｜source｜state or wait｜what it is doing｜可续接``.

    ``resumable`` leaves only the Works this activation could hand its message to or wake.
    """
    lease, source = control.lease, control.source
    private = WorkQueries._private(lease)
    own = and_(*WorkQueries.own_scope(source))
    # A root that this person's message can be handed to.
    takes_message = and_(
        literal(source.origin == TurnOrigin.USER_MESSAGE),
        user_request_root(),
        func.json_type(work.c.source_json, "$.trigger_event_id") == "integer",
        same_person_condition(source_scope_column("actor_person_id"), source.actor_person_id),
        _checkpoint("move_id").is_(None),
        _checkpoint("archived").is_(None),
        or_(private, own),
    )
    can_resume = or_(takes_message, and_(own, work.c.state.in_(_RESUMED_BY_ID)))
    query = (
        select(
            work.c.id,
            work.c.state,
            source_scope_column("origin").label("origin"),
            source_scope_column("plugin_id").label("plugin_id"),
            _source("owner").label("owner"),
            _source("observation_id").label("observation_id"),
            CanonicalPersonModel.display_name.label("name"),
            ChatEventModel.event_kind,
            func.substr(ChatEventModel.content, 1, PROMPT_GOAL_CHARACTERS + 1).label("said"),
            # Every Work of a private chat serves its one counterpart. A group only sees
            # the words already said there, never another member's note.
            case((private, _checkpoint("context_note"))).label("note"),
            select(ExecutionTraceStateModel.privacy_generation)
            .where(ExecutionTraceStateModel.id == 1)
            .scalar_subquery()
            .label("privacy"),
            waits.c.mode,
            waits.c.conditions_json,
            waits.c.deadline,
            can_resume.label("resumable"),
        )
        .select_from(work)
        .outerjoin(
            CanonicalPersonModel,
            CanonicalPersonModel.id == person_root_id(_source("actor_person_id")),
        )
        # The same condition the public history shows a message under. That history never
        # holds a plugin's notice: in a group, only what Yuki said of it.
        .outerjoin(
            ChatEventModel,
            and_(
                ChatEventModel.id == _source("trigger_event_id"),
                ChatEventModel.canonical_conversation_id == work.c.conversation_id,
                ChatEventModel.suppression_status == "keeper",
                or_(private, ChatEventModel.event_kind == "message"),
            ),
        )
        # A literal: the partial index on active waits is never matched by a parameter.
        .outerjoin(
            waits,
            and_(waits.c.work_id == work.c.id, waits.c.status == literal_column("'active'")),
        )
        .where(
            work.c.conversation_id == lease.conversation_id,
            work.c.generation == lease.generation,
            OPEN_WORK,
            work.c.parent_work_id.is_(None),
            ~select(children.c.work_id).where(children.c.work_id == work.c.id).exists(),
            select(CanonicalConversationModel.id)
            .where(
                CanonicalConversationModel.id == lease.conversation_id,
                CanonicalConversationModel.generation == lease.generation,
            )
            .exists(),
        )
        .order_by(work.c.created.desc(), work.c.id.desc())
        .limit(LIMIT + 1)
    )
    if control.current is not None:
        query = query.where(work.c.id != control.current["id"])
    if isinstance(source, PluginInvocationWorkSource):
        # The answer returns to the plugin that called, not to this Conversation.
        query = query.where(own)
    if resumable:
        query = query.where(can_resume)
    async with optional_session(control.repository.database, session, write=False) as reader:
        rows = (await reader.execute(query)).mappings().all()
    now = time.time()
    lines = [
        "｜".join(
            part
            for part in (
                row["id"],
                _origin(row),
                _state(row, now),
                _doing(row),
                "可续接" if row["resumable"] else "",
            )
            if part
        )
        for row in rows[:LIMIT]
    ]
    return [*lines, "还有更多，用 get_tasks 查看"] if len(rows) > LIMIT else lines


class SubtaskOwnerRequired(ValueError):
    def __init__(self, detail: str | None) -> None:
        super().__init__("subtask_requires_current_task")
        self.detail = detail


async def owner_required(control: WorkControl) -> SubtaskOwnerRequired:
    """Why a subtask has no Work to hang on, naming the ones it may belong to."""
    if control.handoff_work_id is not None:
        return SubtaskOwnerRequired(
            f"这条要求已交给任务 {control.handoff_work_id}，由它继续并在它里面委派。本次未派发。"
        )
    if not (others := await other_works(control, resumable=True)):
        return SubtaskOwnerRequired(None)
    return SubtaskOwnerRequired(
        "本会话还有未结束的任务，先说明这次委派属于哪一个，本次未派发：\n"
        + "\n".join(others)
        + "\n属于其中一个就用 manage_task(action=resume, id=该任务, event_id=这条消息) 交给它；"
        "是新的目标就用 manage_task(action=start, goal=具体目标) 登记后再委派，可以同批调用。"
    )


def _source(key: str) -> Any:
    return func.json_extract(work.c.source_json, literal_column(f"'$.{key}'"))


def _checkpoint(key: str) -> Any:
    return func.json_extract(work.c.checkpoint_json, literal_column(f"'$.{key}'"))


def _inline(text: str, characters: int = PROMPT_GOAL_CHARACTERS) -> str:
    """Someone's words inside one column of one line."""
    text = " ".join(text.split()).replace("｜", "|")
    return text if len(text) <= characters else text[:characters] + "…"


def _origin(row: RowMapping) -> str:
    if row["observation_id"]:
        return "观察的会话"
    if row["owner"] == "plugin_background":
        return f"{row['plugin_id']} 通知"
    if row["owner"] == "plugin_invocation":
        return f"{row['plugin_id']} 插件"
    return _ORIGINS.get(row["origin"]) or (
        f"{_inline(row['name'] or '', _NAME_CHARACTERS) or '对方'} 的消息"
    )


def _state(row: RowMapping, now: float) -> str:
    if row["conditions_json"] is None or not row["state"].startswith("waiting_"):
        return _STATES[row["state"]]
    pending = [c for c in json.loads(row["conditions_json"]) if c["matched"] is None]
    if not pending and row["deadline"] is not None:
        return f"等到截止时间 {view_clock(row['deadline'], now)}"
    signals = {
        "conversation": "新消息",
        "question": "对方回答",
        "space": "群开关变化",
        "owned_run": "子任务或命令的结果",
    }
    named = dict.fromkeys(
        signals.get(c["kind"]) or f"{c['plugin_id']} 事件"
        for c in pending
        if c["kind"] != "time_due"
    )
    times = [f" {view_clock(c['due'], now)}" for c in pending if c["kind"] == "time_due"]
    text = ("等" if named else "等到") + ("和" if row["mode"] == "all" else "或").join(
        [*named, *times]
    )
    if row["deadline"] is not None:
        text += f"（最迟 {view_clock(row['deadline'], now)}）"
    return text


def _doing(row: RowMapping) -> str:
    """Its own next step, else the words that opened it.

    A SELF or plugin goal is a fixed template that names nothing, so none is shown.
    """
    if row["note"] is not None:
        step = next_step(json.loads(row["note"]), row["privacy"] or 0)
        if step:
            return _inline(step)
    said = _inline(row["said"] or "")
    if not said:
        return ""
    return f"{'原消息' if row['event_kind'] == 'message' else '原通知'}：“{said}”"
