"""Delegation and observation records: Works a native agent executes, with no Yuki loop.

A delegation is a child Work of the Work that asked for it; an observation is a root
Work of the conversation that asked for it (taskbook §4.1, §4.3). Both carry their
executor in ``runtime_subagents.executor_json`` so neither scheduler starts Main for
them. Their state is settled deterministically from native facts; only decision
facts reach a model: the parent Work for a delegation, a one-off notice Work in the
original conversation for an observation.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import ColumnElement, Select, case, func, or_, select, true, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.external_agents.capabilities import delegation_capabilities, input_refusal
from yuki.external_agents.cards import encode_card, native_error
from yuki.external_agents.db_models import (
    AgentEventModel,
    AgentGrantModel,
    AgentInstanceModel,
    AgentOperationModel,
    AgentSessionModel,
)
from yuki.external_agents.model_usage import ASSISTANT, ASSISTANT_FIELDS, assistant_reports
from yuki.persistence.database import Database
from yuki.runtime.subagent_schema import RESULT_EVENT, children, current_result, result_revision
from yuki.runtime.work_query_schema import work_statuses
from yuki.runtime.work_repository import (
    TERMINAL,
    WorkConflict,
    WorkLease,
    WorkRepository,
    deliver_notices,
    move_work,
    queue_work,
    waiting_for_another_run,
)
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_source import WorkSource, parse_work_source
from yuki.runtime.work_wait_schema import waits

OWNING = frozenset({"delegate", "takeover"})
# The ended states a turn the native owner starts by itself reopens (a cancelled record
# stays cancelled): only these can still bring a next result.
FOLLOWED = ("completed", "failed")
_REQUESTS = frozenset({"permission", "question"})
_RUNNING_REASONS = frozenset({None, "native_executor", "native_followup", "native_request"})
_TERMINAL_NATIVE = {
    "completed": "completed",
    "succeeded": "completed",
    "failed": "failed",
    "cancelled": "cancelled",
    "interrupted": "cancelled",
}


def native_prompt(brief: dict[str, Any]) -> str:
    """The delegated text, built only from the brief the model wrote."""
    parts = [str(brief["goal"]).strip()]
    if brief.get("context"):
        parts.append(f"资料：{brief['context']}")
    if brief.get("acceptance"):
        parts.append(f"验收：{brief['acceptance']}")
    if brief.get("files"):
        parts.append("相关文件：" + "、".join(str(item) for item in brief["files"]))
    return "\n\n".join(parts)


def delegation_state(state: str, reason: str | None) -> str:
    """Card state: Yuki's settlement, not a native status string.

    While waiting on its executor, any recorded loss fact (device offline, a lost SDK
    or ACP process, an unknown result) makes the record unknown, never running.
    """
    if state == "waiting_user":
        return "waiting"
    if state in TERMINAL:
        return state
    if reason in _RUNNING_REASONS:
        return "running"
    return "unknown"


def resolution_key(payload: dict[str, Any]) -> str | None:
    """The native request a progress fact says is resolved (by anyone)."""
    if payload.get("permission_resolved") is not None:
        return str(payload["permission_resolved"])
    native = payload.get("native")
    if payload.get("native_method") == "serverRequest/resolved" and isinstance(native, dict):
        return str(native.get("requestId"))
    return None


def _asks_or_resolves() -> ColumnElement[bool]:
    """In SQL, the only events a list of open requests is made of: a request, or a fact
    with a :func:`resolution_key`. Everything else is progress, whole files included."""
    stored = AgentEventModel.payload_json
    return or_(
        AgentEventModel.kind.in_(_REQUESTS),
        func.json_extract(stored, "$.payload.permission_resolved").is_not(None),
        func.json_extract(stored, "$.payload.native_method") == "serverRequest/resolved",
    )


def _ids(ids: Iterable[str]) -> Any:
    # Home can include more IDs than SQLite accepts as bind variables.
    values = func.json_each(json.dumps(tuple(ids))).table_valued("value")
    return select(values.c.value)


class Delegations:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.works = WorkRepository(database)

    # ---- creation -------------------------------------------------------------

    async def create(
        self,
        lease: WorkLease,
        *,
        parent_id: str | None,
        key: str,
        goal: str,
        brief: dict[str, Any],
        executor: dict[str, Any],
        source: WorkSource,
    ) -> str:
        """Register the record before any native dispatch; idempotent by call key."""
        encoded_brief = json.dumps(brief, ensure_ascii=False, sort_keys=True)
        encoded_executor = json.dumps(executor, ensure_ascii=False, sort_keys=True)
        identity = str(uuid4())
        record_source = source.for_worker(identity, parent_id)
        async with self.database.immediate_session() as session:
            await self.works._assert_lease(session, lease)
            previous = (
                (await session.execute(select(children).where(children.c.source_key == key)))
                .mappings()
                .first()
            )
            if previous is not None:
                if (
                    previous["brief_json"] != encoded_brief
                    or previous["executor_json"] != encoded_executor
                ):
                    raise WorkConflict("subagent_start_conflict")
                return str(previous["work_id"])
            if parent_id is not None:
                parent = (
                    (await session.execute(select(work).where(work.c.id == parent_id)))
                    .mappings()
                    .one()
                )
                if (
                    parent["conversation_id"] != lease.conversation_id
                    or parent["generation"] != lease.generation
                    or parent["state"] in TERMINAL
                ):
                    raise WorkConflict("subagent_parent_unavailable")
            if executor["relationship"] in OWNING and executor.get("session_id"):
                owner = await self.session_owner(session, executor["session_id"])
                if owner is not None:
                    raise DelegationConflict(owner)
            await self.works.accept_in_session(
                session,
                lease,
                identity=identity,
                parent_work_id=parent_id,
                source_key=f"executor:{identity}",
                source=record_source,
                prepared_source_json=record_source.encode(),
                goal=goal,
                # No Yuki loop ever runs it: it waits on its native executor from the start.
                initial_state="waiting_external",
                reason="native_executor",
            )
            await session.execute(
                insert(children).values(
                    work_id=identity,
                    source_key=key,
                    brief_json=encoded_brief,
                    executor_json=encoded_executor,
                )
            )
        return identity

    @staticmethod
    async def session_owner(session: AsyncSession, session_id: str) -> str | None:
        """The live delegation that owns this native session, if any (a fact, not a cap)."""
        value = await session.scalar(select(Delegations._live_owner(session_id)))
        return str(value) if value is not None else None

    @staticmethod
    def _live_owner(session_id: Any) -> Any:
        # Executor declarations have no session index. Read the open set once
        # even when the caller is looking up many session waits.
        assigned = func.json_extract(children.c.executor_json, "$.session_id")
        declarations = (
            select(work.c.id, assigned.label("session_id"))
            .join(children, children.c.work_id == work.c.id)
            .where(
                work.c.state.in_(work_statuses("active")),
                children.c.executor_json.is_not(None),
                func.json_extract(children.c.executor_json, "$.relationship").in_(tuple(OWNING)),
                assigned.is_not(None),
            )
            .cte("declared_owners")
            .prefix_with("MATERIALIZED")
        )
        owner = select(declarations.c.id).where(declarations.c.session_id == session_id).limit(1)
        bound = (
            select(AgentOperationModel.work_id)
            .join(children, children.c.work_id == AgentOperationModel.work_id)
            .join(work, work.c.id == AgentOperationModel.work_id)
            .where(
                AgentOperationModel.session_id == session_id,
                work.c.state.not_in(TERMINAL),
                func.json_extract(children.c.executor_json, "$.relationship").in_(tuple(OWNING)),
            )
            .limit(1)
        )
        return func.coalesce(owner.scalar_subquery(), bound.scalar_subquery())

    @classmethod
    async def can_follow(cls, session: AsyncSession, owner: AgentOperationModel) -> bool:
        """Only the original, still attached session owner can start a follow-up."""
        current = await session.get(AgentOperationModel, owner.id)
        if current is None or current.detached_at is not None:
            return False
        if owner.session_id is None:
            return True
        holder = await cls.session_owner(session, owner.session_id)
        if holder is not None and holder != owner.work_id:
            return False
        latest = await session.scalar(_session_input(owner.session_id))
        if latest is None:
            return True
        return bool(
            latest.work_id == owner.work_id
            and json.loads(latest.source_json).get("delegation_parent_id")
            == json.loads(owner.source_json).get("delegation_parent_id")
        )

    async def executor(self, work_id: str) -> dict[str, Any] | None:
        async with self.database.read_session() as reader:
            return await executor_of(reader, work_id)

    # ---- settlement inside the event writer -------------------------------------

    async def settle(  # noqa: C901
        self,
        session: AsyncSession,
        operation: AgentOperationModel,
        executor: dict[str, Any],
        *,
        event_id: str,
        kind: str,
        payload: dict[str, Any],
        state: dict[str, Any],
        card: str,
        request_key: str | None,
    ) -> None:
        """Apply one wake-class native fact to its record (same writer as the event)."""
        record = (
            (await session.execute(select(work).where(work.c.id == operation.work_id)))
            .mappings()
            .first()
        )
        if record is None or record["state"] in TERMINAL:
            return  # Late facts never revive an ended record.
        if record["state"] == "suspended" and not final_receipt(state):
            # The original fact remains on the execution. Resume reads pending
            # decisions again without sending another prompt or opening a new turn.
            return
        parent_id = json.loads(operation.source_json).get("delegation_parent_id")
        if parent_id and parent_id != record["parent_work_id"]:
            return
        scope = (
            hashlib.sha256(
                json.dumps([operation.id, payload.get("connection_id"), request_key]).encode()
            ).hexdigest()
            if request_key is not None
            else None
        )
        if executor["relationship"] == "observe":
            await self._observed(
                session, record, executor, kind, payload, state, card, event_id, scope
            )
            return
        now = time.time()
        grant_id = executor.get("grant_id")
        if kind == "permission" and grant_id and await _resource_owner_answers(session, operation):
            # A resource approval on a shared instance belongs to its owner (Desktop).
            # The grantee's Work keeps waiting for the result; nobody is woken for it.
            await session.execute(
                update(work)
                .where(work.c.id == record["id"], work.c.state.not_in(TERMINAL))
                .values(reason="resource_owner_approval", updated=now)
            )
            return
        if kind in _REQUESTS and grant_id and await _share_ended(session, grant_id):
            # Nobody can answer it any more (every respond is share_revoked): its text is
            # not forwarded and the record keeps waiting for its run, not for an answer.
            withheld = json.dumps(
                {
                    "kind": "external_agent_card",
                    "event": kind,
                    "operation_id": operation.id,
                    "withheld": "share_revoked",
                    "detail": "机主已撤销这项授权；撤销后原生 Agent 提出的请求不转交、"
                    "也不能再回答。在途执行以原操作回执结束，不再需要就 cancel 这项委派。",
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            await self._tell_parent(
                session,
                record,
                f"delegation:{record['id']}:{scope}:withheld:{request_key or event_id}"[:256],
                withheld,
            )
            return
        if kind in _REQUESTS:
            await session.execute(
                move_work(
                    work.c.id == record["id"],
                    work.c.state.not_in(TERMINAL),
                    state="waiting_user",
                    reason="native_request",
                )
            )
            # A re-delivered native request (same id, new event) is told once.
            await self._tell_parent(
                session,
                record,
                f"delegation:{record['id']}:{scope}:request:{request_key or event_id}"[:256],
                card,
                request=True,
            )
            return
        if final_receipt(state):
            if await turns_out(session, record["id"], besides=operation.id):
                return
            if grant_id and await _share_ended(session, grant_id):
                # Settled by the original operation; text the grantee was never given
                # before revocation is not forwarded to the parent or the group.
                card = json.dumps(
                    {
                        "kind": "external_agent_card",
                        "event": kind,
                        "operation_id": operation.id,
                        "status": state.get("status"),
                        "withheld": "share_revoked",
                        "detail": "机主已撤销这项授权；这份迟到结果按原操作结算，正文不再转交。",
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
            native = str(state.get("status") or "")
            ending = _TERMINAL_NATIVE.get(native, "failed" if state.get("error") else None)
            if ending is None:
                return
            checkpoint = (
                func.json_set(work.c.checkpoint_json, "$.sync_result", card)
                if ending == "completed"
                else func.json_set(work.c.checkpoint_json, "$.reason", card)
            )
            await session.execute(
                move_work(
                    work.c.id == record["id"],
                    work.c.state.not_in(TERMINAL),
                    state=ending,
                    reason=None if ending == "completed" else f"native_{native or 'error'}"[:128],
                    checkpoint_json=checkpoint,
                )
            )
            await self._publish_result(session, record["id"], ending, card, event_id)
            return
        # The executor is gone or its result is unknown: told once per fact, never failed.
        reason = str(payload.get("reason") or "executor_lost")[:128]
        await session.execute(
            update(work)
            .where(work.c.id == record["id"], work.c.state.not_in(TERMINAL))
            .values(reason=reason, updated=now)
        )
        await self._tell_parent(
            session, record, f"delegation:{record['id']}:lost:{operation.id}"[:256], card
        )

    @staticmethod
    async def _publish_result(
        session: AsyncSession, record_id: str, state: str, card: str, event_id: str
    ) -> None:
        """The result card reaches the parent in the same writer as the settlement.

        Same input (key, shape) and notification watermark as the ordinary subtask
        result path, so the wake that delivers the parent's wait already carries the
        card (taskbook §5.2 P3) and the maintenance pass has nothing left to publish.
        """
        row = (
            (
                await session.execute(
                    select(
                        work.c.revision,
                        work.c.parent_work_id,
                        work.c.conversation_id,
                        work.c.generation,
                    ).where(work.c.id == record_id)
                )
            )
            .mappings()
            .one()
        )
        if row["parent_work_id"] is None:
            return
        text = json.dumps(
            {
                "child_id": record_id,
                "detail": (
                    "这是编码 Agent 本轮回执。按原目标核对成果。"
                    '明细用 get_tasks(id=子项ID, view="timeline") 查时间线，不反复催它继续。'
                    '还要它的下一份结果就 wait(for=[{"run": id}])：能接续时等已读之后的下一份，'
                    "不能接续时随即以现有终态唤醒（信号条件带 native_terminal）；"
                    "all 按登记时状态：已结束即满足，运行中等这次运行结束。"
                    "只列还需要结果的项。"
                ),
                "state": state,
                "text": card,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        await deliver_notices(
            session,
            [
                {
                    "conversation_id": row["conversation_id"],
                    "generation": row["generation"],
                    "source_key": f"worker-result:{record_id}:{row['revision']}",
                    "work_id": row["parent_work_id"],
                    "kind": "subagent",
                    "payload_json": json.dumps({"text": text}, ensure_ascii=False, sort_keys=True),
                }
            ],
            run_result=True,
        )
        await session.execute(
            update(children)
            .where(children.c.work_id == record_id)
            .values(
                notified_revision=row["revision"],
                result_json=json.dumps(
                    {"child_id": record_id, "state": state, "text": card, RESULT_EVENT: event_id},
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            )
        )

    async def resolved(self, session: AsyncSession, operation: AgentOperationModel) -> None:
        """A request was answered (by anyone): the delegation runs again once none is left.

        Reads only this record's own requests and answers (indexed by its operations).
        """
        if operation.work_id is None:
            return
        if await pending_requests(session, operation.work_id, "delegate"):
            return
        await session.execute(
            move_work(
                work.c.id == operation.work_id,
                or_(
                    work.c.state == "waiting_user",
                    work.c.reason == "resource_owner_approval",
                ),
                work.c.state.not_in(TERMINAL),
                state="waiting_external",
                reason="native_executor",
            )
        )

    async def unowned(
        self, session: AsyncSession, session_id: str, event: dict[str, Any], permission_id: str
    ) -> None:
        """A wait no operation received goes to the record that last held the session.

        Only metadata was uploaded, so it is answerable only with deny (§4.5, §15.2 #9):
        a delegation's parent gets the card; an observation's user is told where it is.
        A session that record released is not asked about: the release settles it (#645).
        """
        from yuki.external_agents.cards import external_agent_card

        if await release_in_effect(session, session_id) is not None:
            return  # Given back: the release settles the wait (#645).
        last = await last_holder(session, session_id)
        if last is None:
            return
        record = (await session.execute(select(work).where(work.c.id == last))).mappings().first()
        executor = await executor_of(session, last)
        if record is None or executor is None or record["state"] == "suspended":
            return
        observe = executor["relationship"] == "observe"
        payload = event["payload"]
        card = external_agent_card(
            event=event["kind"],
            operation_id=None,
            run_id=None,
            relationship="observe" if observe else "unowned",
            status="requires_action",
            payload={key: payload[key] for key in ("tool", "options") if key in payload},
            permission_id=None if observe else permission_id,
            session_id=session_id,
            read={"get_tasks": {"id": last}},
        )
        key = f"unowned:{payload.get('native_request_id') or event['event_id']}"
        if observe:
            await self._notice(session, record, key, card)
        else:
            await self._tell_parent(
                session, record, f"delegation:{last}:{key}"[:256], card, request=True
            )

    async def device_offline(
        self, session: AsyncSession, operation: AgentOperationModel, event_id: str, card: str
    ) -> None:
        record = (
            (await session.execute(select(work).where(work.c.id == operation.work_id)))
            .mappings()
            .first()
        )
        if record is None or record["state"] in TERMINAL or record["state"] == "suspended":
            return
        executor = await executor_of(session, record["id"])
        await session.execute(
            update(work)
            .where(work.c.id == record["id"])
            .values(reason="device_offline", updated=time.time())
        )
        if executor is not None and executor["relationship"] == "observe":
            await self._notice(session, record, f"{event_id}:{record['id']}", card)
        else:
            await self._tell_parent(session, record, f"delegation:{record['id']}:{event_id}", card)

    async def idle_offline(
        self, session: AsyncSession, record_id: str, event_id: str, card: str
    ) -> None:
        """An ended record's device went away while its parent waits for its next result.

        Same card key as a running record's offline fact (once per connection); the
        ended record keeps its state and reason.
        """
        record = (
            (await session.execute(select(work).where(work.c.id == record_id))).mappings().one()
        )
        await self._tell_parent(session, record, f"delegation:{record_id}:{event_id}", card)

    async def device_online(self, session: AsyncSession, work_id: str) -> None:
        await session.execute(
            update(work)
            .where(work.c.id == work_id, work.c.reason == "device_offline")
            .values(reason="native_executor", updated=time.time())
        )

    async def _tell_parent(
        self,
        session: AsyncSession,
        record: Any,
        source_key: str,
        card: str,
        *,
        wake: bool = True,
        request: bool = False,
    ) -> None:
        """Deliver a card to the parent as the child's own question would be."""
        parent_id = record["parent_work_id"]
        if parent_id is None:
            return
        parent = (
            (await session.execute(select(work).where(work.c.id == parent_id))).mappings().first()
        )
        if parent is None:
            return
        created = await session.scalar(
            insert(inputs)
            .values(
                conversation_id=parent["conversation_id"],
                generation=parent["generation"],
                source_key=source_key,
                work_id=parent_id,
                kind="subagent",
                ready=True,
                payload_json=json.dumps(
                    {"text": card, "child_id": record["id"]}, ensure_ascii=False, sort_keys=True
                ),
                created=time.time(),
            )
            .on_conflict_do_nothing(index_elements=[inputs.c.source_key])
            .returning(inputs.c.id)
        )
        # A suspended or ended parent keeps the card without being revived (§4.6).
        if (
            not wake
            or created is None
            or parent["state"] not in {"waiting_external", "waiting_user"}
            or (
                request
                and await session.scalar(
                    select(waiting_for_another_run(parent_id, record["id"], card))
                )
            )
        ):
            return
        await session.execute(
            update(waits)
            .where(waits.c.work_id == parent_id, waits.c.status == "active")
            .values(status="cancelled", updated=time.time())
        )
        await queue_work(
            session,
            work.c.id == parent_id,
            work.c.state.in_(("waiting_external", "waiting_user")),
            reason="delegation_requires_action",
            checkpoint_json=func.json_remove(work.c.checkpoint_json, "$.accepted_control"),
        )

    async def _observed(
        self,
        session: AsyncSession,
        record: Any,
        executor: dict[str, Any],
        kind: str,
        payload: dict[str, Any],
        state: dict[str, Any],
        card: str,
        event_id: str,
        request_key: str | None,
    ) -> None:
        """Observation wakes narrowly: requests once, whole-turn failure, a lost executor."""
        if kind in _REQUESTS:
            await self._notice(session, record, f"request:{request_key or event_id}", card)
            return
        if (
            payload.get("reason") in {"session_not_found", "not_live"}
            or state.get("pending") is False
        ):
            # The observed session is gone: the observation ends with it (Q3).
            await session.execute(
                move_work(
                    work.c.id == record["id"],
                    work.c.state.not_in(TERMINAL),
                    state="cancelled",
                    reason="observed_session_gone",
                )
            )
        await self._notice(session, record, f"fact:{event_id}", card)

    async def observed_turn_end(
        self,
        session: AsyncSession,
        operation: AgentOperationModel,
        event_id: str,
        payload: dict[str, Any],
        card_text: str,
    ) -> None:
        """Turn end of an observed session: a failed turn always, a finished one on request."""
        if operation.work_id is None:
            return
        executor = await executor_of(session, operation.work_id)
        if executor is None or executor["relationship"] != "observe":
            return
        status = str(payload.get("execution_status") or "")
        if status == "failed" or (status == "completed" and executor.get("notify_turn_end")):
            record = (
                (await session.execute(select(work).where(work.c.id == operation.work_id)))
                .mappings()
                .first()
            )
            if record is not None and record["state"] not in TERMINAL:
                await self._notice(session, record, f"turn:{event_id}", card_text)

    async def _notice(self, session: AsyncSession, record: Any, key: str, card: str) -> None:
        """One ordinary Main in the original conversation tells the user (no loop here)."""
        if record["state"] == "suspended":
            return
        source = parse_work_source(record["source_json"]).for_notice(record["id"])
        source_key = f"observe-notice:{record['id']}:{key}"[:256]
        identity = str(uuid5(NAMESPACE_URL, f"yuki:{source_key}"))
        now = time.time()
        # A notice not yet started takes the new fact too: one Main tells both (§4.5).
        waiting = await session.scalar(
            select(work.c.id).where(
                work.c.conversation_id == record["conversation_id"],
                work.c.state == "queued",
                work.c.source_key.like(f"observe-notice:{record['id']}:%"),
            )
        )
        if waiting is not None:
            await session.execute(
                insert(inputs)
                .values(
                    conversation_id=record["conversation_id"],
                    generation=record["generation"],
                    source_key=f"{source_key}:card"[:256],
                    work_id=waiting,
                    kind="control",
                    ready=True,
                    payload_json=json.dumps({"text": card}, ensure_ascii=False, sort_keys=True),
                    created=now,
                )
                .on_conflict_do_nothing(index_elements=[inputs.c.source_key])
            )
            return
        inserted = await session.scalar(
            insert(work)
            .values(
                id=identity,
                conversation_id=record["conversation_id"],
                generation=record["generation"],
                source_key=source_key,
                source_json=source.encode(),
                goal=(
                    f"告诉用户观察记录 {record['id']} 的新情况：只说明发生了什么、在哪里处理；"
                    "不向被观察的会话发送输入，也不回答或拒绝它的请求。"
                ),
                checkpoint_json="{}",
                state="queued",
                created=now,
                updated=now,
            )
            .on_conflict_do_nothing(index_elements=[work.c.source_key])
            .returning(work.c.id)
        )
        if inserted is None:
            return
        await session.execute(
            insert(inputs)
            .values(
                conversation_id=record["conversation_id"],
                generation=record["generation"],
                source_key=f"{source_key}:card"[:256],
                work_id=identity,
                kind="control",
                ready=True,
                payload_json=json.dumps({"text": card}, ensure_ascii=False, sort_keys=True),
                created=now,
            )
            .on_conflict_do_nothing(index_elements=[inputs.c.source_key])
        )

    # ---- projection ---------------------------------------------------------------

    async def card(
        self,
        reader: AsyncSession,
        work_id: str,
        held_owners: Callable[[str, str], frozenset[str] | None] | None = None,
        declared: Callable[[str, str], list[str] | None] | None = None,
    ) -> dict[str, Any] | None:
        """The bounded card of one record, as get_tasks and the Client API show it.

        With ``held_owners`` (the live connections' own statement) an ended record's
        status line says whether its native owner can still bring a next result, the
        fact a parent needs to choose ``wait(for=[{"run": id}])`` over a timer or its own watcher.
        """
        cards = await self.cards(
            reader, (work_id,), detail=True, held_owners=held_owners, declared=declared
        )
        return cards.get(work_id)

    async def cards(
        self,
        reader: AsyncSession,
        ids: Sequence[str],
        *,
        detail: bool = False,
        held_owners: Callable[[str, str], frozenset[str] | None] | None = None,
        declared: Callable[[str, str], list[str] | None] | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Read one set of facts for all the requested records in this snapshot.

        The Client API needs just the public projection. Only get_tasks reads the
        model usage, operation receipts and live owner information for one record.
        """
        executor_json = children.c.executor_json
        rows = (
            (
                await reader.execute(
                    select(
                        work.c.id,
                        delegation_work_state(),
                        work.c.reason,
                        executor_json,
                        AgentInstanceModel,
                        AgentGrantModel.revoked_at,
                        AgentGrantModel.label.label("shared_name"),
                    )
                    .select_from(children)
                    .join(work, work.c.id == children.c.work_id)
                    .outerjoin(
                        AgentInstanceModel,
                        AgentInstanceModel.id == func.json_extract(executor_json, "$.instance_id"),
                    )
                    .outerjoin(
                        AgentGrantModel,
                        AgentGrantModel.id == func.json_extract(executor_json, "$.grant_id"),
                    )
                    .where(children.c.work_id.in_(_ids(ids)), executor_json.is_not(None))
                )
            )
            .mappings()
            .all()
        )
        if not rows:
            return {}
        executors = {r["id"]: json.loads(r["executor_json"]) for r in rows}
        revoked = {r["id"] for r in rows if r["revoked_at"] is not None}
        pending = await _pending(
            reader, {k: v["relationship"] for k, v in executors.items()}, revoked
        )
        boundaries = await _result_boundaries(
            reader, [r["id"] for r in rows if r["state"] in TERMINAL]
        )
        counts, facts = await _card_events(reader, executors, boundaries, detail)
        op = AgentOperationModel
        operations: dict[str, list[Row[Any]]] = defaultdict(list)
        query = select(op.work_id, op.session_id, _outstanding().label("outstanding"))
        if detail:
            query = query.add_columns(
                func.json_extract(op.result_json, "$.accepted_model").label("model")
            )
        for item in await reader.execute(
            query.where(op.work_id.in_(_ids(executors))).order_by(op.created_at, op.id)
        ):
            operations[item.work_id].append(item)

        cards = {}
        for row in rows:
            key = row["id"]
            executor = executors[key]
            events, last_event, late = counts.get(key, (0, None, 0))
            background = background_tasks(facts[key])
            card = _summary(
                row,
                executor,
                operations[key],
                key in revoked,
                pending[key],
                background,
                last_event,
                late,
            )
            if detail:
                models, usage = assistant_reports(facts[key])
                accepted = {item.model for item in operations[key] if isinstance(item.model, str)}
                card.update(
                    scope=executor.get("scope"),
                    counts={"operations": len(operations[key]), "events": events},
                    background=background,
                    models={
                        "requested": executor.get("model", "unknown"),
                        "scope": executor.get("model_scope", "unknown"),
                        "accepted": sorted(accepted) or "unknown",
                        **models,
                    },
                    request_usage=usage,
                    read={"get_tasks": {"id": key}},
                )
                if key in boundaries:
                    card["after_result"] = {"events": late}
                if declared is not None:
                    await _input_options(
                        reader,
                        card,
                        row[AgentInstanceModel],
                        executor,
                        key in revoked,
                        operations[key],
                        declared,
                    )
                await _add_owner_status(
                    reader, card, row[AgentInstanceModel], key in revoked, held_owners
                )
            card["executor"]["capabilities"] = delegation_capabilities(
                executor, card["executor"]["capabilities"]
            )
            cards[key] = card
        return cards

    async def timeline(
        self, reader: AsyncSession, work_id: str, cursor: int | None, limit: int
    ) -> dict[str, Any]:
        """Dispatch, receipts, native facts and who answered, read from original rows.

        Newest first: the first page holds the latest facts, ``next_cursor`` pages to
        older ones until every event was read once.
        """
        operations = list(
            await reader.scalars(
                select(AgentOperationModel)
                .where(AgentOperationModel.work_id == work_id)
                .order_by(AgentOperationModel.created_at, AgentOperationModel.id)
            )
        )
        query = (
            select(AgentEventModel)
            .join(AgentOperationModel, AgentOperationModel.id == AgentEventModel.operation_id)
            .where(AgentOperationModel.work_id == work_id)
        )
        if cursor is not None:
            query = query.where(AgentEventModel.id < cursor)
        revoked = await _share_revoked_at(reader, work_id)
        if revoked is not None:
            # A revoked share forwards nothing new: later native facts stay with the owner.
            query = query.where(AgentEventModel.created_at <= revoked)
        # One row past the page tells whether an older one exists: an exactly full last
        # page ends the paging itself, with no empty read after it.
        rows = list(
            await reader.scalars(query.order_by(AgentEventModel.id.desc()).limit(limit + 1))
        )
        older, rows = len(rows) > limit, rows[:limit]
        # Only the current result's own settling event: a later round still running
        # keeps the earlier event unmarked, and a result no native event settled has none.
        settled_by = await reader.scalar(
            select(func.json_extract(children.c.result_json, f"$.{RESULT_EVENT}"))
            .join(work, work.c.id == children.c.work_id)
            .where(children.c.work_id == work_id, current_result)
        )
        return {
            "order": "newest_first",
            "operations": [
                operation_entry(item, revoked=revoked is not None) for item in operations
            ],
            "events": [
                {
                    "cursor": row.id,
                    "kind": row.kind,
                    "operation_id": row.operation_id,
                    "received_at": row.created_at.replace(tzinfo=UTC).isoformat(),
                    "payload": json.loads(row.payload_json).get("payload"),
                    **({"permission_id": str(row.id)} if row.kind in _REQUESTS else {}),
                    # The native result this round's result card was settled from.
                    **({"result": True} if row.event_id == settled_by else {}),
                }
                for row in rows
            ],
            # A string, as get_tasks declares its cursor: fed back exactly as returned.
            "next_cursor": str(rows[-1].id) if older else None,
            **(
                {"share_revoked_at": revoked.replace(tzinfo=UTC).isoformat()}
                if revoked is not None
                else {}
            ),
        }


class DelegationConflict(ValueError):
    """Another live delegation owns this native session (one owner per session)."""

    def __init__(self, owner: str) -> None:
        super().__init__("conflict")
        self.owner = owner


def operation_entry(item: AgentOperationModel, *, revoked: bool = False) -> dict[str, Any]:
    from yuki.external_agents.repository import execution_key

    source = json.loads(item.source_json)
    command = json.loads(item.command_json)
    result = json.loads(item.result_json or "{}")
    entry: dict[str, Any] = {
        "operation_id": item.id,
        "run_id": item.run_id,
        "parent_work_id": source.get("delegation_parent_id"),
        "action": item.action,
        "status": result.get("status", "unknown"),
        "pending": result.get("pending", True),
        "created_at": item.created_at.replace(tzinfo=UTC).isoformat(),
        "actor_person_id": item.actor_person_id,
    }
    if item.action in {"queue", "steer"} and not revoked:
        # The operation can be registered long before the connector's first answer.
        if not result:
            entry["status"] = "submitted"
        entry.update(
            admitted=result.get("admitted"),
            executed=result.get("executed"),
            disposition=result.get("disposition"),
            native_error=native_error(result),
            target_operation_id=command.get("arguments", {}).get("operation_id"),
        )
        if item.session_id and (merged := result.get("merged_into_execution")):
            entry["merged_into_execution"] = execution_key(item.session_id, merged)
    if item.action in {"prompt", "queue", "followup"}:
        arguments = command.get("arguments", {})
        if item.session_id and item.native_execution_id:
            entry["execution_id"] = execution_key(item.session_id, item.native_execution_id)
        entry.update(
            reason=result.get("reason")
            if not revoked and result.get("status") == "unknown"
            else None,
            requested_model=arguments.get("model"),
            model_scope=arguments.get("model_scope"),
            accepted_model=result.get("accepted_model"),
            reported_usage=result.get("usage"),
            model_usage=result.get("model_usage"),
            total_cost_usd=result.get("total_cost_usd"),
        )
    if item.action == "respond":
        arguments = command.get("arguments", {})
        entry.update(
            answered_by={"desktop": "user", "resource_owner": "resource_owner"}.get(
                source.get("answered_via"), "yuki"
            ),
            answered_via=source.get("answered_via", "yuki"),
            option=arguments.get("option_id") or arguments.get("decision"),
            reason=source.get("answer_reason"),
            request=source.get("answer_request"),
            error=result.get("error"),
        )
    return {key: value for key, value in entry.items() if value is not None}


def _summary(
    row: Mapping[Any, Any],
    executor: dict[str, Any],
    operations: list[Row[Any]],
    revoked: bool,
    pending: list[dict[str, Any]],
    background: dict[str, Any] | str,
    last_event: datetime | None,
    late: int,
) -> dict[str, Any]:
    work_id = row["id"]
    instance = row[AgentInstanceModel]
    catalog = json.loads(instance.catalog_json) if instance is not None else {}
    session_id = executor.get("session_id") or next(
        (item.session_id for item in reversed(operations) if item.session_id), None
    )
    outstanding = any(op.outstanding for op in operations)
    state = delegation_state(row["state"], row["reason"])
    grant = executor.get("grant_id")
    agent = row["shared_name"] if grant else catalog.get("label") or executor.get("agent_label")
    ended = {"completed": "已完成", "failed": "已失败", "cancelled": "已结束"}
    status_line = {
        "running": f"{agent} 正在运行",
        "waiting": f"{agent} 在等待回答",
        "unknown": f"{agent} 状态未知（{row['reason']}）",
    }.get(state, f"{agent} {ended.get(state, state)}")
    if state == "unknown" and not outstanding:
        status_line = (
            f"{agent} 这一轮断了，结果未知（{row['reason']}）："
            "没有重发，不会再有这一轮的结果，可以在原会话接着做"
        )
    if late:
        status_line = f"{agent} 本轮{ended.get(state, state)}，之后收到 {late} 条进展"
    if state == "cancelled" and outstanding:
        status_line = f"{agent} 已要求停止，那台电脑还没确认停下"
    if executor["relationship"] == "observe":
        status_line = f"正在观察 {agent} 的会话"
    if isinstance(background, dict) and background["open"]:
        status_line += f"；{len(background['open'])} 个后台任务未见结束回执"
    # A revoked share takes no new input and forwards no later result text.
    if revoked:
        status_line += "；机主已撤销这项授权：不接受新输入，之后到达的结果正文和提问都不转交"
    if row["reason"] == "resource_owner_approval" and row["state"] not in TERMINAL:
        # Only the owner answers it, on their Desktop, which is not pushed to them.
        status_line += "；在等机主审批一项资源请求（只有机主能在桌面回答，桌面不会主动提醒）"
    return {
        "id": work_id,
        "executor": {
            **({"shared": True} if grant else {"device_id": executor.get("device_id")}),
            "agent": grant or executor.get("instance_id"),
            "label": agent,
            "session": session_id,
            # What the instance last declared (queue, steer, …); the device decides.
            "capabilities": catalog.get("capabilities"),
        },
        "relationship": executor["relationship"],
        "state": state,
        "status_line": status_line,
        "pending": pending,
        "last_event_at": last_event.replace(tzinfo=UTC).isoformat()
        if last_event is not None
        else None,
    }


async def _input_options(
    reader: AsyncSession,
    card: dict[str, Any],
    instance: AgentInstanceModel | None,
    executor: dict[str, Any],
    revoked: bool,
    operations: list[Row[Any]],
    declared: Callable[[str, str], list[str] | None],
) -> None:
    """Expose only the live declaration on a model read, never as dispatch authority."""
    actions = declared(instance.device_id, instance.local_id) if instance is not None else None
    card["executor"]["capabilities"] = actions
    session = card["executor"]["session"]
    resumable = (
        session is not None
        and not revoked
        and card["relationship"] in OWNING
        and (card["state"] in FOLLOWED or card["state"] == "unknown")
        and not any(op.outstanding for op in operations)
    )
    if not resumable:
        card["can_resume"] = False
    elif not actions:
        card["can_resume"] = None
    else:
        card["can_resume"] = input_refusal(
            executor, "prompt", frozenset(actions)
        ) is None and await Delegations.session_owner(reader, session) in {None, card["id"]}


async def _add_owner_status(
    reader: AsyncSession,
    card: dict[str, Any],
    instance: AgentInstanceModel | None,
    revoked: bool,
    held_owners: Callable[[str, str], frozenset[str] | None] | None,
) -> None:
    work_id = card["id"]
    if (
        held_owners is not None
        and instance is not None
        and card["state"] in FOLLOWED
        and card["relationship"] != "observe"
    ):
        held = held_owners(instance.device_id, instance.local_id)
        owner = await reader.scalar(native_owner(work_id))
        follows = (
            not revoked
            and held is not None
            and await holds_owner(reader, work_id, held)
            and owner is not None
            and await relationship_ended(reader, owner) is None
        )
        card["status_line"] += (
            '；已读这份结果后 wait(for=[{"run": id}]) 等它自己交回的下一份结果'
            if follows
            else '；它不会自己交回下一份结果，wait(for=[{"run": id}]) 按现有终态满足'
        )


async def _result_boundaries(reader: AsyncSession, ids: list[str]) -> dict[str, int]:
    """The last event before each published result. Exclude superseded results."""
    if not ids:
        return {}
    op, ev = AgentOperationModel, AgentEventModel
    settled = (
        select(ev.id)
        .join(op, op.id == ev.operation_id)
        .where(
            op.work_id == children.c.work_id,
            ev.event_id == func.json_extract(children.c.result_json, f"$.{RESULT_EVENT}"),
        )
        .scalar_subquery()
    )
    boundaries: dict[str, int] = {}
    notices = {}
    for key, revision, last in await reader.execute(
        select(children.c.work_id, result_revision, settled)
        .join(work, work.c.id == children.c.work_id)
        .where(children.c.work_id.in_(_ids(ids)), current_result)
    ):
        if last is not None:
            boundaries[key] = last
        else:
            notices[f"worker-result:{key}:{revision}"] = key
    # No native event settled this result (e.g. cancel): the last event before
    # the serialized worker-result publication is its boundary, 0 with none.
    if notices:
        published = {
            # Match SQLite's stored UTC datetime text without rounding to milliseconds.
            notices[k]: datetime.fromtimestamp(t, UTC)
            .replace(tzinfo=None)
            .isoformat(" ", timespec="microseconds")
            for k, t in await reader.execute(
                select(inputs.c.source_key, inputs.c.created).where(
                    inputs.c.source_key.in_(_ids(notices))
                )
            )
        }
        if published:
            times = func.json_each(json.dumps(published)).table_valued("key", "value")
            before = (
                select(func.coalesce(func.max(ev.id), 0))
                .join_from(op, ev, ev.operation_id == op.id)
                .where(op.work_id == times.c.key, ev.created_at <= times.c.value)
                .scalar_subquery()
            )
            boundaries.update((await reader.execute(select(times.c.key, before))).tuples().all())
    return boundaries


async def _card_events(
    reader: AsyncSession, executors: dict[str, Any], boundaries: dict[str, int], detail: bool
) -> tuple[dict[str, tuple[int, datetime, int]], dict[str, list[Row[Any]]]]:
    """Apply each share's own cutoff to all event-derived card fields."""
    op, ev = AgentOperationModel, AgentEventModel
    # Drive the lookup by Work, carrying its result boundary to the event
    # aggregate so no event has to search the page for its cutoff.
    records = func.json_each(
        json.dumps({key: boundaries.get(key) for key in executors})
    ).table_valued("key", "value")
    visible = (
        select(op.work_id)
        .join_from(records, op, op.work_id == records.c.key)
        .join(ev, ev.operation_id == op.id)
    )
    if any(item.get("grant_id") for item in executors.values()):
        visible = (
            visible.join(children, children.c.work_id == op.work_id)
            .outerjoin(
                AgentGrantModel,
                AgentGrantModel.id == func.json_extract(children.c.executor_json, "$.grant_id"),
            )
            .where(
                or_(
                    AgentGrantModel.revoked_at.is_(None),
                    ev.created_at <= AgentGrantModel.revoked_at,
                )
            )
        )
    summary = visible.add_columns(
        func.count(), func.max(ev.created_at), func.count().filter(ev.id > records.c.value)
    )
    counts = {
        row[0]: (row[1], row[2], row[3])
        for row in await reader.execute(summary.group_by(op.work_id))
    }
    relevant = or_(
        ev.kind == "completed", func.json_type(ev.payload_json, "$.payload.native_task") == "object"
    )
    query = visible.add_columns(
        func.json_extract(ev.payload_json, "$.payload.native_task"),
        func.json_extract(ev.payload_json, "$.payload.background_tasks"),
    )
    if detail:
        relevant = or_(relevant, ASSISTANT)
        query = query.add_columns(*ASSISTANT_FIELDS)
    else:
        relevant = or_(
            relevant,
            ASSISTANT & func.json_type(ev.payload_json, "$.payload.background_tasks").is_not(None),
        )
    facts: dict[str, list[Row[Any]]] = defaultdict(list)
    for entry in await reader.execute(query.where(relevant).order_by(ev.id)):
        facts[entry[0]].append(entry)
    return counts, facts


def background_tasks(facts: Sequence[Row[Any]]) -> dict[str, Any] | str:
    """A record's native background tasks, from the task facts its executor published.

    A task with a frame seen and no end receipt seen is open: no claim that it
    ran or runs (its only frame may be a ``pending`` update). An end receipt ends
    it without judging it. With no
    task fact at all (Codex, ACP, an older connector) it is ``unknown``.
    """
    tasks: dict[str, dict[str, Any]] = {}
    ended: set[str] = set()
    known = False
    for _, native_json, listed_json, *_ in facts:
        if native_json is not None:
            native = json.loads(native_json)
            listed = [native]
            if native.get("ended"):
                ended.add(native["task_id"])
        elif listed_json is not None:
            listed = json.loads(listed_json)
        else:
            continue
        known = True
        for item in listed:
            entry = tasks.setdefault(
                item["task_id"],
                {"task_id": item["task_id"], "task_type": None, "description": None},
            )
            for key in ("task_type", "description"):
                entry[key] = entry[key] or item.get(key)
    if not known:
        return "unknown"
    return {"open": [item for key, item in tasks.items() if key not in ended], "ended": len(ended)}


def _session_input(
    session_id: Any, *, observations: bool = False
) -> Select[tuple[AgentOperationModel]]:
    """The input which acquired this session. Late controls never acquire it."""
    query = (
        select(AgentOperationModel)
        .join(children, children.c.work_id == AgentOperationModel.work_id)
        .where(
            AgentOperationModel.session_id == session_id,
            AgentOperationModel.action.in_(("prompt", "queue", "watch")),
            children.c.executor_json.is_not(None),
        )
        .order_by(AgentOperationModel.created_at.desc(), AgentOperationModel.id.desc())
        .limit(1)
    )
    if not observations:
        query = query.where(
            func.json_extract(children.c.executor_json, "$.relationship") != "observe"
        )
    return query


async def last_holder(reader: AsyncSession, session_id: str) -> str | None:
    """Last delegation or observation, independent of responses and old detaches."""
    live = await Delegations.session_owner(reader, session_id)
    if live is not None:
        return live
    holder = await reader.scalar(_session_input(session_id, observations=True))
    return holder.work_id if holder else None


async def release_in_effect(reader: AsyncSession, session_id: str) -> AgentOperationModel | None:
    """A release governs only the session input it actually detaches (#645).

    A late detach of a previous prompt cannot give back a later prompt, even
    on the same record. Observations never acquire the right to answer.
    """
    current = await reader.scalar(_session_input(session_id))
    if current is None:
        return None
    live = await Delegations.session_owner(reader, session_id)
    if live is not None and live != current.work_id:
        return None
    result: AgentOperationModel | None = await reader.scalar(
        _release(session_id, current.work_id, current.id)
    )
    return result


def _release(
    session_id: Any, work_id: Any, operation_id: Any
) -> Select[tuple[AgentOperationModel]]:
    return (
        select(AgentOperationModel)
        .where(
            AgentOperationModel.session_id == session_id,
            AgentOperationModel.action == "detach",
            AgentOperationModel.work_id == work_id,
            func.json_extract(AgentOperationModel.command_json, "$.arguments.release") == 1,
            func.json_extract(AgentOperationModel.command_json, "$.arguments.operation_id")
            == operation_id,
        )
        .order_by(AgentOperationModel.created_at.desc(), AgentOperationModel.id.desc())
        .limit(1)
    )


async def _wait_holders(reader: AsyncSession, ids: set[str]) -> dict[str, str]:
    """Apply last_holder and release_in_effect to the sessions with native waits."""
    sid = AgentSessionModel.id
    op = AgentOperationModel
    latest = _session_input(sid)
    last = _session_input(sid, observations=True)
    facts = (
        select(
            sid.label("session_id"),
            Delegations._live_owner(sid).label("live"),
            last.with_only_columns(op.work_id).scalar_subquery().label("last"),
            latest.with_only_columns(op.work_id).scalar_subquery().label("owner"),
            latest.with_only_columns(op.id).scalar_subquery().label("input_id"),
        )
        .where(sid.in_(_ids(ids)))
        .cte("waiting_sessions")
        .prefix_with("MATERIALIZED")
    )
    current = facts.c
    released = _release(current.session_id, current.owner, current.input_id).exists()
    holder = func.coalesce(current.live, current.last)
    # The holder must have an operation on this session even when another
    # record in the same batch happened to bring the session into scope.
    associated = (
        select(op.id).where(op.work_id == holder, op.session_id == current.session_id).exists()
    )
    result = await reader.execute(
        select(current.session_id, holder).where(
            associated, or_(current.live != current.owner, ~released)
        )
    )
    return {key: value for key, value in result}


async def holds_session_wait(reader: AsyncSession, session_id: str, identity: str) -> bool:
    """An unanswered session wait belongs to its actual holder or to the release."""
    return (
        await last_holder(reader, session_id) == identity
        and await release_in_effect(reader, session_id) is None
    )


async def release_reference(reader: AsyncSession, row: AgentOperationModel) -> bool:
    """Whether a row names, by ID, the release it settles for (#645).

    The named row must be this record's own detach of this session carrying
    ``release``; a ``settled_by`` marker without that fact grants nothing.
    """
    source = json.loads(row.source_json)
    named = source.get("release_operation_id")
    if (
        source.get("settled_by") != "release"
        or not isinstance(named, str)
        or row.work_id is None
        or row.session_id is None
    ):
        return False
    release = await reader.get(AgentOperationModel, named)
    return (
        release is not None
        and release.action == "detach"
        and release.work_id == row.work_id
        and release.session_id == row.session_id
        and json.loads(release.command_json).get("arguments", {}).get("release") is True
    )


async def release_answer(reader: AsyncSession, row: AgentOperationModel) -> bool:
    """Whether a registered command is a release's deny of a session wait (#645).

    Only facts decide: a deny of a wait no operation received (no target operation,
    no response body), naming the record's own release of the session, while that
    record's release is still in effect (no resume, no other delegation since).
    """
    arguments = json.loads(row.command_json).get("arguments", {})
    if (
        row.action != "respond"
        or arguments.get("option_id") != "deny"
        or "response" in arguments
        or "operation_id" in arguments
        or row.session_id is None
        or not await release_reference(reader, row)
    ):
        return False
    release = await release_in_effect(reader, row.session_id)
    return release is not None and release.id == json.loads(row.source_json)["release_operation_id"]


async def waiting_on_parent(
    reader: AsyncSession, work_id: str, *, parent_id: str | None = None
) -> list[dict[str, Any]]:
    """Requests a live delegation record is waiting on its parent to answer (or deny).

    Read from facts (events and answers), never from whether a card was consumed. An
    observation's waits are handled at the native terminal and are never included.
    """
    executor = await executor_of(reader, work_id)
    if executor is None:
        record = await reader.scalar(
            select(AgentOperationModel.work_id).where(AgentOperationModel.run_id == work_id)
        )
        if record is None:
            return []
        work_id = record
        executor = await executor_of(reader, record)
    if executor is None or executor["relationship"] == "observe":
        return []
    query = select(work.c.state).where(work.c.id == work_id)
    if parent_id is not None:
        query = query.where(work.c.parent_work_id == parent_id)
    state = await reader.scalar(query)
    if state is None or state in TERMINAL:
        return []
    return [
        request
        for request in await pending_requests(reader, work_id, executor["relationship"])
        if request["answer_at"] in {"yuki_or_user", "deny_only"}
    ]


# The connector's fact that the SDK owner holding an operation is gone (#844).
OWNER_LOST = "native_sdk_connection_lost"
# A connected process states the owners it holds, and a record's is not among them.
OWNER_NOT_ATTACHED = "original_owner_not_attached"
# An ACP turn is the prompt call of the connector process that sent it. After one of these
# facts no connector reports anything more of that turn. Not `previous_acp_owner_not_attached`:
# reading back a turn that is still being admitted sends it too.
_ACP_TURN_LOST = frozenset(
    {
        "native_prompt_result_unknown",
        "native_acp_process_exited",
        "native_acp_connection_lost",
        OWNER_NOT_ATTACHED,
    }
)
TURN_LOST_DETAIL = (
    "这一轮断了，结果未知：不判失败，也没有重发，之后不会再有这一轮的结果，不要再等它。"
    '先核对已有成果；要接着做就用 manage_task(action="resume", id=子项ID, text=接下来的要求) '
    "在原会话继续，不再需要就 cancel。"
)


def turn_lost(driver: str | None, result: dict[str, Any]) -> bool:
    """Whether this stored receipt says an ACP turn broke without a result.

    SDK owners are not judged here: a real terminal still settles their records.
    """
    return (
        driver == "acp"
        and result.get("status") == "unknown"
        and result.get("reason") in _ACP_TURN_LOST
    )


async def holds_owner(session: AsyncSession, record_id: str, held: frozenset[str]) -> bool:
    """Whether one of the record's operations is a native owner a live process holds.

    ``held`` is that process's own statement (``owners``); a refused input, or one
    the native side has not taken up, is never in it.
    """
    return bool(held) and (
        await session.scalar(
            select(AgentOperationModel.id)
            .where(AgentOperationModel.work_id == record_id, AgentOperationModel.id.in_(held))
            .limit(1)
        )
        is not None
    )


def native_owner(record_id: str) -> Select[tuple[AgentOperationModel]]:
    """The record's newest native input: its detach or its lost session ends follow-ups.

    Which input holds the native owner is the connector's live statement
    (``holds_owner``), never this row.
    """
    return (
        select(AgentOperationModel)
        .where(
            AgentOperationModel.work_id == record_id,
            AgentOperationModel.action.in_(("prompt", "queue")),
        )
        .order_by(AgentOperationModel.created_at.desc(), AgentOperationModel.id.desc())
        .limit(1)
    )


async def next_result(reader: AsyncSession, record_id: str) -> dict[str, Any]:
    """What a parent waiting past a read result of this record can learn now.

    The stored result, with the revision it was really published at (``result_revision``;
    a watermark moved without a new result is not one), and why no further result can
    come from stored facts (``relationship_ended``). An owner lost or not attached is
    written on the wait's own condition when its fact arrives (``owner_lost``).
    """
    revision, state = (
        await reader.execute(
            select(result_revision, func.json_extract(children.c.result_json, "$.state")).where(
                children.c.work_id == record_id
            )
        )
    ).one()
    owner = (await reader.scalars(native_owner(record_id))).one()
    return {
        "revision": revision,
        "status": state,
        "lost": await relationship_ended(reader, owner),
    }


async def relationship_ended(session: AsyncSession, owner: AgentOperationModel) -> str | None:
    """Why the record's native relationship can bring no next result, from stored facts:
    its inputs were released (detached), or another record took the session."""
    if owner.detached_at is not None:
        return "released"
    if not await Delegations.can_follow(session, owner):
        return "session_taken_over"
    return None


async def next_result_waits(session: AsyncSession, device_id: str) -> list[tuple[str, str, str]]:
    """Records on this device an active wait still expects a next result from, with no
    lost owner recorded yet: (record, instance local ID, record state). Active waits only.

    A next result already published (not yet ticked) is not expected.
    """
    conditions = func.json_each(waits.c.conditions_json).table_valued("value")
    record = func.json_extract(conditions.c.value, "$.run_id")
    rows = await session.execute(
        select(record, AgentInstanceModel.local_id, work.c.state)
        .select_from(waits)
        .join(conditions, true())
        .join(children, children.c.work_id == record)
        .join(work, work.c.id == record)
        .join(
            AgentInstanceModel,
            AgentInstanceModel.id == func.json_extract(children.c.executor_json, "$.instance_id"),
        )
        .where(
            waits.c.status == "active",
            func.json_extract(conditions.c.value, "$.kind") == "owned_run",
            func.json_extract(conditions.c.value, "$.after_result").is_not(None),
            func.json_extract(conditions.c.value, "$.matched").is_(None),
            func.json_extract(conditions.c.value, "$.lost").is_(None),
            result_revision <= func.json_extract(conditions.c.value, "$.after_result"),
            AgentInstanceModel.device_id == device_id,
        )
    )
    return sorted({(str(a), str(b), str(c)) for a, b, c in rows})


async def idle_waited(session: AsyncSession, device_id: str) -> list[str]:
    """Ended records on this device that an active wait expects a next result from."""
    return sorted(
        {
            record
            for record, _, state in await next_result_waits(session, device_id)
            if state in TERMINAL
        }
    )


async def owners_gone(
    session: AsyncSession, device_id: str, reported: dict[str, frozenset[str]]
) -> list[str]:
    """Waited-on records of the instances that just stated the owners they hold
    (``reported``, by local ID) whose operations hold none of them."""
    return [
        record
        for record, local_id, _ in await next_result_waits(session, device_id)
        if local_id in reported and not await holds_owner(session, record, reported[local_id])
    ]


def _outstanding() -> ColumnElement[bool]:
    return (
        AgentOperationModel.run_id.is_not(None)
        & AgentOperationModel.detached_at.is_(None)
        & (
            func.coalesce(func.json_type(AgentOperationModel.result_json, "$.pending"), "true")
            != "false"
        )
    )


def _ended_unknown() -> ColumnElement[bool]:
    """The original run closed without a result. An unconfirmed receipt is still live."""
    op = AgentOperationModel
    return (
        op.run_id.is_not(None)
        & func.json_type(op.result_json, "$.pending").is_not_distinct_from("false")
        & func.json_extract(op.result_json, "$.status").is_not_distinct_from("unknown")
    )


def delegation_work_state() -> ColumnElement[str]:
    """A native approval ends with its turn, even on records left by an older Bot.

    Read the original receipt without writing an answer or modifying history. A
    different turn still in flight keeps its own request and state.
    """
    op = AgentOperationModel
    runs = select(op.id).where(op.work_id == work.c.id)
    lost = runs.where(
        _ended_unknown(), func.json_extract(op.result_json, "$.reason") == work.c.reason
    )
    return case(
        (
            (work.c.state == "waiting_user") & ~runs.where(_outstanding()).exists() & lost.exists(),
            "waiting_external",
        ),
        else_=work.c.state,
    ).label("state")


def _turn_out(work_id: str, besides: str | None = None) -> Select[tuple[str]]:
    return (
        select(AgentOperationModel.id)
        .where(
            AgentOperationModel.work_id == work_id,
            AgentOperationModel.id.is_distinct_from(besides),
            _outstanding(),
        )
        .limit(1)
    )


async def turns_out(session: AsyncSession, work_id: str, besides: str | None = None) -> bool:
    """Whether a native run of this record can still bring its result."""
    return bool(await session.scalar(_turn_out(work_id, besides)))


async def unconfirmed_stop(
    reader: AsyncSession, work_id: str, *, until: datetime | None = None
) -> dict[str, Any] | None:
    """What a cancel cannot vouch for: a turn still out, and the step last seen running.

    Only an ACP agent reports a step before it ends; the others leave ``running`` out.
    """
    operation = await reader.scalar(_turn_out(work_id))
    if operation is None:
        return None
    until = until or await _share_revoked_at(reader, work_id)
    native = func.json_extract(AgentEventModel.payload_json, "$.payload.native")
    last = await reader.scalar(
        select(native)
        .where(
            AgentEventModel.operation_id == operation,
            func.json_extract(native, "$.sessionUpdate").in_(("tool_call", "tool_call_update")),
            true() if until is None else AgentEventModel.created_at <= until,
        )
        .order_by(AgentEventModel.id.desc())
        .limit(1)
    )
    step = json.loads(last) if last else {}
    stop: dict[str, Any] = {
        "confirmed": False,
        "note": "停止指令随后发到那台电脑，已经开始的步骤可能照常做完。"
        "先查实际结果，再告诉别人已经停下。",
    }
    if step and step.get("status") not in {"completed", "failed"}:
        given = json.dumps(step.get("rawInput"), ensure_ascii=False)
        stop["running"] = {
            "title": step.get("title"),
            "input": step.get("rawInput") if len(given) <= 600 else given[:600] + "…",
        }
    return stop


def final_receipt(result: dict[str, Any]) -> bool:
    """Nothing more follows this answer: the run ended, or the command was refused.

    A connector's refusal (admitted false, nothing executed) carries no "pending".
    """
    return result.get("pending") is False or result.get("admitted") is False


async def executor_of(reader: AsyncSession, work_id: str | None) -> dict[str, Any] | None:
    if work_id is None:
        return None
    value = await reader.scalar(
        select(children.c.executor_json).where(children.c.work_id == work_id)
    )
    return json.loads(value) if value else None


async def pending_requests(
    reader: AsyncSession, work_id: str, relationship: str
) -> list[dict[str, Any]]:
    """Requests of this record still awaiting an answer, with who may answer them."""
    revoked = {work_id} if await _share_revoked_at(reader, work_id) is not None else set()
    return (await _pending(reader, {work_id: relationship}, revoked))[work_id]


async def _pending(
    reader: AsyncSession, relationships: dict[str, str], revoked: set[str]
) -> dict[str, list[dict[str, Any]]]:
    from yuki.client_api.db_models import ClientDeviceModel
    from yuki.identity.person_identity import same_person_condition

    op = AgentOperationModel
    ev = AgentEventModel
    device = ClientDeviceModel
    scope = op.work_id.in_(_ids(relationships))
    rows = await reader.execute(
        select(
            op.work_id,
            ev.id,
            ev.kind,
            ev.payload_json,
            ev.created_at,
            ev.operation_id,
            func.json_extract(op.source_json, "$.grant_id"),
            ~same_person_condition(device.person_id, op.actor_person_id),
        )
        .select_from(ev)
        .join(op, op.id == ev.operation_id)
        .join(AgentInstanceModel, AgentInstanceModel.id == op.instance_id)
        .join(device, device.id == AgentInstanceModel.device_id)
        .where(scope, _asks_or_resolves(), ~_ended_unknown())
        .order_by(ev.id)
    )
    answered = await _answered(reader, op.work_id, scope)
    pending: dict[str, dict[tuple[str, str, str], dict[str, Any]]] = {
        key: {} for key in relationships
    }
    for key, identity, kind, payload_json, created, operation_id, grant, other_owner in rows:
        payload = json.loads(payload_json).get("payload") or {}
        if not isinstance(payload, dict):
            continue
        if kind in _REQUESTS:
            native = _request_identity(operation_id, payload)
            if native in answered[key]:
                continue
            pending[key][native] = {
                "permission_id": str(identity),
                "kind": kind,
                "tool": payload.get("tool"),
                "options": payload.get("options"),
                "operation_id": operation_id,
                "received_at": created.replace(tzinfo=UTC).isoformat(),
                "answer_at": "native_terminal"
                if relationships[key] == "observe"
                else "resource_owner"
                if kind == "permission" and grant and other_owner
                else "yuki_or_user",
            }
        else:
            _resolve(pending[key], operation_id, payload)
    owning = {key for key, relationship in relationships.items() if relationship != "observe"}
    if eligible := owning - revoked:
        await _unowned_waits(reader, eligible, pending)
    # A revoked share no longer takes input. Only resource-owner approvals remain.
    return {
        key: [
            item
            for item in items.values()
            if key not in revoked or key not in owning or item["answer_at"] == "resource_owner"
        ]
        for key, items in pending.items()
    }


def _resolve(
    pending: dict[tuple[str, str, str], dict[str, Any]], operation_id: str, payload: dict[str, Any]
) -> None:
    resolved = resolution_key(payload)
    if resolved is None:
        return
    if "connection_id" in payload:
        pending.pop((operation_id, str(payload["connection_id"]), resolved), None)
    else:
        for key in list(pending):
            if key[0] == operation_id and key[2] == resolved:
                pending.pop(key)


async def _resource_owner_answers(session: AsyncSession, operation: AgentOperationModel) -> bool:
    """A grantee's operation on a shared instance: approvals go to the device's person."""
    from yuki.client_api.db_models import ClientDeviceModel
    from yuki.identity.person_identity import same_person_id

    if not json.loads(operation.source_json).get("grant_id"):
        return False
    instance = await session.get(AgentInstanceModel, operation.instance_id)
    device = (
        await session.get(ClientDeviceModel, instance.device_id) if instance is not None else None
    )
    return device is not None and not await same_person_id(
        session, device.person_id, operation.actor_person_id
    )


async def _share_revoked_at(reader: AsyncSession, work_id: str) -> datetime | None:
    executor = await executor_of(reader, work_id)
    if executor is None or not executor.get("grant_id"):
        return None
    grant = await reader.get(AgentGrantModel, executor["grant_id"])
    return grant.revoked_at if grant is not None else None


async def _share_ended(session: AsyncSession, grant_id: str) -> bool:
    grant = await session.get(AgentGrantModel, grant_id)
    return grant is not None and grant.revoked_at is not None


def answer_taken() -> ColumnElement[bool]:
    """A respond counts while in flight (no receipt yet), once the native callback took
    it, or once the device said that callback is gone (``request_resolved``).

    Any other unknown or failed receipt leaves the request pending and answerable
    again; the native owner still lets only a still-pending request take an answer.
    """
    return or_(
        AgentOperationModel.result_json.is_(None),
        func.json_type(AgentOperationModel.result_json, "$.response_submitted") == "true",
        func.json_extract(AgentOperationModel.result_json, "$.error.code") == "request_resolved",
        func.json_extract(AgentOperationModel.result_json, "$.error") == "request_resolved",
    )


def _request_identity(operation_id: str, payload: dict[str, Any]) -> tuple[str, str, str]:
    return operation_id, str(payload.get("connection_id")), str(payload.get("native_request_id"))


async def _answered(
    reader: AsyncSession, owner: Any, scope: ColumnElement[bool]
) -> dict[str, set[tuple[str, str, str]]]:
    commands = await reader.execute(
        select(owner, AgentOperationModel.command_json).where(
            scope, AgentOperationModel.action == "respond", answer_taken()
        )
    )
    answered: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
    for key, command in commands:
        args = json.loads(command).get("arguments", {})
        answered[key].add(_request_identity(args.get("operation_id", ""), args))
    return answered


async def _unowned_waits(
    reader: AsyncSession,
    work_ids: set[str],
    pending: dict[str, dict[tuple[str, str, str], dict[str, Any]]],
) -> None:
    """Deny-only callbacks use the original session, never another record's operation."""
    session = AgentSessionModel
    op = AgentOperationModel
    ev = AgentEventModel
    sessions = select(op.session_id).where(op.work_id.in_(_ids(work_ids)))
    rows = (
        await reader.execute(
            select(session.id, ev.id, ev.kind, ev.payload_json, ev.created_at)
            .join(
                ev,
                (ev.instance_id == session.instance_id)
                & (ev.native_session_id == session.native_id),
            )
            .where(session.id.in_(sessions), ev.operation_id.is_(None), _asks_or_resolves())
            .order_by(ev.id)
        )
    ).all()
    if not rows:
        return
    ids = {r[0] for r in rows}
    holders = await _wait_holders(reader, ids)
    answered = await _answered(reader, op.session_id, op.session_id.in_(_ids(ids)))
    for sid, identity, kind, payload_json, created in rows:
        holder = holders.get(sid)
        if holder is None or holder not in work_ids:
            continue
        payload = json.loads(payload_json).get("payload") or {}
        if not isinstance(payload, dict):
            continue
        if kind in _REQUESTS and payload.get("unowned") is True:
            native = _request_identity("", payload)
            if native not in answered[sid]:
                pending[holder][native] = {
                    "permission_id": str(identity),
                    "kind": kind,
                    "tool": payload.get("tool"),
                    "options": ["deny"],
                    "received_at": created.replace(tzinfo=UTC).isoformat(),
                    "answer_at": "deny_only",
                }
        else:
            _resolve(pending[holder], "", payload)


def card_text(card: dict[str, Any]) -> str:
    return encode_card(card)


def tool_name(tool: Any) -> str | None:
    """Only a tool's name: an ACP tool is a whole ToolCallUpdate (title, rawInput)."""
    name = tool.get("kind") or tool.get("name") if isinstance(tool, dict) else tool
    return name[:64] if isinstance(name, str) and name else None


def _epoch(value: Any) -> float:
    return float(
        value.replace(tzinfo=UTC).timestamp() if value.tzinfo is None else value.timestamp()
    )


async def watch_records(reader: AsyncSession) -> list[dict[str, Any]]:
    """Safe facts of every live delegation/observation record, for the watchdog.

    IDs, states, receipt finality and times only; never native payloads or briefs.
    Bounded by the live records (few) and their operations, through existing indexes.
    """
    rows = list(
        (
            await reader.execute(
                select(
                    work.c.id,
                    delegation_work_state(),
                    work.c.reason,
                    work.c.updated,
                    work.c.parent_work_id,
                    children.c.executor_json,
                )
                .join(children, children.c.work_id == work.c.id)
                .where(children.c.executor_json.is_not(None), work.c.state.not_in(TERMINAL))
            )
        ).mappings()
    )
    records: list[dict[str, Any]] = []
    op = AgentOperationModel
    fields = ("pending", "admitted", "status", "reason")
    # SQLite returns the selected values as one JSON array, preserving booleans.
    # Native text, files and command bodies never leave SQLite.
    receipt_fields = func.json_extract(op.result_json, *(f"$.{key}" for key in fields))
    for row in rows:
        executor = json.loads(row["executor_json"])
        operations = []
        current = None
        ended_unknown = False
        query = select(op.id, op.action, op.created_at, op.run_id, receipt_fields).where(
            op.work_id == row["id"]
        )
        for identity, action, created, run, values in await reader.execute(query):
            receipt = dict(zip(fields, json.loads(values), strict=True)) if values else {}
            # Same order as the card, in one pass. Controls never replace a run.
            if run is not None and (current is None or (created, identity) > current):
                current = (created, identity)
                ended_unknown = (
                    receipt.get("pending") is False
                    and receipt.get("status") == "unknown"
                    and receipt.get("reason") == row["reason"]
                )
            operations.append(
                {
                    "id": identity,
                    "action": action,
                    "created": _epoch(created),
                    "final": final_receipt(receipt),
                    "unknown": receipt.get("status") in (None, "unknown"),
                }
            )
        # The record stays open to continue in its session. A new prompt or an
        # unanswered operation on that same record still needs observation.
        if (
            row["state"] == "waiting_external"
            and ended_unknown
            and all(item["final"] for item in operations)
        ):
            continue
        # Newest event per operation through ``(operation_id, id)``; no event scan.
        newest = [
            await reader.scalar(
                select(func.max(AgentEventModel.id)).where(
                    AgentEventModel.operation_id == operation["id"]
                )
            )
            for operation in operations
        ]
        last_id = max((identity for identity in newest if identity is not None), default=None)
        last_event = (
            await reader.scalar(
                select(AgentEventModel.created_at).where(AgentEventModel.id == last_id)
            )
            if last_id is not None
            else None
        )
        # Requests exist only while the record waits for an answer (``waiting_user``);
        # only then are its events and answers read.
        waiting = (
            await waiting_on_parent(reader, row["id"]) if row["state"] == "waiting_user" else []
        )
        records.append(
            {
                "id": row["id"],
                "state": row["state"],
                "reason": row["reason"],
                "updated": float(row["updated"]),
                "parent_work_id": row["parent_work_id"],
                "relationship": executor.get("relationship"),
                "device_id": executor.get("device_id"),
                "operations": operations,
                "last_event": _epoch(last_event) if last_event is not None else None,
                "waiting_on_parent": [
                    {
                        "permission_id": item["permission_id"],
                        "kind": item["kind"],
                        "tool": tool_name(item.get("tool")),
                        "received_at": item["received_at"],
                    }
                    for item in waiting
                ],
            }
        )
    return records
