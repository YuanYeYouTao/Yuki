"""Transactional persistence and exact-partition snapshot loading for Memory Dream."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

from pydantic import BaseModel
from sqlalchemy import Select, Table, delete, func, or_, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from yuki.identity.ownership import optional_dream_owner_from_facts
from yuki.identity.person_identity import current_person_ids
from yuki.memory.dream.db_models import (
    MemoryDreamClusterModel,
    MemoryDreamClusterPreviewModel,
    MemoryDreamFactCheckpointModel,
    MemoryDreamOperationModel,
    MemoryDreamOperationResultModel,
    MemoryDreamOperationSourceModel,
    MemoryDreamRunModel,
    MemoryEvidenceCompactionItemModel,
    MemoryEvidenceCompactionRunModel,
)
from yuki.memory.dream.models import (
    DreamCluster,
    DreamClusterStatus,
    DreamHealth,
    DreamOperationStatus,
    DreamOperationSummary,
    DreamOperationType,
    DreamPlanStatistics,
    DreamRun,
    DreamRunMode,
    DreamRunPage,
    DreamRunStatus,
    DreamStep,
)
from yuki.memory.dream.planning import (
    DreamClusterSpec,
    PreparedDreamCluster,
    PreparedDreamFact,
    prepare_clusters_from_facts,
)
from yuki.memory.embedding.codec import Float32VectorCodec
from yuki.memory.embedding.models import EmbeddingVector
from yuki.memory.embedding.text import EmbeddingDocumentBuilder
from yuki.memory.enums import MemoryStatus
from yuki.memory.models import MemoryFact
from yuki.memory.partition import dream_canonical_owner_complete
from yuki.memory.repository import MemoryFactRepository
from yuki.persistence.database import Database
from yuki.persistence.models import (
    ChatEventModel,
    MemoryDistillPendingModel,
    MemoryEmbeddingModel,
    MemoryEpisodeIndexModel,
    MemoryEvidenceModel,
    MemoryFactModel,
    MemoryFactStateEventModel,
    MemoryProfileModel,
    MemoryPromptMembersModel,
    MemoryResidentSetModel,
    MemoryToolReceiptModel,
)
from yuki.persistence.unit_of_work import optional_session
from yuki.persistence.vec1 import vector_table
from yuki.skills import DEFAULT_SKILL_SEATS
from yuki.skills.directory import publish_directories

_DREAM_PREVIEW_SCHEMA_VERSION = 2


@dataclass(frozen=True, slots=True)
class DreamCandidate:
    fact: MemoryFact
    bot_user_id: str
    normalized_vector: EmbeddingVector | None  # None: no embedding connection
    signature: str
    current_owner: tuple[str | None, str | None, str | None, str | None] | None = None

    @property
    def partition_identity(self) -> tuple[object, ...]:
        fact = self.fact

        if not dream_canonical_owner_complete(fact):
            raise ValueError("incomplete_dream_owner")
        return (
            *(
                self.current_owner
                or (
                    fact.canonical_subject_person_id,
                    fact.canonical_subject_space_id,
                    fact.canonical_visibility_person_id,
                    fact.canonical_visibility_space_id,
                )
            ),
            fact.kind.value,
        )


@dataclass(frozen=True, slots=True)
class DreamCandidateLoad:
    candidates: tuple[DreamCandidate, ...]
    eligible_facts: int
    missing_embeddings: int
    ambiguous_bot_facts: int


def fact_signature(fact: MemoryFact) -> str:
    payload = {
        "id": fact.id,
        "content": fact.content,
        "memory_key": fact.memory_key,
        "category": fact.category,
        "importance": fact.importance,
        "confidence": fact.confidence,
        "source_type": fact.source_type.value,
        "authority": fact.authority.value,
        "status": fact.status.value,
        "conflict_state": fact.conflict_state.value,
        "valid_from": fact.valid_from.isoformat() if fact.valid_from else None,
        "valid_until": fact.valid_until.isoformat() if fact.valid_until else None,
        "evidence_count": fact.evidence_count,
        "updated_at": fact.updated_at.isoformat(),
    }
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


if TYPE_CHECKING:
    from yuki.admin.config_service import RuntimeConfigService


class DreamRepository:
    def __init__(
        self, database: Database, *, runtime_config: RuntimeConfigService | None = None
    ) -> None:
        self.database = database
        self._runtime_config = runtime_config
        self._facts = MemoryFactRepository(database)
        self._codec = Float32VectorCodec()

    async def load_candidates(  # noqa: C901, PLR0912
        self,
        *,
        profile_id: int | None,
        dimensions: int,
        documents: EmbeddingDocumentBuilder,
        maximum_fact_id: int | None = None,
        session: AsyncSession | None = None,
    ) -> DreamCandidateLoad:
        now = datetime.now(UTC)
        conditions: list[Any] = [
            MemoryFactModel.status.in_((MemoryStatus.ACTIVE.value, MemoryStatus.CONTESTED.value)),
            MemoryFactModel.review_state != "quarantined",
            or_(MemoryFactModel.valid_until.is_(None), MemoryFactModel.valid_until > now),
        ]
        if maximum_fact_id is not None:
            conditions.append(MemoryFactModel.id <= maximum_fact_id)
        async with optional_session(self.database, session, write=False) as active:
            candidates: list[DreamCandidate] = []
            eligible = 0
            missing = 0
            ambiguous = 0
            after_id = 0
            statement = select(MemoryFactModel.id)
            if profile_id is not None:
                vectors = vector_table(profile_id)
                statement = (
                    statement.add_columns(
                        MemoryEmbeddingModel.content_hash,
                        vectors.c.vector.label("vector_blob"),
                    )
                    .outerjoin(
                        MemoryEmbeddingModel,
                        (MemoryEmbeddingModel.fact_id == MemoryFactModel.id)
                        & (MemoryEmbeddingModel.profile_id == profile_id),
                    )
                    .outerjoin(vectors, vectors.c.rowid == MemoryEmbeddingModel.id)
                )
            while True:
                rows = (
                    await active.execute(
                        statement.where(*conditions, MemoryFactModel.id > after_id)
                        .order_by(MemoryFactModel.id)
                        .limit(256)
                    )
                ).all()
                if not rows:
                    break
                eligible += len(rows)
                fact_ids = tuple(int(row.id) for row in rows)
                facts = {
                    fact.id: fact for fact in await self._facts.get_facts(fact_ids, session=active)
                }
                roots = await current_person_ids(
                    active,
                    (
                        person
                        for fact in facts.values()
                        for person in (
                            fact.canonical_subject_person_id,
                            fact.canonical_visibility_person_id,
                        )
                        if person is not None
                    ),
                )
                legacy_ids: set[int] = set()
                bots: dict[int, set[str]] = defaultdict(set)
                # These are the original, unfiltered provenance chains. A hidden
                # legacy event or a second bot still contributes to these checks.
                event_sources = await active.execute(
                    select(
                        MemoryEvidenceModel.fact_id,
                        ChatEventModel.canonical_event_id,
                        ChatEventModel.bot_user_id,
                    )
                    .join(ChatEventModel, ChatEventModel.id == MemoryEvidenceModel.event_id)
                    .where(MemoryEvidenceModel.fact_id.in_(fact_ids))
                )
                for fact_id, canonical_event_id, bot_id in event_sources:
                    if canonical_event_id is None:
                        legacy_ids.add(fact_id)
                    if bot_id:
                        bots[fact_id].add(str(bot_id))
                tool_sources = await active.execute(
                    select(
                        MemoryEvidenceModel.fact_id,
                        ChatEventModel.id,
                        ChatEventModel.canonical_event_id,
                        MemoryToolReceiptModel.bot_user_id,
                    )
                    .join(
                        MemoryToolReceiptModel,
                        MemoryToolReceiptModel.id == MemoryEvidenceModel.tool_receipt_id,
                    )
                    .outerjoin(
                        ChatEventModel,
                        ChatEventModel.id == MemoryToolReceiptModel.trigger_event_id,
                    )
                    .where(MemoryEvidenceModel.fact_id.in_(fact_ids))
                )
                for fact_id, event_id, canonical_event_id, bot_id in tool_sources:
                    if event_id is not None and canonical_event_id is None:
                        legacy_ids.add(fact_id)
                    if bot_id:
                        bots[fact_id].add(str(bot_id))

                for row in rows:
                    fact = facts.get(int(row.id))
                    if fact is None:
                        continue
                    if profile_id is not None and (
                        row.vector_blob is None
                        or row.content_hash
                        != documents.content_hash_fields(
                            kind=fact.kind.value,
                            category=fact.category,
                            memory_key=fact.memory_key,
                            content=fact.content,
                        )
                    ):
                        missing += 1
                        continue
                    if fact.id in legacy_ids or not dream_canonical_owner_complete(fact):
                        continue
                    bot_ids = {"self"} if fact.scope_type.value == "self" else bots[fact.id]
                    if len(bot_ids) > 1:
                        ambiguous += 1
                    candidates.append(
                        DreamCandidate(
                            fact=fact,
                            bot_user_id=next(iter(bot_ids), "self"),
                            normalized_vector=(
                                None
                                if profile_id is None
                                else self._codec.decode_normalized(
                                    bytes(row.vector_blob), dimensions=dimensions
                                )
                            ),
                            signature=fact_signature(fact),
                            current_owner=(
                                roots.get(fact.canonical_subject_person_id)
                                if fact.canonical_subject_person_id
                                else None,
                                fact.canonical_subject_space_id,
                                roots.get(fact.canonical_visibility_person_id)
                                if fact.canonical_visibility_person_id
                                else None,
                                fact.canonical_visibility_space_id,
                            ),
                        )
                    )
                after_id = fact_ids[-1]
                if len(rows) < 256:
                    break
        return DreamCandidateLoad(
            candidates=tuple(candidates),
            eligible_facts=eligible,
            missing_embeddings=missing,
            ambiguous_bot_facts=ambiguous,
        )

    async def _unreviewed_facts(self, session: AsyncSession) -> int:
        checkpoints = {
            int(row.fact_id): str(row.signature)
            for row in await session.execute(
                select(
                    MemoryDreamFactCheckpointModel.fact_id,
                    MemoryDreamFactCheckpointModel.signature,
                )
            )
        }
        now = datetime.now(UTC)
        unreviewed = 0
        after_id = 0
        while True:
            fact_ids = tuple(
                int(item)
                for item in await session.scalars(
                    select(MemoryFactModel.id)
                    .where(
                        MemoryFactModel.status.in_(
                            (MemoryStatus.ACTIVE.value, MemoryStatus.CONTESTED.value)
                        ),
                        MemoryFactModel.review_state != "quarantined",
                        or_(
                            MemoryFactModel.valid_until.is_(None),
                            MemoryFactModel.valid_until > now,
                        ),
                        MemoryFactModel.id > after_id,
                    )
                    .order_by(MemoryFactModel.id)
                    .limit(256)
                )
            )
            if not fact_ids:
                return unreviewed
            unreviewed += sum(
                checkpoints.get(fact.id) != fact_signature(fact)
                for fact in await self._facts.get_facts(fact_ids, session=session)
            )
            after_id = fact_ids[-1]

    async def checkpoint_map(self) -> dict[int, str]:
        async with self.database.read_session() as session:
            rows = (
                await session.execute(
                    select(
                        MemoryDreamFactCheckpointModel.fact_id,
                        MemoryDreamFactCheckpointModel.signature,
                    )
                )
            ).all()
        return {int(row.fact_id): str(row.signature) for row in rows}

    async def attempted_fingerprints(self) -> dict[str, datetime]:
        """Only executed attempts affect retry priority, never budget-deferred rows."""
        async with self.database.read_session() as session:
            rows = await session.execute(
                select(
                    MemoryDreamClusterModel.fingerprint,
                    func.max(MemoryDreamClusterModel.updated_at),
                )
                .where(
                    MemoryDreamClusterModel.attempts > 0,
                    (MemoryDreamClusterModel.error_category != "budget_deferred")
                    | MemoryDreamClusterModel.error_category.is_(None),
                )
                .group_by(MemoryDreamClusterModel.fingerprint)
            )
            return {
                fingerprint: attempted for fingerprint, attempted in rows if attempted is not None
            }

    @staticmethod
    def _plan_source_query(fact_ids: tuple[int, ...]) -> Any:
        return select(
            MemoryFactModel.id,
            MemoryFactModel.updated_at,
            MemoryFactModel.scope_type,
            MemoryFactModel.visibility_type,
            MemoryFactModel.kind,
            MemoryFactModel.status,
            MemoryFactModel.review_state,
            MemoryFactModel.canonical_subject_person_id,
            MemoryFactModel.canonical_subject_space_id,
            MemoryFactModel.canonical_visibility_person_id,
            MemoryFactModel.canonical_visibility_space_id,
        ).where(MemoryFactModel.id.in_(fact_ids))

    async def person_roots(self, facts: tuple[Any, ...]) -> dict[str, str]:
        identities = tuple(
            person
            for fact in facts
            for person in (
                fact.canonical_subject_person_id,
                fact.canonical_visibility_person_id,
            )
            if person is not None
        )
        if not identities:
            return {}
        async with self.database.read_session() as reader:
            return await current_person_ids(reader, identities)

    async def prepare_clusters(
        self, clusters: tuple[DreamClusterSpec, ...]
    ) -> tuple[PreparedDreamCluster, ...]:
        # No ORM DTO construction or readable-evidence work is needed for ownership.
        identities = tuple(sorted({identity for spec in clusters for identity in spec[4]}))
        if not identities:
            return prepare_clusters_from_facts(clusters, (), person_roots={})
        rows: list[Any] = []
        async with self.database.read_session() as reader:
            for offset in range(0, len(identities), 512):
                rows.extend(
                    (
                        await reader.execute(
                            self._plan_source_query(identities[offset : offset + 512])
                        )
                    ).all()
                )
        return prepare_clusters_from_facts(
            clusters, tuple(rows), person_roots=await self.person_roots(tuple(rows))
        )

    async def create_run(
        self,
        *,
        mode: DreamRunMode,
        statistics: DreamPlanStatistics,
        clusters: tuple[DreamClusterSpec, ...] | tuple[PreparedDreamCluster, ...],
        snapshot_max_fact_id: int,
        actor_user_id: str | None,
        scheduled_slot: str | None,
        organize_planned: bool = True,
        reviewed: tuple[tuple[int, str], ...] = (),
        session: AsyncSession | None = None,
    ) -> DreamRun:
        """Create one run and its clusters. ``organize_planned=False`` leaves a night's
        consolidation to :meth:`plan_organize`; ``reviewed`` facts need no cluster."""
        if clusters and not isinstance(clusters[0], PreparedDreamCluster):
            if session is not None:
                raise ValueError("Dream plan must be prepared before opening a writer")
            prepared = await self.prepare_clusters(cast(tuple[DreamClusterSpec, ...], clusters))
        else:
            prepared = cast(tuple[PreparedDreamCluster, ...], clusters)

        sources = self._plan_sources(prepared)
        statistics_json = statistics.model_dump_json()
        prepared_statistics = DreamPlanStatistics.model_validate_json(statistics_json)
        now = datetime.now(UTC)
        values = self._cluster_values(prepared, now=now)
        async with optional_session(self.database, session, write=True) as active:
            await self._check_plan_sources(prepared, sources, session=active)
            # Keep a failed bulk INSERT out of the caller's surrounding transaction.
            async with active.begin_nested():
                row = MemoryDreamRunModel(
                    public_id=str(uuid.uuid4()),
                    mode=mode.value,
                    status=DreamRunStatus.PLANNED.value
                    if mode is DreamRunMode.FULL
                    else DreamRunStatus.RUNNING.value,
                    scheduled_slot=scheduled_slot,
                    snapshot_max_fact_id=snapshot_max_fact_id,
                    snapshot_created_at=now,
                    created_by_user_id=actor_user_id,
                    statistics_json=statistics_json,
                    model_calls=0,
                    completed_clusters=0,
                    failed_clusters=0,
                    error_category=None,
                    created_at=now,
                    updated_at=now,
                    started_at=now if mode is DreamRunMode.INCREMENTAL else None,
                    completed_at=None,
                    cancelled_at=None,
                    rolled_back_at=None,
                    organize_planned_at=now if organize_planned else None,
                )
                active.add(row)
                await active.flush()
                await self._insert_clusters(row.id, values, session=active)
                await self._review(reviewed, now=now, session=active)
                return self._run(row, statistics=prepared_statistics)

    async def cluster_keys(self, public_id: str) -> frozenset[str]:
        async with self.database.read_session() as session:
            return frozenset(
                await session.scalars(
                    select(MemoryDreamClusterModel.cluster_key)
                    .join(MemoryDreamRunModel)
                    .where(MemoryDreamRunModel.public_id == public_id)
                )
            )

    async def add_distill_clusters(
        self, public_id: str, clusters: tuple[PreparedDreamCluster, ...]
    ) -> bool:
        """Add further requests about new episodes to a night that has not consolidated yet."""

        sources = self._plan_sources(clusters)
        now = datetime.now(UTC)
        values = self._cluster_values(clusters, now=now)
        async with self.database.immediate_session() as session:
            run = await self._unorganized_run(public_id, session=session)
            if run is None:
                return False
            await self._check_plan_sources(clusters, sources, session=session)
            planned = DreamPlanStatistics.model_validate_json(run.statistics_json)
            run.statistics_json = planned.model_copy(
                update={
                    "distill_clusters": planned.distill_clusters + len(clusters),
                    "estimated_model_calls": planned.estimated_model_calls + len(clusters),
                }
            ).model_dump_json()
            run.snapshot_max_fact_id = max(run.snapshot_max_fact_id, *sources)
            run.updated_at = now
            await session.flush()
            await self._insert_clusters(run.id, values, session=session)
        return True

    @staticmethod
    async def _unorganized_run(
        public_id: str, *, session: AsyncSession
    ) -> MemoryDreamRunModel | None:
        run: MemoryDreamRunModel | None = await session.scalar(
            select(MemoryDreamRunModel).where(
                MemoryDreamRunModel.public_id == public_id,
                MemoryDreamRunModel.status == DreamRunStatus.RUNNING.value,
                MemoryDreamRunModel.organize_planned_at.is_(None),
            )
        )
        return run

    async def plan_organize(
        self,
        public_id: str,
        *,
        statistics: DreamPlanStatistics,
        clusters: tuple[PreparedDreamCluster, ...],
        reviewed: tuple[tuple[int, str], ...],
        snapshot_max_fact_id: int,
    ) -> bool:
        """Add the consolidation of a night whose episodes are done, once."""

        sources = self._plan_sources(clusters)
        now = datetime.now(UTC)
        values = self._cluster_values(clusters, now=now)
        async with self.database.immediate_session() as session:
            run = await self._unorganized_run(public_id, session=session)
            if run is None:
                return False
            await self._check_plan_sources(clusters, sources, session=session)
            spent = DreamPlanStatistics.model_validate_json(run.statistics_json)
            run.statistics_json = statistics.model_copy(
                update={
                    "budget_deferred_clusters": spent.budget_deferred_clusters,
                    "distill_clusters": spent.distill_clusters,
                    "estimated_model_calls": (
                        statistics.estimated_model_calls + spent.distill_clusters
                    ),
                }
            ).model_dump_json()
            run.snapshot_max_fact_id = snapshot_max_fact_id
            run.snapshot_created_at = run.organize_planned_at = run.updated_at = now
            await session.flush()
            await self._insert_clusters(run.id, values, session=session)
            await self._review(reviewed, now=now, session=session)
        return True

    @staticmethod
    def _plan_sources(prepared: tuple[PreparedDreamCluster, ...]) -> dict[int, PreparedDreamFact]:
        sources: dict[int, PreparedDreamFact] = {}
        for cluster in prepared:
            if (
                tuple(fact.id for fact in cluster.facts) != cluster.spec[4]
                or any(optional_dream_owner_from_facts((fact,)) is None for fact in cluster.facts)
                or any(fact.kind != cluster.spec[3] for fact in cluster.facts)
            ):
                raise ValueError("incomplete_dream_owner")
            for fact in cluster.facts:
                if sources.setdefault(fact.id, fact) != fact:
                    raise ValueError("dream_plan_source_changed")
        return sources

    async def _check_plan_sources(  # noqa: C901
        self,
        prepared: tuple[PreparedDreamCluster, ...],
        sources: dict[int, PreparedDreamFact],
        *,
        session: AsyncSession,
    ) -> None:
        identities = tuple(sorted(sources))
        current = {}
        for offset in range(0, len(identities), 512):
            rows = (
                await session.execute(self._plan_source_query(identities[offset : offset + 512]))
            ).all()
            current.update({row.id: PreparedDreamFact.from_fact(row) for row in rows})
        if current != sources:
            raise ValueError("dream_plan_source_changed")
        ownership = []
        for cluster in prepared:
            for fact in cluster.facts:
                if (fact.canonical_subject_space_id, fact.canonical_visibility_space_id) != (
                    cluster.owner[1],
                    cluster.owner[3],
                ):
                    raise ValueError("incomplete_dream_owner")
                for left, right in (
                    (fact.canonical_subject_person_id, cluster.owner[0]),
                    (fact.canonical_visibility_person_id, cluster.owner[2]),
                ):
                    if left is None or right is None:
                        if left != right:
                            raise ValueError("incomplete_dream_owner")
                    elif left != right:
                        ownership.append((left, right))
        if ownership:
            roots = await current_person_ids(
                session, (value for pair in ownership for value in pair)
            )
            if any(
                left not in roots or roots[left] != roots.get(right) for left, right in ownership
            ):
                raise ValueError("dream_plan_source_changed")

    @staticmethod
    def _cluster_values(
        prepared: tuple[PreparedDreamCluster, ...], *, now: datetime
    ) -> list[dict[str, Any]]:
        values = []
        for cluster in prepared:
            key, partition, bot, kind, fact_ids, fingerprint = cluster.spec
            subject_person, subject_space, visibility_person, visibility_space = cluster.owner
            values.append(
                dict(
                    step=cluster.step.value,
                    cluster_key=key,
                    partition_key=partition,
                    bot_user_id=bot,
                    canonical_subject_person_id=subject_person,
                    canonical_subject_space_id=subject_space,
                    canonical_visibility_person_id=visibility_person,
                    canonical_visibility_space_id=visibility_space,
                    kind=kind,
                    status=DreamClusterStatus.PENDING.value,
                    fact_ids_json=json.dumps(fact_ids),
                    fingerprint=fingerprint,
                    attempts=0,
                    model_calls=0,
                    operation_count=0,
                    error_category=None,
                    created_at=now,
                    updated_at=now,
                    completed_at=None,
                )
            )
        return values

    @staticmethod
    async def _insert_clusters(
        run_id: int, values: list[dict[str, Any]], *, session: AsyncSession
    ) -> None:
        rows = [{**value, "run_id": run_id} for value in values]
        for offset in range(0, len(rows), 256):
            await session.execute(
                insert(cast(Table, MemoryDreamClusterModel.__table__)),
                rows[offset : offset + 256],
            )

    async def _review(
        self, facts: tuple[tuple[int, str], ...], *, now: datetime, session: AsyncSession
    ) -> None:
        await self._upsert_checkpoints(
            tuple((identity, signature, None) for identity, signature in facts),
            checked_at=now,
            session=session,
        )

    # ------------------------------------------------------- episodes still to distil
    async def pending_episodes(self) -> tuple[tuple[MemoryFact, ...], ...]:
        """Undistilled episodes per conversation, the conversation that waited longest first."""

        async with self.database.read_session() as session:
            facts = await self.pending_facts(None, session=session)
            roots = await current_person_ids(
                session,
                (
                    fact.canonical_visibility_person_id
                    for fact in facts
                    if fact.canonical_visibility_person_id is not None
                ),
            )
        conversations: dict[tuple[str | None, str | None], list[MemoryFact]] = {}
        for fact in facts:
            person = fact.canonical_visibility_person_id
            conversations.setdefault(
                (roots[person] if person else None, fact.canonical_visibility_space_id), []
            ).append(fact)
        return tuple(tuple(items) for items in conversations.values())

    async def pending_facts(
        self, fact_ids: tuple[int, ...] | None, *, session: AsyncSession
    ) -> tuple[MemoryFact, ...]:
        """Queued episodes nobody retracted, oldest first; all of them without ``fact_ids``."""

        statement = self._pending_ids()
        if fact_ids is not None:
            statement = statement.where(MemoryDistillPendingModel.fact_id.in_(fact_ids))
        ids = tuple(await session.scalars(statement))
        facts = await self._facts.get_facts(ids, session=session)
        return tuple(sorted(facts, key=lambda fact: fact.id))

    @staticmethod
    def _pending_ids() -> Select[tuple[int]]:
        return (
            select(MemoryDistillPendingModel.fact_id)
            .join(MemoryFactModel, MemoryFactModel.id == MemoryDistillPendingModel.fact_id)
            .where(
                MemoryFactModel.status != MemoryStatus.INVALIDATED.value,
                MemoryFactModel.review_state != "quarantined",
            )
        )

    @staticmethod
    async def close_pending(fact_ids: tuple[int, ...], *, session: AsyncSession) -> None:
        """Take read episodes off the queue; one that changed meanwhile stops the write."""

        result = await session.execute(
            delete(MemoryDistillPendingModel).where(MemoryDistillPendingModel.fact_id.in_(fact_ids))
        )
        if cast(CursorResult[Any], result).rowcount != len(fact_ids):
            raise RuntimeError("dream_cluster_stale")

    async def load_vectors(
        self,
        fact_ids: tuple[int, ...],
        *,
        profile_id: int | None,
        dimensions: int,
        session: AsyncSession,
    ) -> dict[int, EmbeddingVector]:
        """The stored vectors of these facts; empty without an embedding connection."""

        found: dict[int, EmbeddingVector] = {}
        if profile_id is None:
            return found
        vectors = vector_table(profile_id)
        for offset in range(0, len(fact_ids), 512):
            rows = await session.execute(
                select(MemoryEmbeddingModel.fact_id, vectors.c.vector)
                .join(vectors, vectors.c.rowid == MemoryEmbeddingModel.id)
                .where(
                    MemoryEmbeddingModel.profile_id == profile_id,
                    MemoryEmbeddingModel.fact_id.in_(fact_ids[offset : offset + 512]),
                )
            )
            for fact_id, blob in rows:
                found[int(fact_id)] = self._codec.decode_normalized(
                    bytes(blob), dimensions=dimensions
                )
        return found

    async def checkpoint_fact(
        self,
        fact: MemoryFact,
        *,
        operation_id: int | None,
        session: AsyncSession,
    ) -> None:
        await self._upsert_checkpoints(
            ((fact.id, fact_signature(fact), operation_id),),
            checked_at=datetime.now(UTC),
            session=session,
        )

    @staticmethod
    async def _upsert_checkpoints(
        facts: tuple[tuple[int, str, int | None], ...],
        *,
        checked_at: datetime,
        session: AsyncSession,
    ) -> None:
        statement = insert(cast(Table, MemoryDreamFactCheckpointModel.__table__))
        statement = statement.on_conflict_do_update(
            index_elements=[MemoryDreamFactCheckpointModel.fact_id],
            set_={
                "signature": statement.excluded.signature,
                "last_operation_id": statement.excluded.last_operation_id,
                "checked_at": statement.excluded.checked_at,
            },
        )
        for offset in range(0, len(facts), 256):
            await session.execute(
                statement,
                [
                    dict(
                        fact_id=identity,
                        signature=signature,
                        last_operation_id=operation,
                        checked_at=checked_at,
                    )
                    for identity, signature, operation in facts[offset : offset + 256]
                ],
            )

    @staticmethod
    def _run_query() -> Select[tuple[MemoryDreamRunModel, int, int]]:
        # Earlier runs counted stale snapshots as failures. Read the groups
        # themselves through the run/status index, without rewriting receipts.
        def count(status: DreamClusterStatus) -> Any:
            return (
                select(func.count())
                .select_from(MemoryDreamClusterModel)
                .where(
                    MemoryDreamClusterModel.run_id == MemoryDreamRunModel.id,
                    MemoryDreamClusterModel.status == status,
                )
                .scalar_subquery()
            )

        return select(
            MemoryDreamRunModel, count(DreamClusterStatus.FAILED), count(DreamClusterStatus.STALE)
        )

    async def get_run(
        self, public_id: str, *, session: AsyncSession | None = None
    ) -> DreamRun | None:
        async with optional_session(self.database, session, write=False) as active:
            row = (
                await active.execute(
                    self._run_query().where(MemoryDreamRunModel.public_id == public_id)
                )
            ).one_or_none()
        return self._run(*row) if row is not None else None

    async def list_runs(self, *, limit: int = 20) -> tuple[DreamRun, ...]:
        async with self.database.read_session() as session:
            rows = (
                await session.execute(
                    self._run_query().order_by(MemoryDreamRunModel.created_at.desc()).limit(limit)
                )
            ).all()
        return tuple(self._run(*row) for row in rows)

    async def run_page(
        self,
        run_public_id: str,
        *,
        page: int = 1,
        page_size: int = 10,
    ) -> DreamRunPage:
        offset = max(0, page - 1) * page_size
        async with self.database.read_session() as session:
            cluster_rows = (
                await session.scalars(
                    select(MemoryDreamClusterModel)
                    .join(
                        MemoryDreamRunModel,
                        MemoryDreamRunModel.id == MemoryDreamClusterModel.run_id,
                    )
                    .where(MemoryDreamRunModel.public_id == run_public_id)
                    .order_by(MemoryDreamClusterModel.id)
                    .offset(offset)
                    .limit(page_size)
                )
            ).all()
            cluster_ids = tuple(row.id for row in cluster_rows)
            operation_rows = (
                (
                    await session.scalars(
                        select(MemoryDreamOperationModel)
                        .where(MemoryDreamOperationModel.cluster_id.in_(cluster_ids))
                        .order_by(
                            MemoryDreamOperationModel.cluster_id,
                            MemoryDreamOperationModel.action_index,
                        )
                    )
                ).all()
                if cluster_ids
                else ()
            )
            operation_ids = tuple(row.id for row in operation_rows)
            result_rows = (
                (
                    await session.scalars(
                        select(MemoryDreamOperationResultModel)
                        .where(MemoryDreamOperationResultModel.operation_id.in_(operation_ids))
                        .order_by(
                            MemoryDreamOperationResultModel.operation_id,
                            MemoryDreamOperationResultModel.position,
                        )
                    )
                ).all()
                if operation_ids
                else ()
            )
            results_by_operation: dict[int, list[int]] = {}
            for result in result_rows:
                results_by_operation.setdefault(result.operation_id, []).append(result.fact_id)
        return DreamRunPage(
            clusters=tuple(self._cluster(row) for row in cluster_rows),
            operations=tuple(
                DreamOperationSummary(
                    public_id=row.public_id,
                    cluster_id=row.cluster_id,
                    operation=DreamOperationType(row.operation_type),
                    status=DreamOperationStatus(row.status),
                    source_fact_ids=tuple(json.loads(row.source_fact_ids_json)),
                    anchor_fact_id=row.anchor_fact_id,
                    output_fact_id=row.output_fact_id,
                    output_fact_ids=tuple(results_by_operation.get(row.id, ())),
                )
                for row in operation_rows
            ),
        )

    async def cluster_for_run(self, run_public_id: str, cluster_id: int) -> DreamCluster | None:
        async with self.database.read_session() as session:
            row = await session.scalar(
                select(MemoryDreamClusterModel)
                .join(
                    MemoryDreamRunModel,
                    MemoryDreamRunModel.id == MemoryDreamClusterModel.run_id,
                )
                .where(
                    MemoryDreamRunModel.public_id == run_public_id,
                    MemoryDreamClusterModel.id == cluster_id,
                )
            )
        return self._cluster(row) if row is not None else None

    async def start_run(
        self, public_id: str, *, retry: bool = False, session: AsyncSession | None = None
    ) -> bool:
        """Admit one run and requeue only its unfinished groups in the same writer.

        A published run has no pending work. Only a retry with actual candidates
        can reopen it, including a completed run with budget-deferred groups.
        """
        now = datetime.now(UTC)
        async with optional_session(self.database, session, write=True) as active:
            other = await active.scalar(
                select(func.count())
                .select_from(MemoryDreamRunModel)
                .where(
                    MemoryDreamRunModel.public_id != public_id,
                    MemoryDreamRunModel.status.in_(
                        (DreamRunStatus.RUNNING.value, DreamRunStatus.ROLLING_BACK.value)
                    ),
                )
            )
            if other:
                return False
            states = (
                (DreamRunStatus.CANCELLED, DreamRunStatus.PARTIAL_FAILED, DreamRunStatus.COMPLETED)
                if retry
                else (DreamRunStatus.PLANNED, DreamRunStatus.CANCELLED)
            )
            run = await active.scalar(
                select(MemoryDreamRunModel).where(
                    MemoryDreamRunModel.public_id == public_id,
                    MemoryDreamRunModel.status.in_(states),
                )
            )
            if run is None:
                return False
            if retry:
                cluster = MemoryDreamClusterModel
                queued = await active.execute(
                    update(cluster)
                    .where(
                        cluster.run_id == run.id,
                        or_(
                            cluster.status == DreamClusterStatus.FAILED,
                            (cluster.status == DreamClusterStatus.SKIPPED)
                            & (cluster.error_category == "budget_deferred"),
                        ),
                    )
                    .values(
                        status=DreamClusterStatus.PENDING.value,
                        error_category=None,
                        completed_at=None,
                        updated_at=now,
                    )
                )
                if not cast(CursorResult[Any], queued).rowcount:
                    return False
                # Older retries incremented the run counters again. Derive the
                # current outcome from its original groups, keeping all attempts.
                run.completed_clusters = (
                    await active.scalar(
                        select(func.count())
                        .select_from(cluster)
                        .where(
                            cluster.run_id == run.id,
                            cluster.status.in_(
                                (DreamClusterStatus.COMPLETED, DreamClusterStatus.SKIPPED)
                            ),
                        )
                    )
                    or 0
                )
                run.failed_clusters = 0
                run.statistics_json = func.json_set(
                    MemoryDreamRunModel.statistics_json, "$.budget_deferred_clusters", 0
                )
            run.status = DreamRunStatus.RUNNING.value
            run.started_at = run.started_at or now
            run.cancelled_at = run.completed_at = run.error_category = None
            run.updated_at = now
            await active.flush()
        return True

    async def active_run(self) -> DreamRun | None:
        """Execution needs the current plan, not a recount after every group."""
        async with self.database.read_session() as session:
            row = await session.scalar(
                select(MemoryDreamRunModel)
                .where(MemoryDreamRunModel.status == DreamRunStatus.RUNNING.value)
                .order_by(MemoryDreamRunModel.created_at)
                .limit(1)
            )
        return self._run(row, row.failed_clusters, None) if row is not None else None

    async def slot_unavailable(self, scheduled_slot: str) -> bool:
        """A running run defers the slot; a run already holding it, whatever its status,
        uses it up, as ``uq_memory_dream_runs_scheduled_slot`` says."""
        async with self.database.read_session() as session:
            return (
                await session.scalar(
                    select(MemoryDreamRunModel.id)
                    .where(
                        or_(
                            MemoryDreamRunModel.status == DreamRunStatus.RUNNING.value,
                            MemoryDreamRunModel.scheduled_slot == scheduled_slot,
                        )
                    )
                    .limit(1)
                )
                is not None
            )

    async def claim_next_cluster(self, run_public_id: str) -> DreamCluster | None:
        now = datetime.now(UTC)
        async with self.database.immediate_session() as session:
            run = await session.scalar(
                select(MemoryDreamRunModel).where(
                    MemoryDreamRunModel.public_id == run_public_id,
                    MemoryDreamRunModel.status == DreamRunStatus.RUNNING.value,
                )
            )
            if run is None:
                return None
            row = await session.scalar(
                select(MemoryDreamClusterModel)
                .where(
                    MemoryDreamClusterModel.run_id == run.id,
                    MemoryDreamClusterModel.status == DreamClusterStatus.PENDING.value,
                )
                .order_by(MemoryDreamClusterModel.id)
                .limit(1)
            )
            if row is None:
                return None
            row.status = DreamClusterStatus.PROCESSING.value
            row.attempts += 1
            row.error_category = None
            row.updated_at = now
            await session.flush()
        return self._cluster(row)

    async def reserve_model_call(
        self,
        *,
        run_public_id: str,
        cluster_id: int,
        maximum: int | Callable[[], int],
    ) -> bool:
        """Persist one actual API attempt before issuing it, including failed attempts."""

        now = datetime.now(UTC)
        async with self.database.immediate_session() as session:
            row = (
                await session.execute(
                    select(MemoryDreamRunModel, MemoryDreamClusterModel)
                    .join(
                        MemoryDreamClusterModel,
                        MemoryDreamClusterModel.run_id == MemoryDreamRunModel.id,
                    )
                    .where(
                        MemoryDreamRunModel.public_id == run_public_id,
                        MemoryDreamRunModel.status == DreamRunStatus.RUNNING.value,
                        MemoryDreamClusterModel.id == cluster_id,
                        MemoryDreamClusterModel.status == DreamClusterStatus.PROCESSING.value,
                    )
                )
            ).one_or_none()
            if row is None:
                return False
            run, cluster = row
            # A limit change can commit while the request waits for this writer.
            if run.model_calls >= (maximum() if callable(maximum) else maximum):
                return False
            run.model_calls += 1
            run.updated_at = now
            cluster.model_calls += 1
            cluster.updated_at = now
        return True

    async def finish_cluster(
        self,
        cluster_id: int,
        *,
        status: DreamClusterStatus,
        operation_count: int,
        error_category: str | None = None,
    ) -> None:
        now = datetime.now(UTC)
        async with self.database.immediate_session() as session:
            row = await session.get(MemoryDreamClusterModel, cluster_id)
            if row is None:
                return
            row.status = status.value
            row.operation_count = operation_count
            row.error_category = error_category[:64] if error_category else None
            row.updated_at = now
            row.completed_at = now if status is not DreamClusterStatus.FAILED else None
            run = await session.get(MemoryDreamRunModel, row.run_id)
            if run is not None:
                if error_category == "budget_deferred":
                    run.statistics_json = func.json_set(
                        MemoryDreamRunModel.statistics_json,
                        "$.budget_deferred_clusters",
                        func.coalesce(
                            func.json_extract(
                                MemoryDreamRunModel.statistics_json, "$.budget_deferred_clusters"
                            ),
                            0,
                        )
                        + 1,
                    )
                elif status in {
                    DreamClusterStatus.COMPLETED,
                    DreamClusterStatus.SKIPPED,
                }:
                    run.completed_clusters += 1
                elif status == DreamClusterStatus.FAILED:
                    run.failed_clusters += 1
                    run.error_category = row.error_category
                run.updated_at = now

    async def finalize_run(self, public_id: str) -> DreamRun | None:
        skill_seats = DEFAULT_SKILL_SEATS
        if self._runtime_config is not None:
            limit = await self._runtime_config.get_effective("memory.skill_directory_seats")
            skill_seats = cast(int, limit.value)
        async with self.database.immediate_session() as session:
            row = await session.scalar(
                select(MemoryDreamRunModel).where(MemoryDreamRunModel.public_id == public_id)
            )
            if row is None:
                return None
            cluster = MemoryDreamClusterModel
            pending, failed, stale = (
                await session.execute(
                    select(
                        func.count().filter(
                            cluster.status.in_(
                                (
                                    DreamClusterStatus.PENDING.value,
                                    DreamClusterStatus.PROCESSING.value,
                                )
                            )
                        ),
                        func.count().filter(cluster.status == DreamClusterStatus.FAILED),
                        func.count().filter(cluster.status == DreamClusterStatus.STALE),
                    ).where(cluster.run_id == row.id)
                )
            ).one()
            if not pending and row.status == DreamRunStatus.RUNNING.value:
                # Only a real finalization publishes newly recorded facts. The
                # immutable audit sequence covers late evidence and Dream's own
                # outputs, even on an empty plan. A duplicate finalizer does nothing.
                # Expiry can happen without a state transition. Keep the
                # publication time even if a retry resets completed_at.
                now = datetime.now(UTC)
                row.published_at = now
                row.published_state_event_id = (
                    await session.scalar(select(func.max(MemoryFactStateEventModel.id))) or 0
                )
                # Reveal the prepared selections together. These predicates
                # cover only edited rows (partial indexes), not fact history.
                for column in (
                    MemoryResidentSetModel.prompt_before_json,
                    MemoryProfileModel.prompt_before_version,
                    MemoryEpisodeIndexModel.prompt_before_json,
                    MemoryFactModel.prompt_before_title,
                ):
                    await session.execute(
                        update(column.class_).where(column.is_not(None)).values({column: None})
                    )
                await session.execute(delete(MemoryPromptMembersModel))
                await publish_directories(session, seats=skill_seats, now=now)
                row.status = (
                    DreamRunStatus.PARTIAL_FAILED.value
                    if failed
                    else DreamRunStatus.COMPLETED.value
                )
                row.completed_at = now
                row.updated_at = now
                await session.flush()
        return self._run(row, failed, stale)

    async def cancel(self, public_id: str, *, session: AsyncSession | None = None) -> bool:
        now = datetime.now(UTC)
        async with optional_session(self.database, session, write=True) as active:
            result = await active.execute(
                update(MemoryDreamRunModel)
                .where(
                    MemoryDreamRunModel.public_id == public_id,
                    MemoryDreamRunModel.status.in_(
                        (DreamRunStatus.PLANNED.value, DreamRunStatus.RUNNING.value)
                    ),
                )
                .values(
                    status=DreamRunStatus.CANCELLED.value,
                    cancelled_at=now,
                    updated_at=now,
                )
            )
        return bool(cast(CursorResult[Any], result).rowcount)

    async def reset_processing_after_restart(self) -> int:
        """Recover bounded batches from committed operations, without replaying effects."""
        recovered = 0
        while True:
            async with self.database.read_session() as reader:
                identities = tuple(
                    await reader.scalars(
                        select(MemoryDreamClusterModel.id)
                        .where(
                            MemoryDreamClusterModel.status == DreamClusterStatus.PROCESSING.value
                        )
                        .order_by(MemoryDreamClusterModel.id)
                        .limit(128)
                    )
                )
            if not identities:
                return recovered

            async def recover_page(
                session: AsyncSession, identities: tuple[int, ...] = identities
            ) -> int:
                rows = tuple(
                    await session.scalars(
                        select(MemoryDreamClusterModel).where(
                            MemoryDreamClusterModel.id.in_(identities),
                            MemoryDreamClusterModel.status == DreamClusterStatus.PROCESSING.value,
                        )
                    )
                )
                if not rows:
                    return 0
                committed: dict[int, int] = {
                    int(row[0]): int(row[1])
                    for row in (
                        await session.execute(
                            select(MemoryDreamOperationModel.cluster_id, func.count())
                            .where(
                                MemoryDreamOperationModel.cluster_id.in_([row.id for row in rows]),
                                MemoryDreamOperationModel.status
                                == DreamOperationStatus.COMMITTED.value,
                            )
                            .group_by(MemoryDreamOperationModel.cluster_id)
                        )
                    ).all()
                }
                runs = {
                    run.id: run
                    for run in await session.scalars(
                        select(MemoryDreamRunModel).where(
                            MemoryDreamRunModel.id.in_({row.run_id for row in rows})
                        )
                    )
                }
                applied = set(
                    await session.scalars(
                        select(MemoryDreamClusterPreviewModel.cluster_id).where(
                            MemoryDreamClusterPreviewModel.cluster_id.in_(identities),
                            MemoryDreamClusterPreviewModel.status == "applied",
                        )
                    )
                )
                now = datetime.now(UTC)
                for row in rows:
                    row.updated_at = now
                    count = int(committed.get(row.id, 0))
                    if count or row.id in applied:
                        row.status = DreamClusterStatus.COMPLETED.value
                        row.operation_count = count
                        row.error_category = "recovered_committed_operation"
                        row.completed_at = now
                        run = runs.get(row.run_id)
                        if run is not None:
                            run.completed_clusters += 1
                            run.updated_at = now
                    else:
                        row.status = DreamClusterStatus.PENDING.value
                        row.error_category = "process_restart"
                return len(rows)

            # This page restores bounded execution metadata from durable receipts;
            # it neither prepares fact evidence nor replays model work. Acquire the
            # writer before reading current state, avoiding a deferred-read upgrade
            # that returns SQLITE_BUSY immediately when another worker is writing.
            async with self.database.immediate_session() as writer:
                recovered += await recover_page(writer)

    async def create_operation(
        self,
        *,
        cluster_id: int,
        action_index: int,
        operation_type: DreamOperationType,
        source_facts: tuple[MemoryFact, ...],
        anchor_fact_id: int | None,
        session: AsyncSession,
        decision_focuses: tuple[str | None, ...] = (),
        public_id: str | None = None,
    ) -> MemoryDreamOperationModel:
        now = datetime.now(UTC)
        row = MemoryDreamOperationModel(
            public_id=public_id or str(uuid.uuid4()),
            cluster_id=cluster_id,
            action_index=action_index,
            operation_type=operation_type.value,
            status=DreamOperationStatus.PROCESSING.value,
            anchor_fact_id=anchor_fact_id,
            output_fact_id=None,
            source_fact_ids_json=json.dumps([item.id for item in source_facts]),
            decision_focuses_json=json.dumps(decision_focuses, ensure_ascii=False),
            added_evidence_ids_json="[]",
            added_relation_ids_json="[]",
            result_signature=None,
            created_at=now,
            committed_at=None,
            rolled_back_at=None,
        )
        session.add(row)
        await session.flush()
        for position, fact in enumerate(source_facts):
            session.add(
                MemoryDreamOperationSourceModel(
                    operation_id=row.id,
                    fact_id=fact.id,
                    position=position,
                    before_status=fact.status.value,
                    before_conflict_state=fact.conflict_state.value,
                    before_invalidated_reason=(
                        fact.invalidated_reason.value if fact.invalidated_reason else None
                    ),
                    before_authority=fact.authority.value,
                    before_confidence=fact.confidence,
                    before_last_confirmed_at=fact.last_confirmed_at,
                    before_signature=fact_signature(fact),
                    after_signature=None,
                )
            )
        await session.flush()
        return row

    @staticmethod
    async def commit_operation(
        operation_id: int,
        *,
        output_fact_id: int | None,
        output_results: tuple[tuple[int, str], ...],
        added_evidence_ids: tuple[int, ...],
        added_relation_ids: tuple[int, ...],
        result_signature: str | None,
        source_signatures: dict[int, str],
        session: AsyncSession,
    ) -> None:
        await session.execute(
            update(MemoryDreamOperationModel)
            .where(MemoryDreamOperationModel.id == operation_id)
            .values(
                status=DreamOperationStatus.COMMITTED.value,
                output_fact_id=output_fact_id,
                added_evidence_ids_json=json.dumps(added_evidence_ids),
                added_relation_ids_json=json.dumps(added_relation_ids),
                result_signature=result_signature,
                committed_at=datetime.now(UTC),
            )
        )
        for fact_id, signature in source_signatures.items():
            await session.execute(
                update(MemoryDreamOperationSourceModel)
                .where(
                    MemoryDreamOperationSourceModel.operation_id == operation_id,
                    MemoryDreamOperationSourceModel.fact_id == fact_id,
                )
                .values(after_signature=signature)
            )
        for position, (fact_id, signature) in enumerate(output_results):
            session.add(
                MemoryDreamOperationResultModel(
                    operation_id=operation_id,
                    fact_id=fact_id,
                    position=position,
                    result_signature=signature,
                )
            )
        await session.flush()

    async def cluster_facts(self, cluster: DreamCluster) -> tuple[MemoryFact, ...]:
        async with self.database.read_session() as session:
            facts = {
                fact.id: fact
                for fact in await self._facts.get_facts(cluster.fact_ids, session=session)
            }
        if any(fact_id not in facts for fact_id in cluster.fact_ids):
            return ()
        return tuple(facts[fact_id] for fact_id in cluster.fact_ids)

    async def save_preview(
        self,
        *,
        cluster_id: int,
        source_fingerprint: str,
        proposal: BaseModel,
        model_calls: int,
        source_characters: int,
        output_characters: int,
    ) -> str:
        """Persist one immutable proposal and supersede older ready proposals."""

        now = datetime.now(UTC)
        public_id = str(uuid.uuid4())
        proposal_json = proposal.model_dump_json()
        async with self.database.immediate_session() as session:
            await session.execute(
                update(MemoryDreamClusterPreviewModel)
                .where(
                    MemoryDreamClusterPreviewModel.cluster_id == cluster_id,
                    MemoryDreamClusterPreviewModel.status == "ready",
                )
                .values(status="superseded")
            )
            session.add(
                MemoryDreamClusterPreviewModel(
                    public_id=public_id,
                    cluster_id=cluster_id,
                    source_fingerprint=source_fingerprint,
                    proposal_json=proposal_json,
                    schema_version=_DREAM_PREVIEW_SCHEMA_VERSION,
                    model_calls=model_calls,
                    source_characters=source_characters,
                    output_characters=output_characters,
                    status="ready",
                    created_at=now,
                    applied_at=None,
                )
            )
        return public_id

    async def ready_preview[Proposal: BaseModel](
        self,
        proposal_type: type[Proposal],
        *,
        cluster_id: int,
        source_fingerprint: str,
        public_id: str | None = None,
    ) -> tuple[int, str, Proposal] | None:
        """Return the exact ready proposal, marking incompatible snapshots stale."""

        async with self.database.read_session() as reader:
            rows = tuple(
                (
                    await reader.execute(
                        select(
                            MemoryDreamClusterPreviewModel.id,
                            MemoryDreamClusterPreviewModel.public_id,
                            MemoryDreamClusterPreviewModel.source_fingerprint,
                            MemoryDreamClusterPreviewModel.schema_version,
                            MemoryDreamClusterPreviewModel.proposal_json,
                        )
                        .where(
                            MemoryDreamClusterPreviewModel.cluster_id == cluster_id,
                            MemoryDreamClusterPreviewModel.status == "ready",
                            *(
                                [MemoryDreamClusterPreviewModel.public_id == public_id]
                                if public_id is not None
                                else []
                            ),
                        )
                        .order_by(MemoryDreamClusterPreviewModel.id.desc())
                    )
                ).all()
            )
        stale = []
        selected = None
        for row in rows:
            if (
                row.source_fingerprint != source_fingerprint
                or row.schema_version != _DREAM_PREVIEW_SCHEMA_VERSION
            ):
                stale.append(row.id)
                continue
            selected = row.id, row.public_id, proposal_type.model_validate_json(row.proposal_json)
            break
        if stale:
            async with self.database.immediate_session() as writer:
                await writer.execute(
                    update(MemoryDreamClusterPreviewModel)
                    .where(
                        MemoryDreamClusterPreviewModel.id.in_(stale),
                        MemoryDreamClusterPreviewModel.status == "ready",
                    )
                    .values(status="stale")
                )
        return selected

    async def stale_previews(self, cluster_id: int) -> None:
        async with self.database.immediate_session() as session:
            await session.execute(
                update(MemoryDreamClusterPreviewModel)
                .where(
                    MemoryDreamClusterPreviewModel.cluster_id == cluster_id,
                    MemoryDreamClusterPreviewModel.status == "ready",
                )
                .values(status="stale")
            )

    @staticmethod
    async def mark_preview_applied(preview_id: int, *, session: AsyncSession) -> None:
        result = await session.execute(
            update(MemoryDreamClusterPreviewModel)
            .where(
                MemoryDreamClusterPreviewModel.id == preview_id,
                MemoryDreamClusterPreviewModel.status == "ready",
            )
            .values(status="applied", applied_at=datetime.now(UTC))
        )
        if not cast(CursorResult[Any], result).rowcount:
            raise RuntimeError("dream_preview_changed")

    async def health(self, *, enabled: bool) -> DreamHealth:
        async with self.database.read_session() as session:
            active = await session.scalar(
                select(MemoryDreamRunModel)
                .where(MemoryDreamRunModel.status == DreamRunStatus.RUNNING.value)
                .order_by(MemoryDreamRunModel.created_at)
                .limit(1)
            )
            runs, clusters = MemoryDreamRunModel, MemoryDreamClusterModel
            pending, planned = (
                await session.execute(
                    select(
                        func.count().filter(runs.status == DreamRunStatus.RUNNING),
                        func.count().filter(runs.status == DreamRunStatus.PLANNED),
                    )
                    .select_from(clusters)
                    .join(runs, runs.id == clusters.run_id)
                    .where(clusters.status == DreamClusterStatus.PENDING)
                )
            ).one()
            failed = int(
                await session.scalar(
                    select(func.count())
                    .select_from(MemoryDreamClusterModel)
                    .where(MemoryDreamClusterModel.status == DreamClusterStatus.FAILED.value)
                )
                or 0
            )
            latest = await session.scalar(
                select(MemoryDreamRunModel)
                .where(MemoryDreamRunModel.completed_at.is_not(None))
                .order_by(MemoryDreamRunModel.completed_at.desc())
                .limit(1)
            )
            # A stale group used to overwrite the run's error, even when
            # another group really failed. Resolve the actual failed attempt.
            failure = None
            if latest is not None and latest.error_category is not None:
                failure = await session.scalar(
                    select(clusters)
                    .where(
                        clusters.run_id == latest.id, clusters.status == DreamClusterStatus.FAILED
                    )
                    .order_by(clusters.updated_at.desc(), clusters.id.desc())
                    .limit(1)
                )
            preview_ready = int(
                await session.scalar(
                    select(func.count())
                    .select_from(MemoryDreamClusterPreviewModel)
                    .where(MemoryDreamClusterPreviewModel.status == "ready")
                )
                or 0
            )
            preview_stale = int(
                await session.scalar(
                    select(func.count())
                    .select_from(MemoryDreamClusterPreviewModel)
                    .where(MemoryDreamClusterPreviewModel.status == "stale")
                )
                or 0
            )
            compaction_rows = (
                await session.execute(
                    select(
                        MemoryEvidenceCompactionItemModel.status,
                        func.count(MemoryEvidenceCompactionItemModel.id),
                    ).group_by(MemoryEvidenceCompactionItemModel.status)
                )
            ).all()
            compaction_counts = {str(row[0]): int(row[1]) for row in compaction_rows}
            compaction_latest = await session.scalar(
                select(MemoryEvidenceCompactionRunModel)
                .order_by(MemoryEvidenceCompactionRunModel.id.desc())
                .limit(1)
            )
            unreviewed = await self._unreviewed_facts(session)
            undistilled = int(
                await session.scalar(
                    select(func.count()).select_from(self._pending_ids().subquery())
                )
                or 0
            )
        return DreamHealth(
            enabled=enabled,
            running=active is not None,
            active_run_id=active.public_id if active is not None else None,
            pending_clusters=pending,
            planned_clusters=planned,
            failed_clusters=failed,
            last_completed_at=latest.completed_at if latest is not None else None,
            last_error_category=failure.error_category if failure is not None else None,
            last_failure_id=f"{failure.id}:{failure.attempts}" if failure is not None else None,
            preview_ready=preview_ready,
            preview_stale=preview_stale,
            compaction_pending=(
                compaction_counts.get("pending", 0) + compaction_counts.get("processing", 0)
            ),
            compaction_completed=compaction_counts.get("completed", 0),
            compaction_skipped=compaction_counts.get("skipped", 0),
            compaction_failed=compaction_counts.get("failed", 0),
            compaction_evidence_before=(
                compaction_latest.evidence_before if compaction_latest is not None else 0
            ),
            compaction_evidence_after=(
                compaction_latest.evidence_after if compaction_latest is not None else 0
            ),
            compaction_last_error_category=(
                compaction_latest.error_category if compaction_latest is not None else None
            ),
            unreviewed_facts=unreviewed,
            undistilled_episodes=undistilled,
        )

    async def committed_operation_ids(self, run_public_id: str) -> tuple[str, ...]:
        async with self.database.read_session() as session:
            return tuple(
                await session.scalars(
                    select(MemoryDreamOperationModel.public_id)
                    .join(
                        MemoryDreamClusterModel,
                        MemoryDreamClusterModel.id == MemoryDreamOperationModel.cluster_id,
                    )
                    .join(
                        MemoryDreamRunModel,
                        MemoryDreamRunModel.id == MemoryDreamClusterModel.run_id,
                    )
                    .where(
                        MemoryDreamRunModel.public_id == run_public_id,
                        MemoryDreamOperationModel.status == DreamOperationStatus.COMMITTED.value,
                    )
                    .order_by(MemoryDreamOperationModel.id.desc())
                )
            )

    async def mark_run_rolling_back(self, public_id: str) -> bool:
        now = datetime.now(UTC)
        async with self.database.immediate_session() as session:
            result = await session.execute(
                update(MemoryDreamRunModel)
                .where(
                    MemoryDreamRunModel.public_id == public_id,
                    MemoryDreamRunModel.status.in_(
                        (
                            DreamRunStatus.COMPLETED.value,
                            DreamRunStatus.PARTIAL_FAILED.value,
                            DreamRunStatus.CANCELLED.value,
                            DreamRunStatus.ROLLING_BACK.value,
                        )
                    ),
                )
                .values(
                    status=DreamRunStatus.ROLLING_BACK.value,
                    updated_at=now,
                )
            )
        return bool(cast(CursorResult[Any], result).rowcount)

    async def mark_run_rolled_back(self, public_id: str) -> None:
        now = datetime.now(UTC)
        async with self.database.immediate_session() as session:
            await session.execute(
                update(MemoryDreamRunModel)
                .where(MemoryDreamRunModel.public_id == public_id)
                .values(
                    status=DreamRunStatus.ROLLED_BACK.value,
                    rolled_back_at=now,
                    updated_at=now,
                )
            )

    @staticmethod
    def _run(
        row: MemoryDreamRunModel,
        failed: int = 0,
        stale: int | None = 0,
        *,
        statistics: DreamPlanStatistics | None = None,
    ) -> DreamRun:
        return DreamRun(
            public_id=row.public_id,
            mode=DreamRunMode(row.mode),
            status=DreamRunStatus(row.status),
            scheduled_slot=row.scheduled_slot,
            snapshot_max_fact_id=row.snapshot_max_fact_id,
            snapshot_created_at=row.snapshot_created_at,
            statistics=statistics
            if statistics is not None
            else DreamPlanStatistics.model_validate_json(row.statistics_json),
            organize_planned=row.organize_planned_at is not None,
            model_calls=row.model_calls,
            completed_clusters=row.completed_clusters,
            failed_clusters=failed,
            stale_clusters=stale,
            error_category=row.error_category,
            created_at=row.created_at,
            updated_at=row.updated_at,
            started_at=row.started_at,
            completed_at=row.completed_at,
            published_at=row.published_at,
            cancelled_at=row.cancelled_at,
            rolled_back_at=row.rolled_back_at,
        )

    @staticmethod
    def _cluster(row: MemoryDreamClusterModel) -> DreamCluster:
        return DreamCluster(
            id=row.id,
            run_id=row.run_id,
            cluster_key=row.cluster_key,
            partition_key=row.partition_key,
            bot_user_id=row.bot_user_id,
            kind=row.kind,
            step=DreamStep(row.step),
            status=DreamClusterStatus(row.status),
            fact_ids=tuple(int(item) for item in json.loads(row.fact_ids_json)),
            fingerprint=row.fingerprint,
            attempts=row.attempts,
            model_calls=row.model_calls,
            operation_count=row.operation_count,
            error_category=row.error_category,
        )
