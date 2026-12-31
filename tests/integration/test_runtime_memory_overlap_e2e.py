"""R05. Exercise in-flight reflection, Dream publication, index build and search.

Failure cases: foreground admission waits for held background model calls, the
preempted batch disappears, a second run replaces it, its first reservation is
refunded, Dream is abandoned, an embedding job stays in progress or the wrong
person's vector leaks into a search. Time every foreground call without using
machine timings as a pass criterion.
The production writer must retain the foreground usage burst after draining.
Only synthetic inputs and local providers.
"""

import asyncio
import time
from contextlib import nullcontext
from datetime import timedelta

import pytest
from sqlalchemy import select
from tests.integration import test_memory_background_priority_e2e as memory
from tests.integration.test_runtime_dispatch_cost_e2e import Sample, save

from yuki.execution_trace.recorder import trace_span
from yuki.memory.embedding.jobs import MemoryEmbeddingJobRepository
from yuki.memory.embedding.semantic import MemorySemanticIndex
from yuki.memory.enums import MemoryKind, MemoryScopeType, MemoryTargetRole
from yuki.memory.models import MemoryEntityTarget
from yuki.persistence.diagnostic_writer import DiagnosticWriter
from yuki.persistence.models import MemorySelfReflectionRunModel as Run


@pytest.mark.parametrize("mode", ["sync", "production", "nested"])
async def test_competing_memory_work(database, tmp_path, monkeypatch, mode):
    writer = DiagnosticWriter() if mode != "sync" else None
    if writer:
        await writer.start()
    try:
        with Sample(database, monkeypatch) as sample:
            await _overlap(database, tmp_path, monkeypatch, sample, writer, mode)
    finally:
        if writer:
            await writer.close()


async def _overlap(database, tmp_path, monkeypatch, sample, writer, mode):
    scene = await memory._scene(database, tmp_path)
    scene.settings.memory_embedding_enabled = True
    upstream = memory._Upstream(hold=frozenset({"reflection", "dream"}))
    executor = memory._executor(database, upstream, writer=writer)
    workers = memory._workers(scene, executor)
    vectors = scene.dream().service._embeddings
    provider = vectors.provider
    index = MemorySemanticIndex(vectors.repository, documents=vectors.documents)
    target = MemoryEntityTarget(
        scope_type=MemoryScopeType.PERSON,
        canonical_subject_person_id=scene.persons["A"],
        role=MemoryTargetRole.CURRENT_PERSON,
        block_id="person",
    )
    expected = {scene.facts[key] for key in ("hike", "tea")}
    index_pending = asyncio.Event()
    publish = asyncio.Event()
    published = asyncio.Event()
    complete = MemoryEmbeddingJobRepository.complete
    encode = provider.embed_documents

    async def committed(repository, writes):
        result = await complete(repository, writes)
        published.set()
        return result

    monkeypatch.setattr(MemoryEmbeddingJobRepository, "complete", committed)

    async def held_embedding(texts):
        index_pending.set()
        await publish.wait()
        return await encode(texts)

    monkeypatch.setattr(provider, "embed_documents", held_embedding)

    async def search():
        query = await provider.embed_query("hiking")
        result = await index.search(
            target=target,
            query_vector=query.vectors[0],
            profile=provider.profile,
            profile_id=vectors.profile_id,
            candidate_limit=10,
            kinds=(MemoryKind.FACT,),
        )
        found = {row.fact_id for row in result.candidates}
        assert found <= expected
        return len(found)

    async def chat():
        # A nested Main request inherits the turn's original privacy generation.
        # Keep the same executor timing boundary across all three cases.
        parent = (
            trace_span("turn", {}, recorder=executor.traces, record_start=False)
            if mode == "nested"
            else nullcontext()
        )
        async with parent:
            began = time.monotonic()
            await memory._chat(executor)
            arrived = upstream.arrival_time[f"chat-{upstream.counts['chat']}"]
            return [round((instant - began) * 1e6) for instant in (arrived, time.monotonic())]

    count = 20
    try:
        await chat()
        sample.counts.clear()
        idle = [await chat() for _ in range(count)]
        idle_counts = dict(sample.counts)
        if writer:
            await writer.drain()
        async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
            reflection = tasks.create_task(workers.reflection.process_once(memory.SCHEDULED))
            await upstream.arrived("reflection-1")
            dream = tasks.create_task(memory._dream(scene))
            await upstream.arrived("dream-1")
            await vectors.start()
            await index_pending.wait()
            sample.counts.clear()
            # The first chat must finish even while Dream and embedding are held.
            loaded = [await chat()]
            assert await reflection == 0
            async with database.read_session() as reader:
                (original,) = (await reader.scalars(select(Run))).all()
                assert original.error_category == "preempted"
                original_id = original.id
            assert upstream.counts["reflection"] == 1
            publish.set()
            upstream.release("dream-1")
            hits = []
            for _ in range(count - 1):
                timing, found = await asyncio.gather(chat(), search())
                loaded.append(timing)
                hits.append(found)
            assert await dream == "completed"
            await published.wait()
            loaded_counts = dict(sample.counts)
            assert await search() == len(expected)
            upstream.release("reflection-2")
            later = memory.SCHEDULED + timedelta(days=1)
            assert await workers.reflection.process_once(later) == 1
            async with database.read_session() as reader:
                (completed,) = (await reader.scalars(select(Run))).all()
                assert completed.id == original_id and completed.status == "completed"
        if writer:
            await writer.drain()
        facts = await memory._facts(database, workers, upstream)
        health = await vectors.health()
        save(
            f"foreground-memory-{mode}" if writer else "foreground-memory",
            dict(
                diagnostics=await writer.health() if writer else None,
                idle_us=idle,
                loaded_us=loaded,
                idle_counts=idle_counts,
                loaded_counts=loaded_counts,
                search_hits=hits,
                indexed=health.ready_embedding_count,
                same_run=True,
                **facts,
            ),
        )
        if writer:
            assert writer.dropped == writer.failures == 0
            assert len(facts["invocations"]) == sum(upstream.counts.values())
        assert health.ready_embedding_count == len(scene.facts)
        assert not (
            health.pending_job_count or health.processing_job_count or health.failed_job_count
        )
        assert facts["reflection_requests_reserved_today"] == 2
        assert upstream.counts["reflection"] == 2
        assert upstream.counts["chat"] == 1 + 2 * count
        assert upstream.counts["dream"] == 1
    finally:
        publish.set()
        await vectors.close()
        await executor.close()
