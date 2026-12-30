"""Run through the administrator and real local HTTP, SQLite and Vec1 in one Bot.

Failure cases: a disabled worker still claims, a newly enabled worker misses backlog,
an in-flight claim is recovered twice, old and new projections or caches are mixed,
a request is closed on disable, shrinking TTL/capacity retains old results, concurrency
changes strand waiters, timeout or retry still uses startup settings, and removing a
runtime override loses the bundle's explicit enablement or enables a disabled connection.
Enabling an invalid legacy connection poisons the next startup, or a valid independent
connection is blocked by an unused legacy setting.
"""

import asyncio
import threading

import pytest
from sqlalchemy import select
from tests.integration.test_embedding_connection_bundle import embedding_http as embedding_http
from tests.integration.test_embedding_connection_bundle import evidence
from tests.support.manage_scene import ManageScene
from tests.unit.test_memory_retrieval import _query, _remember, _target

from yuki.memory.embedding.provider import EmbeddingProviderError
from yuki.persistence.models import MemoryEmbeddingJobModel, RuntimeConfigOverrideModel


def _scene(database, tmp_path, url, **settings):
    return ManageScene(
        database,
        tmp_path,
        extra=(
            '[embedding]\nprovider="openai_compatible"\n'
            f'base_url="{url}"\nmodel="local"\ndimensions=2\n'
        ),
        overrides=settings,
    )


async def _set(scene, field, value):
    key = "memory.embedding_" + field
    reply = await scene.admin(f"config set {key} {value}")
    assert (await scene.app.runtime_config.get_effective(key)).value == value, reply
    assert await scene.app.runtime_config.pending_restart_count() == 0


async def _until(condition):
    async with asyncio.timeout(10):
        while not condition():  # noqa: ASYNC110 - observe the HTTP thread or public runtime state
            await asyncio.sleep(0.01)


async def _ready(runtime, count):
    async with asyncio.timeout(10):
        while (await runtime.health()).ready_embedding_count != count:  # noqa: ASYNC110 - DB evidence
            await asyncio.sleep(0.01)


async def test_inflight_projection_and_cache_follow_their_original_profile(
    database, tmp_path, embedding_http
):
    url, http = embedding_http
    async with _scene(database, tmp_path, url) as scene:
        runtime = scene.app.memory_embeddings
        search = scene.app.persistence.memory_context.retriever
        facts = scene.app.persistence.memories
        release = threading.Event()
        pending = []
        await runtime.start()
        try:
            original = await runtime.health()
            assert original.enabled and original.current_profile
            for i in range(2):
                await _remember(facts, content=f"日落 {i}" + "长" * 120, memory_key=f"sunset-{i}")
            assert not http["requests"]
            await _set(scene, "worker_claim_limit", 1)
            await _set(scene, "worker_interval_seconds", 300.0)
            await _set(scene, "worker_enabled", True)
            await _ready(runtime, 2)
            assert [len(r["body"]["input"]) for r in http["requests"]] == [1, 1]

            async def lookup(text):
                query = _query(text, _target("1001")).model_copy(update={"semantic_enabled": True})
                return await search.retrieve(query)

            http["pause"] = release
            old = asyncio.create_task(lookup("日落"))
            pending.append(old)
            await _until(lambda: len(http["requests"]) == 3)
            http.pop("pause")
            (answer,) = await scene.say(
                "把向量投影长度改为 60", ["config set memory.embedding_max_text_characters 60"]
            )
            assert "需要重启" not in answer["output"]
            await _until(lambda: runtime.documents.max_characters == 60)
            await _ready(runtime, 2)
            changed = await runtime.health()
            assert changed.current_profile != original.current_profile
            assert changed.old_profile_count == 1
            release.set()
            assert (await old).embedding_profile == original.current_profile
            assert (await lookup("日落")).embedding_profile == changed.current_profile
            before = len(http["requests"])
            await lookup("日落")
            assert len(http["requests"]) == before
            await lookup("月亮")
            await _set(scene, "query_cache_max_entries", 1)
            await lookup("日落")
            assert len(http["requests"]) == before + 2
            await _set(scene, "query_cache_ttl_seconds", 0.001)
            await asyncio.sleep(0.01)
            await lookup("日落")
            assert len(http["requests"]) == before + 3
            await _set(scene, "worker_enabled", False)
            await _until(lambda: runtime.worker is None)
            await _set(scene, "enabled", False)
            assert not (await runtime.health()).enabled
            assert (await lookup("日落")).semantic_status == "not_configured"
            await scene.admin("config unset memory.embedding_enabled")
            await _until(lambda: runtime.profile_id is not None)
            assert (await runtime.health()).current_profile == changed.current_profile
            evidence(
                "embedding-live-projection",
                {
                    "original": original.current_profile,
                    "activated": changed.current_profile,
                    "request_sizes": [
                        [len(t) for t in r["body"]["input"]] for r in http["requests"]
                    ],
                },
            )
        finally:
            release.set()
            await asyncio.gather(*pending, return_exceptions=True)
            await runtime.close()


async def test_transport_and_worker_limits_preserve_paid_requests(
    database, tmp_path, embedding_http
):
    url, http = embedding_http
    async with _scene(database, tmp_path, url, memory_embedding_http_concurrency=1) as scene:
        runtime = scene.app.memory_embeddings
        release = threading.Event()
        pending = []
        await runtime.start()
        try:
            http["pause"] = release
            first = asyncio.create_task(runtime.doctor())
            pending.append(first)
            await _until(lambda: len(http["requests"]) == 1)
            second = asyncio.create_task(runtime.doctor())
            pending.append(second)
            await _set(scene, "http_concurrency", 2)
            await _until(lambda: len(http["requests"]) == 2)
            await _set(scene, "request_timeout_seconds", 0.05)
            release.set()
            assert await asyncio.gather(first, second) == [2, 2]
            release = http["pause"] = threading.Event()
            with pytest.raises(EmbeddingProviderError) as error:
                await runtime.doctor()
            assert error.value.code == "embedding_timeout"
            release.set()
            http.pop("pause")
            await _set(scene, "request_timeout_seconds", 2.0)
            await _set(scene, "worker_enabled", True)
            await _until(lambda: runtime.worker is not None and runtime.worker.running)
            await _set(scene, "retry_initial_seconds", 240.0)
            http["status"] = 429
            fact = await _remember(
                scene.app.persistence.memories, content="日落", memory_key="sunset"
            )
            async with asyncio.timeout(10):
                while True:
                    async with database.read_session() as session:
                        job = await session.scalar(
                            select(MemoryEmbeddingJobModel).where(
                                MemoryEmbeddingJobModel.fact_id == fact.id
                            )
                        )
                    if job and job.error_category == "embedding_rate_limited":
                        break
                    await asyncio.sleep(0.01)
            delay = (job.next_attempt_at - job.updated_at).total_seconds()
            assert delay == 240 and job.attempts == 1
            evidence(
                "embedding-live-http",
                {"inflight_completed": 2, "timeout": error.value.code, "retry_seconds": delay},
            )
        finally:
            release.set()
            await asyncio.gather(*pending, return_exceptions=True)
            await runtime.close()


async def test_explicitly_disabled_connection_does_not_open_or_fall_back(
    database, tmp_path, embedding_http
):
    url, http = embedding_http
    scene = _scene(database, tmp_path, url)
    scene.extra += "enabled=false\n"
    async with scene:
        runtime = scene.app.memory_embeddings
        await runtime.start()
        try:
            await _set(scene, "enabled", True)
            assert not runtime.enabled and runtime.provider is None
            assert not http["requests"]
        finally:
            await runtime.close()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("provider", "retired"),
        ("output_type", "invalid"),
        ("model", ""),
        ("dimensions", 3),
        ("base_url", "relative"),
        ("query_instruct", "  "),
    ],
)
async def test_invalid_legacy_connection_cannot_be_enabled(
    database, tmp_path, embedding_http, field, value
):
    url, http = embedding_http
    overrides = {
        "memory_embedding_enabled": False,
        "memory_embedding_base_url": url,
        "memory_embedding_api_key": "fixture-only-legacy",
        f"memory_embedding_{field}": value,
    }
    async with ManageScene(database, tmp_path, overrides=overrides) as scene:
        runtime = scene.app.memory_embeddings
        await runtime.start()
        try:
            reply = await scene.admin("config set memory.embedding_enabled true")
            assert not runtime.enabled and runtime.provider is None, reply
            assert "fixture-only-legacy" not in reply
            assert not await scene.rows(RuntimeConfigOverrideModel)
            assert not http["requests"]
            evidence(f"embedding-live-legacy-{field}", {"rejected_before_commit": True})
        finally:
            await runtime.close()


async def test_independent_connection_supersedes_an_invalid_fallback(
    database, tmp_path, embedding_http
):
    url, http = embedding_http
    async with _scene(
        database,
        tmp_path,
        url,
        memory_embedding_provider="retired",
        memory_embedding_api_key="fixture-only-legacy",
        memory_embedding_base_url="relative",
    ) as scene:
        runtime = scene.app.memory_embeddings
        await runtime.start()
        try:
            await _set(scene, "enabled", False)
            await _set(scene, "enabled", True)
            assert runtime.enabled and runtime.provider is not None
            assert "2 维" in await scene.admin("memory embedding doctor")
            assert len(http["requests"]) == 1
            evidence("embedding-live-priority", {"explicit_connection_probed": True})
        finally:
            await runtime.close()


async def test_connection_replacement_drains_claim_and_never_recovers_it_twice(
    database, tmp_path, embedding_http
):
    from yuki.model_runtime.connections import EmbeddingConnection

    url, http = embedding_http
    async with _scene(database, tmp_path, url, memory_embedding_worker_enabled=True) as scene:
        runtime = scene.app.memory_embeddings
        original = scene.app.model_profiles.embedding
        # A checked connection can answer doctor even before the indexer has started.
        await _set(scene, "enabled", False)
        with pytest.raises(RuntimeError):
            await runtime.doctor()
        assert not http["requests"]
        await scene.admin("config unset memory.embedding_enabled")
        release = http["pause"] = threading.Event()
        await runtime.start()
        try:
            profile = runtime.profile_id
            fact = await _remember(
                scene.app.persistence.memories, content="日落", memory_key="sunset"
            )
            await _until(lambda: len(http["requests"]) == 1)
            http.pop("pause")
            disabled = EmbeddingConnection(enabled=False)
            runtime.activate_connection(
                disabled, runtime.prepare_connection(scene.app.settings, disabled)
            )
            assert not runtime.enabled and runtime.provider is None and runtime.profile_id is None
            prepared = runtime.prepare_connection(scene.app.settings, original)
            runtime.activate_connection(original, prepared)
            assert runtime.provider is prepared
            release.set()
            await _ready(runtime, 1)
            assert runtime.profile_id == profile
            assert len(http["requests"]) == 1
            async with database.read_session() as reader:
                job = await reader.scalar(
                    select(MemoryEmbeddingJobModel).where(
                        MemoryEmbeddingJobModel.fact_id == fact.id
                    )
                )
                assert job.status == "done" and job.attempts == 1
            runtime.activate_connection(None, runtime.prepare_connection(scene.app.settings))
            assert runtime.provider is None and not runtime.enabled
            evidence("embedding-live-claim", {"calls": len(http["requests"]), "preserved": True})
        finally:
            release.set()
            await runtime.close()
