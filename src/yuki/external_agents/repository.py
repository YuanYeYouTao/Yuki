"""Device resources and original receipts, with short, fact-only writer transactions."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import Any, cast
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import Row, Select, and_, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.client_api.db_models import ClientDeviceGrantModel, ClientDeviceModel
from yuki.client_api.errors import ClientError
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.external_agents.answers import settlement
from yuki.external_agents.cards import encode_card, external_agent_card, wake_event
from yuki.external_agents.db_models import (
    ANSWER_COMMAND,
    ANSWER_CONNECTION,
    ANSWER_OPERATION,
    ANSWER_REQUEST,
    GRANT_OF,
    AgentEventModel,
    AgentExecutionModel,
    AgentGrantModel,
    AgentInstanceModel,
    AgentOperationModel,
    AgentSessionModel,
)
from yuki.external_agents.delegation import (
    FOLLOWED,
    OWNER_LOST,
    OWNER_NOT_ATTACHED,
    TURN_LOST_DETAIL,
    Delegations,
    answer_taken,
    executor_of,
    final_receipt,
    holds_owner,
    holds_session_wait,
    idle_waited,
    owners_gone,
    release_answer,
    release_reference,
    resolution_key,
    turn_lost,
)
from yuki.external_agents.errors import ExternalAgentArgumentError
from yuki.external_agents.identity import ConnectorIdentityService, notify_people
from yuki.external_agents.sharing import NEW_INPUT, GrantUse, check_use, shared_run_state
from yuki.identity.credentials import require_person
from yuki.identity.person_identity import person_family_condition, person_root_id, same_person_id
from yuki.persistence.commit_hints import mark_agent_update, mark_change, mark_run_results
from yuki.persistence.database import Database
from yuki.persistence.unit_of_work import optional_session
from yuki.runtime.work_repository import TERMINAL, WorkLease, WorkRepository, move_work
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_wait import PreparedWaitAction, WorkWaitRepository
from yuki.sandbox.db_models import SandboxTaskContinuationModel, SandboxTaskRunModel

# Controls of an original operation (or of a session wait). The Work that issued one is
# told what it settled through a private input, committed with the control's receipt.
CONTROLS = frozenset({"steer", "respond", "cancel", "detach"})


def encode(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)


def without_file_copies(event: dict[str, Any]) -> dict[str, Any]:
    """The fact to keep of an edit: what changed, without the whole file before and after.

    ACP sends both full texts for display next to the tool's own input, which holds the
    edit. An agent that names no input leaves them as the only record: those stay.
    """
    payload = event.get("payload")
    native = payload.get("native") if isinstance(payload, dict) else None
    content = native.get("content") if isinstance(native, dict) else None
    if not isinstance(payload, dict) or not isinstance(native, dict) or not native.get("rawInput"):
        return event
    if not isinstance(content, list):
        return event
    kept = [
        {key: value for key, value in block.items() if key not in {"oldText", "newText"}}
        if isinstance(block, dict) and block.get("type") == "diff"
        else block
        for block in content
    ]
    return {**event, "payload": {**payload, "native": {**native, "content": kept}}}


def instance_key(device_id: str, local_id: str) -> str:
    return str(uuid5(UUID(device_id), f"agent:{local_id}"))


def session_key(instance_id: str, native_id: str) -> str:
    return str(uuid5(UUID(instance_id), f"session:{native_id}"))


def execution_key(session_id: str, native_id: str) -> str:
    return str(uuid5(UUID(session_id), f"execution:{native_id}"))


async def _check_answer(
    writer: AsyncSession, instance: str, session_id: str | None, arguments: dict[str, Any]
) -> None:
    """The first registered answer wins, whether sent by Main or the Desktop."""
    operation = arguments.get("operation_id")
    claimed = select(AgentOperationModel.id).where(
        ANSWER_COMMAND,
        AgentOperationModel.instance_id == instance,
        ANSWER_OPERATION == operation,
        ANSWER_REQUEST == str(arguments["native_request_id"]),
        ANSWER_CONNECTION == arguments.get("connection_id"),
        answer_taken(),
    )
    if operation is None:
        claimed = claimed.where(AgentOperationModel.session_id == session_id)
    if await writer.scalar(claimed.limit(1)) is not None:
        raise ExternalAgentArgumentError(
            "request_already_answered",
            "这个请求已经有人回答（先答者生效），本次未派发；结果见该子任务的时间线。",
        )


def session_observation(operation: AgentOperationModel) -> bool:
    return (
        operation.action == "watch"
        and json.loads(operation.command_json).get("observation_scope") == "session"
    )


class CatalogSuperseded(Exception):
    """The connection owning a prepared catalog was replaced before publication."""


class RetirementSuperseded(Exception):
    """Maintenance no longer has the waiting native target it read."""


async def _retirement_current(
    session: AsyncSession, source: dict[str, Any], command: dict[str, Any], session_id: str | None
) -> bool:
    arguments = command.get("arguments", {})
    target = arguments.get("operation_id")
    if source.get("source_cleanup") != f"external-retire:{target}":
        return True
    # A final receipt, release or transition from queue to turn can overtake
    # preparation. The next maintenance pass reads any new target from scratch.
    current = await session.scalar(
        select(AgentOperationModel.id)
        .join(SandboxTaskRunModel, SandboxTaskRunModel.request_id == AgentOperationModel.id)
        .where(
            AgentOperationModel.id == target,
            AgentOperationModel.session_id == session_id,
            AgentOperationModel.detached_at.is_(None),
            AgentOperationModel.native_execution_id == command.get("execution_id"),
            func.json_extract(AgentOperationModel.result_json, "$.queued_submission_id")
            == arguments.get("queued_submission_id"),
            SandboxTaskRunModel.status == "waiting",
        )
    )
    return current is not None


def original_use(row: AgentOperationModel) -> GrantUse | None:
    """The grant an original operation went through; ending it goes through the same one."""
    grant = json.loads(row.source_json).get("grant_id")
    return GrantUse(grant, row.work_id) if isinstance(grant, str) else None


def _event_sources(operation_ids: str) -> Select[Any]:
    """Recheck the same indexed sources in the writer, including current read ownership."""
    op = AgentOperationModel
    selected = func.json_each(operation_ids).table_valued("value")
    query = select(op.id, op.work_id).where(op.id.in_(select(selected.c.value))).order_by(op.id)
    # As for personal Work reads, include both the actor and a private entry's owner.
    # A host call can be made on a different Work from the one holding the operation.
    entry = CanonicalConversationModel
    return (
        query.add_columns(
            AgentGrantModel.revoked_at,
            person_root_id(op.actor_person_id).label("actor"),
            person_root_id(func.json_extract(work.c.source_json, "$.actor_person_id")).label(
                "work_actor"
            ),
            person_root_id(entry.person_id).label("private_owner"),
        )
        .select_from(op)
        .outerjoin(AgentGrantModel, AgentGrantModel.id == GRANT_OF)
        .outerjoin(work, or_(work.c.id == op.work_id, work.c.id == op.issuer_work_id))
        .outerjoin(entry, and_(entry.id == work.c.conversation_id, entry.kind == "private"))
        .order_by(work.c.id)
    )


def _operation_readers(sources: Iterable[Row[Any]]) -> set[str]:
    """A revoked grant cuts later events off the grantee's card."""
    return {
        person
        for row in sources
        if row.revoked_at is None
        for person in (row.actor, row.work_actor, row.private_owner)
        if person is not None
    }


class AgentRepository:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.identity = ConnectorIdentityService(database)
        self.delegations = Delegations(database)

    async def authorize(
        self,
        session: AsyncSession,
        instance_id: str,
        actor_person_id: str,
        use: GrantUse | None = None,
        *,
        new_input: bool = True,
    ) -> AgentInstanceModel:
        """The device's person, or a grantee acting through a grant on this instance.

        A grantee's new input or read needs the grant active now; ending what already
        runs (cancel, detach) needs only that the record went through that grant.
        """
        instance = await session.get(AgentInstanceModel, instance_id)
        if instance is None:
            raise ValueError("external_agent_not_found")
        device = await session.get(ClientDeviceModel, instance.device_id)
        await require_person(session, actor_person_id)
        if device is not None and await same_person_id(session, device.person_id, actor_person_id):
            return instance
        if device is None or use is None:
            raise ValueError("external_agent_not_found")
        if new_input:
            await check_use(session, use.grant_id, instance_id, actor_person_id)
        else:
            # Ending what already runs needs no active grant, but still its grantee.
            grantee = await session.scalar(
                select(AgentGrantModel.grantee_person_id).where(
                    AgentGrantModel.id == use.grant_id, AgentGrantModel.instance_id == instance_id
                )
            )
            if grantee is None or not await same_person_id(session, grantee, actor_person_id):
                raise ValueError("external_agent_not_found")
        return instance

    async def owns(self, instance: AgentInstanceModel, actor: str) -> bool:
        async with self.database.read_session() as session:
            device = await session.get(ClientDeviceModel, instance.device_id)
            return device is not None and await same_person_id(session, device.person_id, actor)

    async def instance(
        self, identity: str, actor: str, use: GrantUse | None = None, *, new_input: bool = True
    ) -> AgentInstanceModel:
        async with self.database.read_session() as session:
            return await self.authorize(session, identity, actor, use, new_input=new_input)

    async def operation_instance(self, row: AgentOperationModel) -> AgentInstanceModel:
        """The instance an original operation ran on, for maintenance of that operation."""
        return await self.instance(
            row.instance_id, row.actor_person_id, original_use(row), new_input=False
        )

    async def catalog(
        self, actor: str
    ) -> list[tuple[AgentInstanceModel | None, ClientDeviceModel]]:
        async with self.database.read_session() as session:
            root = await require_person(session, actor)
            return [
                (instance, device)
                for instance, device in await session.execute(
                    select(AgentInstanceModel, ClientDeviceModel)
                    .select_from(ClientDeviceModel)
                    .outerjoin(
                        AgentInstanceModel,
                        and_(
                            AgentInstanceModel.device_id == ClientDeviceModel.id,
                            func.coalesce(
                                func.json_extract(AgentInstanceModel.catalog_json, "$._configured"),
                                1,
                            )
                            == 1,
                        ),
                    )
                    .where(
                        person_family_condition(ClientDeviceModel.person_id, root),
                        ClientDeviceModel.revoked_at.is_(None),
                        ClientDeviceModel.purpose == "connector",
                    )
                    .order_by(ClientDeviceModel.id, AgentInstanceModel.id)
                )
            ]

    async def register(
        self,
        device_id: str,
        catalog: list[dict[str, Any]],
        *,
        current: Callable[[], bool] | None = None,
        synchronize: bool = False,
    ) -> frozenset[str]:
        """Write catalog changes; returns the local IDs this write found no longer listed.

        Connection activity and heartbeat remain in memory.
        """
        prepared = {
            str(item["id"]): encode(
                {
                    key: item[key]
                    for key in (
                        "label",
                        "driver",
                        "capabilities",
                        "status",
                        "error_type",
                    )
                    if key in item
                }
            )
            for item in catalog
        }
        async with self.database.read_session() as session:
            await self.identity.require_device(session, device_id)
            existing = {
                row.local_id: row.catalog_json
                for row in await session.scalars(
                    select(AgentInstanceModel).where(AgentInstanceModel.device_id == device_id)
                )
            }
        changes = any(existing.get(key) != value for key, value in prepared.items()) or any(
            key not in prepared and json.loads(value).get("_configured", True)
            for key, value in existing.items()
        )
        if not changes and not synchronize:
            return frozenset()
        async with self.database.immediate_session() as session:
            await self.identity.require_device(session, device_id)
            if current is not None and not current():
                raise CatalogSuperseded
            for local_id, value in prepared.items():
                statement = insert(AgentInstanceModel).values(
                    id=instance_key(device_id, local_id),
                    device_id=device_id,
                    local_id=local_id,
                    catalog_json=value,
                )
                await session.execute(
                    statement.on_conflict_do_update(
                        index_elements=[AgentInstanceModel.id],
                        set_={"catalog_json": value},
                        where=AgentInstanceModel.catalog_json != value,
                    )
                )
            selected = func.json_each(encode(list(prepared))).table_valued("value")
            removed = await session.scalars(
                update(AgentInstanceModel)
                .where(
                    AgentInstanceModel.device_id == device_id,
                    AgentInstanceModel.local_id.not_in(select(selected.c.value)),
                    func.coalesce(
                        func.json_extract(AgentInstanceModel.catalog_json, "$._configured"), 1
                    )
                    == 1,
                )
                .values(
                    catalog_json=func.json_set(
                        AgentInstanceModel.catalog_json, "$._configured", func.json("false")
                    )
                )
                .returning(AgentInstanceModel.local_id)
            )
            gone = frozenset(removed)
            if current is not None and not current():
                raise CatalogSuperseded
        return gone

    async def unowned_requests(
        self, instance: AgentInstanceModel, native_session: str
    ) -> list[dict[str, Any]]:
        """Native waits in this session that no operation received, still unresolved.

        Only metadata was uploaded for them (tool name, time); never their content.
        Callers have already authorized the actor for this instance's device. Only
        this session's unowned waits and their resolutions are read.
        """
        stored = AgentEventModel.payload_json
        async with self.database.read_session() as reader:
            rows = (
                await reader.execute(
                    select(
                        AgentEventModel.id,
                        AgentEventModel.kind,
                        AgentEventModel.payload_json,
                        AgentEventModel.created_at,
                    )
                    .where(
                        AgentEventModel.instance_id == instance.id,
                        AgentEventModel.native_session_id == native_session,
                        AgentEventModel.operation_id.is_(None),
                        or_(
                            and_(
                                AgentEventModel.kind.in_(("permission", "question")),
                                func.json_extract(stored, "$.payload.unowned") == 1,
                            ),
                            func.json_extract(stored, "$.payload.permission_resolved").is_not(None),
                        ),
                    )
                    .order_by(AgentEventModel.id)
                )
            ).all()
        pending: dict[str, dict[str, Any]] = {}
        for identity, kind, payload_json, created in rows:
            payload = json.loads(payload_json).get("payload")
            if not isinstance(payload, dict):
                continue
            if kind in {"permission", "question"} and payload.get("unowned") is True:
                pending[str(payload.get("native_request_id"))] = {
                    "permission_id": str(identity),
                    "kind": kind,
                    "tool": payload.get("tool"),
                    "received_at": created.replace(tzinfo=UTC).isoformat(),
                    "options": ["deny"],
                }
            elif isinstance(payload.get("permission_resolved"), str):
                pending.pop(payload["permission_resolved"], None)
        return list(pending.values())

    async def native_session(
        self,
        identity: str,
        actor: str,
        instance_id: str | None = None,
        use: GrantUse | None = None,
        *,
        new_input: bool = True,
    ) -> AgentSessionModel:
        async with self.database.read_session() as session:
            resource = await session.get(AgentSessionModel, identity)
            if resource is None and instance_id is not None:
                # Under a named agent, the native session ID users see names it too.
                resource = await session.scalar(
                    select(AgentSessionModel).where(
                        AgentSessionModel.instance_id == instance_id,
                        AgentSessionModel.native_id == identity,
                    )
                )
            if resource is None:
                raise ValueError("external_agent_not_found")
            # A grantee reaches any session of the granted instance, as its owner does.
            await self.authorize(session, resource.instance_id, actor, use, new_input=new_input)
            return resource

    @staticmethod
    async def _device_person(session: AsyncSession, instance_id: str, actor: str) -> bool:
        instance = await session.get(AgentInstanceModel, instance_id)
        device = (
            await session.get(ClientDeviceModel, instance.device_id)
            if instance is not None
            else None
        )
        return device is not None and await same_person_id(session, device.person_id, actor)

    async def remember_sessions(
        self, instance_id: str, actor: str, native_ids: list[str], use: GrantUse | None = None
    ) -> dict[str, str]:
        mapping = {value: session_key(instance_id, value) for value in native_ids}
        if not mapping:
            return mapping
        async with self.database.read_session() as session:
            await self.authorize(session, instance_id, actor, use)
            known = set(
                await session.scalars(
                    select(AgentSessionModel.native_id).where(
                        AgentSessionModel.instance_id == instance_id,
                        AgentSessionModel.native_id.in_(native_ids),
                    )
                )
            )
        missing = set(mapping) - known
        if missing:
            async with self.database.immediate_session() as session:
                await self.authorize(session, instance_id, actor, use)
                for native_id in missing:
                    await session.execute(
                        insert(AgentSessionModel)
                        .values(id=mapping[native_id], instance_id=instance_id, native_id=native_id)
                        .on_conflict_do_nothing()
                    )
        return mapping

    async def operation(
        self, identity: str, actor: str, use: GrantUse | None = None, *, new_input: bool = True
    ) -> AgentOperationModel:
        async with self.database.read_session() as session:
            row = await session.scalar(
                select(AgentOperationModel).where(
                    or_(AgentOperationModel.id == identity, AgentOperationModel.run_id == identity)
                )
            )
            if row is None:
                raise ValueError("external_agent_not_found")
            await self.authorize(session, row.instance_id, actor, use, new_input=new_input)
            if (
                use is not None
                and row.work_id != use.record_id
                and not await self._device_person(session, row.instance_id, actor)
            ):
                # A grantee addresses only its own delegation's operations.
                raise ValueError("external_agent_not_found")
            return row

    async def execution_operations(
        self, instance_id: str, session_id: str, native_id: str, actor: str
    ) -> list[AgentOperationModel]:
        async with self.database.read_session() as session:
            await self.authorize(session, instance_id, actor)
            return list(
                await session.scalars(
                    select(AgentOperationModel)
                    .where(
                        AgentOperationModel.instance_id == instance_id,
                        AgentOperationModel.session_id == session_id,
                        AgentOperationModel.native_execution_id == native_id,
                        AgentOperationModel.action.in_(("prompt", "queue")),
                        person_family_condition(AgentOperationModel.actor_person_id, actor),
                        func.coalesce(
                            func.json_extract(AgentOperationModel.result_json, "$.executed"), 1
                        )
                        != 0,
                        func.coalesce(
                            func.json_extract(AgentOperationModel.result_json, "$.admitted"), 1
                        )
                        != 0,
                    )
                    .limit(2)
                )
            )

    async def work_operation(
        self,
        operation_id: str,
        *,
        work_id: str,
        action: str,
        actor_person_id: str,
        session: AsyncSession,
    ) -> dict[str, Any] | None:
        """Read an original Work control receipt, without authorizing a new effect."""
        operation = await session.scalar(
            select(AgentOperationModel).where(
                AgentOperationModel.id == operation_id,
                AgentOperationModel.work_id == work_id,
                AgentOperationModel.action == action,
                AgentOperationModel.actor_person_id == actor_person_id,
            )
        )
        if operation is None:
            return None
        return {**await self.operation_view(operation, session=session), "action": operation.action}

    async def operation_view(
        self, operation: AgentOperationModel, *, session: AsyncSession | None = None
    ) -> dict[str, Any]:
        """Project the original local receipt for public reads and Work recovery."""
        result = json.loads(operation.result_json or "{}")
        native_execution = (
            result.get("execution_id")
            if session_observation(operation)
            else operation.native_execution_id
        )
        native = {
            "session_id": result.get("session_id"),
            "execution_id": native_execution,
        }
        execution_id = (
            execution_key(operation.session_id, native_execution)
            if operation.session_id and native_execution
            else None
        )
        async with optional_session(self.database, session, write=False) as reader:
            if (
                operation.action == "cancel"
                and result.get("admitted") is True
                and result.get("pending") is True
                and operation.native_execution_id is not None
            ):
                # Interrupt admission and the original execution's terminal fact can
                # arrive on different operations (for example, a later watch).
                terminal = await reader.scalar(
                    select(AgentOperationModel.result_json)
                    .where(
                        AgentOperationModel.instance_id == operation.instance_id,
                        AgentOperationModel.session_id == operation.session_id,
                        AgentOperationModel.native_execution_id == operation.native_execution_id,
                        AgentOperationModel.action.in_(("prompt", "queue", "watch")),
                        func.json_type(AgentOperationModel.result_json, "$.admitted") == "true",
                        func.json_type(AgentOperationModel.result_json, "$.pending") == "false",
                        func.json_extract(AgentOperationModel.result_json, "$.status").in_(
                            ("completed", "succeeded", "cancelled", "interrupted", "failed")
                        ),
                    )
                    .order_by(AgentOperationModel.created_at.desc())
                    .limit(1)
                )
                if terminal is not None:
                    native_result = json.loads(terminal)
                    result = {
                        **result,
                        "status": native_result["status"],
                        "pending": False,
                        "native_status": native_result["status"],
                        "error": native_result.get("error"),
                    }
            task = await reader.get(SandboxTaskRunModel, operation.id) if operation.run_id else None
        if isinstance(result.get("error"), dict) and "code" in result["error"]:
            result = {**result, "error_detail": result["error"], "error": result["error"]["code"]}
        if task is not None and task.status == "completed":
            completion = json.loads(task.completion_json or "{}")
            return {
                **completion,
                **(
                    {"status": "detached"}
                    if completion.get("operation_status") == "detached"
                    else {}
                ),
                "instance_id": operation.instance_id,
                "work_id": operation.work_id,
                "native_reference": native,
                "execution_id": execution_id,
            }
        return {
            **result,
            "kind": "external_agent",
            "operation_id": operation.id,
            "request_id": operation.id,
            "instance_id": operation.instance_id,
            "work_id": operation.work_id,
            "session_id": operation.session_id,
            "run_id": operation.run_id,
            "execution_id": execution_id,
            "native_reference": native,
            "pending": result.get("pending", True),
            "status": result.get("status", "unknown"),
            "answered": bool(result),
            "uncertain": not bool(result) or result.get("status") == "unknown",
            "admitted": result.get("admitted") is True,
            "ownership": "observe" if operation.action == "watch" else "execute",
        }

    async def native_execution(
        self, identity: str, actor: str, use: GrantUse | None = None
    ) -> AgentExecutionModel:
        async with self.database.read_session() as session:
            row = await session.get(AgentExecutionModel, identity)
            if row is None:
                raise ValueError("external_agent_not_found")
            resource = await session.get(AgentSessionModel, row.session_id)
            assert resource is not None
            await self.authorize(session, resource.instance_id, actor, use)
            return row

    async def remember_executions(
        self, session_id: str, native_ids: list[str], actor: str, use: GrantUse | None = None
    ) -> dict[str, str]:
        """Publish a queried page's real native turn identities in one short writer."""
        mapping = {value: execution_key(session_id, value) for value in native_ids}
        if not mapping:
            return mapping
        async with self.database.read_session() as reader:
            resource = await reader.get(AgentSessionModel, session_id)
            if resource is None:
                raise ValueError("external_agent_not_found")
            await self.authorize(reader, resource.instance_id, actor, use)
            instance_id = resource.instance_id
            known = set(
                await reader.scalars(
                    select(AgentExecutionModel.native_id).where(
                        AgentExecutionModel.session_id == session_id,
                        AgentExecutionModel.native_id.in_(mapping),
                    )
                )
            )
        missing = set(mapping) - known
        if missing:
            async with self.database.immediate_session() as writer:
                await self.authorize(writer, instance_id, actor, use)
                for native_id in missing:
                    await self._execution(writer, session_id, native_id)
        return mapping

    @staticmethod
    async def _execution(session: AsyncSession, session_id: str, native_id: str) -> str:
        identity = execution_key(session_id, native_id)
        await session.execute(
            insert(AgentExecutionModel)
            .values(id=identity, session_id=session_id, native_id=native_id)
            .on_conflict_do_nothing()
        )
        return identity

    async def prepare(
        self,
        *,
        identity: str,
        instance_id: str,
        actor: str,
        action: str,
        arguments: dict[str, Any],
        command: dict[str, Any],
        source: dict[str, Any],
        session_id: str | None,
        native_execution_id: str | None,
        lease: WorkLease | None,
        issuer_work_id: str | None = None,
        host_call_key: str | None = None,
        use: GrantUse | None = None,
    ) -> tuple[AgentOperationModel, bool]:
        digest = hashlib.sha256(encode(arguments).encode()).hexdigest()
        source_json = encode(source)
        command_json = encode(command)
        task_digest = hashlib.sha256(
            encode({"tool": "external_agent", "arguments": arguments}).encode()
        ).hexdigest()
        progress_json = encode(
            {
                "kind": "external_agent",
                "ownership": "observe" if action == "watch" else "execute",
                "operation_id": identity,
                "instance_id": instance_id,
                "session_id": session_id,
            }
        )
        now = datetime.now(UTC)
        native_run = action in {"prompt", "queue", "watch"}
        run_id = (
            str(uuid5(NAMESPACE_URL, f"yuki:external-agent:{identity}")) if native_run else None
        )
        async with self.database.immediate_session() as session:
            instance = await self.authorize(
                session,
                instance_id,
                actor,
                use,
                # A release only denies what its session still asks: it ends, it adds nothing.
                new_input=action in NEW_INPUT and "release_operation_id" not in source,
            )
            existing = await session.get(AgentOperationModel, identity)
            if existing is not None:
                if existing.payload_hash != digest or existing.source_json != source_json:
                    raise ValueError("external_agent_request_conflict")
                return existing, False
            await self.identity.require_device(session, instance.device_id)
            if action == "cancel" and not await _retirement_current(
                session, source, command, session_id
            ):
                raise RetirementSuperseded
            if lease is not None:
                await WorkRepository(self.database)._assert_lease(session, lease)
                owner = (
                    (await session.execute(select(work).where(work.c.id == source.get("work_id"))))
                    .mappings()
                    .first()
                )
                if owner is None or (owner["state"] in TERMINAL and action != "detach"):
                    # Only ending a relationship may name an ended record.
                    raise ValueError("external_agent_source_obsolete")
                if (
                    "delegation_parent_id" in source
                    and owner["parent_work_id"] != source["delegation_parent_id"]
                ):
                    raise ValueError("version_conflict")
            if (
                session_id
                and source.get("unowned_work_id")
                and not await holds_session_wait(session, session_id, source["unowned_work_id"])
            ):
                raise ValueError("external_agent_question_not_found")
            # Historical control receipts may have no native callback identity.
            callback = command.get("arguments", {})
            if action == "respond" and "native_request_id" in callback:
                await _check_answer(session, instance_id, session_id, callback)
            row = AgentOperationModel(
                id=identity,
                issuer_work_id=issuer_work_id,
                host_call_key=host_call_key,
                instance_id=instance_id,
                session_id=session_id,
                actor_person_id=actor,
                work_id=source.get("work_id"),
                source_json=source_json,
                action=action,
                payload_hash=digest,
                command_json=command_json,
                run_id=run_id,
                native_execution_id=native_execution_id,
                created_at=now,
                dispatched_at=now,
            )
            session.add(row)
            if native_run:
                session.add(
                    SandboxTaskRunModel(
                        request_id=identity,
                        source_conversation_id=source["conversation_id"],
                        source_json=source_json,
                        payload_hash=task_digest,
                        run_id=run_id,
                        status="waiting",
                        progress_json=progress_json,
                        created_at=now,
                        updated_at=now,
                    )
                )
            await session.flush()
            return row, True

    async def response(self, identity: str, result: dict[str, Any]) -> AgentOperationModel:
        serialized = encode(result)
        async with self.database.read_session() as reader:
            original = await reader.get(AgentOperationModel, identity)
            if original is None:
                raise ValueError("external_agent_not_found")
            if original.result_json == serialized:
                return original
            previous = json.loads(original.result_json or "{}")
            if final_receipt(previous) or encode(previous) == serialized:
                return original
        async with self.database.immediate_session() as session:
            query = _event_sources(encode([identity])).add_columns(
                AgentOperationModel, person_root_id(AgentGrantModel.owner_person_id).label("owner")
            )
            sources = (await session.execute(query)).all()
            if not sources:
                raise ValueError("external_agent_not_found")
            row: AgentOperationModel = sources[0].AgentOperationModel
            await self._bind_native(session, row, result)
            await self._project(session, row, result, serialized)
            readers = _operation_readers(sources)
            if owner := sources[0].owner:
                readers.add(owner)
            mark_agent_update(session, readers, progress_only=False)
            if (
                row.run_id is not None
                and final_receipt(result)
                and (executor := await executor_of(session, row.work_id)) is not None
            ):
                # A receipt that ends a record's run (a refusal, an immediate terminal)
                # settles the record exactly like a terminal event would.
                await self.delegations.settle(
                    session,
                    row,
                    executor,
                    event_id=f"receipt:{row.id}",
                    kind="receipt",
                    payload={
                        key: value
                        for key, value in result.items()
                        if key in {"error", "reason", "text"} and isinstance(value, str)
                    }
                    | (
                        {"error": str(result["error"].get("code"))}
                        if isinstance(result.get("error"), dict)
                        else {}
                    ),
                    state=result,
                    card=external_agent_card(
                        event="failed" if result.get("error") else "completed",
                        operation_id=row.id,
                        run_id=row.run_id,
                        relationship="observe"
                        if executor["relationship"] == "observe"
                        else executor["relationship"],
                        status=str(
                            result.get("status") or ("failed" if result.get("error") else "")
                        ),
                        payload={
                            "error": str(
                                result["error"].get("code")
                                if isinstance(result.get("error"), dict)
                                else result.get("error") or ""
                            )
                        }
                        if result.get("error")
                        else {},
                        session_id=row.session_id,
                        read={"get_tasks": {"id": row.work_id}},
                    ),
                    request_key=None,
                )
            if row.action in CONTROLS and row.work_id is not None and row.result_json:
                # One transaction: no reader or restart sees the receipt without it (#668).
                await self._control_settled(session, row)
            return row

    async def _bind_native(
        self, session: AsyncSession, row: AgentOperationModel, native: dict[str, Any]
    ) -> None:
        native_id = native.get("session_id")
        if isinstance(native_id, str):
            internal = session_key(row.instance_id, native_id)
            if row.session_id not in (None, internal):
                raise ValueError("external_agent_response_session_mismatch")
            await session.execute(
                insert(AgentSessionModel)
                .values(id=internal, instance_id=row.instance_id, native_id=native_id)
                .on_conflict_do_nothing()
            )
            row.session_id = internal
        execution = native.get("execution_id")
        if isinstance(execution, str):
            if not session_observation(row):
                if row.native_execution_id not in (None, execution):
                    raise ValueError("external_agent_response_execution_mismatch")
                row.native_execution_id = execution
            if row.session_id is not None:
                await self._execution(session, row.session_id, execution)

    async def _project(
        self,
        session: AsyncSession,
        row: AgentOperationModel,
        result: dict[str, Any],
        serialized: str,
    ) -> None:
        previous = json.loads(row.result_json or "{}")
        # The connector owns reduction; the server only orders its original receipts.
        if row.detached_at is not None or previous.get("pending") is False:
            return
        if (
            "state_sequence" in previous
            and result.get("state_sequence", -1) <= previous["state_sequence"]
        ):
            return
        row.result_json = serialized
        # A shared record can finish without generating a new permission event.
        # Its owner's open approvals must converge even if the grantee is offline.
        if (use := original_use(row)) is not None and (
            not previous
            or final_receipt(result)
            or shared_run_state(previous) != shared_run_state(result)
        ):
            owner = await session.scalar(
                select(person_root_id(AgentGrantModel.owner_person_id))
                .select_from(AgentGrantModel)
                .where(AgentGrantModel.id == use.grant_id)
            )
            if owner is not None:
                mark_change(session, "agent-shares", person=owner)
        if row.action == "respond":
            area = (
                "agent-shares"
                if json.loads(row.source_json).get("answered_via") == "resource_owner"
                else "approvals"
            )
            await notify_people(session, area, row.actor_person_id)
        if row.run_id:
            await session.execute(
                update(SandboxTaskRunModel)
                .where(
                    SandboxTaskRunModel.request_id == row.id,
                    SandboxTaskRunModel.status == "waiting",
                )
                .values(
                    progress_json=func.json_set(
                        SandboxTaskRunModel.progress_json, "$.session_id", row.session_id
                    )
                )
            )
            if result.get("pending") is False:
                await self._complete(session, row, result, serialized)

    @staticmethod
    async def _complete(
        session: AsyncSession,
        row: AgentOperationModel,
        payload: dict[str, Any],
        payload_json: Any,
    ) -> None:
        native_status = payload.get("status")
        status: str | None = None
        if native_status in {"completed", "succeeded"}:
            status = "succeeded"
        elif native_status in {"cancelled", "interrupted"}:
            status = "cancelled"
        elif payload.get("error") or native_status == "failed":
            status = "failed"
        elif native_status == "detached":
            status = "succeeded"
        elif native_status == "unknown":
            status = "unknown"
        if status is None:
            return
        result = func.json_set(
            payload_json,
            "$.kind",
            "external_agent",
            "$.request_id",
            row.id,
            "$.operation_id",
            row.id,
            "$.run_id",
            row.run_id,
            "$.instance_id",
            row.instance_id,
            "$.session_id",
            row.session_id,
            "$.execution_id",
            (
                execution_key(row.session_id, row.native_execution_id)
                if row.session_id and row.native_execution_id
                else None
            ),
            "$.native_reference",
            func.json_object(
                "session_id",
                payload.get("session_id"),
                "execution_id",
                row.native_execution_id,
            ),
            "$.status",
            status,
            "$.native_status",
            payload.get("native_status", native_status),
            "$.pending",
            func.json("false"),
            "$.admitted",
            func.json("true" if payload.get("admitted") is True else "false"),
        )
        completed = await session.scalar(
            update(SandboxTaskRunModel)
            .where(
                SandboxTaskRunModel.request_id == row.id,
                SandboxTaskRunModel.status != "completed",
            )
            .values(status="completed", completion_json=result, updated_at=datetime.now(UTC))
            .returning(SandboxTaskRunModel.request_id)
        )
        if completed is None:
            return
        session.add(
            SandboxTaskContinuationModel(
                request_id=row.id,
                state="ready",
                attempts=0,
                updated_at=datetime.now(UTC),
            )
        )
        if row.work_id is not None:
            mark_run_results(session, {row.work_id})
            await WorkRepository.resettle_deferred(session, row.work_id)

    async def _settle_lost_turn(
        self, session: AsyncSession, operation: AgentOperationModel, driver: str | None
    ) -> bool:
        """End the run of an ACP turn that broke: its result stays unknown for good.

        The record itself stays open with the reason; nothing is judged failed or sent
        again. Read from the stored receipt, so an outdated fact decides nothing.
        """
        result = json.loads(operation.result_json or "{}")
        if (
            operation.action == "watch"
            or result.get("pending") is False
            or not turn_lost(driver, result)
        ):
            return False
        result["pending"] = False
        operation.result_json = encode(result)
        await self._complete(session, operation, result, operation.result_json)
        return True

    async def _settle_stored_losses(
        self, session: AsyncSession, running: Select[tuple[AgentOperationModel]]
    ) -> None:
        """Turns whose loss was stored before a run was settled together with it."""
        stored = running.add_columns(AgentInstanceModel.catalog_json).where(
            func.json_extract(AgentOperationModel.result_json, "$.status") == "unknown"
        )
        for operation, catalog in (await session.execute(stored)).all():
            if await self._settle_lost_turn(session, operation, json.loads(catalog).get("driver")):
                await session.execute(
                    update(work)
                    .where(work.c.id == operation.work_id, work.c.state == "waiting_external")
                    .values(reason=json.loads(operation.result_json)["reason"])
                )

    async def _followups(self, device_id: str, events: list[dict[str, Any]]) -> None:
        """Register the follow-up operation of a turn the native owner started itself.

        The owner process exists because of one delegation (taskbook §4.8): a turn it
        starts on its own (a wake-up, a background task notice) belongs to that
        delegation as a deterministic follow-up operation with its own run and
        receipt; it never claims the original prompt's execution slot.
        """
        wanted, opening = _name_followups(events)
        if not wanted:
            return
        async with self.database.read_session() as reader:
            existing = set(
                await reader.scalars(
                    select(AgentOperationModel.id).where(AgentOperationModel.id.in_(wanted))
                )
            )
            owners = {
                row.id: row
                for row in await reader.scalars(
                    select(AgentOperationModel)
                    .join(
                        AgentInstanceModel, AgentInstanceModel.id == AgentOperationModel.instance_id
                    )
                    .where(
                        AgentInstanceModel.device_id == device_id,
                        AgentOperationModel.id.in_(set(wanted.values())),
                    )
                )
            }
        for event in events:
            identity = event.get("operation_id")
            if identity in wanted and identity not in existing and identity not in opening:
                event["operation_id"] = None
        missing = {
            key: value for key, value in wanted.items() if key not in existing and key in opening
        }
        if not missing:
            return
        now = datetime.now(UTC)
        async with self.database.immediate_session() as session:
            await self.identity.require_device(session, device_id)
            for identity, owner_id in missing.items():
                owner = owners.get(owner_id)
                # A native owner can report a late turn after its session has been
                # taken over or released. Preserve the event without claiming a run.
                if owner is None or not await self.delegations.can_follow(session, owner):
                    for event in events:
                        if event.get("operation_id") == identity:
                            event["operation_id"] = None
                    continue
                run_id = str(uuid5(NAMESPACE_URL, f"yuki:external-agent:{identity}"))
                command = encode(
                    {
                        "type": "followup",
                        "id": identity,
                        "action": "followup",
                        "owner_operation_id": owner.id,
                    }
                )
                inserted = await session.scalar(
                    insert(AgentOperationModel)
                    .values(
                        id=identity,
                        instance_id=owner.instance_id,
                        session_id=owner.session_id,
                        actor_person_id=owner.actor_person_id,
                        work_id=owner.work_id,
                        source_json=owner.source_json,
                        action="followup",
                        payload_hash=hashlib.sha256(command.encode()).hexdigest(),
                        command_json=command,
                        run_id=run_id,
                        created_at=now,
                        dispatched_at=now,
                    )
                    .on_conflict_do_nothing()
                    .returning(AgentOperationModel.id)
                )
                if inserted is None:
                    continue
                source = json.loads(owner.source_json)
                session.add(
                    SandboxTaskRunModel(
                        request_id=identity,
                        source_conversation_id=source["conversation_id"],
                        source_json=owner.source_json,
                        payload_hash=hashlib.sha256(command.encode()).hexdigest(),
                        run_id=run_id,
                        status="waiting",
                        progress_json=encode(
                            {
                                "kind": "external_agent",
                                "ownership": "execute",
                                "operation_id": identity,
                                "instance_id": owner.instance_id,
                                "session_id": owner.session_id,
                            }
                        ),
                        created_at=now,
                        updated_at=now,
                    )
                )
                # The delegation runs again: its owner started a new native turn.
                await session.execute(
                    move_work(
                        work.c.id == owner.work_id,
                        work.c.state.in_(FOLLOWED),
                        state="waiting_external",
                        reason="native_followup",
                    )
                )

    async def receive_events(  # noqa: C901, PLR0912
        self,
        device_id: str,
        events: list[dict[str, Any]],
        *,
        held: frozenset[str] = frozenset(),
    ) -> None:
        """Commit native facts. ``held``: operations whose native owner the device's
        current connection states it holds (none without a connection)."""
        await self._followups(device_id, events)
        events = [without_file_copies(event) for event in events]
        # Decode/serialize before taking the writer. No model, native RPC or network under it.
        prepared: list[tuple[dict[str, Any], str, str, Any, Any, bool]] = []
        for event in events:
            if event.get("kind") == "delta":
                continue
            payload = event.get("payload", {})
            original_wire = encode(
                {
                    key: value
                    for key, value in event.items()
                    if key not in {"sequence", "operation_state"}
                }
            )
            if not isinstance(payload, dict):
                # Unowned/replayed facts keep their existing transport receipt
                # semantics. Only an active operation consumes this payload.
                prepared.append((event, encode(event), original_wire, None, None, False))
                continue
            state = event.get("operation_state")
            # Only a fact that needs a decision becomes a Work input; progress stays
            # on the timeline (taskbook §4.5). Classified before the writer.
            wake = wake_event(event["kind"], payload, state if isinstance(state, dict) else None)
            prepared.append((event, encode(event), original_wire, state, encode(state), wake))
        if not prepared:
            return
        wait_repository = WorkWaitRepository(WorkRepository(self.database))
        operation_ids = encode(
            [event[0]["operation_id"] for event in prepared if event[0].get("operation_id")]
        )
        source_query = _event_sources(operation_ids)
        while True:
            async with self.database.read_session() as reader:
                sources = (await reader.execute(source_query)).all()
                work_ids = {row.work_id for row in sources if row.work_id is not None}
                prepared_waits = {
                    work_id: await wait_repository.prepare_external_action(reader, work_id)
                    for work_id in work_ids
                }
            async with self.database.immediate_session() as session:
                device = await self.identity.require_device(session, device_id)
                if (await session.execute(source_query)).all() != sources:
                    continue
                changed = False
                for work_id, prepared_wait in prepared_waits.items():
                    if not await wait_repository.external_action_current(
                        session, work_id, prepared_wait
                    ):
                        changed = True
                        break
                if changed:
                    continue
                updated: set[str] = set()
                progress = True
                for event, payload_json, original_wire, state, state_json, wake in prepared:
                    instance = await session.scalar(
                        select(AgentInstanceModel).where(
                            AgentInstanceModel.device_id == device_id,
                            AgentInstanceModel.local_id == event["instance_id"],
                        )
                    )
                    if instance is None:
                        raise ValueError("external_agent_instance_unknown")
                    original = (
                        (
                            await session.execute(
                                select(
                                    AgentOperationModel,
                                    func.json_type(AgentOperationModel.result_json, "$.pending"),
                                )
                                .where(AgentOperationModel.id == event["operation_id"])
                                .execution_options(populate_existing=True)
                            )
                        ).first()
                        if event.get("operation_id")
                        else None
                    )
                    operation, pending_type = original if original is not None else (None, None)
                    if event.get("operation_id") and operation is None:
                        raise ValueError("external_agent_operation_unknown")
                    if operation is not None and operation.instance_id != instance.id:
                        raise ValueError("external_agent_event_mismatch")
                    received_at = datetime.now(UTC)
                    added = await session.scalar(
                        insert(AgentEventModel)
                        .values(
                            device_id=device_id,
                            event_id=event["event_id"],
                            operation_id=operation.id if operation is not None else None,
                            kind=event["kind"],
                            payload_json=payload_json,
                            created_at=received_at,
                            instance_id=instance.id,
                            native_session_id=event.get("session_id"),
                        )
                        .on_conflict_do_nothing(index_elements=["device_id", "event_id"])
                        .returning(AgentEventModel.id)
                    )
                    if added is None:
                        original = (
                            await session.execute(
                                select(
                                    AgentEventModel.payload_json,
                                    func.json_type(AgentEventModel.payload_json, "$.sequence"),
                                    func.json_type(
                                        AgentEventModel.payload_json, "$.operation_state"
                                    ),
                                ).where(
                                    AgentEventModel.device_id == device_id,
                                    AgentEventModel.event_id == event["event_id"],
                                )
                            )
                        ).one()
                        # An upgrade can add projection metadata to a v2 fact whose
                        # original commit succeeded but ACK was lost. Keep that row.
                        same_legacy_fact = (
                            original[1] is None
                            and original[2] is None
                            and original[0] == original_wire
                        )
                        # Or a row that still holds the copies of the file.
                        kept = encode(without_file_copies(json.loads(original[0])))
                        if kept != payload_json and not same_legacy_fact:
                            raise ValueError("external_agent_event_conflict")
                        continue
                    # A replay has no new effects, even beside an accepted event.
                    if (
                        operation is None
                        or wake
                        or not isinstance(state, dict)
                        or final_receipt(state)
                    ):
                        progress = False
                    details = event.get("payload")
                    if event["kind"] in {"permission", "question"} or (
                        isinstance(details, dict) and resolution_key(details) is not None
                    ):
                        if operation and json.loads(operation.source_json).get("grant_id"):
                            mark_change(session, "agent-shares", person=device.person_id)
                        await notify_people(
                            session,
                            "approvals",
                            operation.actor_person_id if operation else device.person_id,
                        )
                    if operation is None:
                        if (
                            event["kind"] in {"permission", "question"}
                            and isinstance(event.get("payload"), dict)
                            and event["payload"].get("unowned") is True
                            and isinstance(event.get("session_id"), str)
                        ):
                            await self.delegations.unowned(
                                session,
                                session_key(instance.id, event["session_id"]),
                                event,
                                str(added),
                            )
                        continue
                    updated.add(operation.id)
                    if operation.detached_at is not None:
                        continue
                    payload = event.get("payload", {})
                    if (
                        not isinstance(payload, dict)
                        or not isinstance(state, dict)
                        or not isinstance(event.get("sequence"), int)
                        or state.get("state_sequence") != event["sequence"]
                    ):
                        raise ValueError("invalid_external_agent_event")
                    await self._bind_native(session, operation, event)
                    if any(
                        state.get(key) is not None and state[key] != event.get(key)
                        for key in ("session_id", "execution_id")
                    ):
                        await self._bind_native(session, operation, state)
                    await self._project(session, operation, state, state_json)
                    if (
                        event["kind"] == "progress"
                        and payload.get("status") == "unknown"
                        and payload.get("reason") == OWNER_LOST
                        and not await holds_owner(session, operation.work_id, held)
                    ):
                        # The SDK owner is gone and the current process holds no other
                        # owner of this record (a late fact never ends a held one).
                        await WorkWaitRepository.owner_lost(
                            session, {operation.work_id}, OWNER_LOST
                        )
                    executor = await executor_of(session, operation.work_id)
                    if executor is not None:
                        lost = await self._settle_lost_turn(
                            session, operation, json.loads(instance.catalog_json).get("driver")
                        )
                        settled = await self._settle_record(
                            session,
                            operation,
                            executor,
                            event,
                            payload,
                            state,
                            wake=wake and pending_type != "false",
                            permission_id=str(added),
                            detail=TURN_LOST_DETAIL if lost else None,
                        )
                        if settled or lost:
                            progress = False
                        continue
                    if wake and state.get("pending") is not False and pending_type != "false":
                        native_execution = event.get("execution_id")
                        observe = operation.action == "watch"
                        request = event["kind"] in {"permission", "question"}
                        card = external_agent_card(
                            event=event["kind"],
                            operation_id=operation.id,
                            run_id=operation.run_id,
                            relationship="observe" if observe else "delegate",
                            status=state.get("status"),
                            payload=payload,
                            # An observed request is told, never made answerable (D6).
                            permission_id=str(added) if request and not observe else None,
                            session_id=operation.session_id,
                            execution_id=execution_key(operation.session_id, native_execution)
                            if operation.session_id and native_execution
                            else None,
                        )
                        await self._input(
                            session,
                            operation,
                            event["event_id"],
                            card,
                            prepared_waits=prepared_waits,
                            request=request,
                        )
                if updated:
                    readers = _operation_readers(row for row in sources if row.id in updated)
                    readers.add(device.person_id)
                    mark_agent_update(session, readers, progress_only=progress)
            return

    async def _settle_record(
        self,
        session: AsyncSession,
        operation: AgentOperationModel,
        executor: dict[str, Any],
        event: dict[str, Any],
        payload: dict[str, Any],
        state: dict[str, Any],
        *,
        wake: bool,
        permission_id: str,
        detail: str | None,
    ) -> bool:
        """Return whether the fact crossed from the timeline into Work settlement."""
        observe = executor["relationship"] == "observe"
        native_execution = event.get("execution_id")
        request = event["kind"] in {"permission", "question"}

        def card() -> str:
            return external_agent_card(
                event=event["kind"],
                operation_id=operation.id,
                run_id=operation.run_id,
                relationship="observe" if observe else executor["relationship"],
                status=state.get("status"),
                payload=payload,
                permission_id=permission_id if request and not observe else None,
                session_id=operation.session_id,
                execution_id=execution_key(operation.session_id, native_execution)
                if operation.session_id and native_execution
                else None,
                detail=detail,
                read={"get_tasks": {"id": operation.work_id}},
            )

        if wake:
            await self.delegations.settle(
                session,
                operation,
                executor,
                event_id=event["event_id"],
                kind=event["kind"],
                payload=payload,
                state=state,
                card=card(),
                request_key=str(payload["native_request_id"])
                if "native_request_id" in payload
                else None,
            )
        elif (
            isinstance(payload.get("permission_resolved"), str)
            or payload.get("native_method") == "serverRequest/resolved"
        ):
            await self.delegations.resolved(session, operation)
        elif observe and payload.get("execution_status") in {"completed", "failed"}:
            await self.delegations.observed_turn_end(
                session, operation, event["event_id"], payload, card()
            )
        else:
            return False
        return True

    async def dispatchable(self, identity: str) -> bool:
        """Whether a registered command's original source still permits writing it."""
        async with self.database.read_session() as reader:
            row = await reader.get(AgentOperationModel, identity)
            if row is None or row.result_json is not None:
                return False
            source = json.loads(row.source_json)
            if (
                isinstance(source.get("grant_id"), str)
                and row.action in NEW_INPUT
                and not await self._device_person(reader, row.instance_id, row.actor_person_id)
            ):
                # Revocation, a removed instance or device after registration: this
                # input is never written, and its receipt says it never ran.
                try:
                    await check_use(
                        reader, source["grant_id"], row.instance_id, row.actor_person_id
                    )
                except ValueError:
                    return False
            if row.action == "respond" and row.session_id is not None:
                holder = json.loads(row.source_json).get("unowned_work_id")
                if holder and not await holds_session_wait(reader, row.session_id, holder):
                    return False
            if row.work_id is not None and await release_reference(reader, row):
                # Reopening the same record cannot authorize an old release's denial.
                return await release_answer(reader, row)
            if row.work_id is not None and row.action == "detach":
                # Ending a relationship (release, stopping an observation) is written
                # even though the record ended right after registering it.
                return True
            if row.detached_at is not None:
                return False
            if row.work_id is None:
                return row.action != "cancel" or await _retirement_current(
                    reader,
                    json.loads(row.source_json),
                    json.loads(row.command_json),
                    row.session_id,
                )
            owner = await reader.scalar(
                select(work.c.id)
                .join(
                    CanonicalConversationModel,
                    CanonicalConversationModel.id == work.c.conversation_id,
                )
                .where(
                    work.c.id == row.work_id,
                    work.c.state.not_in(TERMINAL),
                    work.c.generation == func.json_extract(row.source_json, "$.generation"),
                    CanonicalConversationModel.generation == work.c.generation,
                )
            )
            return owner is not None

    async def _control_settled(self, session: AsyncSession, row: AgentOperationModel) -> None:
        """Tell the Work that issued a control what it settled (private input)."""
        assert row.work_id is not None and row.result_json is not None
        waits = WorkWaitRepository(WorkRepository(self.database))
        target_id = json.loads(row.command_json).get("arguments", {}).get("operation_id")
        target = await session.get(AgentOperationModel, target_id) if target_id else None
        # A run the control already ended is matched by the normal completion
        # path (with its real terminal fact); only a still-waiting run is signalled.
        waiting_run = (
            target.run_id
            if target is not None
            and target.run_id
            and target.work_id == row.work_id
            and await session.scalar(
                select(SandboxTaskRunModel.status).where(
                    SandboxTaskRunModel.request_id == target.id
                )
            )
            == "waiting"
            else None
        )
        result = json.loads(row.result_json)
        input_json = encode_card(
            {
                "kind": "external_agent_control",
                "action": row.action,
                "operation_id": row.id,
                "run_id": row.run_id,
                "target_operation_id": target_id,
                **{
                    key: result[key]
                    for key in (
                        "status",
                        "pending",
                        "error",
                        "cancel_requested",
                        "response_submitted",
                        "released_without_device",
                    )
                    if key in result
                },
            }
        )
        if await executor_of(session, row.work_id) is not None:
            # A control on a delegation (an answer, a cancel) changes the record,
            # not a model's context; only a failed control is told to the parent.
            if row.action == "respond" and settlement(result) in {"submitted", "resolved"}:
                await self.delegations.resolved(session, row)
            # A release's own answer is the record's fact: the settlement retries a
            # failure at the next fact; it is never handed to the parent.
            elif result.get("error") is not None and not await release_reference(session, row):
                source = json.loads(row.source_json)
                issuer = row.issuer_work_id or source.get("delegation_parent_id")
                if issuer is None and row.host_call_key is None:
                    issuer = await session.scalar(
                        select(work.c.parent_work_id).where(work.c.id == row.work_id)
                    )
                if issuer is None:
                    return
                # A refusal belongs in the issuer's inbox even while it waits
                # for a user's answer. Native requests have their own wake path.
                active = await waits.prepare_external_action(session, issuer)
                awaiting_reply = any(
                    c["kind"] == "question" and c["matched"] is None for c in active.conditions
                )
                await self.delegations._tell_parent(
                    session,
                    {"id": row.work_id, "parent_work_id": issuer},
                    f"control:{row.id}",
                    input_json,
                    wake=not awaiting_reply and (target is None or waiting_run is not None),
                )
            return
        prepared = {row.work_id: await waits.prepare_external_action(session, row.work_id)}
        await self._input(
            session,
            row,
            f"control:{row.id}",
            input_json,
            prepared_waits=prepared,
            request=False,
        )
        if waiting_run is not None:
            # A Work waiting on that very run hears about the control at once.
            await waits.signal_external_action(
                session, row.work_id, waiting_run, prepared=prepared[row.work_id]
            )

    async def owners_reported(self, device_id: str, reported: dict[str, frozenset[str]]) -> None:
        """Instances that became available on a connection stated the owners they hold;
        an instance the catalog stopped listing holds none.

        A record waited on past a read result whose operations hold none of them has
        no owner that could send its next result (a restarted or replaced process, a
        removed instance).
        Recorded on the wait; the next tick delivers it unless a newer result is there.
        Always read in the writer (as the offline path, F10r): a wait registered with
        the previous connection's owners may commit only after an earlier snapshot; the
        connection's owners are already in memory before this writer starts.
        """
        async with self.database.immediate_session() as writer:
            gone = await owners_gone(writer, device_id, reported)
            await WorkWaitRepository.owner_lost(writer, set(gone), OWNER_NOT_ATTACHED)

    async def catalog_changed(self, device_id: str) -> None:
        """Only this device's owner and grantees see its current availability."""
        hints = self.database.commit_hints
        affected: set[str] = set()
        if hints.subscribers:
            agent, computer = AgentGrantModel, ClientDeviceGrantModel
            readers = (
                select(ClientDeviceModel.person_id.label("person"))
                .where(ClientDeviceModel.id == device_id)
                .union_all(
                    select(agent.grantee_person_id)
                    .join(AgentInstanceModel, AgentInstanceModel.id == agent.instance_id)
                    .where(AgentInstanceModel.device_id == device_id, agent.revoked_at.is_(None)),
                    select(computer.grantee_person_id).where(
                        computer.device_id == device_id, computer.revoked_at.is_(None)
                    ),
                )
                .subquery()
            )
            async with self.database.read_session() as session:
                affected = set(
                    await session.scalars(
                        select(person_root_id(readers.c.person)).select_from(readers)
                    )
                )
        hints.catalog_changed(affected)

    async def connection_event(self, device_id: str, connection_id: str, online: bool) -> None:  # noqa: C901
        """Record transport facts in original Work inputs, never in native receipts."""
        query = (
            select(AgentOperationModel)
            .join(AgentInstanceModel, AgentInstanceModel.id == AgentOperationModel.instance_id)
            .join(work, work.c.id == AgentOperationModel.work_id)
            .where(
                AgentInstanceModel.device_id == device_id,
                work.c.state.not_in(TERMINAL),
                AgentOperationModel.run_id.is_not(None),
                AgentOperationModel.detached_at.is_(None),
                func.coalesce(func.json_type(AgentOperationModel.result_json, "$.pending"), "")
                != "false",
            )
        )
        if online:
            # Reconnecting is progress: the original runs carry on, nobody is woken.
            # A delegation's displayed "device offline" fact is cleared.
            async with self.database.immediate_session() as writer:
                for work_id in set(
                    await writer.scalars(
                        select(AgentOperationModel.work_id)
                        .join(
                            AgentInstanceModel,
                            AgentInstanceModel.id == AgentOperationModel.instance_id,
                        )
                        .join(work, work.c.id == AgentOperationModel.work_id)
                        .where(
                            AgentInstanceModel.device_id == device_id,
                            work.c.reason == "device_offline",
                        )
                    )
                ):
                    if work_id is not None:
                        await self.delegations.device_online(writer, work_id)
                await self._settle_stored_losses(writer, query)
            return
        waits = WorkWaitRepository(WorkRepository(self.database))
        event_id = f"transport:{connection_id}:device_offline"
        while True:
            async with self.database.read_session() as reader:
                operations = list(await reader.scalars(query))
                # Ended records whose parents wait for a next result have no running
                # operation here, and no later fact would end that wait.
                idle = await idle_waited(reader, device_id)
                prepared = {
                    cast(str, row.work_id): await waits.prepare_external_action(
                        reader, cast(str, row.work_id)
                    )
                    for row in operations
                }
            # Even an empty read is checked again in the writer: a wait whose writer read
            # this connection as live may commit only after that snapshot.
            async with self.database.immediate_session() as writer:
                current = list(await writer.scalars(query))
                if {row.id for row in current} != {row.id for row in operations} or (
                    await idle_waited(writer, device_id) != idle
                ):
                    continue
                changed = False
                for work_id, waiting in prepared.items():
                    if not await waits.external_action_current(writer, work_id, waiting):
                        changed = True
                        break
                if changed:
                    continue
                for row in current:
                    if await executor_of(writer, row.work_id) is not None:
                        await self.delegations.device_offline(
                            writer,
                            row,
                            event_id,
                            external_agent_card(
                                event="device_offline",
                                operation_id=row.id,
                                run_id=row.run_id,
                                relationship="observe" if row.action == "watch" else "delegate",
                                status="unknown",
                                device_id=device_id,
                                read={"get_tasks": {"id": row.work_id}},
                            ),
                        )
                        continue
                    await self._input(
                        writer,
                        row,
                        event_id,
                        external_agent_card(
                            event="device_offline",
                            operation_id=row.id,
                            run_id=row.run_id,
                            relationship="observe" if row.action == "watch" else "delegate",
                            status="unknown",
                            device_id=device_id,
                        ),
                        prepared_waits=prepared,
                        request=False,
                    )
                for record_id in idle:
                    await self.delegations.idle_offline(
                        writer,
                        record_id,
                        event_id,
                        external_agent_card(
                            event="device_offline",
                            operation_id=None,
                            run_id=None,
                            relationship="delegate",
                            status="unknown",
                            device_id=device_id,
                            read={"get_tasks": {"id": record_id}},
                        ),
                    )
            return

    async def _input(
        self,
        session: AsyncSession,
        operation: AgentOperationModel,
        event_id: str,
        text: str,
        *,
        prepared_waits: dict[str, PreparedWaitAction],
        request: bool,
    ) -> None:
        """Append one wake-class card to the owning Work and wake it.

        Only decision facts arrive here (requests, terminal or lost executor, control
        results, going offline); progress never does. A request also wakes a Work
        waiting for its user (a root waiting only for messages): the question is the
        input it waits for (taskbook §4.6).
        """
        if operation.work_id is None:
            return
        owner = (
            (
                await session.execute(
                    select(work)
                    .join(
                        CanonicalConversationModel,
                        CanonicalConversationModel.id == work.c.conversation_id,
                    )
                    .where(
                        work.c.id == operation.work_id,
                        work.c.state.not_in(TERMINAL),
                        work.c.generation
                        == func.json_extract(operation.source_json, "$.generation"),
                        CanonicalConversationModel.generation == work.c.generation,
                    )
                )
            )
            .mappings()
            .first()
        )
        if owner is None:
            return
        try:
            await require_person(session, operation.actor_person_id)
        except ClientError:
            return
        # Work stores the card text, marked as a wake signal of this run.
        payload_json = encode(
            {"text": text, "signal": True, "wake": True, "external_run_id": operation.run_id}
        )
        await session.execute(
            insert(inputs)
            .values(
                conversation_id=owner["conversation_id"],
                generation=owner["generation"],
                work_id=owner["id"],
                source_key=f"external-agent:{event_id}:{operation.id}",
                kind="control",
                ready=True,
                payload_json=payload_json,
                created=time.time(),
            )
            .on_conflict_do_nothing(index_elements=[inputs.c.source_key])
        )
        if request and owner["state"] == "waiting_user":
            await WorkWaitRepository(WorkRepository(self.database)).wake_for_request(
                session, owner["id"]
            )
        elif operation.run_id:
            await WorkWaitRepository(WorkRepository(self.database)).signal_external_action(
                session, owner["id"], operation.run_id, prepared=prepared_waits[owner["id"]]
            )

    async def event_page(self, operation_id: str, cursor: int) -> list[dict[str, Any]]:
        async with self.database.read_session() as session:
            instance_id = cast(
                str,
                await session.scalar(
                    select(AgentOperationModel.instance_id).where(
                        AgentOperationModel.id == operation_id
                    )
                ),
            )
            return [
                {
                    **self._event_view(json.loads(row.payload_json), instance_id),
                    "cursor": row.id,
                    "received_at": row.created_at.replace(tzinfo=UTC).isoformat(),
                    **(
                        {"permission_id": str(row.id)}
                        if row.kind in {"permission", "question"}
                        else {}
                    ),
                }
                for row in await session.scalars(
                    select(AgentEventModel)
                    .where(
                        AgentEventModel.operation_id == operation_id, AgentEventModel.id > cursor
                    )
                    .order_by(AgentEventModel.id)
                    .limit(100)
                )
            ]

    @staticmethod
    def _event_view(event: dict[str, Any], instance_id: str) -> dict[str, Any]:
        native_session = event.get("session_id")
        native_execution = event.get("execution_id")
        internal_session = session_key(instance_id, native_session) if native_session else None
        result = {
            **event,
            "instance_id": instance_id,
            "session_id": internal_session,
            "execution_id": execution_key(internal_session, native_execution)
            if internal_session and native_execution
            else None,
            "native_reference": {"session_id": native_session, "execution_id": native_execution},
        }
        if "operation_state" in result:
            state = result["operation_state"]
            result["operation_state"] = {
                **state,
                "session_id": session_key(instance_id, state["session_id"])
                if state.get("session_id")
                else None,
                "execution_id": execution_key(
                    session_key(instance_id, state["session_id"]), state["execution_id"]
                )
                if state.get("session_id") and state.get("execution_id")
                else None,
            }
        return result


def _name_followups(events: list[dict[str, Any]]) -> tuple[dict[str, str], set[str]]:
    """Name each follow-up event's operation; return {operation: owner} and those that
    may open it.

    A task frame names the turn that started the task and may follow its result: it
    reaches that follow-up if one was registered, never opens one.
    """
    wanted: dict[str, str] = {}
    opening: set[str] = set()
    for event in events:
        owner = event.get("owner_operation_id")
        turn = event.get("followup_execution")
        if event.get("operation_id") or not isinstance(owner, str) or not turn:
            continue
        identity = f"followup:{owner}:{turn}"[:256]
        event["operation_id"] = identity
        wanted[identity] = owner
        if not {"native_task", "assistant"}.intersection(event["payload"]):
            opening.add(identity)
    return wanted, opening
