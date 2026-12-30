"""Unified explicit person-memory administration."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import date, datetime
from functools import partial
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.admin.audit import AdminAuditService
from yuki.admin.config_owners import resolve_space_owner
from yuki.admin.config_service import RuntimeConfigService
from yuki.admin.models import AdminActor
from yuki.admin.operations.base import chat_request_id
from yuki.client_api.identity import fingerprint
from yuki.config import Settings
from yuki.conversation.canonical_db_models import ControlCommandReceiptModel
from yuki.identity.authority import person_is_superuser
from yuki.identity.errors import CanonicalIdentityError
from yuki.identity.person_identity import (
    current_person_id,
    person_enabled_condition,
    same_person_id,
)
from yuki.memory.audit import MemoryAuditService
from yuki.memory.context import MemoryContextService
from yuki.memory.dream.models import DreamClusterPreview, DreamRun, DreamRunPage
from yuki.memory.dream.worker import DreamWorker
from yuki.memory.embedding.models import MemoryEmbeddingHealth
from yuki.memory.embedding.runtime import MemoryEmbeddingRuntime
from yuki.memory.enums import (
    MemoryInvalidationReason,
    MemoryKind,
    MemoryScopeType,
    MemoryTargetRole,
)
from yuki.memory.episode_index import IndexOwner, load_index_row
from yuki.memory.fts import SQLiteMemoryFTSIndex
from yuki.memory.maintenance import MemoryMaintenanceWorker
from yuki.memory.models import (
    MemoryConsistencyHealth,
    MemoryEntityTarget,
    MemoryEvidence,
    MemoryFact,
    MemoryFactStateEvent,
    MemoryIndexHealth,
    MemoryRetrievalResult,
)
from yuki.memory.mutation.models import (
    MemoryDecisionActorType,
    MemoryMutationContext,
    MemoryMutationOperation,
    MemoryMutationRequest,
    MemoryMutationRequestBasis,
    MemoryMutationResult,
    MemoryMutationTarget,
)
from yuki.memory.mutation.service import MemoryMutationService
from yuki.memory.profile_admin import apply_rollback, prepare_rollback
from yuki.memory.profiles import ProfileAudience, ProfileStore
from yuki.memory.query import MemoryQueryBuilder
from yuki.memory.resident import ResidentAudience, ResidentMemory
from yuki.memory.retrieval import MemoryRetriever
from yuki.memory.runtime.query_plane import (
    MemoryQueryPlane,
    MemoryReadConsumer,
    MemoryReadRequest,
    ResolvedReadScope,
)
from yuki.memory.self_reflection.worker import SelfReflectionWorker
from yuki.memory.service import MemoryFactService
from yuki.memory.subjects import ResolvedSubject
from yuki.memory.targets import MemoryTargetResolver
from yuki.memory.validation import normalize_memory_text
from yuki.memory.written import written_memories
from yuki.persistence.command_receipts import CommandReceiptRepository
from yuki.persistence.models import ChatEventModel, MemoryFactModel
from yuki.persistence.people_repository import PeopleRepository
from yuki.persistence.repositories import EventLedgerRepository
from yuki.persistence.unit_of_work import optional_session
from yuki.time.formatting import stored_utc


@dataclass(frozen=True, slots=True)
class MemoryPreferenceTrigger:
    """Already-authorized memory mutation correlation. Not an AdminActor.

    Role booleans are historical snapshots. Execution resolves the current
    Person qualification; plugins cannot supply authority.
    """

    user_id: str
    bot_user_id: str
    trigger_message_id: str
    conversation_key: str
    decision_actor_type: str = "admin"
    decision_actor_id: str | None = None
    trigger_event_id: int | None = None
    canonical_conversation_id: str | None = None
    ingress_presence_id: str | None = None
    actor_is_superuser: bool = False
    person_id: str | None = None
    operation_id: str | None = None
    turn_origin: str | None = None


class MemoryAdminService:
    """Manage explicit memories and bounded automatic-memory retention rules."""

    def __init__(
        self,
        *,
        settings: Settings,
        memories: MemoryFactService,
        audit: AdminAuditService,
        memory_context: MemoryContextService | None = None,
        memory_index: SQLiteMemoryFTSIndex | None = None,
        runtime_config: RuntimeConfigService | None = None,
        memory_embeddings: MemoryEmbeddingRuntime | None = None,
        fact_audit: MemoryAuditService | None = None,
        maintenance: MemoryMaintenanceWorker | None = None,
        mutations: MemoryMutationService,
        ledger: EventLedgerRepository,
        self_reflection: SelfReflectionWorker | None = None,
        dream: DreamWorker | None = None,
    ) -> None:
        self._settings = settings
        self._memories = memories
        self._audit = audit
        database = memories.repository.database
        self._database = database
        self.profiles = ProfileStore(database)
        self._memory_index = memory_index or SQLiteMemoryFTSIndex(database)
        self._memory_context = memory_context or MemoryContextService(
            query_builder=MemoryQueryBuilder(MemoryTargetResolver(PeopleRepository(database))),
            retriever=MemoryRetriever(
                repository=memories.repository,
                lexical_index=self._memory_index,
            ),
        )
        self._runtime_config = runtime_config or RuntimeConfigService(
            settings=settings,
            database=database,
        )
        self._memory_embeddings = memory_embeddings
        self._fact_audit = fact_audit or MemoryAuditService(memories.repository)
        self._maintenance = maintenance
        self._mutations = mutations
        self._ledger = ledger
        self._self_reflection = self_reflection
        self._dream = dream

    async def list_memories(
        self,
        actor: AdminActor,
        target: str,
        *,
        target_person_id: str | None = None,
    ) -> tuple[MemoryFact, ...]:
        async with self._database.read_session() as session:
            target_person_id = await self._require_authorized_person_target(
                actor, target, person_id=target_person_id, session=session
            )
            return await self._memories.list_person(person_id=target_person_id, session=session)

    async def profile_target(self, actor: AdminActor, target: str) -> str:
        return await self._require_authorized_person_target(actor, target, person_id=target)

    async def memory_layer_status(self, person: str, layer: str) -> dict[str, int | bool]:
        if layer == "resident":
            current = await ResidentMemory(self._database).render(
                ResidentAudience("private", person, None)
            )
            return {
                "事实": len(current.fact_ids),
                "省略": current.omitted_explicit,
                "画像": len(current.profiles),
            }
        async with self._database.read_session() as session:
            row = await load_index_row(session, IndexOwner("private", person))
            return {
                "近期": len(row.recent) if row else 0,
                "长期印象": len(row.memorable) if row else 0,
                "锁定": bool(row and row.locked),
                "版本": row.revision if row else 0,
            }

    async def change_profile(
        self,
        actor: AdminActor,
        person: str,
        audience: ProfileAudience,
        action: str,
        version: int | None,
    ) -> dict[str, Any]:
        """A single receipt for the write, after any history and evidence reads."""
        operation = "memory.profile"
        async with self._database.read_session() as reader:
            request = await chat_request_id(reader, actor)
            source = await self._actor_person_id(actor, session=reader)
        if source is None:
            raise PermissionError("需要本人要求。")
        bound = fingerprint(operation, person, [audience, action, version])
        prepared = (
            await prepare_rollback(self.profiles, person, audience, version)
            if version is not None
            else None
        )
        before = prepared[1] if prepared else await self.profiles.load(person, audience)
        async with self._database.immediate_session() as writer:
            current = await self._require_authorized_person_target(
                actor, person, person_id=person, session=writer
            )
            if current != person:
                raise ValueError("人物归属已变化，请重新查看。")
            previous = await writer.scalar(
                select(ControlCommandReceiptModel).where(
                    ControlCommandReceiptModel.principal_id == source,
                    ControlCommandReceiptModel.request_id == request.text,
                )
            )
            if previous is not None:
                if previous.payload_hash != bound:
                    raise ValueError("同一请求已经用于其他操作。")
                assert previous.effective_state_json is not None
                return dict(json.loads(previous.effective_state_json))
            if prepared:
                rolled = await apply_rollback(
                    self.profiles, person, audience, prepared, writer=writer
                )
                profile = rolled.commit.profile
                dropped = len(rolled.check.dropped)
            else:
                profile = await self.profiles.set_locked(
                    person, audience, action == "lock", writer=writer
                )
                dropped = 0
            result: dict[str, Any] = {
                "previous": before.current_version if before else 0,
                "was_locked": bool(before and before.locked),
                "version": profile.current_version,
                "locked": profile.locked,
                "dropped": dropped,
                "audience": audience,
                "action": action,
            }
            await CommandReceiptRepository(self._database).record_personal_command(
                writer,
                principal_id=source,
                principal_kind="control",
                person_id=person,
                request_id=request.text,
                operation=operation,
                operation_ref=person,
                payload_hash=bound,
                resource_id=person,
                result=result,
            )
        return result

    async def written_page(
        self,
        actor: AdminActor,
        target: str | None,
        *,
        day: date | None,
        before: int | None,
        limit: int,
    ) -> list[tuple[MemoryFactModel, datetime | None, str | None, str | None, str | None]]:
        zone = ZoneInfo(self._settings.default_timezone)
        async with self._database.read_session() as session:
            if target is not None:
                target = await self._require_authorized_person_target(
                    actor, target, person_id=target, session=session
                )
            elif not await self._is_superuser(actor, session=session):
                raise PermissionError("只有超级管理员能查看所有人的记忆。")
            page = partial(written_memories, zone=zone, person_id=target, before=before)
            rows = list(await session.execute(page(day=day, limit=limit)))
            # Only a short, unfiltered page needs to look for legacy facts without a date.
            if day is None and len(rows) < limit:
                rows.extend(await session.execute(page(undated=True, limit=limit - len(rows))))
            return [
                (fact, stored_utc(at).astimezone(zone) if at else None, reason, person, space)
                for fact, at, reason, person, space in rows
            ]

    async def list_explicit_preferences(
        self,
        actor: AdminActor | MemoryPreferenceTrigger,
        target: str,
        *,
        target_person_id: str,
    ) -> tuple[MemoryFact, ...]:
        async with self._database.read_session() as session:
            person_id = await self._require_authorized_person_target(
                actor, target, person_id=target_person_id, session=session
            )
            return await self._memories.list_preferences(person_id=person_id, session=session)

    async def set_explicit_preference(
        self,
        trigger: MemoryPreferenceTrigger,
        target: str,
        key: str,
        value: str,
        *,
        existing: MemoryFact | None,
        target_person_id: str | None = None,
    ) -> MemoryFact:
        """Route deterministic preference writes through the mutation boundary."""

        target_person_id = await self._require_authorized_person_target(
            trigger, target, person_id=target_person_id
        )
        mutation = await self._apply_mutation(
            trigger,
            target=ResolvedSubject(
                MemoryScopeType.PERSON,
                target,
                None,
                canonical_subject_person_id=target_person_id,
            ),
            operation=(
                MemoryMutationOperation.CORRECT
                if existing is not None
                else MemoryMutationOperation.CREATE
            ),
            fact_id=existing.id if existing is not None else None,
            new_content=value,
            memory_key=key,
            category="preference",
            kind=MemoryKind.PREFERENCE,
            reason="deterministic_preference_set",
            confidence=1.0,
            importance=4,
        )
        row = await self._mutation_fact(mutation)
        assert row is not None
        return row

    async def delete_explicit_preference(
        self,
        trigger: MemoryPreferenceTrigger,
        target: str,
        existing: MemoryFact,
        *,
        target_person_id: str | None = None,
    ) -> bool:
        """Route deterministic preference deletion through the mutation boundary."""

        target_person_id = await self._require_authorized_person_target(
            trigger, target, person_id=target_person_id
        )
        mutation = await self._apply_mutation(
            trigger,
            target=ResolvedSubject(
                MemoryScopeType.PERSON,
                target,
                None,
                canonical_subject_person_id=target_person_id,
            ),
            operation=MemoryMutationOperation.INVALIDATE,
            fact_id=existing.id,
            reason="deterministic_preference_delete",
        )
        return mutation.ok

    async def add_memory(
        self,
        actor: AdminActor | MemoryPreferenceTrigger,
        target: str,
        content: str,
        *,
        target_person_id: str | None = None,
        confidence: float = 1.0,
        request_basis: MemoryMutationRequestBasis = MemoryMutationRequestBasis.USER_REQUESTED,
    ) -> MemoryFact:
        target_person_id = await self._require_authorized_person_target(
            actor, target, person_id=target_person_id
        )
        normalized = " ".join(content.split()).strip()
        if not normalized:
            raise ValueError("记忆内容不能为空")
        mutation = await self._apply_mutation(
            actor,
            target=ResolvedSubject(
                MemoryScopeType.PERSON,
                target,
                None,
                canonical_subject_person_id=target_person_id,
            ),
            operation=MemoryMutationOperation.CREATE,
            new_content=normalized,
            memory_key=None,
            category="explicit",
            kind=MemoryKind.FACT,
            reason="deterministic_memory_add",
            confidence=confidence,
            request_basis=request_basis,
            importance=5,
        )
        row = await self._mutation_fact(mutation)
        assert row is not None
        return row

    async def update_memory(
        self,
        actor: AdminActor,
        target: str,
        memory_id: int,
        content: str,
        *,
        target_person_id: str | None = None,
    ) -> bool:
        target_person_id = await self._require_authorized_person_target(
            actor, target, person_id=target_person_id
        )
        normalized = " ".join(content.split()).strip()
        if not normalized:
            raise ValueError("记忆内容不能为空")
        current = await self._memories.get_fact(memory_id)
        mutation = await self._apply_mutation(
            actor,
            target=ResolvedSubject(
                MemoryScopeType.PERSON,
                target,
                None,
                canonical_subject_person_id=target_person_id,
            ),
            operation=MemoryMutationOperation.CORRECT,
            fact_id=memory_id,
            new_content=normalized,
            memory_key=current.memory_key if current is not None else None,
            category=current.category if current is not None else None,
            kind=current.kind if current is not None else None,
            reason="deterministic_memory_update",
            confidence=1.0,
            importance=current.importance if current is not None else None,
        )
        return mutation.ok and mutation.new_fact_id is not None

    async def delete_memory(
        self,
        actor: AdminActor,
        target: str,
        memory_id: int,
        *,
        target_person_id: str | None = None,
    ) -> bool:
        target_person_id = await self._require_authorized_person_target(
            actor, target, person_id=target_person_id
        )
        mutation = await self._apply_mutation(
            actor,
            target=ResolvedSubject(
                MemoryScopeType.PERSON,
                target,
                None,
                canonical_subject_person_id=target_person_id,
            ),
            operation=MemoryMutationOperation.INVALIDATE,
            fact_id=memory_id,
            reason="deterministic_memory_delete",
        )
        return mutation.ok

    async def list_evidence(
        self,
        actor: AdminActor,
        target: str,
        memory_id: int,
        *,
        target_person_id: str | None = None,
    ) -> tuple[MemoryEvidence, ...]:
        async with self._database.read_session() as session:
            target_person_id = await self._require_authorized_person_target(
                actor, target, person_id=target_person_id, session=session
            )
            fact = await self._memories.get_fact(memory_id, session=session)
            if (
                fact is None
                or fact.scope_type is not MemoryScopeType.PERSON
                or not await self._memories.person_owns_fact(
                    fact, actor_person_id=target_person_id, session=session
                )
            ):
                return ()
            return await self._memories.repository.list_evidence(memory_id, session=session)

    async def search_person(
        self,
        actor: AdminActor,
        user_id: str,
        query: str,
        *,
        limit: int = 20,
        person_id: str | None = None,
    ) -> MemoryRetrievalResult:
        person_id = await self._require_authorized_person_target(
            actor, user_id, person_id=person_id
        )
        runtime = await self._runtime_config.snapshot(user_id=person_id)
        target = MemoryEntityTarget(
            role=MemoryTargetRole.CURRENT_PERSON,
            scope_type=MemoryScopeType.PERSON,
            canonical_subject_person_id=person_id,
            block_id="admin_person",
        )
        result = await MemoryQueryPlane(self._memory_context).read(
            MemoryReadConsumer.ADMIN,
            MemoryReadRequest(
                text=query,
                resolved_scope=ResolvedReadScope(targets=(target,)),
                requested_limit=limit,
            ),
            runtime=runtime,
        )
        await self._require_authorized_person_target(actor, user_id, person_id=person_id)
        return result

    async def search_group(
        self,
        actor: AdminActor,
        group_id: str,
        query: str,
        *,
        limit: int = 20,
        space_id: str | None = None,
    ) -> MemoryRetrievalResult:
        if not await self._is_superuser(actor):
            raise PermissionError("只有超级管理员可以诊断群记忆")

        async with self._database.read_session() as session:
            space_id = await resolve_space_owner(session, space_id or actor.space_id)
        runtime = await self._runtime_config.snapshot(group_id=space_id)
        target = MemoryEntityTarget(
            role=MemoryTargetRole.CURRENT_GROUP,
            scope_type=MemoryScopeType.GROUP,
            canonical_subject_space_id=space_id,
            block_id="admin_group",
        )
        result = await MemoryQueryPlane(self._memory_context).read(
            MemoryReadConsumer.ADMIN,
            MemoryReadRequest(
                text=query,
                resolved_scope=ResolvedReadScope(targets=(target,)),
                requested_limit=limit,
            ),
            runtime=runtime,
        )
        await self._require_superuser(actor)
        return result

    async def index_status(self, actor: AdminActor) -> MemoryIndexHealth:
        return await self._memory_index.health()

    async def rebuild_index(self, actor: AdminActor) -> MemoryIndexHealth:
        await self._require_superuser(actor)
        started = time.perf_counter()
        health = await self._memory_index.rebuild()
        await self._audit.record(
            actor=actor,
            capability="memory",
            operation="index_rebuild",
            target_type="derived_index",
            target_id="memory_facts_fts",
            before=None,
            after=health.model_dump(),
            success=True,
            duration_seconds=time.perf_counter() - started,
        )
        return health

    async def embedding_status(self, actor: AdminActor) -> MemoryEmbeddingHealth:
        if self._memory_embeddings is None:
            raise RuntimeError("memory embedding runtime is unavailable")
        return await self._memory_embeddings.health()

    async def embedding_doctor(self, actor: AdminActor) -> int:
        await self._require_superuser(actor)
        if self._memory_embeddings is None:
            raise RuntimeError("memory embedding runtime is unavailable")
        return await self._memory_embeddings.doctor()

    async def embedding_retry(self, actor: AdminActor) -> int:
        await self._require_superuser(actor)
        if self._memory_embeddings is None:
            raise RuntimeError("memory embedding runtime is unavailable")
        return await self._memory_embeddings.retry(
            actor_person_id=await self._actor_person_id(actor)
        )

    async def embedding_rebuild(self, actor: AdminActor) -> int:
        await self._require_superuser(actor)
        if self._memory_embeddings is None:
            raise RuntimeError("memory embedding runtime is unavailable")
        return await self._memory_embeddings.rebuild(
            actor_person_id=await self._actor_person_id(actor)
        )

    async def embedding_purge_old(self, actor: AdminActor) -> int:
        await self._require_superuser(actor)
        if self._memory_embeddings is None:
            raise RuntimeError("memory embedding runtime is unavailable")
        person_id = await self._actor_person_id(actor)
        assert person_id is not None
        return await self._memory_embeddings.purge_old(actor_person_id=person_id)

    async def show_fact(self, actor: AdminActor, fact_id: int) -> MemoryFact | None:
        async with self._database.read_session() as session:
            fact = await self._fact_audit.get_fact(fact_id, session=session)
            await self._require_fact_access(actor, fact, session=session)
            return fact

    async def explain_fact(self, actor: AdminActor, fact_id: int) -> dict[str, object] | None:
        async with self._database.read_session() as session:
            fact = await self._fact_audit.get_fact(fact_id, session=session)
            await self._require_fact_access(actor, fact, session=session)
            if fact is None:
                return None
            explanation = await self._fact_audit.explain(fact_id, session=session)
            if explanation is not None and await self._is_superuser(actor, session=session):
                explanation["evidence_sources"] = [
                    {
                        "event_id": row.event_id,
                        "source_speaker_user_id": row.source_speaker_user_id,
                        "relation": row.relation.value,
                        "excerpt": row.excerpt,
                    }
                    for row in await self._fact_audit.get_evidence(fact_id, session=session)
                ]
            return explanation

    async def fact_history(
        self, actor: AdminActor, fact_id: int
    ) -> tuple[MemoryFactStateEvent, ...]:
        async with self._database.read_session() as session:
            fact = await self._fact_audit.get_fact(fact_id, session=session)
            await self._require_fact_access(actor, fact, session=session)
            return (
                await self._fact_audit.get_state_history(fact_id, session=session)
                if fact is not None
                else ()
            )

    async def list_conflicts(
        self,
        actor: AdminActor,
        *,
        target_user_id: str | None = None,
        person_id: str | None = None,
    ) -> tuple[MemoryFact, ...]:
        target = target_user_id or actor.user_id
        person_id = await self._require_authorized_person_target(actor, target, person_id=person_id)
        return await self._fact_audit.list_conflicts(person_id=person_id)

    async def correct_fact(
        self,
        actor: AdminActor | MemoryPreferenceTrigger,
        fact_id: int,
        content: str,
        *,
        confidence: float = 1.0,
    ) -> MemoryFact | None:
        fact = await self._fact_audit.get_fact(fact_id)
        await self._require_authorized_fact_mutation(actor, fact)
        expected = normalize_memory_text(content)
        if not expected:
            raise ValueError("memory correction cannot be empty")
        if fact is None:
            return None
        mutation = await self._apply_mutation(
            actor,
            target=ResolvedSubject(fact.scope_type, fact.subject_user_id, fact.group_id),
            operation=MemoryMutationOperation.CORRECT,
            fact_id=fact_id,
            new_content=expected,
            memory_key=fact.memory_key,
            category=fact.category,
            kind=fact.kind,
            reason="memory_fact_correct_command",
            confidence=confidence,
            importance=fact.importance,
        )
        if not mutation.ok or mutation.new_fact_id is None:
            return None
        return await self._memories.get_fact(mutation.new_fact_id)

    async def invalidate_fact(
        self,
        actor: AdminActor | MemoryPreferenceTrigger,
        fact_id: int,
        reason: str | None = None,
    ) -> bool:
        fact = await self._fact_audit.get_fact(fact_id)
        await self._require_authorized_fact_mutation(actor, fact)
        privileged = await self._is_superuser(actor)
        selected = (
            MemoryInvalidationReason.ADMINISTRATOR_INVALIDATED
            if privileged
            else MemoryInvalidationReason.USER_RETRACTED
        )
        if reason and privileged:
            selected = MemoryInvalidationReason(reason)
        if fact is None:
            return False
        mutation = await self._apply_mutation(
            actor,
            target=ResolvedSubject(fact.scope_type, fact.subject_user_id, fact.group_id),
            operation=MemoryMutationOperation.INVALIDATE,
            fact_id=fact_id,
            reason=selected.value,
        )
        return mutation.ok

    async def restore_fact(self, actor: AdminActor, fact_id: int) -> MemoryFact | None:
        fact = await self._fact_audit.get_fact(fact_id)
        await self._require_fact_mutation(actor, fact)
        if (
            fact is not None
            and not await self._is_superuser(actor)
            and fact.invalidated_reason
            not in {
                MemoryInvalidationReason.USER_RETRACTED,
                MemoryInvalidationReason.PLUGIN_EXPLICIT_INVALIDATION,
            }
        ):
            raise PermissionError("只能恢复由本人撤回的记忆")
        if fact is None:
            return None
        mutation = await self._apply_mutation(
            actor,
            target=ResolvedSubject(fact.scope_type, fact.subject_user_id, fact.group_id),
            operation=MemoryMutationOperation.RESTORE,
            fact_id=fact_id,
            reason="memory_fact_restore_command",
        )
        return await self._mutation_fact(mutation, required=False)

    async def merge_facts(
        self,
        actor: AdminActor,
        source_fact_id: int,
        target_fact_id: int,
    ) -> MemoryFact | None:
        await self._require_superuser(actor)
        source = await self._fact_audit.get_fact(source_fact_id)
        if source is None:
            return None
        mutation = await self._apply_mutation(
            actor,
            target=ResolvedSubject(source.scope_type, source.subject_user_id, source.group_id),
            operation=MemoryMutationOperation.MERGE,
            fact_id=source_fact_id,
            merge_fact_id=target_fact_id,
            reason="memory_fact_merge_command",
        )
        return await self._mutation_fact(mutation, required=False)

    async def resolve_conflicts(
        self,
        actor: AdminActor,
        preferred_fact_id: int,
        contested_fact_ids: tuple[int, ...],
    ) -> int:
        await self._require_superuser(actor)
        return await self._memories.resolve_conflicts(
            preferred_fact_id,
            contested_fact_ids,
            actor_user_id=actor.user_id,
        )

    async def consistency_health(self, actor: AdminActor) -> MemoryConsistencyHealth:
        return await self._fact_audit.health()

    async def maintenance_status(
        self,
        actor: AdminActor,
    ) -> tuple[bool, MemoryConsistencyHealth]:
        health = await self._fact_audit.health()
        return bool(self._maintenance and self._maintenance.running), health

    async def run_maintenance_once(self) -> int:
        """Run one maintenance pass after capability authorization already happened."""

        if self._maintenance is None:
            raise RuntimeError("memory maintenance worker is unavailable")
        return await self._maintenance.process_once()

    async def maintenance_run(self, actor: AdminActor) -> int:
        await self._require_superuser(actor)
        return await self.run_maintenance_once()

    async def self_reflection_run(self, actor: AdminActor) -> dict[str, Any]:
        await self._require_superuser(actor)
        if self._self_reflection is None:
            raise RuntimeError("Self Reflection Worker 当前不可用")
        if actor.trigger_event_id is None or actor.canonical_conversation_id is None:
            raise ValueError("Self Reflection 需要内部事件与会话标识")
        return await self._self_reflection.run_now(
            source_event_id=actor.trigger_event_id, conversation_id=actor.canonical_conversation_id
        )

    async def self_reflection_status(
        self, actor: AdminActor, run_id: str | None, *, page: int = 1
    ) -> dict[str, Any] | None:
        await self._require_superuser(actor)
        if self._self_reflection is None:
            raise RuntimeError("Self Reflection Worker 当前不可用")
        return await self._self_reflection.control.get(run_id, page=page)

    async def self_reflection_health(self, actor: AdminActor) -> dict[str, Any] | None:
        if self._self_reflection is None:
            return None
        return (await self._self_reflection.health()).model_dump(mode="json")

    async def self_reflection_retry(self, actor: AdminActor, run_id: int) -> bool:
        await self._require_superuser(actor)
        if self._self_reflection is None:
            raise RuntimeError("Self Reflection Worker 当前不可用")
        return await self._self_reflection.control.resume_batch(run_id)

    async def dream_plan(self, actor: AdminActor) -> DreamRun:
        await self._require_superuser(actor)
        if self._dream is None:
            raise RuntimeError("Memory Dream Worker 当前不可用")
        return await self._dream.plan_full(actor_user_id=actor.user_id)

    async def dream_start(self, actor: AdminActor, public_id: str) -> DreamRun:
        await self._require_superuser(actor)
        if self._dream is None:
            raise RuntimeError("Memory Dream Worker 当前不可用")
        return await self._dream.start_run(public_id)

    async def dream_list(self, actor: AdminActor) -> tuple[DreamRun, ...]:
        await self._require_superuser(actor)
        if self._dream is None:
            raise RuntimeError("Memory Dream Worker 当前不可用")
        return await self._dream.list_runs()

    async def dream_status(self, actor: AdminActor, public_id: str) -> DreamRun | None:
        await self._require_superuser(actor)
        if self._dream is None:
            raise RuntimeError("Memory Dream Worker 当前不可用")
        return await self._dream.status(public_id)

    async def dream_show(
        self,
        actor: AdminActor,
        public_id: str,
        *,
        page: int = 1,
    ) -> DreamRunPage:
        await self._require_superuser(actor)
        if self._dream is None:
            raise RuntimeError("Memory Dream 未初始化")
        return await self._dream.show(public_id, page=page)

    async def dream_preview(
        self,
        actor: AdminActor,
        public_id: str,
        *,
        cluster_id: int,
    ) -> DreamClusterPreview:
        await self._require_superuser(actor)
        if self._dream is None:
            raise RuntimeError("Memory Dream 未初始化")
        return await self._dream.preview(public_id, cluster_id=cluster_id)

    async def dream_cancel(self, actor: AdminActor, public_id: str) -> bool:
        await self._require_superuser(actor)
        if self._dream is None:
            raise RuntimeError("Memory Dream Worker 当前不可用")
        return await self._dream.cancel(public_id)

    async def dream_resume(self, actor: AdminActor, public_id: str) -> DreamRun:
        await self._require_superuser(actor)
        if self._dream is None:
            raise RuntimeError("Memory Dream Worker 当前不可用")
        return await self._dream.resume(public_id)

    async def dream_retry(
        self, actor: AdminActor, public_id: str, *, session: AsyncSession | None = None
    ) -> DreamRun:
        await self._require_superuser(actor, session=session)
        if self._dream is None:
            raise RuntimeError("Memory Dream Worker 当前不可用")
        return await self._dream.retry(public_id, session=session)

    async def dream_rollback_operation(self, actor: AdminActor, public_id: str) -> bool:
        await self._require_superuser(actor)
        if self._dream is None:
            raise RuntimeError("Memory Dream Worker 当前不可用")
        return await self._dream.rollback_operation(public_id)

    async def dream_rollback_run(self, actor: AdminActor, public_id: str) -> int:
        await self._require_superuser(actor)
        if self._dream is None:
            raise RuntimeError("Memory Dream Worker 当前不可用")
        return await self._dream.rollback_run(public_id)

    async def _apply_mutation(
        self,
        actor: AdminActor | MemoryPreferenceTrigger,
        *,
        target: ResolvedSubject,
        operation: MemoryMutationOperation,
        reason: str,
        fact_id: int | None = None,
        merge_fact_id: int | None = None,
        new_content: str | None = None,
        memory_key: str | None = None,
        category: str | None = None,
        kind: MemoryKind | None = None,
        confidence: float = 1.0,
        importance: int | None = None,
        request_basis: MemoryMutationRequestBasis = MemoryMutationRequestBasis.USER_REQUESTED,
    ) -> MemoryMutationResult:
        if not actor.bot_user_id:
            raise RuntimeError("memory mutation is not bound to a real Bot event")
        if actor.trigger_event_id is None:
            raise RuntimeError("memory mutation requires a ledger event anchor")
        event = await self._ledger.get_event(actor.trigger_event_id)
        if (
            event is None
            or event.sender_user_id != actor.user_id
            or event.bot_user_id != actor.bot_user_id
            or event.direction != "inbound"
            or event.event_kind != "message"
            or event.suppression_status not in {None, "keeper"}
            or (
                actor.canonical_conversation_id is not None
                and event.canonical_conversation_id != actor.canonical_conversation_id
            )
            or (
                actor.ingress_presence_id is not None
                and event.ingress_presence_id != actor.ingress_presence_id
            )
        ):
            raise RuntimeError("memory mutation trigger event cannot be verified")
        try:
            decision_actor_type = MemoryDecisionActorType(actor.decision_actor_type)
        except ValueError:
            decision_actor_type = MemoryDecisionActorType.ADMIN
        call_id = actor.call_id if isinstance(actor, AdminActor) else None
        operation_key = f"memory-admin:event:{event.id}" + (f":call:{call_id}" if call_id else "")
        quote_source = event.evidence_content
        preferred_quote = " ".join((new_content or "").split()).strip()
        evidence_quote = (
            preferred_quote
            if preferred_quote and len(preferred_quote) <= 500 and preferred_quote in quote_source
            else quote_source[:500]
        )
        effective_key = memory_key
        if operation is MemoryMutationOperation.CREATE and not effective_key:
            effective_key = f"explicit:{event.id}" + (f":{call_id}" if call_id else "")
        request = MemoryMutationRequest(
            operation=operation,
            request_basis=request_basis,
            fact_id=fact_id,
            merge_fact_id=merge_fact_id,
            target=MemoryMutationTarget(
                subject_ref="current_speaker",
                scope_type=target.scope_type,
            ),
            new_content=new_content,
            memory_key=effective_key,
            category=category,
            kind=kind,
            reason=reason,
            confidence=confidence,
            importance=importance,
            evidence_quote=evidence_quote,
        )
        if fact_id is not None and operation is not MemoryMutationOperation.REASSIGN:
            original_fact = await self._memories.get_fact(fact_id)
            if original_fact is not None:
                target = ResolvedSubject(
                    original_fact.scope_type,
                    original_fact.subject_user_id,
                    original_fact.group_id,
                    original_fact.visibility_type,
                    original_fact.visibility_user_id,
                    original_fact.visibility_group_id,
                    original_fact.canonical_subject_person_id,
                    original_fact.canonical_subject_space_id,
                    original_fact.canonical_visibility_person_id,
                    original_fact.canonical_visibility_space_id,
                )
        return await self._mutations.mutate_resolved(
            request,
            MemoryMutationContext(
                event=event,
                conversation_key=actor.conversation_key,
                turn_origin=(
                    actor.turn_origin
                    if isinstance(actor, MemoryPreferenceTrigger) and actor.turn_origin is not None
                    else event.origin
                ),
                delegation_mode=decision_actor_type.value,
                trigger_actor_user_id=event.sender_user_id,
                decision_actor_type=decision_actor_type,
                decision_actor_id=actor.decision_actor_id or actor.user_id,
                executed_by_bot_user_id=event.bot_user_id,
                actor_is_superuser=await self._is_superuser(actor),
                actor_person_id=event.author_person_id,
                operation_id=(
                    actor.operation_id
                    if isinstance(actor, MemoryPreferenceTrigger) and actor.operation_id is not None
                    else operation_key
                ),
                legacy_operation_id=(
                    f"memory-admin:event:{event.id}"
                    if isinstance(actor, MemoryPreferenceTrigger)
                    and decision_actor_type is MemoryDecisionActorType.PLUGIN
                    and actor.operation_id is not None
                    and actor.operation_id != f"memory-admin:event:{event.id}"
                    else None
                ),
            ),
            target=target,
        )

    async def _mutation_fact(
        self,
        mutation: MemoryMutationResult,
        *,
        required: bool = True,
    ) -> MemoryFact | None:
        fact_id = mutation.new_fact_id or mutation.old_fact_id
        row = await self._memories.get_fact(fact_id) if fact_id is not None else None
        if row is None and required:
            raise ValueError(f"记忆变更未提交：{mutation.reason_code}")
        return row

    async def _require_authorized_person_target(
        self,
        actor: AdminActor | MemoryPreferenceTrigger,
        target: str,
        *,
        person_id: str | None = None,
        session: AsyncSession | None = None,
    ) -> str:
        async with optional_session(self._database, session, write=False) as reader:
            actor_person_id = await self._actor_person_id(actor, session=reader)
            if actor_person_id is not None and not await reader.scalar(
                select(person_enabled_condition(actor_person_id))
            ):
                raise CanonicalIdentityError("canonical_owner_disabled")
            subject = person_id or (actor_person_id if target == actor.user_id else None)
            if subject is None:
                raise CanonicalIdentityError("missing_canonical_owner")
            target_person_id = await current_person_id(reader, subject)
            own = actor_person_id is not None and await same_person_id(
                reader, actor_person_id, target_person_id
            )
            privileged = await self._is_superuser(actor, session=reader)
        if privileged or own:
            return target_person_id
        raise PermissionError("只有当前真实超级管理员可以执行该操作")

    async def _require_authorized_fact_mutation(
        self,
        actor: AdminActor | MemoryPreferenceTrigger,
        fact: MemoryFact | None,
    ) -> None:
        if fact is None:
            return
        if await self._is_superuser(actor):
            return
        if not await self._memories.person_owns_fact(
            fact,
            actor_user_id=actor.user_id,
            actor_person_id=await self._actor_person_id(actor),
        ):
            raise PermissionError("只能查看与本人有关的人物记忆")
        if fact.scope_type is MemoryScopeType.GROUP:
            raise PermissionError("普通用户不能修改群共同事实")

    async def _require_fact_access(
        self, actor: AdminActor, fact: MemoryFact | None, *, session: AsyncSession | None = None
    ) -> None:
        if fact is None:
            return
        if await self._is_superuser(actor, session=session):
            return
        if not await self._memories.person_owns_fact(
            fact,
            actor_user_id=actor.user_id,
            actor_person_id=await self._actor_person_id(actor, session=session),
            session=session,
        ):
            raise PermissionError("只能查看与本人有关的人物记忆")

    async def _require_fact_mutation(
        self,
        actor: AdminActor,
        fact: MemoryFact | None,
    ) -> None:
        await self._require_fact_access(actor, fact)
        if (
            fact is not None
            and fact.scope_type is MemoryScopeType.GROUP
            and not await self._is_superuser(actor)
        ):
            raise PermissionError("普通用户不能修改群共同事实")

    async def _require_superuser(
        self, actor: AdminActor, *, session: AsyncSession | None = None
    ) -> None:
        if not await self._is_superuser(actor, session=session):
            raise PermissionError("只有超级管理员可以执行此记忆管理操作")

    async def _is_superuser(
        self, actor: AdminActor | MemoryPreferenceTrigger, *, session: AsyncSession | None = None
    ) -> bool:
        async with optional_session(self._database, session, write=False) as reader:
            person_id = await self._actor_person_id(actor, session=reader)
            return await person_is_superuser(reader, person_id)

    async def _actor_person_id(
        self,
        actor: AdminActor | MemoryPreferenceTrigger,
        *,
        session: AsyncSession | None = None,
    ) -> str | None:
        if actor.person_id is not None:
            return actor.person_id
        if self._ledger is not None and actor.trigger_event_id is not None:
            async with optional_session(self._database, session, write=False) as reader:
                event = await reader.get(ChatEventModel, actor.trigger_event_id)
            if event is not None and event.sender_user_id == actor.user_id:
                return event.author_person_id
            return None
        return None
