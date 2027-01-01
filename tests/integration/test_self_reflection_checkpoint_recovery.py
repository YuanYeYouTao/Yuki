"""Saved reflection outputs retain their original result positions and effects.

Failure cases for checkpoints paid for before 0182, whose output may still hold
``proposals`` (retired; Dream now settles habits and facts from episodes):

* the saved proposal is written, or an old candidate decision in it fails the run, so the
  batch never finishes;
* a fact its proposal had already committed is removed or repeated;
* the episode of the same checkpoint is lost, or finishing buys a new model request.
"""

import json
from pathlib import Path

import pytest
from sqlalchemy import func, select
from tests.conftest import make_settings
from tests.support.model_executor import InjectedModelExecutor
from tests.unit.test_self_initiative_memory import claim, finish, record, seed

from yuki.llm.fake import FakeLLMProvider
from yuki.memory.self_reflection.control import ReflectionControlRepository
from yuki.memory.self_reflection.repository import SelfReflectionRepository
from yuki.memory.self_reflection.service import (
    _CHECKPOINT,
    ReflectionCheckpoint,
    SelfReflectionMutationError,
    SelfReflectionService,
)
from yuki.persistence.models import (
    MemoryFactModel,
    MemoryMutationReceiptModel,
    MemorySelfReflectionResultModel,
)


def episode(content="我生成了曲线绘图，并校验了实际产物。"):
    return {
        "title": "生成曲线绘图",
        "passages": [{"evidence_refs": ["tool_1"], "content": content}],
        "importance": 4,
    }


async def reflection_case(database, output):
    mutations, _, source, initiative = await seed(database)
    await record(database, source, initiative)
    await finish(database, initiative)
    (batch,) = await claim(database)
    settings = make_settings(
        database.url,
        self_memory_enabled=True,
        memory_self_reflection_max_daily_calls=1,
    )
    provider = FakeLLMProvider(lambda _: json.dumps(output, ensure_ascii=False))
    repository = SelfReflectionRepository(database)
    reflection = SelfReflectionService(
        settings=settings,
        repository=repository,
        mutations=mutations,
        models=InjectedModelExecutor(provider),
    )
    return reflection, mutations, repository, provider, batch, source


async def spend_original_request(database, reflection, run_id):
    # The injected local provider makes no physical HTTP call; seed that original
    # paid-request fact explicitly, then exercise the real persistent limit.
    control = ReflectionControlRepository(database, reflection._settings)
    request_id = await control.reserve_request(run_id)
    await control.finish_request(request_id, "completed", 17)
    return control


async def results(database, run_id):
    async with database.read_session() as reader:
        return tuple(
            (row.result_kind, row.result_index, row.fact_id)
            for row in await reader.scalars(
                select(MemorySelfReflectionResultModel)
                .where(MemorySelfReflectionResultModel.run_id == run_id)
                .order_by(
                    MemorySelfReflectionResultModel.result_kind,
                    MemorySelfReflectionResultModel.result_index,
                )
            )
        )


async def test_new_checkpoint_resumes_original_items_without_model_or_budget_replay(
    database, monkeypatch
):
    reflection, mutations, repository, provider, batch, _ = await reflection_case(
        database, {"episodes": [episode("我画出了第一条曲线。"), episode("我画出了第二条曲线。")]}
    )
    mutate = mutations.mutate_resolved

    async def interrupt_second(request, context, **kwargs):
        if kwargs.get("self_reflection_result") == (batch.run_id, "episode", 2):
            raise RuntimeError("synthetic interruption before the second item commits")
        return await mutate(request, context, **kwargs)

    monkeypatch.setattr(mutations, "mutate_resolved", interrupt_second)
    with pytest.raises(SelfReflectionMutationError, match="episode_commit_2"):
        await reflection.reflect(batch)
    first = await results(database, batch.run_id)
    assert len(first) == 1 and first[0][:2] == ("episode", 1)
    raw = json.loads(await repository.load_checkpoint(batch.run_id))
    assert set(raw) == {"output", "event_map", "tool_map", "completed_counts"}
    assert set(raw["output"]) == {"episodes"}
    control = await spend_original_request(database, reflection, batch.run_id)
    monkeypatch.setattr(mutations, "mutate_resolved", mutate)

    assert await reflection.reflect(batch) == (2, 2)
    final = await results(database, batch.run_id)
    assert first[0] in final
    assert [row[:2] for row in final] == [("episode", 1), ("episode", 2)]
    assert len(provider.requests) == 1
    assert (await control.snapshot())["calls_today"] == 1
    async with database.read_session() as reader:
        assert await reader.scalar(select(func.count(MemoryFactModel.id))) == 2
        assert await reader.scalar(select(func.count(MemoryMutationReceiptModel.id))) == 2
    await repository.complete(batch, results=2, committed=2)
    assert await reflection.reflect(batch) == (2, 2)
    assert len(provider.requests) == 1


@pytest.mark.parametrize("episode_committed", [False, True])
async def test_checkpoint_with_retired_proposals_finishes_with_its_episodes(
    database, episode_committed
):
    reflection, _, repository, provider, batch, _ = await reflection_case(
        database, {"episodes": [episode()]}
    )
    if episode_committed:
        assert await reflection.reflect(batch) == (1, 1)
    committed = await results(database, batch.run_id)
    _, event_map, tool_map = await reflection._input(batch)
    saved = await repository.load_checkpoint(batch.run_id)
    old = {
        "category": "self_preference",
        "kind": "preference",
        "memory_key": "self:verify",
        "content": "我会记录已核验的产物。",
        "evidence_refs": ["tool_1"],
    }
    raw = json.loads(
        _CHECKPOINT.dump_json(
            ReflectionCheckpoint(
                {
                    "proposals": [
                        old,
                        {"operation": "create", "candidate_ref": "candidate_1", **old},
                        {"operation": "noop", "candidate_decision": "defer"},
                    ],
                    "episodes": [episode()],
                },
                event_map,
                tool_map,
            )
        )
    )
    # Retired envelope keys of still older checkpoints.
    raw.update(fact_map={}, candidate_map={}, payload={})
    await repository.save_checkpoint(batch.run_id, json.dumps(raw), expected=saved)
    control = await spend_original_request(database, reflection, batch.run_id)

    requests = len(provider.requests)
    assert await reflection.reflect(batch) == (1, 1)
    recovered = await results(database, batch.run_id)
    assert set(committed) <= set(recovered)
    assert [row[:2] for row in recovered] == [("episode", 1)]
    assert len(provider.requests) == requests
    assert (await control.snapshot())["calls_today"] == 1
    await repository.complete(batch, results=1, committed=1)
    assert await repository.completed_result(batch.run_id) == (1, 1)
    async with database.read_session() as reader:
        assert await reader.scalar(select(func.count(MemoryFactModel.id))) == 1


@pytest.fixture
def reflection_report():
    folder = Path("test-results/phase1-reflection")
    folder.mkdir(parents=True, exist_ok=True)
    return folder / "recovered.json"


async def test_reflection_repair_only_logs_schema_paths_and_resumes_original_batch(
    database, caplog, reflection_report
):
    """A malformed passage can leak its value or leave only 'redacted' in diagnostics.

    Neither attempt may write a bad checkpoint, skip the batch or change its evidence.
    A private field name and value exercise both input and unexpected-key redaction.
    """
    from yuki.model_runtime.structured import StructuredTaskError

    private = "private-proposal-not-for-logs"
    bad = episode()
    bad["passages"][0]["content"] = {private: private}
    bad["importance"] = private
    output = {"episodes": [bad]}
    reflection, _, repository, provider, batch, _ = await reflection_case(database, output)
    with pytest.raises(StructuredTaskError) as failed:
        await reflection.reflect(batch)
    assert failed.value.attempts == len(provider.requests) == 2
    assert await repository.load_checkpoint(batch.run_id) is None
    assert not await results(database, batch.run_id)
    assert private not in caplog.text
    records = [r.getMessage() for r in caplog.records if "structured_task_validation_" in r.msg]
    assert len(records) == 2
    for line in records:
        assert "episodes.0.passages.0.content:string_type" in line
        assert "episodes.0.importance:int_parsing" in line
    output["episodes"] = [episode()]
    assert await reflection.reflect(batch) == (1, 1)
    final = await results(database, batch.run_id)
    assert len(final) == 1
    reflection_report.write_text(
        json.dumps({"diagnostics": records, "run": batch.run_id, "results": len(final)})
    )
