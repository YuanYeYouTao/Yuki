"""Memory Dream partition, mutation, provenance, and rollback contracts."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.exc import OperationalError
from tests.conftest import make_settings
from tests.support.canonical_identity import ensure_presence
from tests.support.correctness_wire import wire
from tests.support.event_seed import seed_event
from tests.support.model_executor import InjectedModelExecutor

from yuki.concurrency import ConcurrencyManager
from yuki.domain.conversations import ScopeType
from yuki.domain.messages import ChatResponse, ToolCall, ToolFunction
from yuki.identity.db_models import (
    CanonicalPersonModel,
    CanonicalSpaceModel,
    IdentityBindingModel,
    SpaceBindingModel,
)
from yuki.llm.fake import FakeLLMProvider
from yuki.memory.claim_processor import MemoryClaimProcessor
from yuki.memory.dream.db_models import (
    MemoryDreamClusterPreviewModel,
    MemoryDreamOperationModel,
    MemoryDreamOperationResultModel,
)
from yuki.memory.dream.models import (
    DreamAction,
    DreamOperationStatus,
    DreamOperationType,
    DreamPlanStatistics,
    DreamRecomposeOutput,
    DreamRunMode,
)
from yuki.memory.dream.repository import (
    DreamCandidate,
    DreamCandidateLoad,
    DreamRepository,
    fact_signature,
)
from yuki.memory.dream.service import DreamService
from yuki.memory.dream.worker import DreamWorker
from yuki.memory.embedding.codec import Float32VectorCodec
from yuki.memory.embedding.models import EmbeddingProviderProfile, EmbeddingVector
from yuki.memory.embedding.repository import MemoryEmbeddingRepository
from yuki.memory.embedding.text import EmbeddingDocumentBuilder
from yuki.memory.enums import (
    MemoryAuthority,
    MemoryConflictState,
    MemoryEvidenceRelation,
    MemoryFactRelationType,
    MemoryKind,
    MemoryScopeType,
    MemorySourceType,
    MemoryStatus,
    SelfMemoryVisibility,
)
from yuki.memory.models import (
    MemoryEvidenceCreate,
    MemoryFact,
    MemoryFactCreate,
)
from yuki.memory.mutation.service import DreamRecomposePlan, MemoryMutationService
from yuki.memory.partition import (
    resolve_active_space_id,
    resolve_fact_canonical_owners,
)
from yuki.memory.repository import MemoryFactRepository
from yuki.memory.resident import ResidentMemory
from yuki.memory.resident_selection import ResidentSelection
from yuki.memory.service import MemoryFactService
from yuki.model_runtime.structured import StructuredTaskRunner
from yuki.persistence.database import Database
from yuki.persistence.models import (
    ChatEventModel,
    MemoryEvidenceModel,
    MemoryFactModel,
    MemoryFactRelationModel,
    MemoryMutationReceiptModel,
)
from yuki.persistence.repositories import EventLedgerRepository


def _resident_wiring(database, settings):
    """Dream worker collaborators for the resident selection step."""
    return {
        "resident": ResidentSelection(
            settings=settings,
            database=database,
            resident=ResidentMemory(database),
            models=SimpleNamespace(),
            concurrency=ConcurrencyManager(),
        ),
    }


def _services(
    database: Database,
) -> tuple[MemoryMutationService, MemoryFactService, EventLedgerRepository, DreamRepository]:
    settings = make_settings(database.url)
    facts = MemoryFactService(MemoryFactRepository(database))
    ledger = EventLedgerRepository(database)
    processor = MemoryClaimProcessor(
        settings=settings,
        facts=facts,
    )
    return (
        MemoryMutationService(
            settings=settings,
            facts=facts,
            processor=processor,
            ledger=ledger,
        ),
        facts,
        ledger,
        DreamRepository(database),
    )


async def _fact_with_evidence(
    facts: MemoryFactService,
    ledger: EventLedgerRepository,
    *,
    message_id: str,
    memory_key: str,
    content: str,
    source_type: MemorySourceType = MemorySourceType.AUTOMATIC,
    authority: MemoryAuthority = MemoryAuthority.SELF_REPORT,
    kind: MemoryKind = MemoryKind.FACT,
    scope_type: MemoryScopeType = MemoryScopeType.PERSON_GROUP,
) -> MemoryFact:
    event, _ = await seed_event(
        ledger,
        bot_user_id="8000",
        origin_key=message_id,
        scope_type=ScopeType.GROUP,
        sender_user_id="1001",
        direction="inbound",
        content=content,
        group_id="3001",
    )
    return await facts.remember(
        MemoryFactCreate(
            scope_type=scope_type,
            subject_user_id="1001" if scope_type is MemoryScopeType.PERSON_GROUP else None,
            group_id="3001" if scope_type is MemoryScopeType.PERSON_GROUP else None,
            visibility_type=(
                SelfMemoryVisibility.GROUP if scope_type is MemoryScopeType.SELF else None
            ),
            visibility_group_id="3001" if scope_type is MemoryScopeType.SELF else None,
            kind=kind,
            memory_key=memory_key,
            category="profile",
            content=content,
            source_type=source_type,
            authority=authority,
        ),
        evidence=MemoryEvidenceCreate(
            event_id=event.id,
            source_speaker_user_id="1001",
            relation=(
                MemoryEvidenceRelation.EXPLICIT_COMMAND
                if source_type is MemorySourceType.EXPLICIT
                else MemoryEvidenceRelation.SELF_STATEMENT
            ),
            confidence=1.0,
            authority=authority,
            excerpt=content,
        ),
    )


def _empty_dream_statistics() -> DreamPlanStatistics:
    return DreamPlanStatistics(
        eligible_facts=0,
        ready_facts=0,
        missing_embeddings=0,
        ambiguous_bot_facts=0,
        partitions=0,
        candidate_clusters=0,
        isolated_facts=0,
        estimated_model_calls=0,
    )


async def test_a_chain_of_similar_facts_is_split_into_its_closest_pairs():
    now = datetime(2026, 10, 12, tzinfo=UTC)
    vectors = ((1.0, 0.0), (1.0, 1.0), (0.0, 1.0), (-1.0, 1.0), (-1.0, 0.0))
    candidates = tuple(
        DreamCandidate(
            fact=MemoryFact(
                id=index,
                scope_type=MemoryScopeType.SELF,
                visibility_type=SelfMemoryVisibility.GLOBAL,
                kind=MemoryKind.FACT,
                memory_key=f"chain:{index}",
                category="profile",
                content=f"chain fact {index}",
                normalized_content=f"chain fact {index}",
                importance=3,
                confidence=1,
                source_type=MemorySourceType.AUTOMATIC,
                status=MemoryStatus.ACTIVE,
                created_at=now,
                updated_at=now,
            ),
            bot_user_id="self",
            normalized_vector=Float32VectorCodec.normalize(
                EmbeddingVector(values=values, dimensions=2)
            ),
            signature=f"chain-signature-{index}",
        )
        for index, values in enumerate(vectors, start=1)
    )
    loaded = DreamCandidateLoad(candidates, len(candidates), 0, 0)
    planner = object.__new__(DreamService)
    planner._settings = make_settings("sqlite+aiosqlite:///:memory:").model_copy(
        update={"memory_dream_similarity_threshold": 0.6, "memory_dream_max_cluster_size": 2}
    )
    planner._codec = Float32VectorCodec()
    clusters, isolated = await planner._clusters(loaded, incremental=False)
    assert tuple(tuple(item.fact.id for item in group) for group in clusters) == (
        (1, 2),
        (3, 4),
    )
    # 5 resembles 4, which is taken: it waits for the next plan instead of costing a request.
    assert not isolated

    async def checkpoints():
        return {item.fact.id: item.signature for item in candidates[:-1]}

    planner._repository = SimpleNamespace(checkpoint_map=checkpoints)
    changed_clusters, changed_isolated = await planner._clusters(loaded, incremental=True)
    # Only pairs with the changed fact 5 count; it gets its reviewed neighbour 4.
    assert tuple(tuple(item.fact.id for item in group) for group in changed_clusters) == ((4, 5),)
    assert not changed_isolated


async def test_candidate_provenance_includes_hidden_bot_and_cluster_preserves_original_ids(
    database,
):
    mutations, facts, ledger, dreams = _services(database)
    sources = tuple(
        [
            await _fact_with_evidence(
                facts,
                ledger,
                message_id=f"full-provenance-{index}",
                memory_key=f"full-provenance:{index}",
                content=f"original source {index}",
            )
            for index in range(2)
        ]
    )
    async with database.immediate_session() as session:
        await ensure_presence(session, "88002")
    hidden, _ = await seed_event(
        ledger,
        bot_user_id="88002",
        origin_key="hidden-other-bot",
        scope_type=ScopeType.GROUP,
        sender_user_id="1001",
        direction="inbound",
        content="hidden provenance",
        group_id="3001",
    )
    documents = EmbeddingDocumentBuilder(template_version=1, max_characters=4000)
    profile = await MemoryEmbeddingRepository(database).ensure_profile(
        EmbeddingProviderProfile(
            provider_id="fake",
            model_id="provenance",
            dimensions=2,
            document_template_version=1,
            endpoint_identity="https://example.invalid/provenance",
        )
    )
    now = datetime.now(UTC)
    async with database.immediate_session() as session:
        await session.execute(
            update(ChatEventModel)
            .where(ChatEventModel.id == hidden.id)
            .values(suppression_status="duplicate", utterance_fingerprint="c" * 64)
        )
        session.add(
            MemoryEvidenceModel(
                fact_id=sources[0].id,
                event_id=hidden.id,
                source_speaker_user_id="1001",
                relation="self_statement",
                confidence=1,
                authority="self_report",
                excerpt="hidden provenance",
                created_at=now,
            )
        )
        await MemoryEmbeddingRepository.store_vectors(
            session,
            profile_id=profile.id,
            records=[
                dict(
                    fact_id=fact.id,
                    profile_id=profile.id,
                    content_hash=documents.content_hash(fact),
                    vector_blob=Float32VectorCodec().encode(
                        EmbeddingVector(values=(1.0, 0.0), dimensions=2)
                    ),
                    created_at=now,
                    updated_at=now,
                )
                for fact in sources
            ],
        )
    loaded = await dreams.load_candidates(profile_id=profile.id, dimensions=2, documents=documents)
    assert [item.fact.id for item in loaded.candidates] == [fact.id for fact in sources]
    assert loaded.eligible_facts == 2 and loaded.missing_embeddings == 0
    assert loaded.ambiguous_bot_facts == 1
    assert loaded.candidates[0].fact.evidence_count == 1
    assert {item.partition_identity for item in loaded.candidates} == {
        loaded.candidates[0].partition_identity
    }
    original_ids = (sources[1].id, sources[0].id)
    cluster = SimpleNamespace(fact_ids=original_ids)
    assert tuple(fact.id for fact in await dreams.cluster_facts(cluster)) == original_ids
    assert await dreams.cluster_facts(SimpleNamespace(fact_ids=(*original_ids, 999999))) == ()
    service = object.__new__(DreamService)
    service._settings, service._facts, service._mutations = (
        make_settings(database.url),
        facts,
        mutations,
    )
    payload, ref_map, fingerprint = await service._input(sources)
    async with database.read_session() as session:
        await facts.repository.prepare_evidence_rows(original_ids, session=session)
        prepared_payload, prepared_map, prepared_fingerprint = await service._input(
            sources, session=session
        )
    assert prepared_payload == payload and prepared_map == ref_map
    assert prepared_fingerprint == fingerprint


@asynccontextmanager
async def _dream_writer(facts, mutations, sources, *, anchor_id, outputs=()):
    async with facts.repository.database.read_session() as reader:
        prepared = await facts.prepare_write(
            tuple(fact.id for fact in sources), targets=sources, session=reader
        )
        await mutations.prepare_dream_evidence(
            sources, anchor_fact_id=anchor_id, recompose_outputs=outputs, session=reader
        )
    async with facts.repository.write_session(prepared) as writer:
        yield writer


async def _rollback(facts, mutations, public_id):
    async with facts.repository.database.read_session() as reader:
        prepared = await mutations.prepare_dream_rollback(public_id, session=reader)
    if prepared is None:
        return ()
    async with facts.repository.write_session(prepared.evidence) as writer:
        return await mutations.rollback_dream_operation(
            public_id=public_id, prepared=prepared, session=writer
        )


@pytest.mark.asyncio
async def test_dream_worker_recovers_disabled_owner_same_run_and_preserves_actual_calls(
    database, monkeypatch
):
    mutations, facts, ledger, dreams = _services(database)
    source = await _fact_with_evidence(
        facts,
        ledger,
        message_id="disabled-owner-restart",
        memory_key="self:experience",
        content="我记得这段共同经历",
        scope_type=MemoryScopeType.SELF,
    )
    provider = FakeLLMProvider(
        responder=lambda request: ChatResponse(
            latency_seconds=0,
            content="",
            tool_calls=(
                ToolCall(
                    id="dream-decision",
                    function=ToolFunction(
                        name=request.tools[0].name,
                        arguments=json.dumps(
                            {
                                "actions": [
                                    {
                                        "operation": "synthesize",
                                        "source_refs": ["memory_1"],
                                        "anchor_ref": "memory_1",
                                        "content": "我记得我们的共同经历",
                                        "importance": 4,
                                    }
                                ]
                            },
                            ensure_ascii=False,
                        ),
                    ),
                ),
            ),
        )
    )
    service = object.__new__(DreamService)
    settings = make_settings(database.url).model_copy(
        update={
            "memory_dream_enabled": True,
            "memory_dream_timezone": "UTC",
            "memory_dream_schedule_hour": (datetime.now(UTC).hour + 1) % 24,
            "memory_dream_poll_seconds": 0.01,
        }
    )
    service._settings = settings
    service._facts, service._mutations, service._repository = facts, mutations, dreams
    case = SimpleNamespace(provider=provider, runner=SimpleNamespace())
    client, captured = wire(case, "chat")
    service._structured = StructuredTaskRunner(case.runner._models)
    service._concurrency = ConcurrencyManager()
    run = await dreams.create_run(
        mode=DreamRunMode.FULL,
        statistics=_empty_dream_statistics(),
        clusters=(
            (
                "restart",
                "partition",
                "8000",
                "fact",
                (source.id,),
                service._cluster_fingerprint((source,)),
            ),
        ),
        snapshot_max_fact_id=source.id,
        actor_user_id=None,
        scheduled_slot=None,
    )
    assert await dreams.start_run(run.public_id)
    async with database.immediate_session() as session:
        await session.execute(update(CanonicalSpaceModel).values(enabled=False))
    resolver = facts.requested_target_owners

    async def legacy_transport_resolution(target, *, session):
        await resolve_active_space_id(session, target.visibility_group_id)

    # Reproduce the old resolver against a real disabled owner after Provider success.
    monkeypatch.setattr(facts, "requested_target_owners", legacy_transport_resolution)
    failed_worker = DreamWorker(
        settings=settings,
        repository=dreams,
        service=service,
        **_resident_wiring(database, settings),
    )
    await failed_worker._drain_active()
    assert len(provider.requests) == 1
    before = await dreams.run_page(run.public_id)
    before_run = await dreams.get_run(run.public_id)
    cluster_id = before.clusters[0].id
    assert before_run.model_calls == 1 and before.clusters[0].model_calls == 1
    assert before_run.status.value == "partial_failed" and not before.operations
    assert before.clusters[0].status.value == "failed"
    assert before.clusters[0].error_category == "MemoryPartitionResolutionError"
    async with database.read_session() as reader:
        ready = await reader.scalar(
            select(func.count())
            .select_from(MemoryDreamClusterPreviewModel)
            .where(
                MemoryDreamClusterPreviewModel.cluster_id == cluster_id,
                MemoryDreamClusterPreviewModel.status == "ready",
            )
        )
    assert ready == 1
    assert (await facts.get_fact(source.id)).status is MemoryStatus.ACTIVE
    monkeypatch.setattr(facts, "requested_target_owners", resolver)
    worker = DreamWorker(
        settings=settings,
        repository=dreams,
        service=service,
        **_resident_wiring(database, settings),
    )
    completed = asyncio.Event()
    finalize = dreams.finalize_run

    async def finalize_and_signal(public_id):
        result = await finalize(public_id)
        completed.set()
        return result

    monkeypatch.setattr(dreams, "finalize_run", finalize_and_signal)
    try:
        await worker.start()
        await worker.retry(run.public_id)
        await asyncio.wait_for(completed.wait(), timeout=5)
        page = await dreams.run_page(run.public_id)
        current_run = await dreams.get_run(run.public_id)
        assert current_run.public_id == run.public_id and current_run.model_calls == 1
        assert page.clusters[0].id == cluster_id and page.clusters[0].attempts == 2
        assert page.clusters[0].model_calls == 1 and len(provider.requests) == len(captured) == 1
        assert len(page.operations) == 1
        output = await facts.get_fact(page.operations[0].output_fact_id)
        assert output.id != source.id and output.status is MemoryStatus.ACTIVE
        assert facts.persisted_target_owners(output) == facts.persisted_target_owners(source)
        assert (await facts.get_fact(source.id)).status is MemoryStatus.SUPERSEDED
        health = await worker.health()
        assert worker._task is not None and not worker._task.done()
        assert health.last_error_category is None
    finally:
        await worker.close()
        await case.runner._models.close()
        await client.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "scope_type", "owner_state"),
    [
        (DreamOperationType.SYNTHESIZE, MemoryScopeType.PERSON_GROUP, "active"),
        (DreamOperationType.KEEP, MemoryScopeType.SELF, "active"),
        (DreamOperationType.CONTEST, MemoryScopeType.PERSON_GROUP, "active"),
        *[
            (DreamOperationType.SYNTHESIZE, scope, state)
            for scope in (MemoryScopeType.PERSON_GROUP, MemoryScopeType.SELF)
            for state in ("space_disabled", "person_disabled", "bindings_disabled")
        ],
    ],
)
async def test_single_source_dream_uses_saved_model_output_and_original_receipt(
    database, operation, owner_state, scope_type
):
    mutations, facts, ledger, dreams = _services(database)
    source = await _fact_with_evidence(
        facts,
        ledger,
        message_id="single-source-synthesis",
        memory_key="drink:coffee",
        content="我喜欢喝不加糖的美式咖啡",
        scope_type=scope_type,
    )
    evidence = (await facts.list_evidence(source.id, limit=10))[0]
    async with database.immediate_session() as session:
        await session.execute(
            update(MemoryFactModel)
            .where(MemoryFactModel.id == source.id)
            .values(last_audited_at=source.created_at)
        )
    source = await facts.get_fact(source.id)
    assert source.last_audited_at is not None
    if owner_state == "bindings_disabled":
        async with database.immediate_session() as session:
            await session.execute(update(IdentityBindingModel).values(status="disabled"))
            await session.execute(update(SpaceBindingModel).values(status="disabled"))
    provider = FakeLLMProvider(
        responder=lambda _: json.dumps(
            {
                "actions": [
                    {
                        "operation": operation.value,
                        "source_refs": ["memory_1"],
                        "anchor_ref": "memory_1",
                        "content": "喜欢无糖美式咖啡",
                        "importance": 4,
                    }
                ]
            },
            ensure_ascii=False,
        )
    )
    service = object.__new__(DreamService)
    service._settings = make_settings(database.url)
    service._facts, service._mutations, service._repository = facts, mutations, dreams
    service._structured = StructuredTaskRunner(InjectedModelExecutor(provider))
    service._concurrency = ConcurrencyManager()
    run = await dreams.create_run(
        mode=DreamRunMode.FULL,
        statistics=_empty_dream_statistics(),
        clusters=(
            (
                "single",
                "partition",
                "8000",
                "fact",
                (source.id,),
                service._cluster_fingerprint((source,)),
            ),
        ),
        snapshot_max_fact_id=source.id,
        actor_user_id=None,
        scheduled_slot=None,
    )
    assert await dreams.start_run(run.public_id)
    cluster = await dreams.claim_next_cluster(run.public_id)
    preview = await service.preview_cluster(run.public_id, cluster.id)
    assert preview.actions[0].source_refs == ("memory_1",)
    async with database.immediate_session() as session:
        if owner_state == "space_disabled":
            await session.execute(update(CanonicalSpaceModel).values(enabled=False))
        elif owner_state == "person_disabled":
            await session.execute(update(CanonicalPersonModel).values(enabled=False))
        persisted = await session.get(MemoryFactModel, source.id)
        assert await resolve_fact_canonical_owners(
            session, persisted
        ) == facts.persisted_target_owners(source)
    assert await service.process_cluster(run, cluster) == (0, 1, True)
    assert len(provider.requests) == 1
    async with database.read_session() as session:
        stored_operation = await session.scalar(select(MemoryDreamOperationModel))
        result = await session.scalar(select(MemoryDreamOperationResultModel))
        receipt = await session.scalar(select(MemoryMutationReceiptModel))
        identities = stored_operation.id, result.fact_id, receipt.id
    replacement = await facts.get_fact(result.fact_id)
    assert facts.persisted_target_owners(replacement) == facts.persisted_target_owners(source)
    if operation is DreamOperationType.SYNTHESIZE:
        assert replacement.id != source.id and replacement.created_at > source.created_at
        assert replacement.last_audited_at is None
        assert replacement.content == "喜欢无糖美式咖啡"
        assert replacement.supersedes_id == source.id and replacement.status is MemoryStatus.ACTIVE
        assert (await facts.get_fact(source.id)).status is MemoryStatus.SUPERSEDED
    else:
        assert replacement.id == source.id and replacement.content == source.content
        assert replacement.status is MemoryStatus.ACTIVE
        assert replacement.conflict_state is (
            MemoryConflictState.CLEAR
            if operation is DreamOperationType.KEEP
            else MemoryConflictState.CONTESTED
        )
    copied = (await facts.list_evidence(replacement.id, limit=10))[0]
    assert (copied.event_id, copied.excerpt, copied.authority, copied.confidence) == (
        evidence.event_id,
        evidence.excerpt,
        evidence.authority,
        evidence.confidence,
    )
    assert await dreams.reset_processing_after_restart() == 1
    assert await dreams.reset_processing_after_restart() == 0
    assert await dreams.claim_next_cluster(run.public_id) is None
    assert len(provider.requests) == 1
    async with database.read_session() as session:
        stored_operation = await session.scalar(select(MemoryDreamOperationModel))
        result = await session.scalar(select(MemoryDreamOperationResultModel))
        receipt = await session.scalar(select(MemoryMutationReceiptModel))
        assert (stored_operation.id, result.fact_id, receipt.id) == identities
        assert await session.scalar(select(func.count(MemoryMutationReceiptModel.id))) == 1
        assert await session.scalar(select(func.count(MemoryEvidenceModel.id))) == (
            2 if operation is DreamOperationType.SYNTHESIZE else 1
        )
    finalized = await dreams.finalize_run(run.public_id)
    assert finalized.status.value == "completed" and finalized.completed_clusters == 1


@pytest.mark.asyncio
async def test_dream_merge_is_atomic_audited_and_reversible(database: Database) -> None:
    mutations, facts, ledger, dreams = _services(database)
    first = await _fact_with_evidence(
        facts,
        ledger,
        message_id="dream-first",
        memory_key="drink:coffee",
        content="我平时喜欢喝美式咖啡",
    )
    second = await _fact_with_evidence(
        facts,
        ledger,
        message_id="dream-second",
        memory_key="preference:americano",
        content="我喜欢不加糖的美式",
    )
    anchor = mutations.select_dream_anchor((first, second))
    run = await dreams.create_run(
        mode=DreamRunMode.FULL,
        statistics=DreamPlanStatistics(
            eligible_facts=2,
            ready_facts=2,
            missing_embeddings=0,
            ambiguous_bot_facts=0,
            partitions=1,
            candidate_clusters=1,
            isolated_facts=0,
            estimated_model_calls=1,
        ),
        clusters=(("cluster", "partition", "8000", "fact", (first.id, second.id), "fp"),),
        snapshot_max_fact_id=max(first.id, second.id),
        actor_user_id="1001",
        scheduled_slot=None,
    )
    assert await dreams.start_run(run.public_id)
    cluster = await dreams.claim_next_cluster(run.public_id)
    assert cluster is not None

    sources = (await facts.get_fact(first.id), await facts.get_fact(second.id))
    async with _dream_writer(facts, mutations, sources, anchor_id=anchor.id) as session:
        operation = await dreams.create_operation(
            cluster_id=cluster.id,
            action_index=1,
            operation_type=DreamOperationType.MERGE,
            source_facts=sources,
            anchor_fact_id=anchor.id,
            session=session,
        )
        result = await mutations.mutate_dream(
            dream_operation_id=operation.id,
            operation_type=DreamOperationType.MERGE,
            source_facts=sources,
            anchor_fact_id=anchor.id,
            content=None,
            importance=None,
            bot_user_id="8000",
            run_public_id=run.public_id,
            session=session,
        )
        current_sources: dict[int, MemoryFact] = {}
        for fact_id in (first.id, second.id):
            current = await facts.repository.get_fact(fact_id, session=session)
            assert current is not None
            current_sources[fact_id] = current
        output = current_sources[anchor.id]
        await dreams.commit_operation(
            operation.id,
            output_fact_id=result.output_fact_id,
            output_results=((output.id, fact_signature(output)),),
            added_evidence_ids=result.added_evidence_ids,
            added_relation_ids=result.added_relation_ids,
            result_signature=fact_signature(output),
            source_signatures={
                fact_id: fact_signature(current) for fact_id, current in current_sources.items()
            },
            session=session,
        )

    assert await dreams.reset_processing_after_restart() == 1
    recovered_run = await dreams.get_run(run.public_id)
    recovered_page = await dreams.run_page(run.public_id)
    assert recovered_run is not None and recovered_run.completed_clusters == 1
    assert recovered_page.clusters[0].status.value == "completed"
    assert recovered_page.clusters[0].operation_count == 1

    merged_source_id = first.id if anchor.id == second.id else second.id
    merged_source = await facts.get_fact(merged_source_id)
    merged_anchor = await facts.get_fact(anchor.id)
    assert merged_source is not None and merged_source.status is MemoryStatus.SUPERSEDED
    assert merged_anchor is not None and merged_anchor.status is MemoryStatus.ACTIVE
    assert len(await facts.list_evidence(anchor.id, limit=10)) == 2
    async with database.read_session() as session:
        receipt = await session.scalar(
            select(MemoryMutationReceiptModel).where(
                MemoryMutationReceiptModel.dream_operation_id == operation.id,
                MemoryMutationReceiptModel.reason_code == "memory_dream_merge",
            )
        )
        assert receipt is not None
        assert receipt.trigger_event_id is None
        assert receipt.trigger_source_type == "dream_operation"

    unrelated = await _fact_with_evidence(
        facts,
        ledger,
        message_id="outside-dream",
        memory_key="outside:topic",
        content="我喜欢散步",
    )
    unrelated_evidence = (await facts.list_evidence(unrelated.id, limit=10))[0]
    async with database.immediate_session() as session:
        assert await facts.repository.add_relation(
            source_fact_id=unrelated.id,
            target_fact_id=first.id,
            relation_type=MemoryFactRelationType.SUPPORTS,
            confidence=1.0,
            source_event_id=None,
            session=session,
        )
        unrelated_relation = await session.scalar(
            select(MemoryFactRelationModel).where(
                MemoryFactRelationModel.source_fact_id == unrelated.id,
                MemoryFactRelationModel.target_fact_id == first.id,
            )
        )
        assert unrelated_relation is not None
    # A reused ID must not authorize deletion outside this operation. Each
    # rejected attempt rolls back its tampered fixture and creates no receipt.
    for field, stale_id, error in (
        ("added_evidence_ids_json", unrelated_evidence.id, "Dream evidence reference"),
        ("added_relation_ids_json", unrelated_relation.id, "Dream relation reference"),
    ):
        async with database.immediate_session() as writer:
            stored = await writer.get(MemoryDreamOperationModel, operation.id)
            old = getattr(stored, field)
            setattr(stored, field, json.dumps([stale_id]))
        try:
            with pytest.raises(RuntimeError, match=error):
                await _rollback(facts, mutations, operation.public_id)
        finally:
            async with database.immediate_session() as writer:
                stored = await writer.get(MemoryDreamOperationModel, operation.id)
                setattr(stored, field, old)
        assert (await facts.list_evidence(unrelated.id, limit=10))[0].id == unrelated_evidence.id
        async with database.read_session() as session:
            assert await session.get(MemoryFactRelationModel, unrelated_relation.id) is not None

    affected = await _rollback(facts, mutations, operation.public_id)
    assert set(affected) == {first.id, second.id}
    restored_source = await facts.get_fact(merged_source_id)
    restored_anchor = await facts.get_fact(anchor.id)
    assert restored_source is not None and restored_source.status is MemoryStatus.ACTIVE
    assert restored_anchor is not None and restored_anchor.status is MemoryStatus.ACTIVE
    assert len(await facts.list_evidence(anchor.id, limit=10)) == 1
    async with database.read_session() as session:
        rolled_back = await session.get(MemoryDreamOperationModel, operation.id)
        rollback_receipts = int(
            await session.scalar(
                select(func.count())
                .select_from(MemoryMutationReceiptModel)
                .where(
                    MemoryMutationReceiptModel.dream_operation_id == operation.id,
                    MemoryMutationReceiptModel.reason_code == "memory_dream_rollback",
                )
            )
            or 0
        )
        evidence_count = int(
            await session.scalar(
                select(func.count())
                .select_from(MemoryEvidenceModel)
                .where(MemoryEvidenceModel.fact_id.in_((first.id, second.id)))
            )
            or 0
        )
    assert rolled_back is not None
    assert rolled_back.status == DreamOperationStatus.ROLLED_BACK.value
    assert rollback_receipts == 1
    assert evidence_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "output_count", "evidence_count"),
    [(MemoryKind.FACT, 5, 13), (MemoryKind.PREFERENCE, 2, 1), (MemoryKind.EPISODE, 2, 1)],
)
async def test_recompose_is_atomic_partial_one_to_many_and_reversible(
    database: Database,
    kind: MemoryKind,
    output_count: int,
    evidence_count: int,
) -> None:
    mutations, facts, ledger, dreams = _services(database)
    source_content = "上午处理点单失败；晚上和群友讨论音乐。" * 60
    first_output = "一次点单工具链失败后，我确认需要减少无意义的中间步骤。" * 12
    second_output = "晚上和群友集中聊了音乐，留下了几次有趣的推荐和争论。" * 12
    source = await _fact_with_evidence(
        facts,
        ledger,
        message_id="dream-recompose-source",
        memory_key="episode:mixed-day",
        content=source_content,
        kind=kind,
    )
    mutations._settings = mutations._settings.model_copy(
        update={"memory_dream_evidence_per_fact": 1}
    )
    for index in range(1, evidence_count):
        event, _ = await seed_event(
            ledger,
            bot_user_id="8000",
            origin_key=f"dream-recompose-evidence-{index}",
            scope_type=ScopeType.GROUP,
            sender_user_id="1001",
            direction="inbound",
            content=source_content,
            group_id="3001",
        )
        await facts.confirm_fact(
            source.id,
            MemoryEvidenceCreate(
                event_id=event.id,
                source_speaker_user_id="1001",
                relation=MemoryEvidenceRelation.CONFIRMATION,
                authority=MemoryAuthority.SELF_REPORT,
                excerpt=source_content,
            ),
        )
    untouched = await _fact_with_evidence(
        facts,
        ledger,
        message_id="dream-recompose-unhandled",
        memory_key="unhandled:source",
        content="尚未整理的独立资料",
        kind=kind,
    )
    run = await dreams.create_run(
        mode=DreamRunMode.FULL,
        statistics=DreamPlanStatistics(
            eligible_facts=2,
            ready_facts=2,
            missing_embeddings=0,
            ambiguous_bot_facts=0,
            partitions=1,
            candidate_clusters=1,
            isolated_facts=0,
            estimated_model_calls=1,
        ),
        clusters=(("recompose", "partition", "8000", kind.value, (source.id, untouched.id), "fp"),),
        snapshot_max_fact_id=untouched.id,
        actor_user_id="1001",
        scheduled_slot=None,
    )
    assert await dreams.start_run(run.public_id)
    cluster = await dreams.claim_next_cluster(run.public_id)
    assert cluster is not None

    current_source = await facts.get_fact(source.id)
    assert current_source is not None
    action = DreamAction(
        operation=DreamOperationType.RECOMPOSE,
        source_refs=("memory_1", "memory_2"),
        anchor_ref="memory_1",
        content="这条上层说明不作为 recompose 正文",
        importance=5,
        outputs=tuple(
            DreamRecomposeOutput(
                focus="长期资料",
                source_refs=("memory_1",),
                content=first_output if index % 2 == 0 else second_output,
                importance=3,
            )
            for index in range(output_count)
        ),
    )
    recompose_outputs = tuple(
        DreamRecomposePlan(
            source_facts=(current_source,),
            content=item.content,
            importance=item.importance,
            focus=item.focus,
        )
        for item in action.outputs
    )
    async with _dream_writer(
        facts,
        mutations,
        (current_source, untouched),
        anchor_id=current_source.id,
        outputs=recompose_outputs,
    ) as session:
        operation = await dreams.create_operation(
            cluster_id=cluster.id,
            action_index=1,
            operation_type=DreamOperationType.RECOMPOSE,
            source_facts=(current_source, untouched),
            anchor_fact_id=current_source.id,
            session=session,
        )
        result = await mutations.mutate_dream(
            dream_operation_id=operation.id,
            operation_type=DreamOperationType.RECOMPOSE,
            source_facts=(current_source, untouched),
            anchor_fact_id=current_source.id,
            content=action.content,
            importance=action.importance,
            recompose_outputs=recompose_outputs,
            bot_user_id="8000",
            run_public_id=run.public_id,
            session=session,
        )
        assert len(result.output_fact_ids) == output_count
        loaded_outputs: list[MemoryFact] = []
        for fact_id in result.output_fact_ids:
            item = await facts.repository.get_fact(fact_id, session=session)
            if item is not None:
                loaded_outputs.append(item)
        outputs = tuple(loaded_outputs)
        assert len(outputs) == output_count
        assert all(item.kind is kind and item.memory_key == source.memory_key for item in outputs)
        latest_source = await facts.repository.get_fact(source.id, session=session)
        assert latest_source is not None
        await dreams.commit_operation(
            operation.id,
            output_fact_id=result.output_fact_id,
            output_results=tuple((item.id, fact_signature(item)) for item in outputs),
            added_evidence_ids=result.added_evidence_ids,
            added_relation_ids=result.added_relation_ids,
            result_signature=fact_signature(outputs[0]),
            source_signatures={
                source.id: fact_signature(latest_source),
                untouched.id: fact_signature(untouched),
            },
            session=session,
        )

    superseded = await facts.get_fact(source.id)
    assert superseded is not None and superseded.status is MemoryStatus.SUPERSEDED
    assert await facts.get_fact(untouched.id) == untouched
    for fact_id in result.output_fact_ids:
        fact = await facts.get_fact(fact_id)
        assert fact is not None and fact.status is MemoryStatus.ACTIVE
        assert len(await facts.list_evidence(fact_id)) == evidence_count
    async with database.read_session() as session:
        persisted_results = tuple(
            (
                await session.scalars(
                    select(MemoryDreamOperationResultModel).where(
                        MemoryDreamOperationResultModel.operation_id == operation.id
                    )
                )
            ).all()
        )
    assert {item.fact_id for item in persisted_results} == set(result.output_fact_ids)

    affected = await _rollback(facts, mutations, operation.public_id)
    assert set(affected) == {source.id, untouched.id, *result.output_fact_ids}
    restored = await facts.get_fact(source.id)
    assert restored is not None and restored.status is MemoryStatus.ACTIVE
    assert await facts.get_fact(untouched.id) == untouched
    for fact_id in result.output_fact_ids:
        invalidated = await facts.get_fact(fact_id)
        assert invalidated is not None and invalidated.status is MemoryStatus.INVALIDATED


@pytest.mark.asyncio
async def test_dream_never_modifies_an_explicit_anchor(database: Database) -> None:
    mutations, facts, ledger, _dreams = _services(database)
    explicit = await _fact_with_evidence(
        facts,
        ledger,
        message_id="dream-explicit",
        memory_key="identity:explicit",
        content="这是用户明确要求长期保留的事实",
        source_type=MemorySourceType.EXPLICIT,
        authority=MemoryAuthority.EXPLICIT,
    )
    automatic = await _fact_with_evidence(
        facts,
        ledger,
        message_id="dream-automatic",
        memory_key="identity:auto",
        content="这是自动提取的近似事实",
    )
    async with _dream_writer(
        facts, mutations, (explicit, automatic), anchor_id=explicit.id
    ) as session:
        with pytest.raises(ValueError, match="explicit memory anchor"):
            await mutations.mutate_dream(
                dream_operation_id=1,
                operation_type=DreamOperationType.SYNTHESIZE,
                source_facts=(explicit, automatic),
                anchor_fact_id=explicit.id,
                content="模型不得改写这个显式事实",
                importance=5,
                bot_user_id="8000",
                run_public_id="protected",
                session=session,
            )


@pytest.mark.asyncio
async def test_dream_resolution_records_conflict_provenance(database: Database) -> None:
    mutations, facts, ledger, dreams = _services(database)
    preferred = await _fact_with_evidence(
        facts,
        ledger,
        message_id="dream-resolve-preferred",
        memory_key="location:current",
        content="我现在住在连江",
    )
    rejected = await _fact_with_evidence(
        facts,
        ledger,
        message_id="dream-resolve-rejected",
        memory_key="location:old",
        content="我现在住在福州",
    )
    run = await dreams.create_run(
        mode=DreamRunMode.FULL,
        statistics=DreamPlanStatistics(
            eligible_facts=2,
            ready_facts=2,
            missing_embeddings=0,
            ambiguous_bot_facts=0,
            partitions=1,
            candidate_clusters=1,
            isolated_facts=0,
            estimated_model_calls=1,
        ),
        clusters=(("resolve", "partition", "8000", "fact", (preferred.id, rejected.id), "fp"),),
        snapshot_max_fact_id=rejected.id,
        actor_user_id="1001",
        scheduled_slot=None,
    )
    assert await dreams.start_run(run.public_id)
    cluster = await dreams.claim_next_cluster(run.public_id)
    assert cluster is not None
    async with _dream_writer(
        facts, mutations, (preferred, rejected), anchor_id=preferred.id
    ) as session:
        operation = await dreams.create_operation(
            cluster_id=cluster.id,
            action_index=1,
            operation_type=DreamOperationType.RESOLVE,
            source_facts=(preferred, rejected),
            anchor_fact_id=preferred.id,
            session=session,
        )
        result = await mutations.mutate_dream(
            dream_operation_id=operation.id,
            operation_type=DreamOperationType.RESOLVE,
            source_facts=(preferred, rejected),
            anchor_fact_id=preferred.id,
            content=None,
            importance=None,
            bot_user_id="8000",
            run_public_id=run.public_id,
            session=session,
        )
        current_preferred = await facts.repository.get_fact(preferred.id, session=session)
        current_rejected = await facts.repository.get_fact(rejected.id, session=session)
        assert current_preferred is not None and current_rejected is not None
        await dreams.commit_operation(
            operation.id,
            output_fact_id=result.output_fact_id,
            output_results=((current_preferred.id, fact_signature(current_preferred)),),
            added_evidence_ids=result.added_evidence_ids,
            added_relation_ids=result.added_relation_ids,
            result_signature=fact_signature(current_preferred),
            source_signatures={
                preferred.id: fact_signature(current_preferred),
                rejected.id: fact_signature(current_rejected),
            },
            session=session,
        )

    resolved = await facts.get_fact(rejected.id)
    assert resolved is not None and resolved.status is MemoryStatus.INVALIDATED
    async with database.read_session() as session:
        relation = await session.scalar(
            select(MemoryFactRelationModel).where(
                MemoryFactRelationModel.source_fact_id == rejected.id,
                MemoryFactRelationModel.target_fact_id == preferred.id,
                MemoryFactRelationModel.relation_type == MemoryFactRelationType.CONTRADICTS.value,
            )
        )
    assert relation is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("disable_owners", [False, True])
async def test_dream_recompose_consumes_actual_outputs_and_normalizes_model_metadata(
    database, disable_owners
):
    mutations, facts, ledger, dreams = _services(database)
    sources = tuple(
        [
            await _fact_with_evidence(
                facts,
                ledger,
                message_id=f"actual-source-{index}",
                memory_key=f"source:{index}",
                content=f"实际来源内容 {index}",
            )
            for index in range(3)
        ]
    )
    if disable_owners:
        async with database.immediate_session() as session:
            await session.execute(update(CanonicalSpaceModel).values(enabled=False))
            await session.execute(update(CanonicalPersonModel).values(enabled=False))
            await session.execute(update(SpaceBindingModel).values(status="disabled"))
            await session.execute(update(IdentityBindingModel).values(status="disabled"))
    provider = FakeLLMProvider(
        responder=lambda _: json.dumps(
            {
                "planner_note": "无消费元数据",
                "actions": [
                    {
                        "operation": "recompose",
                        "source_refs": ["memory_1", "memory_2", "memory_3", "memory_1"],
                        "notes": "仅实际产物消费 memory_1",
                        "outputs": [
                            {
                                "focus": "第一个来源",
                                "source_refs": ["memory_1", "memory_1"],
                                "content": "重组第一个来源",
                                "importance": 4,
                                "metadata": {"unused": True},
                            }
                        ],
                    },
                    {
                        "operation": "synthesize",
                        "source_refs": ["memory_2", "memory_2"],
                        "anchor_ref": "memory_2",
                        "content": "继续整理第二个来源",
                        "importance": 4,
                        "metadata": {"unused": True},
                    },
                ],
            },
            ensure_ascii=False,
        )
    )
    service = object.__new__(DreamService)
    service._settings = make_settings(database.url)
    service._facts, service._mutations, service._repository = facts, mutations, dreams
    service._structured = StructuredTaskRunner(InjectedModelExecutor(provider))
    service._concurrency = ConcurrencyManager()
    run = await dreams.create_run(
        mode=DreamRunMode.FULL,
        statistics=_empty_dream_statistics(),
        clusters=(
            (
                "actual",
                "partition",
                "8000",
                "fact",
                tuple(row.id for row in sources),
                service._cluster_fingerprint(sources),
            ),
        ),
        snapshot_max_fact_id=sources[-1].id,
        actor_user_id=None,
        scheduled_slot=None,
    )
    assert await dreams.start_run(run.public_id)
    cluster = await dreams.claim_next_cluster(run.public_id)
    preview = await service.preview_cluster(run.public_id, cluster.id)
    assert preview.actions[0].source_refs == ("memory_1", "memory_2", "memory_3")
    assert preview.actions[0].outputs[0].source_refs == ("memory_1",)
    assert preview.actions[1].source_refs == ("memory_2",)
    assert await service.process_cluster(run, cluster) == (0, 2, True)
    assert len(provider.requests) == 1
    page = await dreams.run_page(run.public_id)
    assert [operation.source_fact_ids for operation in page.operations] == [
        (sources[0].id,),
        (sources[1].id,),
    ]
    for operation, source in zip(page.operations, sources, strict=False):
        output = await facts.get_fact(operation.output_fact_id)
        assert output.id != source.id and output.created_at > source.created_at
        assert facts.persisted_target_owners(output) == facts.persisted_target_owners(source)
        evidence = await facts.list_evidence(output.id)
        original = await facts.list_evidence(source.id)
        assert len(evidence) == 1 and evidence[0].event_id == original[0].event_id
        assert (await facts.get_fact(source.id)).status is MemoryStatus.SUPERSEDED
    assert (await facts.get_fact(sources[2].id)).status is MemoryStatus.ACTIVE
    assert (await facts.get_fact(sources[2].id)).content == sources[2].content
    assert await dreams.reset_processing_after_restart() == 1
    assert await dreams.claim_next_cluster(run.public_id) is None
    assert len(provider.requests) == 1
    async with database.read_session() as session:
        assert await session.scalar(select(func.count(MemoryMutationReceiptModel.id))) == 2


@pytest.mark.parametrize("cancelled", [False, True])
async def test_dream_loop_database_failure_and_cancellation(database, monkeypatch, cancelled):
    from unittest.mock import AsyncMock

    loop_settings = make_settings(database.url, memory_dream_poll_seconds=0.001)
    worker = DreamWorker(
        settings=loop_settings,
        repository=SimpleNamespace(),
        service=SimpleNamespace(),
        **_resident_wiring(database, loop_settings),
    )
    attempts = 0

    async def schedule():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            if cancelled:
                raise asyncio.CancelledError
            raise OperationalError("schedule", {}, RuntimeError("database unavailable"))
        worker._stop.set()
        worker._wake.set()

    drain = AsyncMock()
    monkeypatch.setattr(worker, "_schedule_if_due", schedule)
    monkeypatch.setattr(worker, "_drain_active", drain)
    worker._wake.set()
    if cancelled:
        with pytest.raises(asyncio.CancelledError):
            await worker._run()
        drain.assert_not_awaited()
    else:
        await asyncio.wait_for(worker._run(), timeout=2)
        assert attempts == 2
        drain.assert_awaited_once()
