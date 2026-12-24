"""Paid Memory results finish through their original SQLite receipts and budgets."""

from contextlib import asynccontextmanager

import pytest
from sqlalchemy import select, update
from tests.conftest import make_settings
from tests.support.model_executor import InjectedModelExecutor
from tests.support.service_dependencies import tool_dependencies
from tests.unit.test_dream_busy_recovery import _case
from tests.unit.test_memory_mutation import _event, _service

from yuki.llm.fake import FakeLLMProvider
from yuki.memory.dream.db_models import MemoryDreamClusterModel
from yuki.memory.dream.models import DreamClusterStatus, DreamOutput
from yuki.memory.dream.service import DreamBudgetExhausted
from yuki.memory.self_reflection.models import SelfReflectionOutput
from yuki.memory.self_reflection.repository import SelfReflectionRepository
from yuki.memory.self_reflection.service import (
    _CHECKPOINT,
    ReflectionCheckpoint,
    SelfReflectionService,
)
from yuki.memory.self_reflection.worker import SelfReflectionWorker
from yuki.persistence.models import MemorySelfReflectionRunModel


@pytest.mark.parametrize("merge_owner", [False, True])
async def test_reflection_checkpoint_finishes_after_the_original_daily_request_is_spent(
    database, merge_owner
):
    mutations, _, ledger, _ = _service(database, self_memory_enabled=True)
    repository = SelfReflectionRepository(database)
    await repository.scan_new_events()
    source = await _event(
        ledger,
        message_id="reflection-paid-tail",
        sender_user_id="1001",
        content="我觉得你很喜欢认真核对事实",
    )
    settings = make_settings(
        database.url,
        self_memory_enabled=True,
        memory_self_reflection_enabled=True,
        memory_self_reflection_event_threshold=1,
        memory_self_reflection_character_threshold=1,
        memory_self_reflection_max_daily_calls=1,
    )
    await repository.scan_new_events()
    (batch,) = await repository.claim_due(
        scheduled_slot="original-paid",
        event_threshold=1,
        character_threshold=1,
        max_wait_seconds=0,
        max_events=10,
        max_characters=16000,
        force=True,
        self_name="Yuki",
    )
    provider = FakeLLMProvider(lambda _: (_ for _ in ()).throw(AssertionError("replayed model")))
    service = SelfReflectionService(
        settings=settings,
        repository=repository,
        mutations=mutations,
        models=InjectedModelExecutor(provider),
    )
    _, event_map, tool_map = await service._input(batch)
    output = SelfReflectionOutput.model_validate(
        {
            "episodes": [
                {
                    "title": "聊到核对事实",
                    "passages": [
                        {"evidence_refs": ["event_1"], "content": "对方说我很喜欢认真核对事实。"}
                    ],
                    "importance": 3,
                }
            ]
        }
    )
    await repository.save_checkpoint(
        batch.run_id,
        _CHECKPOINT.dump_json(
            ReflectionCheckpoint(output.model_dump(mode="json"), event_map, tool_map)
        ).decode(),
    )
    worker = SelfReflectionWorker(
        settings=settings,
        repository=repository,
        service=service,
        social=tool_dependencies(database, settings)["social_service"],
    )
    paid = await worker.control.reserve_request(batch.run_id)
    await worker.control.finish_request(paid, "completed", 12)
    if merge_owner:
        from tests.unit.test_memory_person_identity import merge_people

        from yuki.identity.canonical_repository import find_identity_binding

        async with database.read_session() as reader:
            target = (await find_identity_binding(reader, "1002")).person_id
            saved = (await reader.get(MemorySelfReflectionRunModel, batch.run_id)).checkpoint_json
        await merge_people(database, source.author_person_id, target)
        async with database.read_session() as reader:
            assert (
                await reader.get(MemorySelfReflectionRunModel, batch.run_id)
            ).checkpoint_json == saved
    assert await repository.recover_interrupted(batch.run_id, "sqlite_busy") == "failed"
    await worker.run_now(
        source_event_id=source.id, conversation_id=source.canonical_conversation_id
    )
    assert await worker.process_once() == 1
    assert not provider.requests
    assert (await worker.control.snapshot())["calls_today"] == 1
    async with database.read_session() as reader:
        original = await reader.get(MemorySelfReflectionRunModel, batch.run_id)
        assert original.status == "completed" and original.committed_count == 1


async def test_dream_worker_applies_paid_preview_at_limit_and_defers_only_new_request(
    database, monkeypatch
):
    _, dreams, service, run, worker, calls = await _case(database, monkeypatch, clusters=3)
    settings = make_settings(database.url, memory_dream_max_model_calls_per_run=2)
    service._settings = worker._settings = settings
    first = await dreams.claim_next_cluster(run.public_id)
    _, operations, valid = await service.process_cluster(run, first)
    assert valid
    await dreams.finish_cluster(
        first.id, status=DreamClusterStatus.COMPLETED, operation_count=operations
    )
    second = await dreams.claim_next_cluster(run.public_id)
    assert await dreams.reserve_model_call(
        run_public_id=run.public_id, cluster_id=second.id, maximum=2
    )
    _, _, fingerprint = await service._input(await dreams.cluster_facts(second))
    await dreams.save_preview(
        cluster_id=second.id,
        source_fingerprint=fingerprint,
        proposal=DreamOutput(),
        model_calls=1,
        source_characters=10,
        output_characters=0,
    )
    async with database.immediate_session() as writer:
        await writer.execute(
            update(MemoryDreamClusterModel)
            .where(MemoryDreamClusterModel.id == second.id)
            .values(status="pending")
        )

    async def no_more_requests(*args, **kwargs):
        assert not await dreams.reserve_model_call(
            run_public_id=run.public_id, cluster_id=kwargs["cluster"].id, maximum=2
        )
        raise DreamBudgetExhausted()

    monkeypatch.setattr(service, "_decide", no_more_requests)
    await worker._drain_active()
    assert len(calls) == 1 and (await dreams.get_run(run.public_id)).model_calls == 2
    async with database.read_session() as reader:
        rows = list(
            await reader.scalars(
                select(MemoryDreamClusterModel).order_by(MemoryDreamClusterModel.id)
            )
        )
    assert rows[1].status == "completed" and rows[1].error_category is None
    assert rows[2].status == "skipped" and rows[2].error_category == "budget_deferred"


@pytest.mark.parametrize("recovery", ["worker", "restart"])
async def test_empty_paid_dream_applied_receipt_prevents_model_replay(
    database, monkeypatch, recovery
):
    _facts, dreams, service, run, worker, calls = await _case(database, monkeypatch)
    original = service._facts.repository.write_session
    decide = service._decide

    async def empty_decision(*args, **kwargs):
        await decide(*args, **kwargs)
        return DreamOutput(), 1

    monkeypatch.setattr(service, "_decide", empty_decision)

    @asynccontextmanager
    async def uncertain(*args, **kwargs):
        async with original(*args, **kwargs) as writer:
            yield writer
        raise RuntimeError("commit acknowledgement lost")

    monkeypatch.setattr(service._facts.repository, "write_session", uncertain)
    if recovery == "worker":
        await worker._drain_active()
    else:
        cluster = await dreams.claim_next_cluster(run.public_id)
        with pytest.raises(RuntimeError, match="acknowledgement"):
            await service.process_cluster(run, cluster)
        assert await dreams.reset_processing_after_restart() == 1
    page = await dreams.run_page(run.public_id)
    assert page.clusters[0].status == DreamClusterStatus.COMPLETED
    assert page.clusters[0].operation_count == 0
    assert len(calls) == 1
