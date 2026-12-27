"""A long query must search the same authorized facts as its distinguishing tail.

Failure modes: lost CJK/Latin tails and aliases, expression depth or variable limits
on a long batch, false exhaustive flags, projection of owner fields, numeric masking
in the new template, stale vectors after an upgrade, and maintenance hashing a
different document than the worker after a cold start. SQLite, Vec1, a local HTTP
endpoint and real retrieval run here, leaving JSON in test-results/model-connections.
"""

from datetime import UTC, datetime

import pytest
from sqlalchemy import select
from tests.conftest import make_settings
from tests.integration.test_embedding_connection_bundle import embedding_http as embedding_http
from tests.integration.test_embedding_connection_bundle import evidence
from tests.unit.test_memory_retrieval import _query, _remember, _retriever, _target

from yuki.memory.authorized_scope import AuthorizedMemoryScope
from yuki.memory.embedding.runtime import MemoryEmbeddingRuntime
from yuki.memory.embedding.worker import MemoryEmbeddingWorker
from yuki.memory.enums import MemoryScopeType, MemorySourceType
from yuki.memory.quality.hygiene import MemoryProvenanceHygiene
from yuki.model_runtime.connections import EmbeddingConnection
from yuki.persistence.models import MemoryEmbeddingJobModel, PersonAliasModel


@pytest.mark.parametrize("tail", ["壶口瀑布", "tournier", "北川", "水壶"])
async def test_long_query_and_alias(database, tail):
    facts, search = _retriever(database)
    content = "武夷山" if tail == "北川" else tail
    fact = await _remember(facts, content=content, memory_key="travel")
    await _remember(facts, content=content, memory_key="another", user_id="1002")
    owner = fact.canonical_subject_person_id
    if tail == "北川":
        now = datetime.now(UTC)
        async with database.immediate_session() as session:
            session.add(
                PersonAliasModel(
                    alias=tail,
                    alias_type="nickname",
                    canonical_person_id=owner,
                    first_seen_at=now,
                    last_seen_at=now,
                )
            )
    scope = AuthorizedMemoryScope(
        requester_person_id=owner, allowed_scopes=(MemoryScopeType.PERSON,)
    )
    prefix = (
        " ".join(f"token{i}" for i in range(1010))
        + " "
        + "".join(chr(0x5100 + i) for i in range(80))
    )
    query = _query(prefix + " " + tail, _target("1001")).model_copy(
        update={"semantic_enabled": False}
    )
    results = []
    for global_scope in (True, False):
        for batch in (12, 2000):
            current = query.model_copy(update={"query_term_limit": batch})
            result = (
                await search.retrieve_authorized(current, scope, limit=4)
                if global_scope
                else await search.retrieve(current)
            )
            ids = [h.fact.id for h in result.hits]
            assert ids == [fact.id] and result.exhaustive
            results.append(
                {
                    "global": global_scope,
                    "batch": batch,
                    "ids": ids,
                    "exhaustive": result.exhaustive,
                }
            )
    await _remember(facts, content=content, memory_key="same")
    limited = await search.retrieve_authorized(
        query.model_copy(update={"candidate_limit": 1}), scope, limit=4
    )
    assert limited.truncated and not limited.exhaustive
    evidence(
        "search-" + tail, {"query": query.text, "hits": results, "limited": limited.partial_reason}
    )


async def test_template_transition_and_hygiene(database, embedding_http):
    url, state = embedding_http
    facts, search = _retriever(database)
    text = "总价12345 日期20261227 订单号604010005829"
    from tests.support.canonical_identity import ensure_person

    identity = "8811223344"
    async with database.immediate_session() as writer:
        await ensure_person(writer, identity)
    fact = await _remember(
        facts,
        content=text + " 余" * 80,
        memory_key="order",
        user_id=identity,
        source=MemorySourceType.EXPLICIT,
    )
    query = _query(text, _target(identity)).model_copy(update={"semantic_enabled": True})

    async def start(version, maximum):
        settings = make_settings(
            database.url,
            memory_embedding_worker_enabled=False,
            memory_embedding_max_text_characters=maximum,
        )
        connection = EmbeddingConnection(
            provider="openai_compatible",
            dimensions=2,
            base_url=url,
            model="fixture",
            document_template_version=version,
        )
        runtime = MemoryEmbeddingRuntime(
            settings=settings,
            database=database,
            facts=facts,
            retriever=search,
            connection=connection,
        )
        await runtime.start()
        worker = MemoryEmbeddingWorker(
            provider=runtime.provider,
            jobs=runtime.jobs,
            interval_seconds=1,
            claim_limit=5,
            retry_initial_seconds=1,
        )
        return runtime, worker

    # A missing declared credential does not dispatch as an anonymous local endpoint.
    for provider in ("qwen_dashscope", "openai_compatible"):
        unused = MemoryEmbeddingRuntime(
            settings=make_settings(database.url),
            database=database,
            facts=facts,
            retriever=search,
            connection=EmbeddingConnection(
                provider=provider, base_url=url, model="unused", api_key_env="MISSING_EMBEDDING"
            ),
        )
        await unused.start()
        try:
            assert unused.provider is None and unused.profile_id is None
            assert not state["requests"]
        finally:
            await unused.close()
    ids = []
    selected = {}
    for version, maximum in [(1, 120), (2, 120), (2, 128)]:
        runtime, worker = await start(version, maximum)
        try:
            assert runtime.profile_id not in ids
            ids.append(runtime.profile_id)
            selected[version, maximum] = runtime.provider.profile
            assert await worker.process_once() == 1
            result = await search.retrieve(query)
            assert result.exhaustive and result.hits[0].fact.id == fact.id
            document, question = [request["body"]["input"][0] for request in state["requests"][-2:]]
            assert len(document) == maximum
            for projection in [document, question]:
                assert identity not in projection
                assert (text in projection) == (version == 2)
                assert ("[id]" in projection) == (version == 1)
        finally:
            await runtime.close()
    extra = await _remember(
        facts,
        content=text + " 字" * 150,
        memory_key="copy",
        user_id=identity,
        source=MemorySourceType.EXPLICIT,
    )
    # Rolling back must target the originally enabled profile, not the newest row.
    assert not (await MemoryProvenanceHygiene(database).scan()).enqueue_embedding_fact_ids
    hygiene = MemoryProvenanceHygiene(database, profile=selected[2, 120])
    plan = await hygiene.scan()
    assert extra.id in plan.enqueue_embedding_fact_ids
    other = MemoryProvenanceHygiene(database, profile=selected[2, 128])
    with pytest.raises(RuntimeError, match="fingerprint changed"):
        await other.apply(plan.fingerprint)
    await hygiene.apply(plan.fingerprint)
    async with database.read_session() as reader:
        job = await reader.scalar(
            select(MemoryEmbeddingJobModel).where(
                MemoryEmbeddingJobModel.fact_id == extra.id,
                MemoryEmbeddingJobModel.profile_id == ids[1],
            )
        )
    runtime, worker = await start(2, 120)
    try:
        assert runtime.profile_id == ids[1]
        assert job.content_hash == runtime.documents.content_hash(extra)
        assert await worker.process_once() == 1
        assert await worker.process_once() == 0
        assert (await facts.get_fact(fact.id)).content == fact.content
        evidence(
            "template-v2", {"profiles": ids, "requests": state["requests"], "queued": job.fact_id}
        )
    finally:
        await runtime.close()
