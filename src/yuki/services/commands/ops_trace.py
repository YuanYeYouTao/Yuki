"""A time line over original trace entries. Missing diagnostics never imply an effect."""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import select
from sqlalchemy.orm import load_only

from yuki.execution_trace.db_models import ExecutionTraceEntryModel as Entry
from yuki.execution_trace.payload import decode_payload
from yuki.execution_trace.recorder import current_trace
from yuki.identity.person_identity import person_family_condition
from yuki.llm.failure_words import category_words
from yuki.model_runtime.models import ModelCapability
from yuki.persistence.models import ChatEventModel as Event
from yuki.runtime.work_wait_schema import waits
from yuki.services.commands.family import CommandRefused, UsageProblem
from yuki.services.commands.ops_facts import page_number
from yuki.services.commands.results import PAGE, Caller, others_refused
from yuki.tool_results.redaction import redact_sensitive_text

if TYPE_CHECKING:
    from yuki.container import ApplicationContainer

_END = ("turn_end", "turn_error", "chat_processing_error")
_STEPS = (
    "chat_processing_start",
    "conversation_lock",
    "chat_preparation",
    "turn_start",
    "model_phases",
    "provider_start",
    "tool_start",
    "tool_disposition",
    "social_delivery",
    *_END,
)
_WAIT = {
    "time_due": "到时间",
    "conversation": "新消息",
    "question": "问题答复",
    "space": "群开关变化",
    "owned_run": "执行结果",
    "plugin_event": "插件消息",
}


def data(entry: Entry) -> dict[str, Any]:
    if entry.payload_gzip is None or entry.payload_sha256 is None:
        return {}
    payload: dict[str, Any] = decode_payload(
        entry.payload_gzip, size=entry.payload_bytes, digest=entry.payload_sha256
    )["data"]
    return payload


def result(end: Entry | None) -> str:
    if end is None:
        return "没有结束记录"
    info = data(end)
    error = info.get("error_category")
    if "TurnSupersededError" in (error, info.get("cancelled_by")):
        return "被新消息取代"
    if error == "CancelledError":
        return "已取消"
    if end.kind.endswith("_error"):
        return f"出错（{category_words(error or '未分类')}）"
    state = info.get("result", {}).get("work_state")
    return {
        "waiting_external": "等待中",
        "waiting_user": "等待答复",
        "failed": "出错",
        "cancelled": "已取消",
    }.get(state, "完成")


@dataclass(slots=True)
class Step:
    start: float
    end: float
    what: str
    category: str
    entry: Entry | None = None

    def line(self, number: str, first: float) -> str:
        duration = self.end - self.start
        shown = f"{duration:.1f}" if duration >= 1 else f"{duration:.3f}"
        return f"{number}. +{self.start - first:.3f} 秒  {self.what}  {shown} 秒"


def _stamp(entry: Entry) -> float:
    return entry.created_at.replace(tzinfo=UTC).timestamp()


# ModelExecutor records these checks without dispatching to the profile.
_SKIPPED = {
    "skipped_capability": "能力不符，跳过",
    "skipped_capacity": "容量不足，跳过",
    "skipped_usage_limit": "达到用量上限，跳过",
}


def _hop(hop: dict[str, Any]) -> str:
    # A legacy HTTP status alone cannot distinguish quota from throttling.
    category = hop.get("category")
    reason = _SKIPPED.get(hop["outcome"], category or hop["outcome"])
    if error := hop.get("error_category"):
        reason = category_words(error)
        if category and category != error:
            reason += f"（{category}）"
    if hop.get("physical") == 0:
        reason += "，未派发"
    delay = hop.get("retry_after_seconds")
    if delay is not None:
        reason += f"，服务商建议 {delay:g} 秒后重试"
    return f"{hop['profile_id']} {reason}"


def _model(info: dict[str, Any]) -> str:
    hops = info.get("route_hops", [])
    error = info.get("error_category")
    # The selected profile can change before a request is dispatched or a hop recorded.
    if hops and hops[-1]["outcome"] != "success":
        result = f"（{category_words(error)}）" if error else ""
        return f"模型路由{result} " + " → ".join(_hop(hop) for hop in hops)
    model = f"请求模型 {info.get('profile_id', '未知')}（{info.get('model', '未知')}）"
    if len(hops) > 1:
        previous = " → ".join(_hop(hop) for hop in hops[:-1])
        model += f"（备用，之前 {previous}）"
    if error:
        model += " " + category_words(error)
    return model


def _tool(info: dict[str, Any]) -> str:
    return str(info.get("call", {}).get("function", {}).get("name", "未知"))


def _tool_step(entry: Entry, end: Entry | None, now: float, live: bool) -> Step:
    start = _stamp(entry)
    at = _stamp(end) if end else now if live else start
    text = "工具 " + _tool(data(entry))
    if end and end.kind == "tool_error":
        text += " " + category_words(data(end).get("error_category", "失败"))
    elif not end and not live:
        text += "，没有结束记录"
    return Step(start, at, text, "工具", entry)


def _events(entries: list[Entry], now: float, live: bool, names: dict[str, str]) -> list[Step]:
    """An end belongs only to the span with that same operation ID."""
    ends = {e.operation_id: e for e in entries if e.kind in {"tool_end", "tool_error"}}
    model_operations = {e.operation_id for e in entries if e.kind == "model_phases"}
    parts = []
    for e in entries:
        t = _stamp(e)
        if e.kind == "chat_preparation":
            parts.append(Step(t - data(e).get("total_seconds", 0), t, "准备会话", "准备", e))
        elif e.kind == "conversation_lock":
            info = data(e)
            seconds = info.get("coordinator_wait_seconds", 0) + info.get(
                "conversation_wait_seconds", 0
            )
            if seconds:
                parts.append(Step(t - seconds, t, "等待 会话锁", "等待", e))
        elif e.kind == "model_phases":
            info = data(e)
            parts.append(Step(t - info.get("logical_call_seconds", 0), t, _model(info), "模型", e))
        elif e.kind == "provider_start" and e.parent_operation_id not in model_operations:
            model = data(e).get("model", "未知")
            active = live and e.turn_id == entries[-1].turn_id
            parts.append(
                Step(
                    t,
                    now if active else t,
                    "请求模型 " + names.get(model, model) + ("" if active else "，没有结束记录"),
                    "模型",
                    e,
                )
            )
        elif e.kind == "tool_start":
            parts.append(_tool_step(e, ends.get(e.operation_id), now, live))
        elif e.kind == "tool_disposition":
            info = data(e)
            label = "复用" if info.get("reused") else "执行" if info.get("executed") else "未执行"
            parts.append(
                Step(
                    t,
                    t,
                    f"工具 {info.get('tool', '未知')}（{label}）{info.get('error_code') or ''}",
                    "工具",
                    e,
                )
            )
        elif e.kind == "social_delivery" and e.delivered_event_id is not None:
            parts.append(Step(t, t, "已送达", "送达", e))
    return parts


def _partition(parts: list[Step], start: float, end: float) -> tuple[list[Step], str]:
    """Show nested events, counting only the union of their intervals."""
    covered = start
    totals: dict[str, float] = defaultdict(float)
    steps = []
    for step in sorted(parts, key=lambda s: s.start):
        if step.start > covered:
            if round(step.start - covered, 3):
                steps.append(Step(covered, step.start, "没有记录", "没有记录"))
            totals["没有记录"] += step.start - covered
            covered = step.start
        totals[step.category] += max(step.end - covered, 0)
        covered = max(covered, step.end)
        steps.append(step)
    if end > covered:
        steps.append(Step(covered, end, "没有记录", "没有记录"))
        totals["没有记录"] += end - covered
    shown = [f"{name} {duration:.3f} 秒" for name, duration in totals.items() if duration]
    return steps, f"合计 {end - start:.3f} 秒＝" + (" + ".join(shown) or "没有计时记录")


def _page(steps: list[Step], first: int, start: float, anchor: int) -> list[str]:
    """Group repeated tools, keeping the original step numbers and time without records."""
    lines: list[str] = []
    index = first - 1
    while index < len(steps) and len(lines) < PAGE:
        item = steps[index]
        stop = index + 1
        count = 1
        gap = 0.0
        if item.category == "工具":
            while stop < len(steps):
                following = stop + int(steps[stop].category == "没有记录")
                if following >= len(steps) or steps[following].what != item.what:
                    break
                if following > stop:
                    gap += steps[stop].end - steps[stop].start
                count += 1
                stop = following + 1
        if count == 1:
            lines.append(item.line(str(index + 1), start))
        else:
            label = f"{item.what} ×{count}"
            if gap:
                label += f"（其中 {gap:.3f} 秒没有记录）"
            combined = Step(item.start, steps[stop - 1].end, label, item.category)
            lines.append(combined.line(f"{index + 1}-{stop}", start))
        index = stop
    if index < len(steps):
        lines.append(f"接着看：trace {anchor} {index + 1}-")
    return lines


class TraceReader:
    def __init__(self, app: ApplicationContainer) -> None:
        self.app = app
        self.db = app.database

    @staticmethod
    def visible(caller: Caller) -> Any:
        return select(Event.id).where(
            person_family_condition(Event.author_person_id, caller.person.principal_id.text),
            Event.direction == "inbound",
            Event.author_kind == "person",
        )

    async def recent(self, caller: Caller, *, page: int = 1, here: bool = False) -> list[Entry]:
        query = (
            select(Entry)
            .options(load_only(Entry.id, Entry.turn_id, Entry.created_at))
            .where(
                Entry.kind.in_(("chat_processing_start", "turn_start")),
                Entry.parent_operation_id.is_(None),
                Entry.expires_at > datetime.now(UTC),
            )
        )
        if here:
            query = query.where(Entry.conversation_id == caller.actor.canonical_conversation_id)
        if scope := current_trace.get():
            query = query.where(Entry.turn_id != scope.turn_id)
        if not caller.superuser:
            query = query.where(Entry.source_event_id.in_(self.visible(caller)))
        async with self.db.read_session() as reader:
            return list(
                await reader.scalars(
                    query.order_by(Entry.id.desc())
                    .offset((page - 1) * PAGE)
                    .limit(1 if here else PAGE + 1)
                )
            )

    async def list_turns(self, caller: Caller, page: int) -> str:
        starts = await self.recent(caller, page=page)
        if not starts:
            return "没有查到可看的执行记录。"
        async with self.db.read_session() as reader:
            query = (
                select(Entry)
                .where(
                    Entry.turn_id.in_([item.turn_id for item in starts]),
                    Entry.kind.in_(_END),
                    Entry.expires_at > datetime.now(UTC),
                )
                .order_by(Entry.id)
            )
            ends = {entry.turn_id: entry for entry in await reader.scalars(query)}
        lines = []
        for start in starts[:PAGE]:
            end = ends.get(start.turn_id)
            duration = f"{_stamp(end) - _stamp(start):.2f} 秒" if end else "时长未知"
            when = start.created_at.replace(tzinfo=UTC).astimezone(self.app.management_facts.zone)
            lines.append(f"{start.id} {when:%m-%d %H:%M:%S} {duration} {result(end)}")
        if len(starts) > PAGE:
            lines.append(f"下一页：trace list {page + 1}")
        return "\n".join(lines)

    async def run(self, caller: Caller, action: str, argument: str) -> str:
        if action == "list":
            return await self.list_turns(caller, page_number(argument) if argument else 1)
        args = argument.split()
        if len(args) > 3:
            raise UsageProblem()
        first = 1
        detail = 0
        page = 1
        if len(args) > 1:
            if args[1].endswith("-"):
                first = page_number(args[1][:-1])
            else:
                detail = page_number(args[1])
                if caller.actor.space_id:
                    raise CommandRefused("private_chat_required", "步骤详情只在私聊里返回。")
            if len(args) == 3:
                page = page_number(args[2])
        if args:
            number = args[0]
        else:
            starts = await self.recent(caller, here=True)
            if not starts:
                raise CommandRefused("not_found", "这个会话没有可看的上一轮记录。")
            number = str(starts[0].id)
        return await self.timeline(number, caller, first=first, detail=detail, page=page)

    async def _read(
        self, number: int | str, caller: Caller | None
    ) -> tuple[list[Entry], list[Any]]:
        now = datetime.now(UTC)
        key = str(number)
        anchor = (
            Entry.id == int(key) if key.isdecimal() and len(key) <= 18 else Entry.work_id == key
        )
        missing = CommandRefused("not_found", "没有找到这轮执行记录，可能已经过期。")
        async with self.db.read_session() as reader:
            start = await reader.scalar(
                select(Entry)
                .options(load_only(Entry.turn_id, Entry.source_event_id))
                .where(anchor, Entry.expires_at > now)
                .order_by(Entry.id)
                .limit(1)
            )
            if start is None:
                raise missing
            own = caller is not None and not caller.superuser
            if caller and own:
                if not await reader.scalar(
                    self.visible(caller).where(Event.id == start.source_event_id)
                ):
                    raise others_refused()
            # The same original event may resume in more than one activation.
            where = (
                Entry.source_event_id == start.source_event_id
                if start.source_event_id
                else Entry.turn_id == start.turn_id
            )
            entries = list(
                await reader.scalars(
                    select(Entry)
                    .where(
                        where,
                        Entry.expires_at > now,
                        Entry.kind.in_((*_STEPS, "tool_end", "tool_error")),
                    )
                    .order_by(Entry.id)
                )
            )
            if not entries:
                raise missing
            work_ids = {entry.work_id for entry in entries if entry.work_id}
            if not work_ids:
                return entries, []
            conditions = await reader.execute(
                select(
                    waits.c.created, waits.c.updated, waits.c.status, waits.c.conditions_json
                ).where(
                    waits.c.work_id.in_(work_ids),
                    waits.c.conversation_id.in_({e.conversation_id for e in entries}),
                )
            )
            return entries, list(conditions)

    async def timeline(
        self,
        number: int | str,
        caller: Caller | None = None,
        *,
        first: int = 1,
        detail: int = 0,
        page: int = 1,
    ) -> str:
        entries, conditions = await self._read(number, caller)
        last = entries[-1]
        turns = {entry.turn_id for entry in entries}
        trace = self.app.models.traces
        live = bool(
            trace
            and last.conversation_id
            and any(span.turn_id in turns for span in trace.live_spans(last.conversation_id))
        )
        current = datetime.now(UTC).timestamp()
        names = {
            p.model: f"{p.id}（{p.model}）"
            for p in self.app.models.router.catalog.profiles.values()
            if ModelCapability.TOOLS in p.capabilities
        }
        parts = _events(entries, current, live, names)
        waiting = False
        for begin, finish, status, raw in conditions:
            if begin < _stamp(entries[0]):
                continue
            name = "、".join(_WAIT.get(item["kind"], item["kind"]) for item in json.loads(raw))
            active = status == "active"
            waiting |= active
            parts.append(Step(begin, current if active else finish, "等待 " + name, "等待"))
        start = min([_stamp(entries[0]), *(step.start for step in parts)])
        end = max([_stamp(last), *(step.end for step in parts)])
        steps, total = _partition(parts, start, end)
        anchor = entries[0].id
        if detail:
            if detail > len(steps):
                raise UsageProblem("没有这一步。")
            return self._detail(anchor, steps[detail - 1], entries, detail, page)
        finished = next(
            (e for e in reversed(entries) if e.kind in _END and e.turn_id == last.turn_id), None
        )
        status = "执行中" if live else "等待中" if waiting else result(finished)
        delivered = sum(1 for e in entries if e.kind == "social_delivery" and e.delivered_event_id)
        sent = f"发出 {delivered} 条" if delivered else "没有发出消息的送达记录"
        lines = [f"编号 {anchor}  {status}，{sent}", *_page(steps, first, start, anchor)]
        if live or waiting:
            lines.append(
                "现在："
                + next(
                    (step.what for step in reversed(steps) if step.category != "没有记录"),
                    "没有步骤记录",
                )
            )
        return "\n".join([*lines, total])

    @staticmethod
    def _detail(anchor: int, item: Step, entries: list[Entry], number: int, page: int) -> str:
        entry = item.entry
        text = item.what
        if entry and entry.kind == "tool_start":
            end = next(
                (
                    e
                    for e in entries
                    if e.operation_id == entry.operation_id and e.kind in {"tool_end", "tool_error"}
                ),
                None,
            )
            arguments = data(entry).get("call", {}).get("function", {}).get("arguments")
            output = data(end) if end else {}
            outcome = output.get("result", output.get("error_category", "没有记录"))
            text += f"\n参数：{arguments}\n结果：{outcome}"
        elif entry and entry.kind in {
            "model_phases",
            "social_delivery",
            "conversation_lock",
            "chat_preparation",
            "tool_disposition",
        }:
            info = data(entry)
            fields = (
                "task",
                "route_hops",
                "outcome",
                "logical_call_seconds",
                "exclusive_seconds",
                "http_seconds",
                "transport_seconds",
                "image_encode_seconds",
                "call_api_seconds",
                "nested_seconds",
                "prompt_tokens",
                "completion_tokens",
                "error_category",
                "stage_seconds",
                "error_code",
                "reused",
                "executed",
            )
            if details := {k: info[k] for k in fields if k in info}:
                text += "\n" + json.dumps(details, ensure_ascii=False, indent=2)
        content = redact_sensitive_text(text)
        offset = (page - 1) * 1200
        return content[offset : offset + 1200] + (
            f"\n下一页：trace {anchor} {number} {page + 1}" if len(content) > offset + 1200 else ""
        )
