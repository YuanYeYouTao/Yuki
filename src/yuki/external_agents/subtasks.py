"""The one subtask tool set, when the executor is a native agent on a device (D1, D5).

``start_subtask``/``message_task``/``manage_task``/``get_tasks`` call here when the
target Work is a delegation or observation record. Everything goes through the
existing ``ExternalAgentService`` registration (non-blocking dispatch, receipts,
capability refusals at the point of execution); no vendor-specific branch exists.
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, select, true, update

from yuki.external_agents.computer_sharing import ComputerGrants
from yuki.external_agents.db_models import AgentEventModel, AgentOperationModel
from yuki.external_agents.delegation import (
    DelegationConflict,
    Delegations,
    executor_of,
    holds_session_wait,
    native_prompt,
    turns_out,
    unconfirmed_stop,
    waiting_on_parent,
)
from yuki.external_agents.errors import ExternalAgentArgumentError
from yuki.external_agents.sharing import (
    FULL_ACCESS,
    AgentShares,
    GrantUse,
    narrowed_scope,
    session_scope,
)
from yuki.runtime.other_works import owner_required
from yuki.runtime.work_repository import TERMINAL, move_work
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_source import parse_work_source

_BRIEF = ("goal", "context", "acceptance", "files")
# What an answer lists of each request still waiting on the parent.
_LISTED = ("permission_id", "kind", "tool", "received_at", "answer_at")


def _service(control: Any) -> Any:
    service = control.deployment.external_agents
    if service is None:
        raise ValueError("external_agent_unavailable")
    return service


_FAILED_RELEASE = "已失败的委派先用 cancel 放弃恢复；需要交还会话的话，之后再 release"


def _conflict(owner: str) -> ExternalAgentArgumentError:
    return ExternalAgentArgumentError(
        "conflict",
        f"该会话已由委派 {owner} 拥有（原生会话同时只有一个回合）；"
        "要补充用 message_task；Agent 运行时不接收追加的，等这一轮结束后用 "
        "manage_task(action=resume, id, text) 在同一会话继续。",
    )


def _request_id(work_id: str, key: str, purpose: str) -> str:
    digest = hashlib.sha256(key.encode()).hexdigest()[:32]
    return f"delegation:{work_id}:{purpose}:{digest}"


def _dispatched(result: dict[str, Any]) -> dict[str, Any]:
    """Nothing native was written: say so as a failed tool result, never as success."""
    error = result.get("error")
    if error and result.get("executed") is False:
        code = error.get("code") if isinstance(error, dict) else str(error)
        raise ExternalAgentArgumentError(
            str(code), f"本次未派发（{code}），原生没有收到；处理原因后再试。"
        )
    return result


def _actor(control: Any) -> str:
    # SELF carries no Person (``""``): it has no devices or agents of its own.
    actor: str | None = control.source.actor_person_id
    if not actor:
        raise ValueError("external_agent_person_source_required")
    return actor


def _input_options(executor: dict[str, Any]) -> dict[str, Any]:
    """A new input keeps this delegation's own scope and explicit model choice."""
    return {k: executor[k] for k in ("scope", "model", "model_scope") if k in executor}


async def prepare_external(  # noqa: C901, PLR0912
    control: Any, args: dict[str, Any]
) -> tuple[dict[str, Any], str | None, dict[str, Any], str]:
    """Resolve native entry and arguments before writes. The local ID is not persisted."""
    relationship = args.get("relationship", "delegate")
    executor_arg = args.get("executor")
    if not isinstance(executor_arg, dict):
        raise ExternalAgentArgumentError(
            "executor_required",
            "观察或接手需要 executor：agent 用 get_tasks 的 agents 目录中的 ID。",
        )
    if relationship != "delegate" and not args.get("session"):
        raise ExternalAgentArgumentError(
            "session_required", "observe 与 takeover 需要 session：用 agents 目录列出的会话 ID。"
        )
    service = _service(control)
    actor = _actor(control)
    instance, grant = await _agent(service, executor_arg["agent"], actor)
    if grant is not None and relationship == "observe":
        raise ExternalAgentArgumentError(
            "share_observe_owner_only",
            "观察会话只由机主本人发起，不随授权开放；可以用 start_subtask 新建委派，"
            "或带 session 接续实例上的会话。本次未派发。",
        )
    if executor_arg.get("device") not in (None, instance.device_id):
        raise ValueError("external_agent_target_mismatch")
    session_id = args.get("session")
    if session_id is not None:
        resource = await service.repository.native_session(
            session_id, actor, instance.id, GrantUse(grant.id, None) if grant else None
        )
        if resource.instance_id != instance.id:
            raise ValueError("external_agent_target_mismatch")
        session_id = resource.id
    if relationship != "observe":
        args = {**args, "scope": await _scope(control, session_id, args.get("scope"), grant)}
    executor: dict[str, Any] = {
        "device_id": instance.device_id,
        "instance_id": instance.id,
        "relationship": relationship,
        **({"grant_id": grant.id} if grant is not None else {}),
    }
    if "model" in executor_arg or "model_scope" in executor_arg:
        if relationship == "observe":
            raise ExternalAgentArgumentError("observe_only", "观察不能指定原生会话的模型。")
        if not executor_arg.get("model", "").strip():
            raise ExternalAgentArgumentError("model_required", "请提供明确的 executor.model。")
        executor.update(
            model=executor_arg["model"], model_scope=executor_arg.get("model_scope", "main")
        )
    for name in ("cwd", "scope"):
        if name in args:
            executor[name] = args[name]
    if session_id is not None:
        # A fork starts a new native session: the original is not owned or touched.
        executor["forked_from" if args.get("fork") else "session_id"] = session_id
    if relationship == "observe" and args.get("notify_turn_end"):
        executor["notify_turn_end"] = True
    return executor, session_id, args, instance.local_id


async def start_external(  # noqa: C901
    control: Any, args: dict[str, Any], key: str
) -> dict[str, Any]:
    """Register a delegation (or observation) record, then dispatch its native action."""
    executor, session_id, args, local_id = await prepare_external(control, args)
    relationship = executor["relationship"]
    if relationship != "observe" and control.current is None:
        raise await owner_required(control)
    service = _service(control)
    brief = {name: args[name] for name in _BRIEF if name in args}
    if control.current is not None and relationship != "observe":
        async with control.repository.database.read_session() as reader:
            parent_source = await reader.scalar(
                select(work.c.source_json).where(work.c.id == control.current["id"])
            )
        source = parse_work_source(parent_source)
        parent_id: str | None = control.current["id"]
    else:
        source = control.source
        parent_id = None
    delegations = Delegations(control.repository.database)
    try:
        identity = await delegations.create(
            control.lease,
            parent_id=parent_id,
            key=key,
            goal=args["goal"],
            brief=brief,
            executor=executor,
            source=source,
        )
    except DelegationConflict as conflict:
        raise _conflict(conflict.owner) from conflict
    native: dict[str, Any] = {"instance_id": executor["instance_id"]}
    if session_id is not None:
        native["session_id"] = session_id
    if relationship == "observe":
        native.update(action="watch", observation="observe")
    else:
        native.update(action="prompt", prompt=native_prompt(brief))
        if session_id is not None:
            native["resume"] = True
        if args.get("fork"):
            native["fork"] = True
        if "cwd" in args:
            native["cwd"] = args["cwd"]
        native.update(_input_options(executor))
    try:
        result = await service.execute(
            native,
            _request_id(identity, key, "start"),
            control.source.actor_person_id,
            host_call_key=key,
            owner_work_id=identity,
        )
    except Exception as error:
        await _end_unstarted(control, identity, error)
        raise
    if result.get("error") and result.get("executed") is False:
        await _end_unstarted(control, identity, ValueError(str(result["error"])))
        return {"id": identity, "status": "failed", "error": result["error"]}
    return {
        "id": identity,
        "status": "observing" if relationship == "observe" else "running",
        "relationship": relationship,
        "parent": parent_id,
        "capabilities": service.declared_capabilities(executor["device_id"], local_id),
        **({"wait_for_result": {"for": [{"run": identity}]}} if relationship != "observe" else {}),
        "dispatch": {
            key: value
            for key, value in (
                ("status", _receipt(result)),
                ("pending", result.get("pending")),
                ("operation_id", result.get("operation_id")),
            )
            if value is not None
        },
    }


def _receipt(result: dict[str, Any]) -> Any:
    """What the computer answered. Until it does, all that is known is that it was sent on."""
    return "submitted" if result.get("answered") is False else result.get("status")


async def _agent(service: Any, agent: str, actor: str) -> tuple[Any, Any]:
    """The actor's own instance, or the instance another Person granted to them."""
    try:
        return await service.repository.instance(agent, actor), None
    except ValueError as error:
        if str(error) != "external_agent_not_found":
            raise
    grant, instance = await AgentShares(service).usable(agent, actor)
    return instance, grant


async def _scope(control: Any, session_id: str | None, requested: Any, grant: Any) -> Any:
    """A new session runs with full access unless narrowed; a resumed one keeps its own.

    Whoever resumes, the session's latest scope stands, never one recomputed for that
    Person. The device's owner may still name another scope; a grantee only a
    narrower one.
    """
    if session_id is None:
        return FULL_ACCESS if requested is None else requested
    async with control.repository.database.read_session() as reader:
        original = await session_scope(reader, session_id)
    if requested is None:
        return original
    return narrowed_scope(original, requested) if grant is not None else requested


async def _settled_by_parent(writer: Any, identity: str) -> None:
    """The parent ended this record itself: settled without a result notice (§4.1)."""
    from yuki.runtime.subagent_schema import children, watermark

    await writer.execute(
        update(children)
        .where(children.c.work_id == identity)
        .values(watermark(select(work.c.revision).where(work.c.id == identity).scalar_subquery()))
    )


async def _end_unstarted(control: Any, identity: str, error: BaseException) -> None:
    """Nothing native was registered: the record fails with that fact, never retried."""
    code = getattr(error, "code", None) or str(error) or type(error).__name__
    async with control.repository.database.immediate_session() as writer:
        await writer.execute(
            move_work(
                work.c.id == identity,
                work.c.state.not_in(TERMINAL),
                state="failed",
                reason=str(code)[:128],
            )
        )
        # The parent already holds this failure as its tool result.
        await _settled_by_parent(writer, identity)


async def _latest_operation(control: Any, identity: str) -> AgentOperationModel | None:
    async with control.repository.database.read_session() as reader:
        operation: AgentOperationModel | None = await reader.scalar(
            select(AgentOperationModel)
            .where(
                AgentOperationModel.work_id == identity,
                AgentOperationModel.action.in_(("prompt", "queue", "watch")),
            )
            .order_by(AgentOperationModel.created_at.desc(), AgentOperationModel.id.desc())
            .limit(1)
        )
        return operation


async def message_external(  # noqa: C901
    control: Any, args: dict[str, Any], key: str, identity: str, executor: dict[str, Any]
) -> dict[str, Any]:
    """Text joins the native session; reply_to + answer settles one native request."""
    if executor["relationship"] == "observe":
        raise ExternalAgentArgumentError(
            "observe_only", "观察关系只看不答：不发送输入，也不回答或拒绝请求。"
        )
    service = _service(control)
    text = args.get("text")
    if "answer" in args or (args.get("reply_to") and "answer" in args):
        try:
            event_key = int(str(args.get("reply_to")))
        except ValueError as error:
            raise ExternalAgentArgumentError(
                "permission_id_required", "reply_to 填卡片里的 permission_id。"
            ) from error
        async with control.repository.database.read_session() as reader:
            event = await reader.get(AgentEventModel, event_key)
            operation = (
                await reader.get(AgentOperationModel, event.operation_id)
                if event is not None and event.operation_id is not None
                else None
            )
        if event is not None and event.operation_id is None:
            return await _deny_unowned(control, service, identity, key, event, args)
        if event is None or operation is None or operation.work_id != identity:
            raise ExternalAgentArgumentError(
                "external_agent_question_not_found", "reply_to 不是这个子任务的待回答请求。"
            )
        answer = args["answer"]
        native: dict[str, Any] = {
            "action": "respond",
            "operation_id": operation.id,
            "permission_id": str(event_key),
        }
        if isinstance(answer, dict):
            native["response"] = answer
        else:
            native["option_id"] = str(answer)
        payload = json.loads(event.payload_json).get("payload") or {}
        answer = {
            "answered_via": "yuki",
            "answer_reason": text,
            "answer_request": {"kind": event.kind, "tool": payload.get("tool")},
        }
        result = _dispatched(
            await service.execute(
                native,
                _request_id(identity, key, "answer"),
                control.source.actor_person_id,
                provenance=answer,
                host_call_key=key,
                owner_work_id=identity,
            )
        )
        return {
            "id": identity,
            "answered": str(event_key),
            "status": result.get("status"),
            "remaining": await _remaining(control, identity),
        }
    if not text:
        raise ValueError("invalid_subagent_message")
    latest = await _latest_operation(control, identity)
    if latest is None or latest.session_id is None:
        raise ExternalAgentArgumentError(
            "session_not_ready", "原生会话还没有确认；等待回执后再追加。"
        )
    mode = args.get("mode", "queue")
    native = {"action": mode, "prompt": text}
    if mode == "queue":
        native.update(_input_options(executor))
    if mode == "steer":
        native["operation_id"] = latest.id
    else:
        native["session_id"] = latest.session_id
    result = _dispatched(
        await service.execute(
            native,
            _request_id(identity, key, mode),
            control.source.actor_person_id,
            host_call_key=key,
            owner_work_id=identity,
        )
    )
    return {
        "id": identity,
        "status": result.get("status"),
        "operation_id": result.get("operation_id"),
        "pending": result.get("pending"),
    }


async def _deny_unowned(
    control: Any, service: Any, identity: str, key: str, event: Any, args: dict[str, Any]
) -> dict[str, Any]:
    """A wait no operation received, on a session this record held: deny only."""
    session_id = await unowned_session(control.repository.database, identity, event)
    if session_id is None:
        raise ExternalAgentArgumentError(
            "external_agent_question_not_found", "reply_to 不是这个子任务会话上的等待。"
        )
    answer = args["answer"]
    native: dict[str, Any] = {
        "action": "respond",
        "session_id": session_id,
        "permission_id": str(event.id),
    }
    if isinstance(answer, dict):
        native["response"] = answer
    else:
        native["option_id"] = str(answer)
    result = _dispatched(
        await service.execute(
            native,
            _request_id(identity, key, "deny"),
            control.source.actor_person_id,
            provenance={"unowned_work_id": identity},
            host_call_key=key,
        )
    )
    return {
        "id": identity,
        "answered": str(event.id),
        "status": result.get("status"),
        "remaining": await _remaining(control, identity),
    }


async def _remaining(control: Any, identity: str) -> list[dict[str, Any]]:
    """Every other request of this record still waiting on the parent, one by one.

    The answer just registered counts while in flight; if its receipt comes back
    unknown or failed, the request is pending again (on the card, and in a refused wait).
    """
    async with control.repository.database.read_session() as reader:
        waiting = await waiting_on_parent(reader, identity)
    return [{key: item[key] for key in _LISTED} for item in waiting]


async def unowned_session(database: Any, identity: str, event: Any) -> str | None:
    """The internal session of a wait that this record can still deny."""
    from yuki.external_agents.repository import session_key

    if event.instance_id is None or event.native_session_id is None:
        return None
    session_id = session_key(event.instance_id, event.native_session_id)
    async with database.read_session() as reader:
        return session_id if await holds_session_wait(reader, session_id, identity) else None


async def _manage_native_pause(
    control: Any,
    identity: str,
    action: str,
    revision: int | None,
) -> dict[str, Any] | None:
    """Pause Yuki's reactions, leaving the native process and outstanding turns intact."""
    from yuki.runtime.work_management import WorkManagementError, manage_work

    database = control.repository.database
    async with database.read_session() as reader:
        row = (
            await reader.execute(select(work.c.state, work.c.revision).where(work.c.id == identity))
        ).one()
        # Its turn broke meanwhile: nothing runs that a bare resume could follow.
        broken = row.state == "suspended" and not await turns_out(reader, identity)
    if action == "resume" and (row.state != "suspended" or broken):
        return None
    waiting = await _remaining(control, identity) if action == "resume" else []
    async with database.immediate_session() as writer:
        await control.repository._assert_lease(writer, control.lease)
        expected = row.revision if revision is None else revision
        if action == "pause":
            try:
                _, state = await manage_work(writer, identity, expected, "pause")
            except WorkManagementError as exc:
                raise ValueError(exc.code) from exc
        else:
            state = "waiting_user" if waiting else "waiting_external"
            changed = await writer.execute(
                move_work(
                    work.c.id == identity,
                    work.c.state == "suspended",
                    work.c.revision == expected,
                    state=state,
                    reason="native_request" if waiting else "native_executor",
                )
            )
            if not changed.rowcount:
                raise ValueError("version_conflict")
        pending = await turns_out(writer, identity)
    return {
        "id": identity,
        "status": state,
        "native_pending": pending,
        "native_action": "unchanged",
        "remaining": waiting,
    }


async def manage_external(  # noqa: C901, PLR0912
    control: Any,
    action: str,
    identity: str,
    key: str,
    text: str | None,
    executor: dict[str, Any],
    *,
    revision: int | None = None,
) -> dict[str, Any]:
    """Pause, resume, cancel or release a delegation. Observations never own native runs.

    ``revision`` is the one the caller read the record at, if any. cancel checks it in
    the writer that ends the record, and resume in the writer that reopens it before
    anything is dispatched; a record moved on since then is a version_conflict.
    A failed record only opens cancel (give up recovery); release it afterwards.
    """
    from yuki.runtime.work_management import WorkManagementError, manage_work

    database = control.repository.database
    service = _service(control)
    observe = executor["relationship"] == "observe"
    if action in {"pause", "resume"}:
        local = await _manage_native_pause(control, identity, action, revision)
        if local is not None:
            if action == "resume" and text and not observe:
                local["instruction"] = await message_external(
                    control, {"text": text}, key, identity, executor
                )
            return local
    if action == "resume":
        if observe:
            raise ExternalAgentArgumentError("observe_only", "观察不能恢复；需要时重新开始观察。")
        if not text:
            raise ExternalAgentArgumentError(
                "resume_text_required", "恢复编码 Agent 子任务需要 text：在同一会话继续的要求。"
            )
        latest = await _latest_operation(control, identity)
        session = executor.get("session_id") or (latest.session_id if latest else None)
        request_id = _request_id(identity, key, "resume")
        async with database.read_session() as reader:
            prior = (
                (await reader.execute(select(work).where(work.c.id == identity))).mappings().one()
            )
            # A replayed call reads its original receipt: nothing is reopened or moved.
            replayed = await reader.get(AgentOperationModel, request_id) is not None
        reopened_at = datetime.now(UTC)
        reopened = False
        if not replayed:
            async with database.immediate_session() as writer:
                await control.repository._assert_lease(writer, control.lease)
                if session is not None:
                    owner = await Delegations.session_owner(writer, session)
                    if owner is not None and owner != identity:
                        raise _conflict(owner)
                resumer = await _resumer(writer, control, identity)
                # An open record whose turn broke starts a new turn like an ended one.
                broken = not await turns_out(writer, identity)
                changed = await writer.execute(
                    move_work(
                        work.c.id == identity,
                        work.c.state.in_(
                            ("completed", "failed", "waiting_external", "waiting_user", "suspended")
                            if broken
                            else ("completed", "failed")
                        ),
                        true() if revision is None else work.c.revision == revision,
                        state="waiting_external",
                        reason="native_executor",
                        parent_work_id=prior["parent_work_id"] if resumer is None else resumer,
                    )
                )
                if revision is not None and not changed.rowcount:
                    raise ValueError("version_conflict")
                reopened = bool(changed.rowcount)
                if reopened and resumer is not None and prior["parent_work_id"] is not None:
                    # The earlier parent no longer owns this record's runs.
                    await control.repository.resettle_deferred(writer, prior["parent_work_id"])
        native: dict[str, Any] = {
            "action": "prompt",
            "instance_id": executor["instance_id"],
            "prompt": text,
            "resume": True,
        }
        if session is not None:
            native["session_id"] = session
        native.update(_input_options(executor))
        try:
            result = await service.execute(
                native,
                request_id,
                control.source.actor_person_id,
                owner_work_id=identity,
                host_call_key=key,
            )
        except Exception:
            if reopened:
                await _unopen(database, prior, request_id, reopened_at)
            raise
        if result.get("error") and result.get("executed") is False:
            if reopened:
                await _unopen(database, prior, request_id, reopened_at)
            _dispatched(result)
        return {"id": identity, "status": "running", "dispatch": _receipt(result)}
    if action == "release" and not observe:
        async with database.read_session() as reader:
            state = await reader.scalar(select(work.c.state).where(work.c.id == identity))
        if state == "failed":
            # Refused before any native operation: cancel first, then release.
            raise ExternalAgentArgumentError("failed_record_release", _FAILED_RELEASE)
    if action == "release" or observe:
        # Release (or stopping an observation) detaches Yuki's operations first; a
        # releasing connector closes Yuki's own native process at the turn boundary.
        selection = await service.release(
            identity,
            control.source.actor_person_id,
            request_id=_request_id(identity, key, action),
            host_call_key=key,
            close_owner=action == "release" and not observe,
        )
    async with database.immediate_session() as writer:
        await control.repository._assert_lease(writer, control.lease)
        row = (await writer.execute(select(work).where(work.c.id == identity))).mappings().one()
        abandon = action == "cancel" and not observe
        if abandon and revision is not None and row["revision"] != revision:
            raise ValueError("version_conflict")
        # Cancel also ends a failed record (gives up its recovery), so the reply matches
        # its stored state. Its native run already ended: only the retire sweep cancels
        # waiting runs. Any other ended record stays as it is and the reply names it.
        state = row["state"]
        if state not in TERMINAL or (abandon and state == "failed"):
            if action == "release" or observe:
                # A repeated release belongs to its original set of runs. A resume
                # also changes the revision before its new prompt is registered.
                if row["revision"] != selection.revision or await writer.scalar(
                    select(AgentOperationModel.id)
                    .where(
                        AgentOperationModel.work_id == identity,
                        AgentOperationModel.run_id.is_not(None),
                        AgentOperationModel.detached_at.is_(None),
                    )
                    .limit(1)
                ):
                    return {
                        "id": identity,
                        "status": row["state"],
                        "relationship": executor["relationship"],
                    }
                # Ending Yuki's relationship only: the operations are already detached,
                # so no native cancel follows (taskbook §4.11).
                await writer.execute(
                    move_work(
                        work.c.id == identity,
                        state="cancelled",
                        reason="released" if action == "release" else "observation_stopped",
                    )
                )
            else:
                try:
                    await manage_work(writer, identity, row["revision"], "cancel", reason=text)
                except WorkManagementError as exc:
                    raise ValueError(exc.code) from exc
            await _settled_by_parent(writer, identity)
            state = "cancelled"
        stop = await unconfirmed_stop(writer, identity) if state == "cancelled" else None
    return {
        "id": identity,
        "status": state,
        "relationship": executor["relationship"],
        **({"stop": stop} if stop is not None else {}),
    }


async def _resumer(writer: Any, control: Any, identity: str) -> str | None:
    """The Work a resume moves the record to, or None when the record stays put.

    The resumed run is the resumer's own execution: its result, its questions and its
    completion's deferral belong to the Work that resumed (#709, #844). Waits other
    Works hold on the record stay valid: they read its runs, not its parent.
    A Work tree stays in one conversation and generation, as at creation.
    """
    if control.current is None:
        return None
    record = (await writer.execute(select(work).where(work.c.id == identity))).mappings().one()
    resumer = str(control.current["id"])
    if (
        record["parent_work_id"] == resumer
        or record["conversation_id"] != control.lease.conversation_id
        or record["generation"] != control.lease.generation
    ):
        return None
    return resumer


async def _unopen(database: Any, prior: Any, request_id: str, reopened_at: datetime) -> None:
    """A resume that registered nothing gives the record back exactly as it was.

    Not over another caller's run registered on the reopened record meanwhile; the
    restored revision keeps the original result's publication watermark, so no second
    result is published for a run that never started; the result keeps the revision it
    was published at (``watermark``), so nobody takes the restore for a new result.
    """
    from yuki.runtime.subagent_schema import children, watermark

    async with database.immediate_session() as writer:
        if await writer.get(AgentOperationModel, request_id) is not None:
            return
        other = await writer.scalar(
            select(AgentOperationModel.id)
            .where(
                AgentOperationModel.work_id == prior["id"],
                AgentOperationModel.created_at >= reopened_at,
            )
            .limit(1)
        )
        if other is not None:
            return
        restored = await writer.scalar(
            move_work(
                work.c.id == prior["id"],
                work.c.state == "waiting_external",
                state=prior["state"],
                reason=prior["reason"],
                parent_work_id=prior["parent_work_id"],
            ).returning(work.c.revision)
        )
        if restored is not None:
            await writer.execute(
                update(children)
                .where(
                    children.c.work_id == prior["id"],
                    children.c.notified_revision == prior["revision"],
                )
                .values(watermark(restored))
            )


async def authorize_record(control: Any, identity: str) -> None:
    """A record is managed by the person it acts for, from any of their conversations.

    The Desktop's "this computer" actions reach a delegation from the person's own
    conversation, not from the parent Work (§7.3); another person never can.
    """
    from yuki.identity.person_identity import same_person_id

    async with control.repository.database.read_session() as reader:
        source_json = await reader.scalar(select(work.c.source_json).where(work.c.id == identity))
        actor = parse_work_source(source_json).actor_person_id if source_json else None
        if not actor or not await same_person_id(reader, actor, _actor(control)):
            raise ValueError("subtask_not_owned")


async def record_executor(control: Any, identity: str) -> dict[str, Any] | None:
    async with control.repository.database.read_session() as reader:
        return await executor_of(reader, identity)


async def browse(control: Any, agents: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    """get_tasks(agents=…): devices and agents, an agent's sessions, or a session's history."""
    from yuki.external_agents.views import agent_view

    service = _service(control)
    actor = _actor(control)
    # Reads are not registered; the id only names this one device RPC.
    request_id = f"browse:{time.time_ns()}"
    grant = None
    if "agent" in agents:
        # A granted instance is read through its grant, as the owner reads their own.
        instance, grant = await _agent(service, agents["agent"], actor)
        agents = {**agents, "agent": instance.id}
    grant_id = grant.id if grant is not None else None
    if "session" in agents:
        wire: dict[str, Any] = {"action": "get", "session_id": agents["session"]}
        if "agent" in agents:
            wire["instance_id"] = agents["agent"]
        if args.get("history"):
            wire["include_history"] = True
        if "cursor" in args:
            wire["native_cursor"] = args["cursor"]
        return agent_view(await service.execute(wire, request_id, actor, grant_id=grant_id))
    if "agent" in agents:
        wire = {"action": "list", "instance_id": agents["agent"]}
        if "cursor" in args:
            wire["native_cursor"] = args["cursor"]
        return agent_view(await service.execute(wire, request_id, actor, grant_id=grant_id))
    catalog = await service.catalog(actor, agents.get("device"))
    running = await _running_records(control, actor)
    for device in catalog["devices"]:
        device["records"] = running.get(device["id"], [])
    if "device" not in agents:
        # Instances others granted to the actor: a reference and what it allows, no device.
        catalog["shared"] = await AgentShares(service).catalog(actor)
        catalog["shared_computers"] = await ComputerGrants(service).catalog(actor)
    return agent_view(catalog)


async def _running_records(control: Any, actor: str) -> dict[str, list[dict[str, Any]]]:
    """Facts on the card: what each device is running or waiting on (no cap, D3)."""
    from yuki.external_agents.delegation import delegation_state, delegation_work_state
    from yuki.identity.person_identity import person_family_condition
    from yuki.runtime.subagent_schema import children

    rows: dict[str, list[dict[str, Any]]] = {}
    async with control.repository.database.read_session() as reader:
        records = (
            await reader.execute(
                select(work.c.id, delegation_work_state(), work.c.reason, children.c.executor_json)
                .join(children, children.c.work_id == work.c.id)
                .where(
                    children.c.executor_json.is_not(None),
                    work.c.state.not_in(TERMINAL),
                    person_family_condition(
                        func.json_extract(work.c.source_json, "$.actor_person_id"), actor
                    ),
                )
                .order_by(work.c.created, work.c.id)
            )
        ).all()
    for identity, state, reason, executor_json in records:
        executor = json.loads(executor_json)
        rows.setdefault(executor["device_id"], []).append(
            {
                "id": identity,
                "agent": executor["instance_id"],
                "relationship": executor["relationship"],
                "state": delegation_state(state, reason),
            }
        )
    return rows
