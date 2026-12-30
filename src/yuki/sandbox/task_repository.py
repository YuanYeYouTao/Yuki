"""Durable receipt handoff; stored sources are anchors, never renewed authority."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any, cast
from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import IntegrityError

from yuki.persistence.commit_hints import mark_run_results
from yuki.persistence.database import Database
from yuki.sandbox.db_models import SandboxTaskContinuationModel, SandboxTaskRunModel

LOCAL_PROCESS_MISSING = ("run_not_found", "process_owner_lost")


def legacy_local_cleanup(result: dict[str, Any]) -> bool:
    """Old Host receipts synthesized cancellation from exactly these two replies."""
    return (
        result.get("status") == "cancelled"
        and result.get("error") in LOCAL_PROCESS_MISSING
        and set(result) == {"run_id", "status", "pending", "error"}
    )


def _merge_redelivery(existing: SandboxTaskRunModel, run_id: str, payload: str) -> None:
    if existing.run_id != run_id:
        raise ValueError("conflicting_task_completion")
    if existing.completion_json == payload:
        return
    old = json.loads(existing.completion_json or "{}")
    if not (
        legacy_local_cleanup(old)
        and old["run_id"] == run_id
        and "terminal_target" in json.loads(existing.source_json)
    ):
        raise ValueError("conflicting_task_completion")
    # Keep the original cleanup receipt even when the real process exit arrives later.
    existing.progress_json = json.dumps({**json.loads(existing.progress_json), "cleanup": old})
    existing.completion_json = payload
    existing.updated_at = datetime.now(UTC)


def canonical_json(value: Any, *, limit: int) -> str:
    serialized = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    if len(serialized.encode()) > limit:
        raise ValueError("sandbox_task_payload_too_large")
    return serialized


def _initial_progress(arguments: dict[str, Any], *, owned_work: bool) -> str:
    """Only new terminals may outlive a completion. A retry reuses its stored choice."""
    if arguments.get("tool") == "draw":
        return json.dumps({"kind": "draw"})
    if arguments.get("tool") != "terminal_exec":
        return "{}"
    command = arguments.get("arguments", {})
    policy = command.get("on_finish", "keep" if command.get("tty") is True else "wait")
    if policy == "close" and not owned_work:
        raise ValueError("close_on_finish_requires_work")
    if owned_work and policy in ("keep", "close"):
        return json.dumps({"terminal_on_finish": policy})
    return "{}"


class SandboxTaskRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    async def prepare(
        self,
        request_id: str,
        arguments: dict[str, Any],
        source: dict[str, Any],
        *,
        run_id: str | None = None,
    ) -> SandboxTaskRunModel:
        row, _ = await self.prepare_once(request_id, arguments, source, run_id=run_id)
        return row

    async def prepare_once(  # noqa: C901
        self,
        request_id: str,
        arguments: dict[str, Any],
        source: dict[str, Any],
        *,
        run_id: str | None = None,
    ) -> tuple[SandboxTaskRunModel, bool]:
        """Return the durable run and whether this caller inserted it."""
        if not isinstance(request_id, str) or not 1 <= len(request_id) <= 256:
            raise ValueError("invalid_request_id")
        if not isinstance(source.get("conversation_id"), str):
            raise ValueError("invalid_task_source")
        conversation_id = str(UUID(source["conversation_id"]))
        from yuki.runtime.work_activation import current_work_control

        control = current_work_control.get()
        owned_work = bool(
            control is not None
            and control.current is not None
            and source.get("work_id") == control.current["id"]
            and conversation_id == control.lease.conversation_id
        )
        if owned_work:
            assert control is not None
            await control.validate()
            if not await control.repository.valid(control.lease):
                raise ValueError("invalid_task_work_lease")
            generation = source.get("generation")
            if generation is not None and (
                type(generation) is not int or generation != control.lease.generation
            ):
                raise ValueError("invalid_task_work_generation")
            # Anchor the terminal receipt to the original validated Work lease.
            source = {
                **source,
                "conversation_id": control.lease.conversation_id,
                "generation": control.lease.generation,
            }
        if (
            not owned_work
            and not (
                isinstance(source.get("parent_execution_id"), str) and source["parent_execution_id"]
            )
            and (type(source.get("trigger_event_id")) is not int or source["trigger_event_id"] <= 0)
        ):
            raise ValueError("invalid_task_event_anchor")
        source_json = canonical_json(source, limit=65536)
        serialized = canonical_json(arguments, limit=262144)
        digest = hashlib.sha256(serialized.encode()).hexdigest()
        now = datetime.now(UTC)
        row = SandboxTaskRunModel(
            request_id=request_id,
            run_id=run_id,
            source_conversation_id=conversation_id,
            source_json=source_json,
            payload_hash=digest,
            status="waiting",
            progress_json=_initial_progress(arguments, owned_work=owned_work),
            created_at=now,
            updated_at=now,
        )
        try:
            async with self.database.immediate_session() as session:
                if owned_work:
                    from yuki.runtime.work_schema_v1 import work

                    assert control is not None
                    await control.repository._assert_lease(session, control.lease)
                    live = await session.scalar(
                        select(work.c.id).where(
                            work.c.id == source["work_id"],
                            work.c.generation == source["generation"],
                            work.c.state.not_in(("completed", "failed", "cancelled")),
                        )
                    )
                    if live is None:
                        raise ValueError("invalid_task_work_source")
                session.add(row)
                await session.flush()
        except IntegrityError:
            # Concurrent retries may both attempt the insert. Only an identical
            # existing receipt is reusable; foreign-key failures still propagate.
            existing = await self.get(request_id)
            if existing is None:
                raise
            if (
                existing.payload_hash != digest
                or existing.source_json != source_json
                or (run_id is not None and existing.run_id != run_id)
            ):
                raise ValueError("sandbox_task_idempotency_conflict") from None
            return existing, False
        return row, True

    async def get(self, request_id: str) -> SandboxTaskRunModel | None:
        async with self.database.read_session() as session:
            return await session.get(SandboxTaskRunModel, request_id)

    async def by_run(self, run_id: str) -> SandboxTaskRunModel | None:
        async with self.database.read_session() as session:
            return cast(
                SandboxTaskRunModel | None,
                await session.scalar(
                    select(SandboxTaskRunModel).where(SandboxTaskRunModel.run_id == run_id)
                ),
            )

    async def unfinished(self, kind: str) -> tuple[SandboxTaskRunModel, ...]:
        async with self.database.read_session() as session:
            return tuple(
                await session.scalars(
                    select(SandboxTaskRunModel).where(
                        SandboxTaskRunModel.status == "waiting",
                        func.json_extract(SandboxTaskRunModel.progress_json, "$.kind") == kind,
                    )
                )
            )

    async def peers(self) -> tuple[str, ...]:
        peer = func.json_extract(SandboxTaskRunModel.progress_json, "$.peer_id")
        async with self.database.read_session() as session:
            return tuple(
                await session.scalars(
                    select(peer)
                    .where(peer.is_not(None), SandboxTaskRunModel.status == "waiting")
                    .distinct()
                )
            )

    async def receive_permission(self, event: dict[str, Any]) -> None:
        """Commit the original callback and wait delivery before acknowledging its cursor."""
        from yuki.conversation.canonical_db_models import CanonicalConversationModel
        from yuki.runtime.work_repository import TERMINAL, WorkRepository, encode_json
        from yuki.runtime.work_schema_v1 import inputs, work
        from yuki.runtime.work_wait import WorkWaitRepository

        payload = encode_json(
            {
                "text": encode_json({"kind": "acp_permission", **event}),
                "signal": True,
                "external_run_id": event["run_id"],
            }
        )
        wait_repository = WorkWaitRepository(WorkRepository(self.database))
        statement = select(
            SandboxTaskRunModel.run_id,
            SandboxTaskRunModel.source_conversation_id,
            func.json_extract(SandboxTaskRunModel.progress_json, "$.peer_id").label("peer_id"),
            func.json_extract(SandboxTaskRunModel.source_json, "$.work_id").label("work_id"),
            func.json_extract(SandboxTaskRunModel.source_json, "$.generation").label("generation"),
        ).where(SandboxTaskRunModel.request_id == event["request_id"])
        while True:
            async with self.database.read_session() as reader:
                observed = (await reader.execute(statement)).first()
                if observed is None:
                    raise ValueError("unknown_external_agent_request")
                prepared_wait = await wait_repository.prepare_external_action(
                    reader, observed.work_id
                )
            async with self.database.immediate_session() as session:
                task = (await session.execute(statement)).first()
                if task != observed or not await wait_repository.external_action_current(
                    session, observed.work_id, prepared_wait
                ):
                    # No mutation yet: prepare the current original callback and
                    # wait selection after this empty writer has exited.
                    continue
                if task is None:
                    raise ValueError("unknown_external_agent_request")
                if task.peer_id != event["peer_id"]:
                    raise ValueError("external_agent_event_peer_mismatch")
                if task.run_id not in (None, event["run_id"]):
                    raise ValueError("external_agent_event_run_mismatch")
                await session.execute(
                    update(SandboxTaskRunModel)
                    .where(SandboxTaskRunModel.request_id == event["request_id"])
                    .values(run_id=event["run_id"])
                )
                owner = (
                    (await session.execute(select(work).where(work.c.id == task.work_id)))
                    .mappings()
                    .first()
                )
                if owner is None or owner["state"] in TERMINAL:
                    return
                generation = await session.scalar(
                    select(CanonicalConversationModel.generation).where(
                        CanonicalConversationModel.id == task.source_conversation_id
                    )
                )
                if generation != task.generation or generation != owner["generation"]:
                    return
                created = await session.scalar(
                    insert(inputs)
                    .values(
                        conversation_id=owner["conversation_id"],
                        generation=owner["generation"],
                        source_key=f"acp-permission:{event['peer_id']}:{event['event_id']}",
                        work_id=owner["id"],
                        kind="control",
                        ready=True,
                        payload_json=payload,
                        created=datetime.now(UTC).timestamp(),
                    )
                    .on_conflict_do_nothing(index_elements=[inputs.c.source_key])
                    .returning(inputs.c.id)
                )
                if created is not None:
                    await wait_repository.signal_external_action(
                        session, owner["id"], event["run_id"], prepared=prepared_wait
                    )

            return

    async def bind_run(self, request_id: str, run_id: str) -> None:
        """Keep a returned/rediscovered Manager identity without changing the source."""
        run_id = str(UUID(run_id))
        async with self.database.immediate_session() as session:
            changed = await session.execute(
                update(SandboxTaskRunModel)
                .where(
                    SandboxTaskRunModel.request_id == request_id,
                    or_(SandboxTaskRunModel.run_id.is_(None), SandboxTaskRunModel.run_id == run_id),
                )
                .values(run_id=run_id)
                .returning(SandboxTaskRunModel.request_id)
            )
            if changed.scalar_one_or_none() is None:
                raise ValueError("sandbox_task_run_binding_conflict")

    async def reject(self, request_id: str, result: dict[str, Any]) -> None:
        """A definitive admission rejection has no execution or continuation to recover."""
        payload = canonical_json(result, limit=16384)
        async with self.database.immediate_session() as session:
            await session.execute(
                update(SandboxTaskRunModel)
                .where(
                    SandboxTaskRunModel.request_id == request_id,
                    SandboxTaskRunModel.status == "waiting",
                    SandboxTaskRunModel.run_id.is_(None),
                )
                .values(
                    status="completed",
                    completion_json=payload,
                    updated_at=datetime.now(UTC),
                )
            )

    async def receive(self, event: dict[str, Any]) -> None:
        """Persist a completion before the caller may acknowledge it to Manager."""
        if str(event.get("request_id", "")).startswith("control:"):
            from yuki.sandbox.control_completions import record_control_completion

            await record_control_completion(self.database, event)
            return
        run_id = str(UUID(event["run_id"]))
        result = event.get("result")
        if (
            not isinstance(result, dict)
            or result.get("run_id") != run_id
            or result.get("status") not in {"succeeded", "failed", "cancelled"}
            or result.get("pending") is not False
        ):
            raise ValueError("invalid_task_completion")
        payload = canonical_json(result, limit=240000)
        request_id = event["request_id"]
        async with self.database.immediate_session() as session:
            changed = await session.execute(
                update(SandboxTaskRunModel)
                .where(
                    SandboxTaskRunModel.request_id == request_id,
                    SandboxTaskRunModel.status == "waiting",
                    or_(SandboxTaskRunModel.run_id.is_(None), SandboxTaskRunModel.run_id == run_id),
                )
                .values(
                    run_id=run_id,
                    status="completed",
                    completion_json=payload,
                    updated_at=datetime.now(UTC),
                )
                .returning(SandboxTaskRunModel.source_json, SandboxTaskRunModel.progress_json)
            )
            ended = changed.first()
            if ended is not None:
                reason = "task_cancelled" if result["status"] == "cancelled" else None
                if "cleanup" in json.loads(ended.progress_json):
                    reason = "terminal_cleanup"
                session.add(
                    SandboxTaskContinuationModel(
                        request_id=request_id,
                        state="blocked" if reason else "ready",
                        attempts=0,
                        reason=reason,
                        updated_at=datetime.now(UTC),
                    )
                )
                owner = json.loads(ended.source_json).get("work_id")
                if isinstance(owner, str):
                    from yuki.runtime.work_repository import WorkRepository

                    mark_run_results(session, {owner})
                    await WorkRepository.resettle_deferred(session, owner)
                progress = ended.progress_json
            else:
                existing = await session.get(SandboxTaskRunModel, request_id)
                if existing is None:
                    raise ValueError("unknown_task_completion")
                _merge_redelivery(existing, run_id, payload)
                progress = existing.progress_json
        # A terminal may outlive every activation. Redelivery after a crash
        # between these commits must still settle the original step before ack.
        if "terminal_on_finish" in json.loads(progress):
            from yuki.runtime.work_repository import WorkRepository

            await WorkRepository(self.database).resolve_terminal_receipt(run_id)
