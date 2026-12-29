"""A Dream writer must recheck both hops exactly against the reader's graph.

Before changing preparation: a graph without external edges repeats the same
lookup, a two-hop graph repeats the first scope in the writer, an added first
edge, removed second edge or same-size replacement is missed, or an unrelated
third-hop edge invalidates an otherwise good paid preview. Keep original
receipts, evidence and owner checks even for the empty-action proposal.
"""

from contextlib import asynccontextmanager

import pytest
from sqlalchemy import delete, event, select
from tests.integration import test_memory_background_priority_e2e as memory
from tests.integration.test_diagnostic_burst_e2e import evidence

from yuki.memory.dream.db_models import MemoryDreamClusterPreviewModel as Preview
from yuki.memory.enums import MemoryFactRelationType
from yuki.persistence.models import MemoryFactRelationModel as Relation


@pytest.mark.parametrize("change", ["empty", "stable", "add", "remove", "replace", "outside"])
async def test_dream_rechecks_the_actual_two_hops(database, tmp_path, monkeypatch, change):
    scene = await memory._scene(database, tmp_path)
    upstream = memory._Upstream()
    executor = memory._executor(database, upstream)
    memory._workers(scene, executor)
    repository = scene.chat._memories.repository
    for key in ("one", "two", "three"):
        await scene.fact(key, "A", key, evidence=(scene.events["hike"],))

    async def relate(source, target):
        async with database.immediate_session() as writer:
            assert await repository.add_relation(
                session=writer,
                source_fact_id=scene.facts[source],
                target_fact_id=scene.facts[target],
                relation_type=MemoryFactRelationType.SUPPORTS,
                confidence=1,
                source_event_id=scene.events["hike"],
            )

    if change != "empty":
        await relate("hike", "one")
        await relate("two", "one")
    enter = repository.write_session
    reads = []

    @asynccontextmanager
    async def interleaved(prepared):
        if change == "add":
            await relate("three", "hike")
        elif change in ("remove", "replace"):
            async with database.immediate_session() as writer:
                await writer.execute(
                    delete(Relation).where(Relation.source_fact_id == scene.facts["two"])
                )
            if change == "replace":
                await relate("three", "one")
        elif change == "outside":
            await relate("two", "three")

        def capture(_conn, _cursor, sql, parameters, *_):
            if sql.startswith("SELECT") and Relation.__tablename__ in sql:
                reads.append(set(parameters))

        engine = database.engine.sync_engine
        event.listen(engine, "before_cursor_execute", capture)
        try:
            async with enter(prepared) as writer:
                yield writer
        finally:
            event.remove(engine, "before_cursor_execute", capture)

    monkeypatch.setattr(repository, "write_session", interleaved)
    try:
        status = await memory._dream(scene)
    finally:
        await executor.close()
    async with database.read_session() as reader:
        (preview,) = (await reader.scalars(select(Preview.status))).all()
    evidence(
        f"dream-{change}",
        status=status,
        preview=preview,
        scope_lengths=[len(scope) for scope in reads],
        sent=upstream.counts,
    )
    assert upstream.counts["dream"] == 1
    assert (preview == "applied") == (change in ("empty", "stable", "outside"))
    # The final lookup covers all preceding members in the same snapshot.
    assert not any(earlier <= later for i, earlier in enumerate(reads) for later in reads[i + 1 :])
