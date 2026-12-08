"""Unified, auditable, and idempotent orchestration for Memory V2 writes."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any

from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.config import Settings
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.domain.conversations import ScopeType
from yuki.domain.memory_config import MemoryConfigScope
from yuki.event_prompt import (
    ChatEventPromptRenderer,
    self_mention_content,
    self_mention_evidence,
)
from yuki.identity.authority import person_is_superuser
from yuki.identity.person_identity import (
    current_person_ids,
    person_enabled_condition,
    person_family_condition,
    same_person_id,
)
from yuki.memory.claim_processor import (
    MemoryClaimProcessor,
    MemoryClaimResolution,
    MemoryProcessingContext,
)
from yuki.memory.dream.db_models import (
    MemoryDreamClusterModel,
    MemoryDreamOperationModel,
    MemoryDreamOperationResultModel,
    MemoryDreamOperationSourceModel,
)
from yuki.memory.dream.models import (
    DreamMutationResult,
    DreamOperationStatus,
    DreamOperationType,
)
from yuki.memory.dream.repository import fact_signature
from yuki.memory.enums import (
    MemoryAuthority,
    MemoryClaimOperation,
    MemoryConflictState,
    MemoryEvidenceRelation,
    MemoryFactRelationType,
    MemoryInvalidationReason,
    MemoryKind,
    MemoryResolutionAction,
    MemoryReviewState,
    MemoryScopeType,
    MemorySourceType,
    MemoryStateAction,
    MemoryStatus,
    MemoryTemporalMode,
    SelfMemoryVisibility,
)
from yuki.memory.job_claims import fence_memory_job_claim
from yuki.memory.models import (
    MemoryEvidenceCreate,
    MemoryFact,
    MemoryFactCreate,
    MemoryFactQuery,
    MemoryJob,
    MemoryResolutionPlan,
)
from yuki.memory.mutation.models import (
    MemoryDecisionActorType,
    MemoryMutationAppliedOperation,
    MemoryMutationCandidate,
    MemoryMutationContext,
    MemoryMutationOperation,
    MemoryMutationOutcome,
    MemoryMutationReceipt,
    MemoryMutationRequest,
    MemoryMutationRequestBasis,
    MemoryMutationResult,
    MemoryMutationSelector,
    SelfMemoryVisibilityMode,
)
from yuki.memory.mutation.repository import MemoryMutationReceiptRepository
from yuki.memory.partition import (
    MemoryFactCanonicalOwners,
    MemoryPartitionResolutionError,
    resolve_canonical_memory_partition_for_event,
)
from yuki.memory.repository import PreparedMemoryEvidence
from yuki.memory.self_origin import resolve_self_origin
from yuki.memory.service import MemoryFactService
from yuki.memory.subjects import (
    ResolvedSubject,
    SubjectContextBuilder,
    SubjectResolutionContext,
    SubjectResolver,
)
from yuki.memory.temporal import MemoryTemporalResolver
from yuki.memory.validation import (
    ValidatedMemoryClaim,
    normalize_memory_text,
)
from yuki.persistence.models import (
    ChatEventModel,
    MembershipModel,
    MemoryEvidenceModel,
    MemoryFactModel,
    MemoryFactRelationModel,
    MemorySelfReflectionResultModel,
    MemoryToolReceiptModel,
)
from yuki.persistence.repositories import EventLedgerRepository
from yuki.persistence.repository_helpers import _event_record, keeper_event_clause
from yuki.persistence.repository_records import EventRecord
from yuki.runtime.effect_outcomes import current_result_capture
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_repository import WorkRepository
from yuki.time.formatting import stored_utc

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DreamRecomposePlan:
    source_facts: tuple[MemoryFact, ...]
    content: str
    importance: int
    focus: str  # becomes the title of an episode output (memory layering P2)


@dataclass(frozen=True, slots=True)
class PreparedDreamRollback:
    operation: MemoryDreamOperationModel
    cluster: MemoryDreamClusterModel
    sources: tuple[MemoryDreamOperationSourceModel, ...]
    current_sources: dict[int, MemoryFact]
    output_ids: tuple[int, ...]
    affected_ids: tuple[int, ...]
    added_evidence: tuple[int, ...]
    added_relations: tuple[int, ...]
    evidence: PreparedMemoryEvidence
    remaining_evidence: dict[int, tuple[Any, ...]]
    source_values: tuple[dict[str, Any], ...]
    operation_values: dict[str, Any]
    cluster_values: dict[str, Any]
    source_rows_values: tuple[dict[str, Any], ...]
    result_rows_values: tuple[dict[str, Any], ...]


class MemoryMutationRejected(ValueError):
    """A stable policy or request rejection safe to return to the main Agent."""

    def __init__(
        self,
        reason_code: str,
        *,
        candidates: tuple[MemoryMutationCandidate, ...] = (),
    ) -> None:
        super().__init__(reason_code)
        self.reason_code = reason_code
        self.candidates = candidates


@dataclass(frozen=True, slots=True)
class _PreparedMutation:
    request: MemoryMutationRequest
    context: MemoryMutationContext
    subject_ref: str
    target: ResolvedSubject
    target_owners: MemoryFactCanonicalOwners
    actor_person_id: str | None
    actor_owns_target: bool
    fact: MemoryFact | None
    merge_fact: MemoryFact | None
    evidence: MemoryEvidenceCreate
    claim: ValidatedMemoryClaim | None
    idempotency_key: str
    claim_fingerprint: str
    target_fingerprint: str


@dataclass(frozen=True, slots=True)
class _MutationSourceProof:
    events: tuple[dict[str, Any], ...]
    receipts: tuple[dict[str, Any], ...]
    conversations: tuple[dict[str, Any], ...]
    origins: tuple[tuple[str | None, str | None, object], ...]


@dataclass(frozen=True, slots=True)
class _AppliedMutation:
    operation: MemoryMutationAppliedOperation
    outcome: MemoryMutationOutcome
    old_fact_id: int | None
    new_fact_id: int | None
    reason_code: str


@dataclass(frozen=True, slots=True)
class _DreamAction:
    """One Dream action on its checked current sources, inside the cluster writer."""

    sources: tuple[MemoryFact, ...]
    anchor: MemoryFact | None
    content: str | None
    importance: int | None
    recompose_outputs: tuple[DreamRecomposePlan, ...]
    bot_user_id: str
    reason_code: str
    session: AsyncSession


# A Dream handler's output fact IDs and its receipt outcome.
_DreamOutput = tuple[tuple[int, ...], MemoryMutationOutcome]


@dataclass(frozen=True, slots=True)
class PreparedMemoryMutation:
    """Reader-prepared domain mutation for one caller-owned atomic writer."""

    evidence: PreparedMemoryEvidence
    apply: Callable[[AsyncSession], Awaitable[MemoryMutationResult]]


class MemoryMutationService:
    """The only supported orchestration boundary for durable Memory V2 changes."""

    def __init__(
        self,
        *,
        settings: Settings,
        facts: MemoryFactService,
        processor: MemoryClaimProcessor,
        ledger: EventLedgerRepository,
        receipts: MemoryMutationReceiptRepository | None = None,
        subject_resolver: SubjectResolver | None = None,
        temporal_resolver: MemoryTemporalResolver | None = None,
    ) -> None:
        self._settings = settings
        self._facts = facts
        self._processor = processor
        self._ledger = ledger
        self._receipts = receipts or MemoryMutationReceiptRepository(facts.repository.database)
        self._subjects = subject_resolver or SubjectResolver()
        self._subject_context = SubjectContextBuilder(database=facts.repository.database)
        self._temporal = temporal_resolver or MemoryTemporalResolver()

    async def mutate(
        self,
        request: MemoryMutationRequest,
        context: MemoryMutationContext,
    ) -> MemoryMutationResult:
        """Validate, resolve, commit, and receipt one requested mutation."""

        original = await self._original_operation(request, context)
        if original is not None:
            return original
        try:
            prepared = await self._prepare(request, context)
        except MemoryMutationRejected as exc:
            return self._rejected(
                request.operation,
                exc.reason_code,
                candidates=exc.candidates,
            )
        return await self._commit_prepared(prepared)

    async def _original_operation(
        self, request: MemoryMutationRequest, context: MemoryMutationContext
    ) -> MemoryMutationResult | None:
        if context.operation_id is None:
            return None
        receipt = await self._receipts.find(
            idempotency_key=_fingerprint({"operation_id": context.operation_id}),
        )
        if receipt is None:
            if context.legacy_operation_id is not None:
                legacy = await self._receipts.find(
                    idempotency_key=_fingerprint({"operation_id": context.legacy_operation_id}),
                )
                if (
                    legacy is not None
                    and legacy.decision_actor_type is MemoryDecisionActorType.PLUGIN
                    and legacy.decision_actor_id in {None, context.decision_actor_id}
                ):
                    # An old event-wide receipt cannot identify a particular
                    # plugin call. Keep its effect and identity without replay.
                    return self._rejected(
                        request.operation, "memory_operation_legacy_identity_unknown"
                    )
            return None
        return self._original_result(
            receipt,
            claim_fingerprint=_request_fingerprint(request, context),
            operation=request.operation,
        )

    def _original_result(
        self,
        receipt: MemoryMutationReceipt,
        *,
        claim_fingerprint: str,
        operation: MemoryMutationOperation,
    ) -> MemoryMutationResult:
        if receipt.claim_fingerprint != claim_fingerprint:
            return self._rejected(operation, "memory_operation_payload_conflict")
        return MemoryMutationResult.from_receipt(
            receipt, deduplicated=True, requested_operation=operation
        )

    @staticmethod
    def select_dream_anchor(facts: tuple[MemoryFact, ...]) -> MemoryFact:
        """Choose one stable metadata anchor without asking the model for identity fields."""

        return min(facts, key=lambda fact: fact.id)

    async def mutate_dream(
        self,
        *,
        dream_operation_id: int,
        operation_type: DreamOperationType,
        source_facts: tuple[MemoryFact, ...],
        anchor_fact_id: int | None,
        content: str | None,
        importance: int | None,
        recompose_outputs: tuple[DreamRecomposePlan, ...] = (),
        bot_user_id: str,
        run_public_id: str,
        session: AsyncSession,
        mutation_id: str | None = None,
    ) -> DreamMutationResult:
        """Apply one already-validated Dream action inside its cluster transaction."""

        sources, anchor = await self._dream_sources(
            operation_type, source_facts, anchor_fact_id, session=session
        )
        requested, applied = self._dream_receipt_operations(operation_type)
        fingerprint = _fingerprint(
            {
                "operation_id": dream_operation_id,
                "operation": operation_type.value,
                "sources": [item.id for item in sources],
                "anchor": anchor.id if anchor else None,
                "content": content,
                "recompose_outputs": [
                    {
                        "sources": [item.id for item in output.source_facts],
                        "content": output.content,
                        "importance": output.importance,
                    }
                    for output in recompose_outputs
                ],
            }
        )
        existing = await self._receipts.find(idempotency_key=fingerprint, session=session)
        if existing is not None:
            return DreamMutationResult(
                operation_id=dream_operation_id,
                output_fact_ids=(
                    (existing.new_fact_id,) if existing.new_fact_id is not None else ()
                ),
                added_evidence_ids=(),
                added_relation_ids=(),
                changed=False,
            )
        receipt = await self._receipts.reserve_dream(
            mutation_id=mutation_id or str(uuid.uuid4()),
            idempotency_key=fingerprint,
            claim_fingerprint=fingerprint,
            target_fingerprint=hashlib.sha256(
                repr(self._dream_partition(sources[0])).encode()
            ).hexdigest(),
            dream_operation_id=dream_operation_id,
            conversation_key=f"memory-dream:{bot_user_id}:{run_public_id}",
            current_group_id=sources[0].group_id or sources[0].visibility_group_id,
            bot_user_id=bot_user_id,
            requested_operation=requested,
            created_at=datetime.now(UTC),
            session=session,
        )

        source_ids = tuple(item.id for item in sources)
        before_evidence_offsets = {
            fact_id: len(session.info["memory_evidence_additions"].get(fact_id, ()))
            for fact_id in source_ids
        }
        before_relation_offset = len(session.info["memory_added_relation_ids"])
        reason_code = f"memory_dream_{operation_type.value}"
        output_fact_ids, outcome = await self._dream_handlers[operation_type](
            self,
            _DreamAction(
                sources=sources,
                anchor=anchor,
                content=content,
                importance=importance,
                recompose_outputs=recompose_outputs,
                bot_user_id=bot_user_id,
                reason_code=reason_code,
                session=session,
            ),
        )
        changed = outcome is not MemoryMutationOutcome.NO_CHANGE

        affected_ids = tuple(dict.fromkeys((*source_ids, *output_fact_ids)))
        added_evidence_ids = tuple(
            sorted(
                row.id
                for fact_id in affected_ids
                for row in session.info["memory_evidence_additions"].get(fact_id, ())[
                    before_evidence_offsets.get(fact_id, 0) :
                ]
            )
        )
        added_relation_ids = tuple(
            sorted(session.info["memory_added_relation_ids"][before_relation_offset:])
        )
        await self._receipts.finalize(
            receipt.id,
            applied_operation=applied if changed else MemoryMutationAppliedOperation.NOOP,
            old_fact_id=sources[0].id,
            new_fact_id=output_fact_ids[0] if output_fact_ids else None,
            outcome=outcome,
            reason_code=reason_code,
            session=session,
        )
        return DreamMutationResult(
            operation_id=dream_operation_id,
            output_fact_ids=output_fact_ids,
            added_evidence_ids=added_evidence_ids,
            added_relation_ids=added_relation_ids,
            changed=changed,
        )

    async def _dream_sources(
        self,
        operation_type: DreamOperationType,
        source_facts: tuple[MemoryFact, ...],
        anchor_fact_id: int | None,
        *,
        session: AsyncSession,
    ) -> tuple[tuple[MemoryFact, ...], MemoryFact | None]:
        """The current sources and anchor, refused when this action may not change them."""

        current_by_id = {
            fact.id: fact
            for fact in await self._facts.repository.get_facts(
                tuple(snapshot.id for snapshot in source_facts), session=session
            )
        }
        current: list[MemoryFact] = []
        for snapshot in source_facts:
            fact = current_by_id.get(snapshot.id)
            if fact is None or fact.status not in {MemoryStatus.ACTIVE, MemoryStatus.CONTESTED}:
                raise ValueError("dream source changed before commit")
            current.append(fact)
        sources = tuple(current)
        first = sources[0]
        same_kind = all(item.kind == first.kind for item in sources[1:])
        if not same_kind or not await self._facts.same_targets(sources, session=session):
            raise ValueError("dream mutation cannot cross memory partitions")
        explicit = tuple(item for item in sources if self._dream_explicit(item))
        if (
            operation_type
            in {
                DreamOperationType.CONTEST,
                DreamOperationType.SYNTHESIZE,
                DreamOperationType.RECOMPOSE,
            }
            and explicit
        ):
            raise ValueError("dream cannot modify an explicit memory anchor")
        if operation_type is DreamOperationType.MERGE and len(explicit) > 1:
            raise ValueError("dream cannot merge two explicit memory anchors")

        anchor = next((item for item in sources if item.id == anchor_fact_id), None)
        if operation_type in {
            DreamOperationType.MERGE,
            DreamOperationType.SYNTHESIZE,
            DreamOperationType.RECOMPOSE,
            DreamOperationType.RESOLVE,
        }:
            if anchor is None:
                raise ValueError("dream mutation anchor is missing")
            if explicit and anchor.id != explicit[0].id:
                raise ValueError("an explicit memory must remain the dream anchor")
        return sources, anchor

    # Each Dream action's handler changes the checked sources and returns its output fact IDs
    # and receipt outcome; the action changed something exactly when that outcome is not
    # NO_CHANGE. Handlers run after the shared checks and receipt reservation.

    async def _dream_keep(self, action: _DreamAction) -> _DreamOutput:
        """keep: nothing changes; the first source is the output."""
        return (action.sources[0].id,), MemoryMutationOutcome.NO_CHANGE

    async def _dream_merge(self, action: _DreamAction) -> _DreamOutput:
        """merge: every other source merges into the anchor with its own evidence."""
        anchor = action.anchor
        assert anchor is not None
        changed = False
        for source in action.sources:
            if source.id == anchor.id:
                continue
            merged = await self._facts.merge_facts(
                source.id,
                anchor.id,
                actor_user_id=action.bot_user_id,
                source_evidence=await self._dream_evidence_bundle(
                    (source,), session=action.session
                ),
                confirmed_at=max(item.last_confirmed_at for item in action.sources),
                session=action.session,
            )
            changed = changed or merged is not None
        return (anchor.id,), (
            MemoryMutationOutcome.COMMITTED if changed else MemoryMutationOutcome.NO_CHANGE
        )

    async def _dream_synthesize(self, action: _DreamAction) -> _DreamOutput:
        """synthesize: one new fact on the anchor's identity supersedes every source."""
        anchor = action.anchor
        assert anchor is not None
        normalized = normalize_memory_text(action.content or "")
        if not normalized:
            raise ValueError("dream synthesis content cannot be empty")
        await self._dream_supersede(action.sources, action)
        created = await self._dream_output(
            action,
            anchor,
            action.sources,
            content=normalized,
            importance=action.importance or anchor.importance,
        )
        return (created,), MemoryMutationOutcome.COMMITTED

    async def _dream_recompose(self, action: _DreamAction) -> _DreamOutput:
        """recompose: one new fact per output supersedes the sources the outputs name."""
        source_by_id = {item.id: item for item in action.sources}
        referenced = {
            source.id for output in action.recompose_outputs for source in output.source_facts
        }
        normalized_outputs = tuple(
            normalize_memory_text(output.content) for output in action.recompose_outputs
        )
        if any(not item for item in normalized_outputs):
            raise ValueError("dream recompose content cannot be empty")
        await self._dream_supersede(
            tuple(source for source in action.sources if source.id in referenced), action
        )
        created_ids: list[int] = []
        for output, normalized in zip(action.recompose_outputs, normalized_outputs, strict=True):
            output_sources = tuple(source_by_id[item.id] for item in output.source_facts)
            output_anchor = self.select_dream_anchor(output_sources)
            created_ids.append(
                await self._dream_output(
                    action,
                    output_anchor,
                    output_sources,
                    content=normalized,
                    title=output.focus if output_anchor.kind is MemoryKind.EPISODE else None,
                    importance=output.importance,
                )
            )
        return tuple(created_ids), MemoryMutationOutcome.COMMITTED

    async def _dream_contest(self, action: _DreamAction) -> _DreamOutput:
        """contest: every source is contested and every pair contradicts."""
        changed = False
        for source in action.sources:
            changed = (
                await self._facts.contest_fact(
                    source.id,
                    reason_code=action.reason_code,
                    actor_user_id=action.bot_user_id,
                    session=action.session,
                )
                or changed
            )
        for index, source in enumerate(action.sources):
            for target in action.sources[index + 1 :]:
                await self._facts.repository.add_relation(
                    source_fact_id=source.id,
                    target_fact_id=target.id,
                    relation_type=MemoryFactRelationType.CONTRADICTS,
                    confidence=1.0,
                    source_event_id=None,
                    session=action.session,
                )
        return (action.sources[0].id,), (
            MemoryMutationOutcome.COMMITTED_AS_CONTESTED
            if changed
            else MemoryMutationOutcome.NO_CHANGE
        )

    async def _dream_resolve(self, action: _DreamAction) -> _DreamOutput:
        """resolve: every other source contradicts the anchor and is invalidated."""
        anchor = action.anchor
        assert anchor is not None
        changed = False
        for source in action.sources:
            if source.id == anchor.id:
                continue
            if self._dream_explicit(source):
                raise ValueError("dream cannot invalidate an explicit memory")
            await self._facts.repository.add_relation(
                source_fact_id=source.id,
                target_fact_id=anchor.id,
                relation_type=MemoryFactRelationType.CONTRADICTS,
                confidence=1.0,
                source_event_id=None,
                session=action.session,
            )
            changed = (
                await self._facts.invalidate_fact(
                    source.id,
                    reason=MemoryInvalidationReason.CONFLICT_RESOLUTION,
                    actor_user_id=action.bot_user_id,
                    session=action.session,
                )
                or changed
            )
        if not self._dream_explicit(anchor) and (
            anchor.status is MemoryStatus.CONTESTED
            or anchor.conflict_state is MemoryConflictState.CONTESTED
        ):
            await self._facts.repository.transition(
                anchor.id,
                status=MemoryStatus.ACTIVE,
                conflict_state=MemoryConflictState.CLEAR,
                invalidated_reason=None,
                action=MemoryStateAction.CONFLICT_CLEARED,
                reason_code=action.reason_code,
                source_event_id=None,
                actor_user_id=action.bot_user_id,
                session=action.session,
            )
            changed = True
        return (anchor.id,), (
            MemoryMutationOutcome.COMMITTED if changed else MemoryMutationOutcome.NO_CHANGE
        )

    _dream_handlers = MappingProxyType(
        {
            DreamOperationType.KEEP: _dream_keep,
            DreamOperationType.MERGE: _dream_merge,
            DreamOperationType.SYNTHESIZE: _dream_synthesize,
            DreamOperationType.RECOMPOSE: _dream_recompose,
            DreamOperationType.CONTEST: _dream_contest,
            DreamOperationType.RESOLVE: _dream_resolve,
        }
    )

    async def _dream_supersede(self, sources: tuple[MemoryFact, ...], action: _DreamAction) -> None:
        for source in sources:
            await self._facts.repository.transition(
                source.id,
                status=MemoryStatus.SUPERSEDED,
                conflict_state=MemoryConflictState.CLEAR,
                invalidated_reason=None,
                action=MemoryStateAction.SUPERSEDED,
                reason_code=action.reason_code,
                source_event_id=None,
                actor_user_id=action.bot_user_id,
                session=action.session,
            )

    async def _dream_output(
        self,
        action: _DreamAction,
        anchor: MemoryFact,
        sources: tuple[MemoryFact, ...],
        *,
        content: str,
        **written: object,
    ) -> int:
        """A new fact on the anchor's identity that refines its sources and keeps their evidence.

        ``written`` holds the other fields the model wrote: importance, and title for recompose.
        """
        replacement = anchor.model_copy(
            update={
                "content": content,
                **written,
                "status": MemoryStatus.ACTIVE,
                "conflict_state": MemoryConflictState.CLEAR,
                "invalidated_reason": None,
                "last_audited_at": None,
                "valid_from": min(
                    (item.valid_from for item in sources if item.valid_from is not None),
                    default=anchor.valid_from,
                ),
                "valid_until": (
                    None
                    if any(item.valid_until is None for item in sources)
                    else max(item.valid_until for item in sources if item.valid_until is not None)
                ),
            }
        )
        created = await self._facts.repository.create_fact(
            replacement,
            normalized_content=content.casefold(),
            supersedes_id=anchor.id,
            recorded_at=datetime.now(UTC),
            session=action.session,
        )
        evidence = await self._dream_evidence_bundle(sources, session=action.session)
        await self._facts.append_evidence_bundle(
            created.id,
            evidence,
            confirmed_at=max(item.last_confirmed_at for item in sources),
            session=action.session,
        )
        await self._facts.repository.record_created(
            created.id,
            status=MemoryStatus.ACTIVE,
            conflict_state=MemoryConflictState.CLEAR,
            reason_code=action.reason_code,
            source_event_id=None,
            actor_user_id=action.bot_user_id,
            session=action.session,
        )
        for source in sources:
            await self._facts.repository.add_relation(
                source_fact_id=source.id,
                target_fact_id=created.id,
                relation_type=MemoryFactRelationType.REFINES,
                confidence=1.0,
                source_event_id=None,
                session=action.session,
            )
        return created.id

    async def prepare_dream_rollback(  # noqa: C901, PLR0912
        self,
        public_id: str,
        *,
        session: AsyncSession,
    ) -> PreparedDreamRollback | None:
        """Decode one operation and validate its original source/result receipts on a reader."""
        operation_row = (
            await session.execute(
                select(MemoryDreamOperationModel, MemoryDreamClusterModel)
                .join(
                    MemoryDreamClusterModel,
                    MemoryDreamClusterModel.id == MemoryDreamOperationModel.cluster_id,
                )
                .where(
                    MemoryDreamOperationModel.public_id == public_id,
                    MemoryDreamOperationModel.status == DreamOperationStatus.COMMITTED.value,
                )
            )
        ).one_or_none()
        if operation_row is None:
            return None
        operation, cluster = operation_row
        source_rows = tuple(
            (
                await session.scalars(
                    select(MemoryDreamOperationSourceModel)
                    .where(MemoryDreamOperationSourceModel.operation_id == operation.id)
                    .order_by(MemoryDreamOperationSourceModel.position)
                )
            ).all()
        )
        if not source_rows or any(row.after_signature is None for row in source_rows):
            raise RuntimeError("Dream operation is missing its committed source signatures")
        current_sources: dict[int, MemoryFact] = {}
        for source in source_rows:
            current = await self._facts.repository.get_fact(source.fact_id, session=session)
            if current is None or fact_signature(current) != source.after_signature:
                raise RuntimeError("Dream source changed after this operation")
            current_sources[source.fact_id] = current
        result_rows = tuple(
            (
                await session.scalars(
                    select(MemoryDreamOperationResultModel)
                    .where(MemoryDreamOperationResultModel.operation_id == operation.id)
                    .order_by(MemoryDreamOperationResultModel.position)
                )
            ).all()
        )
        output_ids: tuple[int, ...]
        expected_signatures: tuple[str | None, ...]
        if not result_rows and operation.output_fact_id is not None:
            output_ids = (operation.output_fact_id,)
            expected_signatures = (operation.result_signature,)
        else:
            output_ids = tuple(row.fact_id for row in result_rows)
            expected_signatures = tuple(row.result_signature for row in result_rows)
        for fact_id, signature in zip(output_ids, expected_signatures, strict=True):
            output = await self._facts.repository.get_fact(fact_id, session=session)
            if output is None or signature is None or fact_signature(output) != signature:
                raise RuntimeError("Dream result changed after this operation")

        affected_ids = tuple(
            dict.fromkeys(
                (
                    *(source.fact_id for source in source_rows),
                    *output_ids,
                )
            )
        )
        dependencies = int(
            await session.scalar(
                select(func.count())
                .select_from(MemoryDreamOperationSourceModel)
                .join(
                    MemoryDreamOperationModel,
                    MemoryDreamOperationModel.id == MemoryDreamOperationSourceModel.operation_id,
                )
                .where(
                    MemoryDreamOperationSourceModel.fact_id.in_(affected_ids),
                    MemoryDreamOperationModel.id > operation.id,
                    MemoryDreamOperationModel.status == DreamOperationStatus.COMMITTED.value,
                )
            )
            or 0
        )
        if dependencies:
            raise RuntimeError("Dream operation has later dependent operations")

        added_evidence = tuple(int(item) for item in json.loads(operation.added_evidence_ids_json))
        added_relations = tuple(int(item) for item in json.loads(operation.added_relation_ids_json))
        # Persisted JSON IDs are not ownership proofs. Historical table rebuilds
        # can reuse IDs; never delete another fact's evidence or relation.
        if added_evidence:
            foreign_evidence = await session.scalar(
                select(MemoryEvidenceModel.id)
                .where(
                    MemoryEvidenceModel.id.in_(added_evidence),
                    MemoryEvidenceModel.fact_id.not_in(affected_ids),
                )
                .limit(1)
            )
            if foreign_evidence is not None:
                raise RuntimeError("Dream evidence reference belongs to an unrelated fact")
        if added_relations:
            relation_rows = await session.scalars(
                select(MemoryFactRelationModel).where(
                    MemoryFactRelationModel.id.in_(added_relations)
                )
            )
            if any(
                row.source_fact_id not in affected_ids or row.target_fact_id not in affected_ids
                for row in relation_rows
            ):
                raise RuntimeError("Dream relation reference belongs to an unrelated fact")

        evidence = await self._facts.prepare_write(affected_ids, session=session)
        removed = set(added_evidence)
        remaining_evidence = {
            fact_id: tuple(
                row
                for row in session.info["memory_evidence_rows"][fact_id]
                if row.id not in removed
            )
            for fact_id in affected_ids
        }

        def values(row: Any) -> dict[str, Any]:
            return {column.key: getattr(row, column.key) for column in row.__table__.columns}

        source_values = tuple(
            dict(row)
            for row in (
                await session.execute(
                    select(
                        *(
                            getattr(MemoryFactModel, name)
                            for name in (
                                "id",
                                "content",
                                "memory_key",
                                "category",
                                "importance",
                                "confidence",
                                "source_type",
                                "authority",
                                "status",
                                "conflict_state",
                                "valid_from",
                                "valid_until",
                                "updated_at",
                                "scope_type",
                                "visibility_type",
                                "canonical_subject_person_id",
                                "canonical_subject_space_id",
                                "canonical_visibility_person_id",
                                "canonical_visibility_space_id",
                            )
                        )
                    ).where(MemoryFactModel.id.in_(affected_ids))
                )
            ).mappings()
        )
        return PreparedDreamRollback(
            operation,
            cluster,
            source_rows,
            current_sources,
            output_ids,
            affected_ids,
            added_evidence,
            added_relations,
            evidence,
            remaining_evidence,
            source_values,
            values(operation),
            {key: getattr(cluster, key) for key in ("id", "partition_key", "bot_user_id")},
            tuple(values(row) for row in source_rows),
            tuple(values(row) for row in result_rows),
        )

    async def rollback_dream_operation(  # noqa: C901, PLR0912
        self,
        *,
        public_id: str,
        prepared: PreparedDreamRollback,
        session: AsyncSession,
        mutation_id: str | None = None,
    ) -> tuple[int, ...]:
        """Commit one prepared rollback after checking current owners and dependency absence."""
        operation, cluster, source_rows = prepared.operation, prepared.cluster, prepared.sources
        current_sources, output_ids, affected_ids = (
            prepared.current_sources,
            prepared.output_ids,
            prepared.affected_ids,
        )
        added_evidence, added_relations = prepared.added_evidence, prepared.added_relations
        remaining_evidence = prepared.remaining_evidence
        for model, rows in (
            (MemoryDreamOperationModel, (prepared.operation_values,)),
            (MemoryDreamClusterModel, (prepared.cluster_values,)),
            (MemoryFactModel, prepared.source_values),
            (MemoryDreamOperationSourceModel, prepared.source_rows_values),
            (MemoryDreamOperationResultModel, prepared.result_rows_values),
        ):
            for row in rows:
                if (
                    await session.scalar(
                        select(model.id).where(
                            *(getattr(model, key) == value for key, value in row.items())
                        )
                    )
                    is None
                ):
                    raise RuntimeError("Dream rollback preparation changed")
        for model, expected in (
            (MemoryDreamOperationSourceModel, prepared.source_rows_values),
            (MemoryDreamOperationResultModel, prepared.result_rows_values),
        ):
            current_ids = set(
                await session.scalars(select(model.id).where(model.operation_id == operation.id))
            )
            if current_ids != {row["id"] for row in expected}:
                raise RuntimeError("Dream rollback sources changed")
        if (
            await session.scalar(
                select(MemoryDreamOperationSourceModel.id)
                .join(
                    MemoryDreamOperationModel,
                    MemoryDreamOperationModel.id == MemoryDreamOperationSourceModel.operation_id,
                )
                .where(
                    MemoryDreamOperationSourceModel.fact_id.in_(affected_ids),
                    MemoryDreamOperationModel.id > operation.id,
                    MemoryDreamOperationModel.status == DreamOperationStatus.COMMITTED.value,
                )
                .limit(1)
            )
            is not None
        ):
            raise RuntimeError("Dream operation has later dependent operations")
        if (
            added_evidence
            and await session.scalar(
                select(MemoryEvidenceModel.id)
                .where(
                    MemoryEvidenceModel.id.in_(added_evidence),
                    MemoryEvidenceModel.fact_id.not_in(affected_ids),
                )
                .limit(1)
            )
            is not None
        ):
            raise RuntimeError("Dream evidence reference belongs to an unrelated fact")
        if (
            added_relations
            and await session.scalar(
                select(MemoryFactRelationModel.id)
                .where(
                    MemoryFactRelationModel.id.in_(added_relations),
                    or_(
                        MemoryFactRelationModel.source_fact_id.not_in(affected_ids),
                        MemoryFactRelationModel.target_fact_id.not_in(affected_ids),
                    ),
                )
                .limit(1)
            )
            is not None
        ):
            raise RuntimeError("Dream relation reference belongs to an unrelated fact")
        fingerprint = hashlib.sha256(f"dream-rollback:{operation.id}".encode()).hexdigest()
        receipt = await self._receipts.reserve_dream(
            mutation_id=mutation_id or str(uuid.uuid4()),
            idempotency_key=fingerprint,
            claim_fingerprint=fingerprint,
            target_fingerprint=hashlib.sha256(cluster.partition_key.encode()).hexdigest(),
            dream_operation_id=operation.id,
            conversation_key=f"memory-dream-rollback:{cluster.bot_user_id}:{public_id}",
            current_group_id=(
                current_sources[source_rows[0].fact_id].group_id
                or current_sources[source_rows[0].fact_id].visibility_group_id
            ),
            bot_user_id=cluster.bot_user_id,
            requested_operation=MemoryMutationOperation.RESTORE,
            created_at=datetime.now(UTC),
            session=session,
        )
        if added_evidence:
            await session.execute(
                delete(MemoryEvidenceModel).where(MemoryEvidenceModel.id.in_(added_evidence))
            )
            for fact_id, rows in remaining_evidence.items():
                session.info["memory_evidence_rows"][fact_id] = rows
                session.info["memory_evidence_counts"][fact_id] = len(rows)
        if added_relations:
            await session.execute(
                delete(MemoryFactRelationModel).where(
                    MemoryFactRelationModel.id.in_(added_relations)
                )
            )
        source_ids = {row.fact_id for row in source_rows}
        for output_fact_id in output_ids:
            if output_fact_id in source_ids:
                continue
            await self._facts.repository.transition(
                output_fact_id,
                status=MemoryStatus.INVALIDATED,
                conflict_state=MemoryConflictState.CLEAR,
                invalidated_reason=MemoryInvalidationReason.DREAM_ROLLBACK,
                action=MemoryStateAction.INVALIDATED,
                reason_code=MemoryInvalidationReason.DREAM_ROLLBACK.value,
                source_event_id=None,
                actor_user_id=cluster.bot_user_id,
                session=session,
            )
        for source in source_rows:
            if source.before_signature == source.after_signature:
                continue
            await self._facts.repository.transition(
                source.fact_id,
                status=MemoryStatus(source.before_status),
                conflict_state=MemoryConflictState(source.before_conflict_state),
                invalidated_reason=(
                    MemoryInvalidationReason(source.before_invalidated_reason)
                    if source.before_invalidated_reason is not None
                    else None
                ),
                action=(
                    MemoryStateAction.RESTORED
                    if source.before_status == MemoryStatus.ACTIVE.value
                    else MemoryStateAction.CONTESTED
                ),
                reason_code="memory_dream_rollback",
                source_event_id=None,
                actor_user_id=cluster.bot_user_id,
                session=session,
            )
            await self._facts.repository.restore_confirmation_metadata(
                source.fact_id,
                authority=source.before_authority,
                confidence=source.before_confidence,
                last_confirmed_at=source.before_last_confirmed_at,
                session=session,
            )
        await session.execute(
            update(MemoryDreamOperationModel)
            .where(MemoryDreamOperationModel.id == operation.id)
            .values(
                status=DreamOperationStatus.ROLLED_BACK.value,
                rolled_back_at=datetime.now(UTC),
            )
        )
        await session.execute(
            update(MemoryDreamClusterModel)
            .where(MemoryDreamClusterModel.id == cluster.id)
            .values(
                status="rolled_back",
                updated_at=datetime.now(UTC),
            )
        )
        await self._receipts.finalize(
            receipt.id,
            applied_operation=MemoryMutationAppliedOperation.RESTORE,
            old_fact_id=output_ids[0] if output_ids else None,
            new_fact_id=source_rows[0].fact_id,
            outcome=MemoryMutationOutcome.COMMITTED,
            reason_code="memory_dream_rollback",
            session=session,
        )
        return affected_ids

    async def prepare_dream_evidence(
        self,
        facts: tuple[MemoryFact, ...],
        *,
        anchor_fact_id: int | None,
        recompose_outputs: tuple[DreamRecomposePlan, ...] = (),
        session: AsyncSession,
    ) -> None:
        anchor = next((fact for fact in facts if fact.id == anchor_fact_id), None)
        if anchor is not None:
            for source in facts:
                if source.id != anchor.id:
                    await self._facts.prepare_evidence_copy((source.id,), anchor, session=session)
                    await self._dream_evidence_bundle((source,), session=session)
        await self._dream_evidence_bundle(facts, session=session)
        for output in recompose_outputs:
            await self._dream_evidence_bundle(output.source_facts, session=session)

    async def _dream_evidence_bundle(
        self,
        facts: tuple[MemoryFact, ...],
        *,
        session: AsyncSession,
    ) -> tuple[MemoryEvidenceCreate, ...]:
        key = tuple(fact.id for fact in facts)
        bundles: dict[tuple[int, ...], tuple[MemoryEvidenceCreate, ...]] = session.info.setdefault(
            "memory_dream_evidence_bundles", {}
        )
        if key in bundles:
            return bundles[key]
        rows: dict[tuple[str, int], MemoryEvidenceCreate] = {}
        for fact in facts:
            evidence_rows = await self._facts.repository.list_evidence(
                fact.id, limit=None, session=session
            )
            for evidence in evidence_rows:
                source = (
                    ("event", evidence.event_id)
                    if evidence.event_id is not None
                    else ("tool", evidence.tool_receipt_id)
                )
                assert source[1] is not None
                rows[(source[0], int(source[1]))] = MemoryEvidenceCreate(
                    event_id=evidence.event_id,
                    tool_receipt_id=evidence.tool_receipt_id,
                    source_speaker_user_id=evidence.source_speaker_user_id,
                    relation=evidence.relation,
                    confidence=evidence.confidence,
                    authority=evidence.authority,
                    excerpt=evidence.excerpt,
                )
        bundles[key] = tuple(rows.values())
        return bundles[key]

    @staticmethod
    def _dream_partition(fact: MemoryFact) -> tuple[object, ...]:
        return (
            fact.scope_type,
            fact.canonical_subject_person_id,
            fact.canonical_subject_space_id,
            fact.visibility_type,
            fact.canonical_visibility_person_id,
            fact.canonical_visibility_space_id,
            fact.kind,
        )

    @staticmethod
    def _dream_explicit(fact: MemoryFact) -> bool:
        return bool(
            fact.source_type is MemorySourceType.EXPLICIT
            or fact.authority is MemoryAuthority.EXPLICIT
        )

    @staticmethod
    def _dream_receipt_operations(
        operation: DreamOperationType,
    ) -> tuple[MemoryMutationOperation, MemoryMutationAppliedOperation]:
        return {
            DreamOperationType.KEEP: (
                MemoryMutationOperation.UPDATE_METADATA,
                MemoryMutationAppliedOperation.NOOP,
            ),
            DreamOperationType.MERGE: (
                MemoryMutationOperation.MERGE,
                MemoryMutationAppliedOperation.MERGE,
            ),
            DreamOperationType.SYNTHESIZE: (
                MemoryMutationOperation.CORRECT,
                MemoryMutationAppliedOperation.CORRECT,
            ),
            DreamOperationType.RECOMPOSE: (
                MemoryMutationOperation.CORRECT,
                MemoryMutationAppliedOperation.CORRECT,
            ),
            DreamOperationType.CONTEST: (
                MemoryMutationOperation.CONTEST,
                MemoryMutationAppliedOperation.CONTEST,
            ),
            DreamOperationType.RESOLVE: (
                MemoryMutationOperation.RESTORE,
                MemoryMutationAppliedOperation.RESTORE,
            ),
        }[operation]

    async def mutate_resolved(
        self,
        request: MemoryMutationRequest,
        context: MemoryMutationContext,
        *,
        target: ResolvedSubject,
        additional_evidence: tuple[MemoryEvidenceCreate, ...] = (),
        self_reflection_result: tuple[int, str, int] | None = None,
    ) -> MemoryMutationResult:
        """Apply a trusted command/admin/plugin target through the same boundary."""

        original = await self._original_operation(request, context)
        if original is not None:
            return original
        if additional_evidence and not self._trusted_self_reflection(context):
            return self._rejected(request.operation, "evidence_bundle_requires_self_reflection")
        if additional_evidence and context.initiative_run_id is not None:
            async with self._facts.repository.database.read_session() as session:
                for evidence in additional_evidence:
                    row = (
                        await session.get(MemoryToolReceiptModel, evidence.tool_receipt_id)
                        if evidence.tool_receipt_id
                        else None
                    )
                    if (
                        evidence.event_id is not None
                        or row is None
                        or row.initiative_run_id != context.initiative_run_id
                        or evidence.source_speaker_user_id != row.bot_user_id
                        or evidence.authority is not MemoryAuthority.AGENT_REFLECTION
                        or evidence.relation is not MemoryEvidenceRelation.AGENT_REFLECTION
                        or not evidence.excerpt
                        or evidence.excerpt not in row.result_excerpt
                    ):
                        return self._rejected(request.operation, "cross_initiative_evidence")
        if (
            additional_evidence
            and context.initiative_run_id is None
            and (
                context.event is None
                or not await self._evidence_matches_conversation(
                    additional_evidence,
                    context.event,
                )
            )
        ):
            return self._rejected(request.operation, "cross_conversation_evidence")
        try:
            prepared = await self._prepare(request, context, target_override=target)
        except MemoryMutationRejected as exc:
            return self._rejected(
                request.operation,
                exc.reason_code,
                candidates=exc.candidates,
            )
        if self_reflection_result is not None and not self._trusted_self_reflection(context):
            return self._rejected(request.operation, "result_mapping_requires_self_reflection")
        return await self._commit_prepared(
            prepared,
            additional_evidence=additional_evidence,
            self_reflection_result=self_reflection_result,
        )

    async def _prepare_self_origin(  # noqa: C901, PLR0912
        self,
        request: MemoryMutationRequest,
        context: MemoryMutationContext,
        target: ResolvedSubject | None,
    ) -> _PreparedMutation:
        main_self = bool(
            context.delegation_mode == "main_agent"
            and context.decision_actor_type is MemoryDecisionActorType.AGENT
            and context.decision_actor_id
        )
        if not (self._trusted_self_reflection(context) or main_self):
            raise MemoryMutationRejected("untrusted_actorless_memory_source")
        if not main_self and (context.evidence_tool_receipt_id is None or target is None):
            raise MemoryMutationRejected("initiative_tool_evidence_required")
        fact = await self._load_fact(request.fact_id)
        merge_fact = await self._load_fact(request.merge_fact_id)
        async with self._facts.repository.database.read_session() as session:
            source = await resolve_self_origin(
                session,
                initiative_run_id=context.initiative_run_id,
                execution_id=context.decision_actor_id,
                require_live=main_self,
                group_id=context.source_group_id,
            )
            if main_self:
                if context.executed_by_bot_user_id != source.bot_user_id:
                    raise MemoryMutationRejected("initiative_evidence_source_mismatch")
                if request.evidence_event_id is not None:
                    raise MemoryMutationRejected("initiative_tool_evidence_required")
                quote = (request.evidence_quote or "").strip()
                if not quote:
                    raise MemoryMutationRejected("evidence_quote_not_in_tool_receipt")
                refs = tuple(dict.fromkeys(request.evidence_refs))
                query = select(MemoryToolReceiptModel).where(
                    MemoryToolReceiptModel.initiative_run_id == source.initiative_run_id,
                    MemoryToolReceiptModel.execution_id == context.decision_actor_id,
                    MemoryToolReceiptModel.result_excerpt.contains(quote, autoescape=True),
                )
                if refs and refs != ("current_event",):
                    receipt_ids = tuple(
                        int(ref[5:])
                        for ref in refs
                        if ref.startswith("tool_") and ref[5:].isdigit()
                    )
                    query = query.where(MemoryToolReceiptModel.id.in_(receipt_ids))
                receipt = await session.scalar(
                    query.order_by(MemoryToolReceiptModel.id.desc()).limit(1)
                )
                if receipt is None:
                    raise MemoryMutationRejected("initiative_tool_evidence_required")
                context = replace(context, evidence_tool_receipt_id=receipt.id)
                # The current scene's visibility: its group, or (a wake in a private
                # Conversation, #541) that Conversation's counterpart.
                target = self._resolve_visibility(
                    request,
                    ResolvedSubject(
                        MemoryScopeType.SELF,
                        None,
                        None,
                        SelfMemoryVisibility.GROUP,
                        None,
                        source.group_id,
                    )
                    if source.space_id
                    else ResolvedSubject(
                        MemoryScopeType.SELF,
                        None,
                        None,
                        SelfMemoryVisibility.PRIVATE,
                        source.user_id,
                    ),
                    None,
                    fact=fact,
                )
            assert target is not None
            receipt = await session.get(MemoryToolReceiptModel, context.evidence_tool_receipt_id)
            if (
                receipt is None
                or receipt.initiative_run_id != source.initiative_run_id
                or receipt.trigger_event_id is not None
                or receipt.canonical_space_id != source.space_id
                or receipt.canonical_person_id != source.person_id
                or receipt.bot_user_id != source.bot_user_id
            ):
                raise MemoryMutationRejected("initiative_evidence_source_mismatch")
            quote = (request.evidence_quote or "").strip()
            if not quote or quote not in receipt.result_excerpt:
                raise MemoryMutationRejected("evidence_quote_not_in_tool_receipt")
            scene = SelfMemoryVisibility.GROUP if source.space_id else SelfMemoryVisibility.PRIVATE
            private = target.visibility_type is SelfMemoryVisibility.PRIVATE
            if (
                target.scope_type is not MemoryScopeType.SELF
                or target.visibility_type not in {SelfMemoryVisibility.GLOBAL, scene}
                or target.visibility_user_id != (source.user_id if private else None)
                or (
                    target.visibility_type is SelfMemoryVisibility.GROUP
                    and target.visibility_group_id != source.group_id
                )
            ):
                raise MemoryMutationRejected("initiative_memory_scope_forbidden")
            if target.visibility_type is SelfMemoryVisibility.GROUP:
                target = replace(target, canonical_visibility_space_id=source.space_id)
            if private:
                target = replace(target, canonical_visibility_person_id=source.person_id)
            owners = await self._facts.requested_target_owners(target, session=session)
        context = replace(
            context,
            source_occurred_at=source.occurred_at,
            source_group_id=source.group_id,
            trigger_actor_user_id=source.bot_user_id,
            executed_by_bot_user_id=source.bot_user_id,
            conversation_key=source.partition,
            config_scope=MemoryConfigScope(person_id=source.person_id, space_id=source.space_id),
        )
        self._validate_self_request(request, target, None, fact=fact, merge_fact=merge_fact)
        await self._validate_fact_requirements(
            request,
            target,
            owners,
            fact,
            merge_fact,
            context,
            actor_person_id=None,
        )
        evidence = MemoryEvidenceCreate(
            tool_receipt_id=context.evidence_tool_receipt_id,
            source_speaker_user_id=source.bot_user_id,
            relation=MemoryEvidenceRelation.AGENT_REFLECTION,
            authority=MemoryAuthority.AGENT_REFLECTION,
            confidence=request.confidence,
            excerpt=quote,
        )
        claim = self._validated_claim(
            request,
            context,
            subject_ref="self",
            fact=fact,
            source_type=MemorySourceType.AUTOMATIC,
            evidence=evidence,
            target_override=target,
            resolved_target=target,
            actor_owns_target=False,
        )
        target_payload = _canonical_target_payload(
            target.scope_type, target.visibility_type, owners
        )
        common = {
            "initiative_run_id": source.initiative_run_id,
            "receipt_id": context.evidence_tool_receipt_id,
            "target": target_payload,
            "namespace": context.delegation_mode,
            "memory_key": request.memory_key or (fact.memory_key if fact else ""),
            "content": normalize_memory_text(request.new_content or "").casefold(),
            "operation": request.operation.value,
            "fact_id": request.fact_id,
            "merge_fact_id": request.merge_fact_id,
        }
        fingerprint = _request_fingerprint(request, context)
        identity = (
            _fingerprint({"operation_id": context.operation_id})
            if context.operation_id is not None
            else _fingerprint({**common, "request": _request_payload(request)})
        )
        return _PreparedMutation(
            request,
            context,
            "self",
            target,
            owners,
            None,
            False,
            fact,
            merge_fact,
            evidence,
            claim,
            identity,
            fingerprint,
            _fingerprint(target_payload),
        )

    async def prepare_mutation(
        self,
        request: MemoryMutationRequest,
        context: MemoryMutationContext,
        *,
        target: ResolvedSubject | None = None,
    ) -> PreparedMemoryMutation:
        """Resolve the actual source and complete evidence before a supplied writer."""
        prepared = await self._prepare(request, context, target_override=target)
        return await self._prepare_commit(prepared)

    async def apply_mutation(
        self,
        prepared: PreparedMemoryMutation,
        *,
        session: AsyncSession,
    ) -> MemoryMutationResult:
        """Recheck and apply the same domain rules inside the caller's transaction."""
        await self._facts.repository.use_prepared_write(prepared.evidence, session=session)
        return await prepared.apply(session)

    async def after_commit(self, result: MemoryMutationResult) -> None:
        """Schedule derived embeddings only after the owning transaction committed."""
        if not result.deduplicated:
            await self._schedule_embedding_after_commit(result.new_fact_id)

    async def _prepare_commit(  # noqa: C901
        self,
        prepared: _PreparedMutation,
        *,
        additional_evidence: tuple[MemoryEvidenceCreate, ...] = (),
        self_reflection_result: tuple[int, str, int] | None = None,
    ) -> PreparedMemoryMutation:
        request = prepared.request
        context = prepared.context
        evidence_sources = (prepared.evidence, *additional_evidence)
        async with self._facts.repository.database.read_session() as source_session:
            source_snapshot = await self._mutation_source_snapshot(
                context.event, evidence_sources, session=source_session
            )
        claim_resolution: MemoryClaimResolution | None = None
        if request.operation is MemoryMutationOperation.CREATE:
            if prepared.claim is None:
                raise MemoryMutationRejected("validated_claim_required")
            claim_resolution = self._processor.resolve(
                prepared.claim,
                MemoryProcessingContext(
                    event=context.event,
                    config_scope=context.config_scope,
                ),
            )
        mutation_id = str(uuid.uuid4())
        facts = tuple(fact for fact in (prepared.fact, prepared.merge_fact) if fact is not None)
        targets: tuple[MemoryFact | MemoryFactCreate, ...] = facts
        if prepared.claim is not None:
            targets = (*targets, prepared.claim.fact)
        replacement = None
        if request.operation in {
            MemoryMutationOperation.REASSIGN,
            MemoryMutationOperation.UPDATE_METADATA,
        }:
            replacement = self._version_replacement(prepared)
            targets = (*targets, replacement)
        copies: list[
            tuple[tuple[int, ...], MemoryFact | MemoryFactCreate, MemoryAuthority | None]
        ] = []
        if request.operation is MemoryMutationOperation.MERGE:
            source = self._required_fact(prepared)
            if prepared.merge_fact is None:
                raise MemoryMutationRejected("merge_fact_required")
            copies.append(((source.id,), prepared.merge_fact, None))
        elif request.operation is MemoryMutationOperation.CORRECT:
            source = self._required_fact(prepared)
            assert prepared.claim is not None
            copies.append(((source.id,), prepared.claim.fact, None))
        elif replacement is not None:
            source = self._required_fact(prepared)
            copies.append(
                (
                    (source.id,),
                    replacement,
                    replacement.authority
                    if request.operation is MemoryMutationOperation.REASSIGN
                    else None,
                )
            )
        evidence_preparation = await self._facts.prepare_write(
            tuple(fact.id for fact in facts), targets=targets, copies=tuple(copies)
        )

        async def apply(session: AsyncSession) -> MemoryMutationResult:  # noqa: C901, PLR0912
            duplicate = await self._receipts.find(
                idempotency_key=prepared.idempotency_key,
                session=session,
            )
            if duplicate is not None:
                return self._original_result(
                    duplicate,
                    claim_fingerprint=prepared.claim_fingerprint,
                    operation=request.operation,
                )
            if context.legacy_operation_id is not None:
                legacy = await self._receipts.find(
                    idempotency_key=_fingerprint({"operation_id": context.legacy_operation_id}),
                    session=session,
                )
                if (
                    legacy is not None
                    and legacy.decision_actor_type is MemoryDecisionActorType.PLUGIN
                    and legacy.decision_actor_id in {None, context.decision_actor_id}
                ):
                    return self._rejected(
                        request.operation, "memory_operation_legacy_identity_unknown"
                    )

            capture = current_result_capture.get()
            if capture is not None and not (capture.work_id and capture.effect_key):
                capture = None
            try:
                current_owners = (
                    self._facts.persisted_target_owners(prepared.fact)
                    if request.target is None and prepared.fact is not None
                    else await self._facts.requested_target_owners(prepared.target, session=session)
                )
                current_actor = (
                    context.actor_person_id or context.event.author_person_id
                    if context.event is not None
                    else None
                )
                if current_actor and not await session.scalar(
                    select(person_enabled_condition(current_actor))
                ):
                    raise MemoryMutationRejected("memory_resolution_snapshot_changed")
            except MemoryPartitionResolutionError:
                raise MemoryMutationRejected("memory_resolution_snapshot_changed") from None
            if (
                not await _same_target_owners(session, current_owners, prepared.target_owners)
                or current_actor != prepared.actor_person_id
                or not await self._mutation_sources_current(source_snapshot, session=session)
            ):
                raise MemoryMutationRejected("memory_resolution_snapshot_changed")
            current_context = replace(
                context,
                actor_is_superuser=await person_is_superuser(
                    session,
                    context.actor_person_id
                    or (context.event.author_person_id if context.event is not None else None),
                ),
            )
            self._authorize(
                request.operation,
                prepared.target,
                current_context,
                actor_owns_target=prepared.actor_owns_target,
            )
            await self._validate_fact_requirements(
                request,
                prepared.target,
                current_owners,
                prepared.fact,
                prepared.merge_fact,
                current_context,
                actor_person_id=current_actor,
                session=session,
            )
            current_prepared = replace(prepared, context=current_context)
            current_facts = {
                fact.id: fact
                for fact in await self._facts.repository.get_facts(
                    tuple(fact.id for fact in facts),
                    session=session,
                )
            }
            for snapshot in facts:
                current = current_facts.get(snapshot.id)
                if (
                    current is None
                    or fact_signature(current) != fact_signature(snapshot)
                    or (
                        self._facts.target_signature(
                            scope_type=current.scope_type,
                            visibility_type=current.visibility_type,
                            owners=self._facts.persisted_target_owners(current),
                        )
                        != self._facts.target_signature(
                            scope_type=snapshot.scope_type,
                            visibility_type=snapshot.visibility_type,
                            owners=self._facts.persisted_target_owners(snapshot),
                        )
                    )
                ):
                    raise MemoryMutationRejected("memory_resolution_snapshot_changed")
            reserved = await self._receipts.reserve(
                mutation_id=mutation_id,
                idempotency_key=prepared.idempotency_key,
                claim_fingerprint=prepared.claim_fingerprint,
                target_fingerprint=prepared.target_fingerprint,
                trigger_event_id=context.event.id if context.event else None,
                initiative_run_id=context.initiative_run_id,
                conversation_key=context.conversation_key,
                current_group_id=context.group_id,
                turn_origin=context.turn_origin,
                delegation_mode=context.delegation_mode,
                trigger_actor_user_id=context.trigger_actor_user_id,
                decision_actor_type=context.decision_actor_type,
                decision_actor_id=context.decision_actor_id,
                executed_by_bot_user_id=context.executed_by_bot_user_id,
                requested_operation=request.operation,
                created_at=datetime.now(UTC),
                session=session,
            )
            if capture is not None:
                control = current_work_control.get()
                if control is not None:
                    await control.repository._assert_lease(session, control.lease)
                await WorkRepository.bind_domain_receipt(
                    session,
                    capture.work_id,
                    capture.effect_key,
                    f"memory:{reserved.mutation_id}",
                )
            applied = await self._apply(
                current_prepared,
                session=session,
                claim_resolution=claim_resolution,
            )
            if applied.new_fact_id is not None and additional_evidence:
                await self._facts.append_evidence_bundle(
                    applied.new_fact_id,
                    additional_evidence,
                    confirmed_at=context.occurred_at,
                    session=session,
                )
            if applied.new_fact_id is not None and self_reflection_result is not None:
                run_id, result_kind, result_index = self_reflection_result
                session.add(
                    MemorySelfReflectionResultModel(
                        run_id=run_id,
                        fact_id=applied.new_fact_id,
                        result_kind=result_kind,
                        result_index=result_index,
                        created_at=datetime.now(UTC),
                    )
                )
            receipt = await self._receipts.finalize(
                reserved.id,
                applied_operation=applied.operation,
                old_fact_id=applied.old_fact_id,
                new_fact_id=applied.new_fact_id,
                outcome=applied.outcome,
                reason_code=applied.reason_code,
                session=session,
            )
            return MemoryMutationResult.from_receipt(receipt, deduplicated=False)

        return PreparedMemoryMutation(evidence_preparation, apply)

    async def _commit_prepared(
        self,
        prepared: _PreparedMutation,
        *,
        additional_evidence: tuple[MemoryEvidenceCreate, ...] = (),
        self_reflection_result: tuple[int, str, int] | None = None,
    ) -> MemoryMutationResult:
        request = prepared.request
        existing = await self._receipts.find(
            idempotency_key=prepared.idempotency_key,
        )
        if existing is not None:
            return self._original_result(
                existing,
                claim_fingerprint=prepared.claim_fingerprint,
                operation=request.operation,
            )
        plan = await self._prepare_commit(
            prepared,
            additional_evidence=additional_evidence,
            self_reflection_result=self_reflection_result,
        )
        try:
            async with self._facts.repository.write_session(plan.evidence) as writer:
                result = await plan.apply(writer)
        except BaseException as exc:
            # Unknown commit acknowledgements are resolved by the original receipt.
            # Cancellation still propagates after verification; never replay the work.
            try:
                duplicate = await self._receipts.find(
                    idempotency_key=prepared.idempotency_key,
                )
            except BaseException as verification_error:
                raise exc from verification_error
            if isinstance(exc, asyncio.CancelledError) or duplicate is None:
                raise
            return self._original_result(
                duplicate,
                claim_fingerprint=prepared.claim_fingerprint,
                operation=request.operation,
            )
        if not result.deduplicated:
            await self._schedule_embedding_after_commit(result.new_fact_id)
        return result

    async def _mutation_source_snapshot(  # noqa: C901, PLR0912
        self,
        event: EventRecord | None,
        evidence: tuple[MemoryEvidenceCreate, ...],
        *,
        session: AsyncSession,
    ) -> _MutationSourceProof:
        """Freeze the original source set before resolution; never rebase it on retry."""

        event_ids = {item.event_id for item in evidence if item.event_id is not None}
        if event is not None:
            event_ids.add(event.id)
        events: list[dict[str, Any]] = []
        receipts: list[dict[str, Any]] = []
        conversations: list[dict[str, Any]] = []
        origins: list[tuple[str | None, str | None, object]] = []
        receipt_ids = {item.tool_receipt_id for item in evidence if item.tool_receipt_id}
        for receipt_id in sorted(receipt_ids):
            receipt = await session.get(MemoryToolReceiptModel, receipt_id)
            if receipt is None:
                raise MemoryMutationRejected("memory_resolution_snapshot_changed")
            receipts.append(
                {column.key: getattr(receipt, column.key) for column in receipt.__table__.columns}
            )
            if receipt.trigger_event_id is not None:
                event_ids.add(receipt.trigger_event_id)
            else:
                try:
                    origin = await resolve_self_origin(
                        session,
                        initiative_run_id=receipt.initiative_run_id,
                        execution_id=receipt.execution_id,
                        require_live=False,
                        require_group_projection=False,
                    )
                except MemoryPartitionResolutionError:
                    raise MemoryMutationRejected("memory_resolution_snapshot_changed") from None
                if (
                    receipt.canonical_space_id != origin.space_id
                    or receipt.canonical_person_id != origin.person_id
                    or receipt.bot_user_id != origin.bot_user_id
                ):
                    raise MemoryMutationRejected("memory_resolution_snapshot_changed")
                origins.append((receipt.initiative_run_id, receipt.execution_id, origin))
        conversation_ids: set[str] = set()
        for event_id in sorted(event_ids):
            row = await session.scalar(
                select(ChatEventModel).where(ChatEventModel.id == event_id, keeper_event_clause())
            )
            if row is None:
                raise MemoryMutationRejected("memory_resolution_snapshot_changed")
            current = _event_record(row)
            current = replace(current, occurred_at=current.occurred_at.replace(tzinfo=UTC))
            if event is not None and event_id == event.id:
                if current != replace(event, occurred_at=stored_utc(event.occurred_at)):
                    raise MemoryMutationRejected("memory_resolution_snapshot_changed")
            events.append(
                {column.key: getattr(row, column.key) for column in row.__table__.columns}
            )
            if current.canonical_conversation_id:
                conversation_ids.add(current.canonical_conversation_id)
        for conversation_id in sorted(conversation_ids):
            scene = (
                await session.execute(
                    select(
                        CanonicalConversationModel.id,
                        CanonicalConversationModel.kind,
                        CanonicalConversationModel.person_id,
                        CanonicalConversationModel.space_id,
                        CanonicalConversationModel.generation,
                        CanonicalConversationModel.starts_after_event_id,
                        CanonicalConversationModel.last_generation_change_event_id,
                    ).where(CanonicalConversationModel.id == conversation_id)
                )
            ).one_or_none()
            if scene is None:
                raise MemoryMutationRejected("memory_resolution_snapshot_changed")
            conversations.append(dict(scene._mapping))
        return _MutationSourceProof(
            tuple(events), tuple(receipts), tuple(conversations), tuple(origins)
        )

    async def _mutation_sources_current(
        self, prepared: _MutationSourceProof, *, session: AsyncSession
    ) -> bool:
        """Compare original source values in SQL; body decoding was completed on the reader."""

        for model, values in (
            (ChatEventModel, prepared.events),
            (MemoryToolReceiptModel, prepared.receipts),
            (CanonicalConversationModel, prepared.conversations),
        ):
            for offset in range(0, len(values), 128):
                page = values[offset : offset + 128]
                matched = set(
                    await session.scalars(
                        select(model.id).where(
                            or_(
                                *(
                                    and_(
                                        *(
                                            getattr(model, key) == value
                                            for key, value in row.items()
                                        )
                                    )
                                    for row in page
                                )
                            )
                        )
                    )
                )
                if matched != {row["id"] for row in page}:
                    return False
        for initiative_id, execution_id, original in prepared.origins:
            try:
                current = await resolve_self_origin(
                    session,
                    initiative_run_id=initiative_id,
                    execution_id=execution_id,
                    require_live=False,
                    require_group_projection=False,
                )
            except MemoryPartitionResolutionError:
                return False
            if current != original:
                return False
        return True

    @staticmethod
    def _trusted_self_reflection(context: MemoryMutationContext) -> bool:
        return bool(
            context.turn_origin == "memory_self_reflection"
            and context.decision_actor_type is MemoryDecisionActorType.REFLECTION
            and context.decision_actor_id == "yuki_self_reflection"
        )

    async def _evidence_matches_conversation(  # noqa: C901
        self,
        evidence: tuple[MemoryEvidenceCreate, ...],
        anchor: EventRecord,
    ) -> bool:
        for item in evidence:
            if (
                item.authority is not MemoryAuthority.AGENT_REFLECTION
                or item.relation is not MemoryEvidenceRelation.AGENT_REFLECTION
            ):
                return False
            if item.event_id is None:
                continue
            event = await self._ledger.get_event(item.event_id)
            if event is None:
                return False
            if event.scope_type is not anchor.scope_type:
                return False
            event_conversation_id = (event.canonical_conversation_id or "").strip()
            anchor_conversation_id = (anchor.canonical_conversation_id or "").strip()
            if event_conversation_id or anchor_conversation_id:
                if (
                    not event_conversation_id
                    or not anchor_conversation_id
                    or event_conversation_id != anchor_conversation_id
                ):
                    return False
                continue
            if event.bot_user_id != anchor.bot_user_id:
                return False
            if anchor.scope_type is ScopeType.GROUP:
                if event.group_id != anchor.group_id:
                    return False
            elif event.private_peer_user_id != anchor.private_peer_user_id:
                return False
        return True

    async def mutate_validated_claim(  # noqa: C901
        self,
        claim: ValidatedMemoryClaim,
        processing_context: MemoryProcessingContext,
        *,
        conversation_key: str,
        job: MemoryJob,
    ) -> MemoryMutationResult:
        """Commit one Worker claim through the same receipt and transaction boundary."""

        event = processing_context.event
        operation = self._claim_requested_operation(claim.operation)
        if (
            event is None
            or event.direction != "inbound"
            or not event.author_is_human()
            or not await self._validated_claim_matches_event(claim, event)
        ):
            return self._rejected(operation, "untrusted_trigger_event")
        if job.event_id != event.id:
            raise ValueError("memory job claim does not own the source event")
        try:
            async with self._facts.repository.database.read_session() as identity_session:
                target_owners = await self._facts.requested_target_owners(
                    claim.fact,
                    session=identity_session,
                )
                actor_person_id = event.author_person_id
                if actor_person_id and not await identity_session.scalar(
                    select(person_enabled_condition(actor_person_id))
                ):
                    raise MemoryMutationRejected("memory_resolution_snapshot_changed")
                source_snapshot = await self._mutation_source_snapshot(
                    event, (claim.evidence,), session=identity_session
                )
        except MemoryPartitionResolutionError:
            return self._rejected(operation, "canonical_identity_unavailable")
        target_payload = _canonical_target_payload(
            claim.fact.scope_type,
            claim.fact.visibility_type,
            target_owners,
        )
        common = {
            "event_id": event.id,
            "target": target_payload,
            "memory_key": normalize_memory_text(claim.fact.memory_key),
            "content": normalize_memory_text(
                claim.fact.content,
            ).casefold(),
        }
        claim_fingerprint = _fingerprint(
            {
                **common,
                "claim": claim.fact.model_dump(
                    mode="json", exclude={"title"} if claim.fact.title is None else None
                ),
                "evidence": claim.evidence.model_dump(mode="json"),
            }
        )
        idempotency_key = _fingerprint({"automatic_claim": claim_fingerprint})
        target_fingerprint = _fingerprint(target_payload)
        existing = await self._receipts.find(
            idempotency_key=idempotency_key,
        )
        if existing is not None:
            return MemoryMutationResult.from_receipt(
                existing,
                deduplicated=True,
                requested_operation=operation,
            )
        claim_resolution = self._processor.resolve(claim, processing_context)
        mutation_id = str(uuid.uuid4())
        evidence_preparation = await self._facts.prepare_write((), targets=(claim.fact,))

        async def apply(session: AsyncSession) -> MemoryMutationResult:
            duplicate = await self._receipts.find(
                idempotency_key=idempotency_key,
                session=session,
            )
            if duplicate is not None:
                return MemoryMutationResult.from_receipt(
                    duplicate,
                    deduplicated=True,
                    requested_operation=operation,
                )
            try:
                current_owners = await self._facts.requested_target_owners(
                    claim.fact, session=session
                )
                current_actor = event.author_person_id
                if current_actor and not await session.scalar(
                    select(person_enabled_condition(current_actor))
                ):
                    raise MemoryMutationRejected("memory_resolution_snapshot_changed")
            except MemoryPartitionResolutionError:
                raise MemoryMutationRejected("memory_resolution_snapshot_changed") from None
            if (
                not await _same_target_owners(session, current_owners, target_owners)
                or current_actor != actor_person_id
                or not await self._mutation_sources_current(source_snapshot, session=session)
            ):
                raise MemoryMutationRejected("memory_resolution_snapshot_changed")
            if not await self._validated_claim_matches_event(claim, event, session=session):
                raise MemoryMutationRejected("memory_resolution_snapshot_changed")
            await fence_memory_job_claim(session, job)
            reserved = await self._receipts.reserve(
                mutation_id=mutation_id,
                idempotency_key=idempotency_key,
                claim_fingerprint=claim_fingerprint,
                target_fingerprint=target_fingerprint,
                trigger_event_id=event.id,
                conversation_key=conversation_key,
                current_group_id=event.group_id,
                turn_origin=event.origin,
                delegation_mode="automatic_extraction",
                trigger_actor_user_id=event.sender_user_id,
                decision_actor_type=MemoryDecisionActorType.WORKER,
                decision_actor_id="memory_worker",
                executed_by_bot_user_id=event.bot_user_id,
                requested_operation=operation,
                created_at=datetime.now(UTC),
                session=session,
            )
            processed = await self._processor.apply_resolution(
                claim_resolution,
                session=session,
            )
            applied = self._claim_applied(
                action=processed.action,
                fact_id=processed.fact_id,
                reason_code=processed.reason_code,
            )
            receipt = await self._receipts.finalize(
                reserved.id,
                applied_operation=applied.operation,
                old_fact_id=applied.old_fact_id,
                new_fact_id=applied.new_fact_id,
                outcome=applied.outcome,
                reason_code=applied.reason_code,
                session=session,
            )
            return MemoryMutationResult.from_receipt(receipt, deduplicated=False)

        try:
            async with self._facts.repository.write_session(evidence_preparation) as writer:
                result = await apply(writer)
        except BaseException as exc:
            # Unknown commit acknowledgements are resolved by the original receipt.
            # Cancellation still propagates after verification; never replay the work.
            try:
                duplicate = await self._receipts.find(
                    idempotency_key=idempotency_key,
                )
            except BaseException as verification_error:
                raise exc from verification_error
            if isinstance(exc, asyncio.CancelledError) or duplicate is None:
                raise
            return MemoryMutationResult.from_receipt(
                duplicate,
                deduplicated=True,
                requested_operation=operation,
            )
        if not result.deduplicated:
            await self._schedule_embedding_after_commit(result.new_fact_id)
        return result

    async def _prepare(  # noqa: C901, PLR0912
        self,
        request: MemoryMutationRequest,
        context: MemoryMutationContext,
        *,
        target_override: ResolvedSubject | None = None,
    ) -> _PreparedMutation:
        request_fingerprint = _request_fingerprint(request, context)
        event = context.event
        if event is None:
            return await self._prepare_self_origin(request, context, target_override)
        if context.initiative_run_id is not None:
            raise MemoryMutationRejected("ambiguous_mutation_source")
        trusted_self_reflection = (
            context.turn_origin == "memory_self_reflection"
            and context.decision_actor_type is MemoryDecisionActorType.REFLECTION
            and context.decision_actor_id == "yuki_self_reflection"
            and event.direction in {"inbound", "outbound"}
            and (
                (event.direction == "inbound" and event.author_is_human())
                or (event.direction == "outbound" and event.author_is_yuki())
            )
        )
        if (
            (not trusted_self_reflection and event.direction != "inbound")
            or event.sender_user_id != context.trigger_actor_user_id
            or event.bot_user_id != context.executed_by_bot_user_id
            or (not trusted_self_reflection and not event.author_is_human())
        ):
            raise MemoryMutationRejected("untrusted_trigger_event")
        if tuple(dict.fromkeys(request.evidence_refs)) != ("current_event",):
            raise MemoryMutationRejected("unsupported_evidence_reference")
        fact = await self._load_fact(request.fact_id)
        merge_fact = await self._load_fact(request.merge_fact_id)
        if request.target is None:
            if fact is None:
                raise MemoryMutationRejected("target_required")
            if request.operation is MemoryMutationOperation.REASSIGN:
                raise MemoryMutationRejected("reassign_target_required")
            subject_ref = "existing_fact"
            target = target_override or self._target_from_fact(fact)
        else:
            subject_context = await self._subject_context.build(event)
            subject_ref = self._normalize_subject_ref(request.target.subject_ref, subject_context)
            resolved_target = target_override or self._subjects.resolve(
                event,
                subject_ref=subject_ref,
                scope_type=request.target.scope_type,
                context=subject_context,
            )
            if resolved_target is None:
                raise MemoryMutationRejected("target_not_available_in_current_event")
            target = resolved_target
            if request.target.scope_type is not target.scope_type:
                raise MemoryMutationRejected("target_scope_mismatch")
        request = self._normalize_visibility_hint(request, target)
        target = self._resolve_visibility(request, target, event, fact=fact)
        target = await self._subject_context.resolve_target(event, target)
        try:
            async with self._facts.repository.database.read_session() as identity_session:
                target_owners = (
                    self._facts.persisted_target_owners(fact)
                    if request.target is None and fact is not None
                    else await self._facts.requested_target_owners(
                        target,
                        session=identity_session,
                    )
                )
                actor_person_id = context.actor_person_id or event.author_person_id
                if actor_person_id and not await identity_session.scalar(
                    select(person_enabled_condition(actor_person_id))
                ):
                    raise MemoryMutationRejected("memory_resolution_snapshot_changed")
                actor_owns_target = bool(
                    actor_person_id
                    and target_owners.subject_person_id
                    and await same_person_id(
                        identity_session, actor_person_id, target_owners.subject_person_id
                    )
                )
                context = replace(
                    context,
                    actor_is_superuser=await person_is_superuser(
                        identity_session, context.actor_person_id or event.author_person_id
                    ),
                )
        except MemoryPartitionResolutionError as exc:
            raise MemoryMutationRejected("canonical_identity_unavailable") from exc

        self._authorize(
            request.operation,
            target,
            context,
            actor_owns_target=actor_owns_target,
        )
        if request.operation is MemoryMutationOperation.REASSIGN and request.selector is not None:
            raise MemoryMutationRejected("selector_not_supported_for_reassign")
        if request.operation is not MemoryMutationOperation.CREATE and fact is None:
            if request.selector is None:
                raise MemoryMutationRejected("memory_selector_required")
            fact = await self._locate_fact(
                target,
                request.selector,
                statuses=self._locator_statuses(request.operation, merge_target=False),
            )
            request = request.model_copy(update={"fact_id": fact.id, "selector": None})
        if request.operation is MemoryMutationOperation.MERGE and merge_fact is None:
            if request.merge_selector is None:
                raise MemoryMutationRejected("merge_selector_required")
            merge_fact = await self._locate_fact(
                target,
                request.merge_selector,
                statuses=self._locator_statuses(request.operation, merge_target=True),
            )
            request = request.model_copy(
                update={"merge_fact_id": merge_fact.id, "merge_selector": None}
            )
        self._validate_self_request(request, target, event, fact=fact, merge_fact=merge_fact)
        await self._validate_fact_requirements(
            request,
            target,
            target_owners,
            fact,
            merge_fact,
            context,
            actor_person_id=actor_person_id,
        )
        if trusted_self_reflection and context.evidence_tool_receipt_id is not None:
            quote = normalize_memory_text(request.evidence_quote or "")
        elif trusted_self_reflection:
            quote = self._self_reflection_evidence_quote(
                request, event, self_name=self._settings.character_identity.display_name
            )
        else:
            quote = self._evidence_quote(
                request, event, self_name=self._settings.character_identity.display_name
            )
        if not quote:
            raise MemoryMutationRejected("memory_evidence_quote_required")
        authority, source_type = self._provenance(
            target,
            context,
            request,
            actor_owns_target=actor_owns_target,
        )
        evidence = MemoryEvidenceCreate(
            event_id=(None if context.evidence_tool_receipt_id is not None else event.id),
            tool_receipt_id=context.evidence_tool_receipt_id,
            source_speaker_user_id=(
                event.bot_user_id
                if context.evidence_tool_receipt_id is not None
                else event.sender_user_id
            ),
            relation=self._evidence_relation(request.operation, authority, source_type),
            confidence=request.confidence,
            authority=authority,
            excerpt=quote,
        )
        claim = self._validated_claim(
            request,
            context,
            subject_ref=subject_ref,
            fact=fact,
            source_type=source_type,
            evidence=evidence,
            target_override=target if target_override is not None else None,
            resolved_target=target,
            actor_owns_target=actor_owns_target,
        )
        content = normalize_memory_text(
            request.new_content or (fact.content if fact is not None else ""),
        )
        key = normalize_memory_text(
            request.memory_key or (fact.memory_key if fact is not None else ""),
        )
        target_payload = _canonical_target_payload(
            target.scope_type,
            target.visibility_type,
            target_owners,
        )
        target_fingerprint = _fingerprint(target_payload)
        common = {
            "event_id": event.id,
            "target": target_payload,
            "memory_key": key,
            "content": content.casefold(),
        }
        if context.decision_actor_type in {
            MemoryDecisionActorType.REFLECTION,
            MemoryDecisionActorType.SYSTEM,
        }:
            common["decision_namespace"] = context.delegation_mode
        claim_fingerprint = request_fingerprint
        idempotency_key = (
            _fingerprint({"operation_id": context.operation_id})
            if context.operation_id is not None
            else _fingerprint({**common, "request": _request_payload(request)})
        )
        return _PreparedMutation(
            request=request,
            context=context,
            subject_ref=subject_ref,
            target=target,
            target_owners=target_owners,
            actor_person_id=actor_person_id,
            actor_owns_target=actor_owns_target,
            fact=fact,
            merge_fact=merge_fact,
            evidence=evidence,
            claim=claim,
            idempotency_key=idempotency_key,
            claim_fingerprint=claim_fingerprint,
            target_fingerprint=target_fingerprint,
        )

    async def _apply(  # noqa: C901, PLR0912
        self,
        prepared: _PreparedMutation,
        *,
        session: AsyncSession,
        claim_resolution: MemoryClaimResolution | None = None,
    ) -> _AppliedMutation:
        operation = prepared.request.operation
        if operation is MemoryMutationOperation.CORRECT:
            fact = self._required_fact(prepared)
            claim = prepared.claim
            if claim is None:
                raise MemoryMutationRejected("validated_claim_required")
            updated = await self._facts.version_fact(
                fact.id,
                replacement=claim.fact,
                evidence=prepared.evidence,
                actor_user_id=prepared.context.trigger_actor_user_id,
                reason_code="explicit_correction",
                copy_existing_evidence=True,
                confirmed_at=prepared.context.occurred_at,
                session=session,
            )
            return self._claim_result(
                prepared,
                MemoryResolutionAction.SUPERSEDE,
                updated.id if updated else None,
                "explicit_correction",
            )
        if operation is MemoryMutationOperation.CREATE:
            claim = prepared.claim
            if claim is None:
                raise MemoryMutationRejected("validated_claim_required")
            if claim_resolution is None:
                raise MemoryMutationRejected("claim_resolution_required")
            processed = await self._processor.apply_resolution(
                claim_resolution,
                session=session,
            )
            return self._claim_result(
                prepared, processed.action, processed.fact_id, processed.reason_code
            )
        if operation is MemoryMutationOperation.CONTEST and prepared.request.new_content:
            claim = prepared.claim
            fact = self._required_fact(prepared)
            if claim is None:
                raise MemoryMutationRejected("contest_fact_required")
            result = await self._facts.apply_claim(
                claim,
                candidates=(fact,),
                plan=MemoryResolutionPlan(
                    action=MemoryResolutionAction.CONTEST,
                    existing_fact_id=fact.id,
                    new_fact_status=MemoryStatus.CONTESTED,
                    new_conflict_state=MemoryConflictState.CONTESTED,
                    relation_types=(MemoryFactRelationType.CONTRADICTS,),
                    reason_code="agent_requested_contest",
                ),
                session=session,
            )
            return _AppliedMutation(
                MemoryMutationAppliedOperation.CONTEST,
                MemoryMutationOutcome.COMMITTED_AS_CONTESTED,
                fact.id,
                result.id if result is not None else None,
                "agent_requested_contest",
            )
        if operation is MemoryMutationOperation.CONTEST:
            fact = self._required_fact(prepared)
            changed = await self._facts.contest_fact(
                fact.id,
                reason_code="agent_requested_contest",
                actor_user_id=prepared.context.trigger_actor_user_id,
                evidence=prepared.evidence,
                session=session,
            )
            return self._direct_result(
                operation=MemoryMutationAppliedOperation.CONTEST,
                changed=changed,
                old_fact_id=fact.id,
                new_fact_id=fact.id,
                reason_code="agent_requested_contest",
                contested=True,
            )
        if operation is MemoryMutationOperation.INVALIDATE:
            fact = self._required_fact(prepared)
            invalidation_reason = self._invalidation_reason(prepared)
            changed = await self._facts.invalidate_fact(
                fact.id,
                reason=invalidation_reason,
                actor_user_id=prepared.context.trigger_actor_user_id,
                evidence=prepared.evidence,
                session=session,
            )
            return self._direct_result(
                operation=MemoryMutationAppliedOperation.INVALIDATE,
                changed=changed,
                old_fact_id=fact.id,
                new_fact_id=None,
                reason_code=invalidation_reason.value,
            )
        if operation is MemoryMutationOperation.RESTORE:
            fact = self._required_fact(prepared)
            restored = await self._facts.restore_fact(
                fact.id,
                actor_user_id=prepared.context.trigger_actor_user_id,
                evidence=prepared.evidence,
                confirmed_at=prepared.context.occurred_at,
                session=session,
            )
            return self._direct_result(
                operation=MemoryMutationAppliedOperation.RESTORE,
                changed=restored is not None,
                old_fact_id=fact.id,
                new_fact_id=restored.id if restored is not None else None,
                reason_code="explicit_restore",
            )
        if operation is MemoryMutationOperation.MERGE:
            fact = self._required_fact(prepared)
            merge_fact = prepared.merge_fact
            if merge_fact is None:
                raise MemoryMutationRejected("merge_fact_required")
            merged = await self._facts.merge_facts(
                fact.id,
                merge_fact.id,
                actor_user_id=prepared.context.trigger_actor_user_id,
                evidence=prepared.evidence,
                confirmed_at=prepared.context.occurred_at,
                session=session,
            )
            return self._direct_result(
                operation=MemoryMutationAppliedOperation.MERGE,
                changed=merged is not None,
                old_fact_id=fact.id,
                new_fact_id=merged.id if merged is not None else None,
                reason_code="merged",
            )
        if operation in {
            MemoryMutationOperation.REASSIGN,
            MemoryMutationOperation.UPDATE_METADATA,
        }:
            return await self._version(prepared, session=session)
        raise MemoryMutationRejected("unsupported_operation")

    def _version_replacement(self, prepared: _PreparedMutation) -> MemoryFactCreate:
        fact = self._required_fact(prepared)
        request = prepared.request
        reassign = request.operation is MemoryMutationOperation.REASSIGN
        target = prepared.target if reassign else self._target_from_fact(fact)
        authority, source_type = self._provenance(
            target,
            prepared.context,
            request,
            actor_owns_target=prepared.actor_owns_target,
        )
        temporal = None
        if request.valid_from is not None or request.valid_until is not None:
            temporal = self._temporal.resolve(
                mode=(
                    MemoryTemporalMode.TEMPORARY
                    if request.valid_until is not None
                    else MemoryTemporalMode.PERSISTENT
                ),
                valid_from=request.valid_from,
                valid_until=request.valid_until,
                occurred_at=prepared.context.occurred_at,
                timezone_name=self._settings.default_timezone,
            )
        replacement = MemoryFactCreate(
            scope_type=target.scope_type,
            subject_user_id=target.subject_user_id,
            group_id=target.group_id,
            visibility_type=target.visibility_type,
            visibility_user_id=target.visibility_user_id,
            visibility_group_id=target.visibility_group_id,
            canonical_subject_person_id=target.canonical_subject_person_id,
            canonical_subject_space_id=target.canonical_subject_space_id,
            canonical_visibility_person_id=target.canonical_visibility_person_id,
            canonical_visibility_space_id=target.canonical_visibility_space_id,
            kind=request.kind or fact.kind,
            memory_key=normalize_memory_text(
                request.memory_key or fact.memory_key,
            ),
            category=normalize_memory_text(request.category or fact.category),
            content=normalize_memory_text(
                request.new_content or fact.content,
            ),
            title=request.title or fact.title,
            importance=request.importance or fact.importance,
            confidence=request.confidence,
            source_type=source_type,
            authority=authority,
            valid_from=temporal.valid_from if temporal is not None else fact.valid_from,
            valid_until=temporal.valid_until if temporal is not None else fact.valid_until,
            validation_version=fact.validation_version,
            last_audited_at=(
                datetime.now(UTC) if request.review_state is not None else fact.last_audited_at
            ),
            review_state=request.review_state or fact.review_state,
        )
        return replacement

    async def _version(
        self,
        prepared: _PreparedMutation,
        *,
        session: AsyncSession,
    ) -> _AppliedMutation:
        fact = self._required_fact(prepared)
        reassign = prepared.request.operation is MemoryMutationOperation.REASSIGN
        replacement = self._version_replacement(prepared)
        authority = replacement.authority
        versioned = await self._facts.version_fact(
            fact.id,
            replacement=replacement,
            evidence=prepared.evidence,
            actor_user_id=prepared.context.trigger_actor_user_id,
            reason_code="memory_reassigned" if reassign else "metadata_updated",
            copy_existing_evidence=True,
            copied_evidence_authority=authority if reassign else None,
            confirmed_at=prepared.context.occurred_at,
            session=session,
        )
        operation = (
            MemoryMutationAppliedOperation.REASSIGN
            if reassign
            else MemoryMutationAppliedOperation.UPDATE_METADATA
        )
        return self._direct_result(
            operation=operation,
            changed=versioned is not None,
            old_fact_id=fact.id,
            new_fact_id=versioned.id if versioned is not None else None,
            reason_code="memory_reassigned" if reassign else "metadata_updated",
        )

    def _validated_claim(
        self,
        request: MemoryMutationRequest,
        context: MemoryMutationContext,
        *,
        subject_ref: str,
        fact: MemoryFact | None,
        source_type: MemorySourceType,
        evidence: MemoryEvidenceCreate,
        target_override: ResolvedSubject | None,
        resolved_target: ResolvedSubject,
        actor_owns_target: bool,
    ) -> ValidatedMemoryClaim | None:
        if request.operation not in {
            MemoryMutationOperation.CREATE,
            MemoryMutationOperation.CORRECT,
            MemoryMutationOperation.CONTEST,
        }:
            return None
        if request.operation is MemoryMutationOperation.CONTEST and request.new_content is None:
            return None
        content = normalize_memory_text(request.new_content or "")
        key = normalize_memory_text(
            request.memory_key or (fact.memory_key if fact is not None else ""),
        )
        category = normalize_memory_text(
            request.category or (fact.category if fact is not None else ""),
        )
        if not content or not key or not category:
            raise MemoryMutationRejected("memory_content_key_and_category_required")
        try:
            temporal = self._temporal.resolve(
                mode=MemoryTemporalMode.TEMPORARY
                if request.valid_until is not None
                else MemoryTemporalMode.PERSISTENT,
                valid_from=request.valid_from,
                valid_until=request.valid_until,
                occurred_at=context.occurred_at,
                timezone_name=self._settings.default_timezone,
            )
        except ValueError as exc:
            raise MemoryMutationRejected("invalid_memory_temporal_range") from exc
        return ValidatedMemoryClaim(
            operation=MemoryClaimOperation.ASSERT
            if request.operation is MemoryMutationOperation.CREATE
            else MemoryClaimOperation.CORRECT,
            fact=MemoryFactCreate(
                scope_type=resolved_target.scope_type,
                subject_user_id=resolved_target.subject_user_id,
                group_id=resolved_target.group_id,
                visibility_type=resolved_target.visibility_type,
                visibility_user_id=resolved_target.visibility_user_id,
                visibility_group_id=resolved_target.visibility_group_id,
                canonical_subject_person_id=resolved_target.canonical_subject_person_id,
                canonical_subject_space_id=resolved_target.canonical_subject_space_id,
                canonical_visibility_person_id=resolved_target.canonical_visibility_person_id,
                canonical_visibility_space_id=resolved_target.canonical_visibility_space_id,
                kind=request.kind or (fact.kind if fact else MemoryKind.FACT),
                memory_key=key,
                category=category,
                content=content,
                title=request.title or (fact.title if fact else None),
                importance=request.importance or (fact.importance if fact else 3),
                confidence=request.confidence,
                source_type=source_type,
                authority=evidence.authority,
                valid_from=temporal.valid_from,
                valid_until=temporal.valid_until,
                last_audited_at=datetime.now(UTC) if request.review_state is not None else None,
                review_state=request.review_state or MemoryReviewState.VERIFIED,
            ),
            evidence=evidence,
            subject_is_speaker=actor_owns_target,
            occurred_at=context.occurred_at,
        )

    async def _load_fact(self, fact_id: int | None) -> MemoryFact | None:
        if fact_id is None:
            return None
        fact = await self._facts.get_fact(fact_id)
        if fact is None:
            raise MemoryMutationRejected("memory_fact_not_found")
        return fact

    async def _locate_fact(
        self,
        target: ResolvedSubject,
        selector: MemoryMutationSelector,
        *,
        statuses: tuple[MemoryStatus, ...],
    ) -> MemoryFact:
        memory_key = (
            normalize_memory_text(selector.memory_key) if selector.memory_key is not None else None
        )
        normalized_content = (
            normalize_memory_text(selector.old_content)
            if selector.old_content is not None
            else None
        )
        category = (
            normalize_memory_text(selector.category) if selector.category is not None else None
        )
        if memory_key == "":
            memory_key = None
        if normalized_content == "":
            normalized_content = None
        if memory_key is None and normalized_content is None:
            raise MemoryMutationRejected("invalid_memory_selector")
        rows = await self._facts.repository.list_mutation_locator_candidates(
            MemoryFactQuery(
                scope_type=target.scope_type,
                subject_user_id=target.subject_user_id,
                group_id=target.group_id,
                visibility_type=target.visibility_type,
                visibility_user_id=target.visibility_user_id,
                visibility_group_id=target.visibility_group_id,
                canonical_subject_person_id=target.canonical_subject_person_id,
                canonical_subject_space_id=target.canonical_subject_space_id,
                canonical_visibility_person_id=target.canonical_visibility_person_id,
                canonical_visibility_space_id=target.canonical_visibility_space_id,
            ),
            memory_key=memory_key,
            normalized_content=normalized_content,
            category=category,
            statuses=statuses,
            limit=4,
        )
        exact = tuple(
            fact
            for fact in rows
            if (memory_key is None or fact.memory_key == memory_key)
            and (normalized_content is None or fact.normalized_content == normalized_content)
            and (category is None or fact.category == category)
        )
        if len(exact) == 1:
            return exact[0]
        candidates = tuple(
            MemoryMutationCandidate(
                fact_id=fact.id,
                memory_key=fact.memory_key,
                category=fact.category,
                kind=fact.kind,
                content=fact.content,
                status=fact.status,
            )
            for fact in rows[:3]
        )
        if candidates:
            raise MemoryMutationRejected(
                "memory_candidate_ambiguous",
                candidates=candidates,
            )
        raise MemoryMutationRejected("memory_candidate_not_found")

    @staticmethod
    def _locator_statuses(
        operation: MemoryMutationOperation,
        *,
        merge_target: bool,
    ) -> tuple[MemoryStatus, ...]:
        if operation is MemoryMutationOperation.RESTORE:
            return (MemoryStatus.INVALIDATED,)
        if operation is MemoryMutationOperation.MERGE and merge_target:
            return (MemoryStatus.ACTIVE,)
        return (MemoryStatus.ACTIVE, MemoryStatus.CONTESTED)

    def _resolve_visibility(  # noqa: C901
        self,
        request: MemoryMutationRequest,
        target: ResolvedSubject,
        event: EventRecord | None,
        *,
        fact: MemoryFact | None,
    ) -> ResolvedSubject:
        if target.scope_type is not MemoryScopeType.SELF:
            return target
        if not self._settings.self_memory_enabled:
            raise MemoryMutationRejected("self_memory_disabled")
        if request.target is None:
            if fact is None or fact.scope_type is not MemoryScopeType.SELF:
                raise MemoryMutationRejected("self_memory_requires_self_subject_ref")
        elif request.target.subject_ref.strip().casefold() != "self":
            raise MemoryMutationRejected("self_memory_requires_self_subject_ref")
        if (
            request.visibility is None
            and fact is not None
            and fact.scope_type is MemoryScopeType.SELF
        ):
            return self._target_from_fact(fact)
        mode = request.visibility or SelfMemoryVisibilityMode.CURRENT_SCOPE
        if mode is SelfMemoryVisibilityMode.GLOBAL:
            return ResolvedSubject(
                MemoryScopeType.SELF,
                None,
                None,
                SelfMemoryVisibility.GLOBAL,
            )
        if target.visibility_type is not None:
            return target
        if event is None:
            raise MemoryMutationRejected("initiative_memory_scope_required")
        if event.scope_type is ScopeType.PRIVATE or event.group_id is None:
            return ResolvedSubject(
                MemoryScopeType.SELF,
                None,
                None,
                SelfMemoryVisibility.PRIVATE,
                event.sender_user_id,
                None,
            )
        return ResolvedSubject(
            MemoryScopeType.SELF,
            None,
            None,
            SelfMemoryVisibility.GROUP,
            None,
            event.group_id,
        )

    def _normalize_visibility_hint(
        self,
        request: MemoryMutationRequest,
        target: ResolvedSubject,
    ) -> MemoryMutationRequest:
        """Discard a SELF-only hint once the authoritative target is non-SELF."""

        if target.scope_type is MemoryScopeType.SELF or request.visibility is None:
            return request
        return request.model_copy(update={"visibility": None})

    @staticmethod
    def _validate_self_request(
        request: MemoryMutationRequest,
        target: ResolvedSubject,
        event: EventRecord | None,
        *,
        fact: MemoryFact | None,
        merge_fact: MemoryFact | None,
    ) -> None:
        if target.scope_type is not MemoryScopeType.SELF:
            return
        if target.visibility_type is SelfMemoryVisibility.GLOBAL and event is not None:
            category = normalize_memory_text(
                request.category or (fact.category if fact else "")
            ).casefold()
            if event.scope_type is ScopeType.PRIVATE and category not in {
                "self_preference",
                "self_reflection",
                "self_principle",
            }:
                raise MemoryMutationRejected("private_self_fact_cannot_be_global")

    async def _validate_fact_requirements(  # noqa: C901, PLR0912
        self,
        request: MemoryMutationRequest,
        target: ResolvedSubject,
        target_owners: MemoryFactCanonicalOwners,
        fact: MemoryFact | None,
        merge_fact: MemoryFact | None,
        context: MemoryMutationContext,
        *,
        actor_person_id: str | None,
        session: AsyncSession | None = None,
    ) -> None:
        if request.review_state is not None and context.decision_actor_type not in {
            MemoryDecisionActorType.SYSTEM,
            MemoryDecisionActorType.REFLECTION,
        }:
            raise MemoryMutationRejected("review_state_requires_internal_auditor")
        if request.review_state is not None and request.operation not in {
            MemoryMutationOperation.UPDATE_METADATA,
            MemoryMutationOperation.CORRECT,
        }:
            raise MemoryMutationRejected("review_state_requires_metadata_update")
        if request.operation is MemoryMutationOperation.CREATE:
            if fact is not None or merge_fact is not None:
                raise MemoryMutationRejected("create_does_not_accept_fact_id")
            return
        if fact is None:
            raise MemoryMutationRejected("fact_id_required")
        if (
            request.expected_fact_state is not None
            and fact.status is not request.expected_fact_state
        ):
            raise MemoryMutationRejected("expected_fact_state_mismatch")
        if (
            request.operation is not MemoryMutationOperation.REASSIGN
            and not await self._facts.same_targets((fact, target), session=session)
        ):
            raise MemoryMutationRejected("fact_target_mismatch")
        if request.operation is MemoryMutationOperation.REASSIGN:
            if (
                context.group_id is None
                or fact.scope_type is not MemoryScopeType.PERSON_GROUP
                or fact.canonical_subject_space_id != target_owners.subject_space_id
                or target.scope_type is not MemoryScopeType.PERSON_GROUP
                or target_owners.subject_space_id is None
            ):
                raise MemoryMutationRejected("reassign_must_remain_in_current_group")
            if (
                not context.actor_is_superuser
                and not await self._facts.person_owns_fact(
                    fact, actor_person_id=actor_person_id, session=session
                )
                and fact.authority in {MemoryAuthority.EXPLICIT, MemoryAuthority.SELF_REPORT}
            ):
                raise MemoryMutationRejected("third_party_cannot_reassign_subject_owned_fact")
        if request.operation is MemoryMutationOperation.MERGE:
            if merge_fact is None:
                raise MemoryMutationRejected("merge_fact_required")
            if not await self._facts.same_targets((merge_fact, target), session=session):
                raise MemoryMutationRejected("merge_target_mismatch")
        elif merge_fact is not None:
            raise MemoryMutationRejected("merge_fact_id_only_valid_for_merge")

    @staticmethod
    def _authorize(
        operation: MemoryMutationOperation,
        target: ResolvedSubject,
        context: MemoryMutationContext,
        *,
        actor_owns_target: bool,
    ) -> None:
        if context.actor_is_superuser or context.decision_actor_type in {
            MemoryDecisionActorType.REFLECTION,
            MemoryDecisionActorType.SYSTEM,
        }:
            return
        if target.scope_type is MemoryScopeType.SELF:
            if context.decision_actor_type is not MemoryDecisionActorType.AGENT:
                raise MemoryMutationRejected("self_memory_requires_agent_judgment")
            allowed = {
                MemoryMutationOperation.CREATE,
                MemoryMutationOperation.CORRECT,
                MemoryMutationOperation.INVALIDATE,
                MemoryMutationOperation.RESTORE,
                MemoryMutationOperation.CONTEST,
                MemoryMutationOperation.MERGE,
            }
            if operation not in allowed:
                raise MemoryMutationRejected("operation_not_allowed_for_self_memory")
            return
        if actor_owns_target:
            allowed = {
                MemoryMutationOperation.CREATE,
                MemoryMutationOperation.CORRECT,
                MemoryMutationOperation.INVALIDATE,
                MemoryMutationOperation.RESTORE,
                MemoryMutationOperation.CONTEST,
                MemoryMutationOperation.MERGE,
                MemoryMutationOperation.UPDATE_METADATA,
            }
        elif target.scope_type is MemoryScopeType.GROUP:
            allowed = {
                MemoryMutationOperation.CREATE,
                MemoryMutationOperation.CORRECT,
                MemoryMutationOperation.INVALIDATE,
                MemoryMutationOperation.CONTEST,
                MemoryMutationOperation.MERGE,
                MemoryMutationOperation.UPDATE_METADATA,
            }
        else:
            allowed = {
                MemoryMutationOperation.CREATE,
                MemoryMutationOperation.CORRECT,
                MemoryMutationOperation.CONTEST,
                MemoryMutationOperation.MERGE,
                MemoryMutationOperation.REASSIGN,
            }
        if operation not in allowed:
            raise MemoryMutationRejected("operation_not_allowed_for_target")

    @staticmethod
    def _normalize_subject_ref(subject_ref: str, subject_context: SubjectResolutionContext) -> str:
        normalized = subject_ref.strip().casefold()
        aliases = {
            "current_speaker": "speaker",
            "current_group": "group",
            "replied_message_author": "reply_author",
        }
        normalized = aliases.get(normalized, normalized)
        if normalized == "mentioned_user":
            available = tuple(
                item
                for item in subject_context.available_subjects
                if item.subject_ref.startswith("member_")
            )
            if len(available) != 1:
                raise MemoryMutationRejected("mentioned_user_is_ambiguous")
            return available[0].subject_ref
        return normalized

    @staticmethod
    def _evidence_quote(
        request: MemoryMutationRequest, event: EventRecord, *, self_name: str
    ) -> str:
        source = normalize_memory_text(event.evidence_content)
        if not source:
            raise MemoryMutationRejected("empty_trigger_event")
        if request.evidence_quote is None:
            return source
        # The model read Yuki's own mentions under her character name; either form is this event.
        rendered = normalize_memory_text(self_mention_evidence(event, self_name))
        quote = normalize_memory_text(request.evidence_quote)
        if not quote or (quote not in source and quote not in rendered):
            raise MemoryMutationRejected("evidence_quote_not_in_current_event")
        return quote

    @staticmethod
    def _self_reflection_evidence_quote(
        request: MemoryMutationRequest,
        event: EventRecord,
        *,
        self_name: str,
    ) -> str:
        source = normalize_memory_text(
            ChatEventPromptRenderer.event_content(event),
        )
        if not source:
            raise MemoryMutationRejected("empty_trigger_event")
        shown = replace(event, content=self_mention_content(event, event.content, self_name))
        rendered = normalize_memory_text(ChatEventPromptRenderer.event_content(shown))
        quote = normalize_memory_text(request.evidence_quote or "")
        if not quote or (quote not in source and quote not in rendered):
            raise MemoryMutationRejected("evidence_quote_not_in_current_event")
        return quote

    @staticmethod
    def _provenance(
        target: ResolvedSubject,
        context: MemoryMutationContext,
        request: MemoryMutationRequest,
        *,
        actor_owns_target: bool,
    ) -> tuple[MemoryAuthority, MemorySourceType]:
        if target.scope_type is MemoryScopeType.SELF:
            return MemoryAuthority.AGENT_REFLECTION, MemorySourceType.AUTOMATIC
        if (target.canonical_subject_person_id or target.subject_user_id) and not actor_owns_target:
            return MemoryAuthority.THIRD_PARTY, MemorySourceType.AUTOMATIC
        if target.scope_type is MemoryScopeType.GROUP:
            return MemoryAuthority.GROUP_REPORT, MemorySourceType.AUTOMATIC
        if (
            context.decision_actor_type
            not in {
                MemoryDecisionActorType.REFLECTION,
                MemoryDecisionActorType.SYSTEM,
                MemoryDecisionActorType.WORKER,
            }
            and context.turn_origin not in {"plugin_background", "scheduled_automation"}
            and request.request_basis is MemoryMutationRequestBasis.USER_REQUESTED
        ):
            return MemoryAuthority.EXPLICIT, MemorySourceType.EXPLICIT
        return MemoryAuthority.SELF_REPORT, MemorySourceType.AUTOMATIC

    @staticmethod
    def _evidence_relation(
        operation: MemoryMutationOperation,
        authority: MemoryAuthority,
        source_type: MemorySourceType,
    ) -> MemoryEvidenceRelation:
        if authority is MemoryAuthority.AGENT_REFLECTION:
            return MemoryEvidenceRelation.AGENT_REFLECTION
        if operation is MemoryMutationOperation.INVALIDATE:
            return MemoryEvidenceRelation.RETRACTION
        if operation in {
            MemoryMutationOperation.CORRECT,
            MemoryMutationOperation.CONTEST,
            MemoryMutationOperation.REASSIGN,
            MemoryMutationOperation.UPDATE_METADATA,
        }:
            return MemoryEvidenceRelation.CORRECTION
        if operation in {MemoryMutationOperation.RESTORE, MemoryMutationOperation.MERGE}:
            return MemoryEvidenceRelation.CONFIRMATION
        if source_type is MemorySourceType.EXPLICIT:
            return MemoryEvidenceRelation.EXPLICIT_COMMAND
        if authority is MemoryAuthority.THIRD_PARTY:
            return MemoryEvidenceRelation.THIRD_PARTY_STATEMENT
        if authority is MemoryAuthority.GROUP_REPORT:
            return MemoryEvidenceRelation.GROUP_STATEMENT
        return MemoryEvidenceRelation.SELF_STATEMENT

    @staticmethod
    def _invalidation_reason(prepared: _PreparedMutation) -> MemoryInvalidationReason:
        context = prepared.context
        requested = prepared.request.reason
        if context.decision_actor_type is MemoryDecisionActorType.PLUGIN:
            return MemoryInvalidationReason.PLUGIN_EXPLICIT_INVALIDATION
        if (
            context.decision_actor_type
            in {MemoryDecisionActorType.AGENT, MemoryDecisionActorType.COMMAND}
            and prepared.request.request_basis is MemoryMutationRequestBasis.USER_REQUESTED
            and prepared.actor_owns_target
        ):
            return MemoryInvalidationReason.USER_RETRACTED
        if context.actor_is_superuser:
            try:
                return MemoryInvalidationReason(requested)
            except ValueError:
                return MemoryInvalidationReason.ADMINISTRATOR_INVALIDATED
        if context.decision_actor_type in {
            MemoryDecisionActorType.REFLECTION,
            MemoryDecisionActorType.SYSTEM,
        }:
            try:
                return MemoryInvalidationReason(requested)
            except ValueError:
                return MemoryInvalidationReason.STALE
        return MemoryInvalidationReason.USER_RETRACTED

    @staticmethod
    def _required_fact(prepared: _PreparedMutation) -> MemoryFact:
        if prepared.fact is None:
            raise MemoryMutationRejected("fact_id_required")
        return prepared.fact

    @staticmethod
    def _target_from_fact(fact: MemoryFact) -> ResolvedSubject:
        return ResolvedSubject(
            fact.scope_type,
            fact.subject_user_id,
            fact.group_id,
            fact.visibility_type,
            fact.visibility_user_id,
            fact.visibility_group_id,
            fact.canonical_subject_person_id,
            fact.canonical_subject_space_id,
            fact.canonical_visibility_person_id,
            fact.canonical_visibility_space_id,
        )

    @staticmethod
    def _claim_result(
        prepared: _PreparedMutation,
        action: MemoryResolutionAction,
        fact_id: int | None,
        reason_code: str,
    ) -> _AppliedMutation:
        return MemoryMutationService._claim_applied(
            action=action,
            fact_id=fact_id,
            reason_code=reason_code,
            old_fact_id=prepared.fact.id if prepared.fact is not None else None,
        )

    @staticmethod
    def _claim_applied(
        *,
        action: MemoryResolutionAction,
        fact_id: int | None,
        reason_code: str,
        old_fact_id: int | None = None,
    ) -> _AppliedMutation:
        if action is MemoryResolutionAction.CREATE:
            applied = MemoryMutationAppliedOperation.CREATE
            outcome = MemoryMutationOutcome.COMMITTED
            new_fact_id = fact_id
        elif action is MemoryResolutionAction.MERGE_EVIDENCE:
            applied = MemoryMutationAppliedOperation.MERGE_EVIDENCE
            outcome = MemoryMutationOutcome.COMMITTED
            old_fact_id = fact_id
            new_fact_id = fact_id
        elif action is MemoryResolutionAction.SUPERSEDE:
            applied = MemoryMutationAppliedOperation.CORRECT
            outcome = MemoryMutationOutcome.COMMITTED
            new_fact_id = fact_id
        elif action is MemoryResolutionAction.CONTEST:
            applied = MemoryMutationAppliedOperation.CONTEST
            outcome = MemoryMutationOutcome.COMMITTED_AS_CONTESTED
            new_fact_id = fact_id
        elif action is MemoryResolutionAction.INVALIDATE:
            applied = MemoryMutationAppliedOperation.INVALIDATE
            outcome = MemoryMutationOutcome.COMMITTED
            old_fact_id = fact_id or old_fact_id
            new_fact_id = None
        else:
            applied = MemoryMutationAppliedOperation.NOOP
            outcome = MemoryMutationOutcome.NO_CHANGE
            new_fact_id = None
        return _AppliedMutation(applied, outcome, old_fact_id, new_fact_id, reason_code)

    @staticmethod
    def _claim_requested_operation(
        operation: MemoryClaimOperation,
    ) -> MemoryMutationOperation:
        if operation is MemoryClaimOperation.CORRECT:
            return MemoryMutationOperation.CORRECT
        if operation is MemoryClaimOperation.RETRACT:
            return MemoryMutationOperation.INVALIDATE
        return MemoryMutationOperation.CREATE

    async def _validated_claim_matches_event(
        self,
        claim: ValidatedMemoryClaim,
        event: EventRecord,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        if (
            claim.evidence.event_id != event.id
            or claim.evidence.source_speaker_user_id != event.sender_user_id
        ):
            return False
        if session is None:
            async with self._facts.repository.database.read_session() as owned:
                return await self._validated_claim_matches_event(claim, event, session=owned)
        try:
            owners = await self._facts.requested_target_owners(claim.fact, session=session)
            source = await resolve_canonical_memory_partition_for_event(session, event)
        except MemoryPartitionResolutionError:
            return False
        if claim.fact.scope_type is MemoryScopeType.PERSON:
            return bool(
                owners.subject_person_id
                and event.author_person_id
                and await same_person_id(session, owners.subject_person_id, event.author_person_id)
            )
        if owners.subject_space_id is None or owners.subject_space_id != source.space_id:
            return False
        if claim.fact.scope_type is MemoryScopeType.GROUP:
            return True
        if claim.fact.scope_type is not MemoryScopeType.PERSON_GROUP:
            return False
        if (
            owners.subject_person_id
            and event.author_person_id
            and await same_person_id(session, owners.subject_person_id, event.author_person_id)
        ):
            return True
        # Named-member aliases, mentions and replies all resolve to actual members
        # of the source Space before a claim reaches this private boundary.
        return (
            await session.scalar(
                select(MembershipModel.canonical_person_id).where(
                    person_family_condition(
                        MembershipModel.canonical_person_id, owners.subject_person_id
                    ),
                    MembershipModel.canonical_space_id == source.space_id,
                )
            )
            is not None
        )

    @staticmethod
    def _direct_result(
        *,
        operation: MemoryMutationAppliedOperation,
        changed: bool,
        old_fact_id: int | None,
        new_fact_id: int | None,
        reason_code: str,
        contested: bool = False,
    ) -> _AppliedMutation:
        return _AppliedMutation(
            operation if changed else MemoryMutationAppliedOperation.NOOP,
            (
                MemoryMutationOutcome.COMMITTED_AS_CONTESTED
                if changed and contested
                else MemoryMutationOutcome.COMMITTED
                if changed
                else MemoryMutationOutcome.NO_CHANGE
            ),
            old_fact_id,
            new_fact_id if changed else None,
            reason_code if changed else "no_state_change",
        )

    async def _schedule_embedding_after_commit(self, fact_id: int | None) -> None:
        if fact_id is not None:
            await self._facts.schedule_embedding(fact_id)

    @staticmethod
    def _rejected(
        operation: MemoryMutationOperation,
        reason_code: str,
        *,
        candidates: tuple[MemoryMutationCandidate, ...] = (),
    ) -> MemoryMutationResult:
        return MemoryMutationResult(
            ok=False,
            mutation_id=None,
            requested_operation=operation,
            applied_operation=MemoryMutationAppliedOperation.NOOP,
            outcome=MemoryMutationOutcome.REJECTED,
            reason_code=reason_code,
            candidates=candidates,
        )


def _canonical_target_payload(
    scope_type: MemoryScopeType,
    visibility_type: SelfMemoryVisibility | None,
    owners: MemoryFactCanonicalOwners,
) -> dict[str, str | None]:
    """One receipt identity for both Agent tools and background Workers."""

    return {
        "scope_type": scope_type.value,
        "canonical_subject_person_id": owners.subject_person_id,
        "canonical_subject_space_id": owners.subject_space_id,
        "visibility_type": visibility_type.value if visibility_type is not None else None,
        "canonical_visibility_person_id": owners.visibility_person_id,
        "canonical_visibility_space_id": owners.visibility_space_id,
    }


def _fingerprint(payload: object) -> str:
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _request_payload(request: MemoryMutationRequest) -> dict[str, Any]:
    """Fingerprinted request fields; an absent title keeps receipts written before titles."""
    return request.model_dump(mode="json", exclude={"title"} if request.title is None else None)


def _request_fingerprint(request: MemoryMutationRequest, context: MemoryMutationContext) -> str:
    return _fingerprint(
        {
            "request": _request_payload(request),
            "event_id": context.event.id if context.event is not None else None,
            "initiative_run_id": context.initiative_run_id,
            "execution_id": context.decision_actor_id,
        }
    )


async def _same_target_owners(
    session: AsyncSession,
    left: MemoryFactCanonicalOwners,
    right: MemoryFactCanonicalOwners,
) -> bool:
    """A same-human merge preserves the original prepared Memory target."""
    if left == right:
        return True
    if (left.subject_space_id, left.visibility_space_id) != (
        right.subject_space_id,
        right.visibility_space_id,
    ):
        return False
    pairs = (
        (left.subject_person_id, right.subject_person_id),
        (left.visibility_person_id, right.visibility_person_id),
    )
    if any((a is None) != (b is None) for a, b in pairs):
        return False
    roots = await current_person_ids(session, (p for pair in pairs for p in pair if p))
    return all(a == b or (a in roots and b in roots and roots[a] == roots[b]) for a, b in pairs)
