"""E2E: the owner-reviewed clean-up of stock facts and the Dream backlog (#682).

Design history: docs/history/2026-11/Yuki-记忆分层P3提取收紧任务书-2026-11-22.md §8. Its
extraction cases X1-X7 left with the hourly extraction, and the model scan that drew up
plans (X10, X14) with the extraction rule it classified by; the other numbers are kept.

Real SQLite and the real write path, the real Dream service, repository and worker loop
body, real Main turns and the real ``yuki`` CLI (child process) for
``show/apply/revert``. The model is the only stand-in: the Dream double returns fixed
structured output.

Each case writes normalized JSON (written facts with ID, kind, category and status,
planned IDs, Dream clusters and operations; person/space/conversation IDs replaced by fixture
labels, times stripped) to ``test-results/memory-stock-cleanup/<X-case>.json``;
identical input gives byte-identical artifacts.

Failure cases, written before the implementation:
  X8  two automatic synonyms of an explicit fact still coexist after a Dream merge to it
      (or the explicit anchor changes);
  X9  the per-run cluster cap is still 12 (20 pending clusters are not all planned, the
      run pays more than 24 calls, or the P1 selection step is counted in them);
  X11 ``apply`` invalidates anything when a planned fact changed or was retracted;
  X12 the clean-up cannot be reverted, or ``revert`` restores a fact that was later
      invalidated for another reason;
  X13 the Dream backlog is invisible (``DreamHealth.unreviewed_facts`` missing or not
      falling by the reviewed count);
  X15 the CLI output, the stats output or the logs carry fact text;
  X16 a cleaned fact still renders in the resident segment, or an unplanned fact
      (the evaluation-set basis analogue) changes state.

X17 is the #682 follow-up beyond the task book (production: Dream merges 0 while new
facts keep arriving):
  X17 a new synonym of an already reviewed fact reaches the scheduled
      incremental Dream run without that fact (the reviewed fact is grouped with its
      other reviewed neighbour and the group is dropped), so the duplicate stays active;
      or the run pays more Dream calls than before, changes the older fact, or touches
      the unrelated reviewed fact.
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import func, select
from tests.support.memory_resident_scene import (
    QQ,
    ResidentScene,
    _refs,
    build_dream_worker,
    build_selection,
    normalize,
    run_cli,
)
from tests.support.model_executor import HttpBoundaryModelExecutor

from yuki.memory.enums import (
    MemoryAuthority,
    MemoryFactRelationType,
    MemoryInvalidationReason,
    MemoryKind,
    MemorySourceType,
)
from yuki.persistence.models import (
    MemoryFactModel,
    MemoryFactRelationModel,
    MemoryFactStateEventModel,
)

RESULTS = Path(__file__).resolve().parents[2] / "test-results" / "memory-stock-cleanup"
EXPLICIT = {"source_type": MemorySourceType.EXPLICIT, "authority": MemoryAuthority.EXPLICIT}


@pytest.fixture
async def scene(database, tmp_path):
    return await ResidentScene(database, tmp_path).build()


# ---------------------------------------------------------------------- helpers
def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _artifact(scene: ResidentScene, case: str, payload: dict[str, Any]) -> Path:
    RESULTS.mkdir(parents=True, exist_ok=True)
    path = RESULTS / f"{case}.json"
    path.write_text(normalize(payload, scene.labels()) + "\n", encoding="utf-8")
    return path


async def _facts(scene: ResidentScene, fact_ids: list[int]) -> list[dict[str, Any]]:
    async with scene.database.read_session() as reader:
        rows = (
            await reader.scalars(
                select(MemoryFactModel)
                .where(MemoryFactModel.id.in_(fact_ids))
                .order_by(MemoryFactModel.id)
            )
        ).all()
    return [
        {
            "id": row.id,
            "kind": row.kind,
            "category": row.category,
            "status": row.status,
            "invalidated_reason": row.invalidated_reason,
            "source_type": row.source_type,
        }
        for row in rows
    ]


# --------------------------------------------------------------------------- X8
def _dream_aliases(request, contents: dict[int, str]) -> dict[int, str]:
    by_text = {" ".join(content.split()): fact_id for fact_id, content in contents.items()}
    aliases: dict[int, str] = {}
    for message in request.messages:
        try:
            payload = json.loads(message.content or "")
        except ValueError:
            continue
        for row in _refs(payload):
            fact_id = by_text.get(" ".join(str(row["content"]).split()))
            if fact_id is not None:
                aliases[fact_id] = str(row["ref"])
    return aliases


async def test_x08_dream_merges_automatic_synonyms_into_the_explicit_anchor(scene):
    """Case 8: existing Dream merge, now reachable for backlog synonyms."""
    a1 = await scene.event("private:A", "A", "记住：回复先写结论", key="a1")
    a2 = await scene.event("private:A", "A", "回我的时候先讲结论", key="a2")
    a3 = await scene.event("private:A", "A", "先说结论，再说过程", key="a3")
    anchor = await scene.fact(
        "anchor", "A", "回复先写结论", evidence=(a1,), kind=MemoryKind.PREFERENCE, **EXPLICIT
    )
    first = await scene.fact(
        "syn1", "A", "回复时先讲结论", evidence=(a2,), kind=MemoryKind.PREFERENCE
    )
    second = await scene.fact(
        "syn2", "A", "先说结论再说过程", evidence=(a3,), kind=MemoryKind.PREFERENCE
    )
    async with scene.database.read_session() as reader:
        anchor_before = (await reader.get(MemoryFactModel, anchor)).content

    def merge(request):
        aliases = _dream_aliases(request, scene.contents)
        return json.dumps(
            {
                "actions": [
                    {
                        "operation": "merge",
                        "source_refs": [aliases[anchor], aliases[first], aliases[second]],
                        "anchor_ref": aliases[anchor],
                    }
                ]
            }
        )

    scene.dream_responder = merge
    run = await scene.dream_run(clusters=(("anchor", "syn1", "syn2"),))
    async with scene.database.read_session() as reader:
        relations = sorted(
            (row.source_fact_id, row.target_fact_id)
            for row in (
                await reader.scalars(
                    select(MemoryFactRelationModel).where(
                        MemoryFactRelationModel.relation_type
                        == MemoryFactRelationType.EQUIVALENT.value
                    )
                )
            ).all()
        )
        anchor_after = await reader.get(MemoryFactModel, anchor)

    facts = await _facts(scene, [anchor, first, second])
    assert run.status.value == "completed"
    assert [row["status"] for row in facts] == ["active", "superseded", "superseded"]
    assert relations == [(first, anchor), (second, anchor)]
    assert anchor_after.content == anchor_before and anchor_after.status == "active"
    _artifact(scene, "X8", {"facts": facts, "equivalent_to_anchor": relations})


# ------------------------------------------------------------------ X9 / X13 Dream
class _OrthogonalEmbedding:
    """Fake embedding with one-hot vectors: each ``alike`` consecutive facts resemble each other."""

    def __new__(cls, *, alike: int = 1):
        from yuki.memory.embedding.fake import FakeEmbeddingProvider
        from yuki.memory.embedding.models import EmbeddingVector

        class Provider(FakeEmbeddingProvider):
            def __init__(self) -> None:
                super().__init__(dimensions=256)
                self._slots: dict[str, int] = {}

            def _vector(self, text: str) -> EmbeddingVector:
                slot = self._slots.setdefault(text, len(self._slots)) // alike
                values = tuple(1.0 if index == slot else 0.0 for index in range(256))
                return EmbeddingVector(values=values, dimensions=256)

        return Provider()


async def _scheduled_dream(scene: ResidentScene, provider):
    """Real embeddings (fake provider) + the real incremental plan + the worker loop body."""
    from yuki.concurrency import ConcurrencyManager
    from yuki.memory.dream.repository import DreamRepository
    from yuki.memory.dream.service import DreamService
    from yuki.memory.embedding.runtime import MemoryEmbeddingRuntime
    from yuki.memory.embedding.worker import MemoryEmbeddingWorker
    from yuki.memory.fts import SQLiteMemoryFTSIndex
    from yuki.memory.retrieval import MemoryRetriever

    settings = scene.settings.model_copy(
        update={
            "memory_embedding_enabled": True,
            "memory_embedding_worker_enabled": False,
            "memory_embedding_dimensions": 256,
        }
    )
    memories = scene.chat._memories
    embeddings = MemoryEmbeddingRuntime(
        settings=settings,
        database=scene.database,
        facts=memories,
        retriever=MemoryRetriever(
            repository=memories.repository, lexical_index=SQLiteMemoryFTSIndex(scene.database)
        ),
        provider=provider,
    )
    await embeddings.start()
    assert embeddings.jobs is not None
    vectors = MemoryEmbeddingWorker(
        provider=provider,
        jobs=embeddings.jobs,
        interval_seconds=1,
        claim_limit=20,
        retry_initial_seconds=1,
    )
    while await vectors.process_once():
        pass
    models = HttpBoundaryModelExecutor(scene.provider)
    repository = DreamRepository(scene.database)
    service = DreamService(
        settings=settings,
        repository=repository,
        facts=memories,
        mutations=scene.harness_mutations(),
        embeddings=embeddings,
        models=models,
        concurrency=ConcurrencyManager(),
    )
    worker = build_dream_worker(scene, repository, service, build_selection(scene, models))
    return repository, service, worker


def _keep_all(request) -> str:
    refs = sorted(
        {
            str(row["ref"])
            for message in request.messages[1:]
            for row in _refs(json.loads(message.content or "null"))
        }
    )
    return json.dumps({"actions": [{"operation": "keep", "source_refs": refs}]})


async def _pending_facts(scene: ResidentScene, count: int) -> list[int]:
    ids = []
    for index in range(count):
        event = await scene.event("private:A", "A", f"长期事实样本 {index}")
        ids.append(
            await scene.fact(f"pending_{index}", "A", f"长期事实样本 {index}", evidence=(event,))
        )
    return ids


async def test_x09_one_run_plans_forty_clusters(scene):
    """Case 9: 40 pending pairs of similar facts, default settings -> all 40 in one run."""
    await _pending_facts(scene, 80)
    repository, service, worker = await _scheduled_dream(scene, _OrthogonalEmbedding(alike=2))
    scene.dream_responder = _keep_all
    scene.selection_responder = lambda request: json.dumps({"selected": []})
    run = await service.plan_incremental(scheduled_slot="x9")
    # A scheduled incremental run is created running, as the worker loop plans it.
    await worker._drain_active()
    finished = await repository.get_run(run.public_id)

    assert scene.settings.memory_dream_max_clusters_per_run == 48
    assert scene.settings.memory_dream_max_model_calls_per_run == 48
    assert finished.statistics.candidate_clusters >= 40
    assert finished.completed_clusters == 40
    assert len(scene.dream_requests) == finished.model_calls == 40 <= 48
    # The pending facts are person facts: persons have no core set any more (P4 §4.4),
    # so the group core-set selection step has no due owner and makes no call.
    assert len(scene.selection_requests) == 0
    _artifact(
        scene,
        "X9",
        {
            "cluster_cap": scene.settings.memory_dream_max_clusters_per_run,
            "planned_clusters": finished.completed_clusters + finished.failed_clusters,
            "dream_model_calls": finished.model_calls,
            "selection_calls": len(scene.selection_requests),
            "status": finished.status.value,
        },
    )


async def test_x13_backlog_is_visible_and_falls_by_the_reviewed_count(scene):
    """Case 13: 60 unreviewed pairs; one run reviews 48 of them."""
    await _pending_facts(scene, 120)
    repository, service, worker = await _scheduled_dream(scene, _OrthogonalEmbedding(alike=2))
    scene.dream_responder = _keep_all
    scene.selection_responder = lambda request: json.dumps({"selected": []})
    before = (await worker.health()).unreviewed_facts
    run = await service.plan_incremental(scheduled_slot="x13")
    # A scheduled incremental run is created running, as the worker loop plans it.
    await worker._drain_active()
    finished = await repository.get_run(run.public_id)
    after = (await worker.health()).unreviewed_facts

    reviewed = 2 * finished.completed_clusters
    assert before == 120
    assert reviewed == 96
    assert after == before - reviewed
    _artifact(
        scene,
        "X13",
        {"unreviewed_before": before, "reviewed": reviewed, "unreviewed_after": after},
    )


# -------------------------------------------------------------------------- X17
REPLY = "回我消息时先说结论"
REPORT = "写周报先列结论再附数据"
NEW_REPLY = "回消息先讲结论别绕弯"
# The fixture's own meaning per text; the Dream stand-in merges by this, not by cluster.
MEANING = {REPLY: "reply", REPORT: "report", NEW_REPLY: "reply"}
# Reply·report 0.89, reply·new 0.83, report·new 0.52 against the default 0.70.
GEOMETRY = {REPLY: (1.0, 0.0, 0.0), REPORT: (1.0, 0.5, 0.0), NEW_REPLY: (1.0, -0.6, 0.3)}


class _GeometryEmbedding:
    """Fake embedding giving each fixture text its ``GEOMETRY`` vector (zero-padded)."""

    def __new__(cls):
        from yuki.memory.embedding.fake import FakeEmbeddingProvider
        from yuki.memory.embedding.models import EmbeddingVector

        class Provider(FakeEmbeddingProvider):
            def _vector(self, text: str) -> EmbeddingVector:
                head = GEOMETRY[text.rsplit("\nFact: ", 1)[1]]
                return EmbeddingVector(values=head + (0.0,) * (256 - len(head)), dimensions=256)

        return Provider(dimensions=256)


def _cosine(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    def norm(vector: tuple[float, ...]) -> float:
        return sum(value * value for value in vector) ** 0.5

    return sum(a * b for a, b in zip(left, right, strict=True)) / (norm(left) * norm(right))


async def test_x17_new_synonym_reaches_dream_with_its_reviewed_original(scene):
    """Case 17: A and B reviewed together; a later synonym N of A is merged into A.

    Failure cases, written before the fix (F1, F8, F9 here; F2-F7 in
    tests/unit/test_dream_planning_cost.py):
      F1 a new synonym N of a reviewed fact A, where A was clustered with reviewed B and
         B·N is below the threshold, is planned as a singleton instead of with A;
      F2 incremental mode emits a cluster with no changed fact (a wasted Dream call);
      F3 full-mode clusters differ from before the fix;
      F4 a fact appears in two clusters of one run, or a changed fact appears in none;
      F5 a changed fact with no neighbour costs a request, or is never settled;
      F6 an unchanged fact adjacent to no changed fact enters a cluster;
      F7 complete-link or the max cluster size is violated, or a cluster crosses
         partitions;
      F8 the scheduled incremental run still leaves N active beside A; N must be
         superseded into A with A's ID, content and status unchanged, B untouched, and
         no more Dream calls than before for the same data (one: N's cluster);
      F9 the artifact differs between two runs.
    """
    threshold = scene.settings.memory_dream_similarity_threshold
    assert _cosine(GEOMETRY[REPLY], GEOMETRY[REPORT]) >= threshold
    assert _cosine(GEOMETRY[REPLY], GEOMETRY[NEW_REPLY]) >= threshold
    assert _cosine(GEOMETRY[REPORT], GEOMETRY[NEW_REPLY]) < threshold
    provider = _GeometryEmbedding()
    scene.selection_responder = lambda request: json.dumps({"selected": []})

    async def scheduled(slot: str):
        repository, service, worker = await _scheduled_dream(scene, provider)
        requests = len(scene.dream_requests)
        run = await service.plan_incremental(scheduled_slot=slot)
        # A scheduled incremental run is created running, as the worker loop plans it.
        await worker._drain_active()
        return (
            await repository.get_run(run.public_id),
            await repository.run_page(run.public_id, page_size=50),
            len(scene.dream_requests) - requests,
        )

    # Day 1: two related but different preferences are reviewed together.
    preference = {"kind": MemoryKind.PREFERENCE}
    said = await scene.event("private:A", "A", f"以后{REPLY}", key="reply")
    older = await scene.fact("reply", "A", REPLY, evidence=(said,), **preference)
    said = await scene.event("private:A", "A", f"以后{REPORT}", key="report")
    report = await scene.fact("report", "A", REPORT, evidence=(said,), **preference)
    scene.dream_responder = _keep_all
    first, first_page, first_calls = await scheduled("x17-day-1")

    # Day 2: the same meaning as A arrives again.
    said = await scene.event("private:A", "A", f"{NEW_REPLY}，其他都好说", key="new")
    new = await scene.fact("new", "A", NEW_REPLY, evidence=(said,), **preference)
    contents = await scene.contents_of([older, report, new])
    assert contents == {older: REPLY, report: REPORT, new: NEW_REPLY}
    labels = {older: "A", report: "B", new: "N"}

    def merge_same_meaning(request) -> str:
        aliases = _dream_aliases(request, contents)
        meanings: dict[str, list[str]] = {}
        for fact_id in sorted(aliases):
            meanings.setdefault(MEANING[contents[fact_id]], []).append(aliases[fact_id])
        return json.dumps(
            {
                "actions": [
                    {"operation": "merge", "source_refs": refs, "anchor_ref": refs[0]}
                    if len(refs) > 1
                    else {"operation": "keep", "source_refs": refs}
                    for refs in meanings.values()
                ]
            }
        )

    scene.dream_responder = merge_same_meaning
    second, second_page, second_calls = await scheduled("x17-day-2")

    async with scene.database.read_session() as reader:
        relations = sorted(
            (labels[row.source_fact_id], labels[row.target_fact_id])
            for row in (
                await reader.scalars(
                    select(MemoryFactRelationModel).where(
                        MemoryFactRelationModel.relation_type
                        == MemoryFactRelationType.EQUIVALENT.value
                    )
                )
            ).all()
        )
    facts = await _facts(scene, [older, report, new])
    after = await scene.contents_of([older, report])

    def run_record(run, page, calls: int) -> dict[str, Any]:
        return {
            "status": run.status.value,
            "clusters": [sorted(labels[i] for i in item.fact_ids) for item in page.clusters],
            "operations": [
                {
                    "operation": item.operation.value,
                    "sources": sorted(labels[i] for i in item.source_fact_ids),
                    "anchor": labels.get(item.anchor_fact_id),
                }
                for item in page.operations
            ],
            "dream_model_calls": run.model_calls,
            "dream_requests": calls,
        }

    runs = [
        run_record(first, first_page, first_calls),
        run_record(second, second_page, second_calls),
    ]
    assert [row["status"] for row in facts] == ["active", "active", "superseded"]
    assert relations == [("N", "A")]
    assert runs[1]["clusters"] == [["A", "N"]]
    assert after == {older: REPLY, report: REPORT}
    assert runs[0]["clusters"] == [["A", "B"]]
    assert [run["status"] for run in runs] == ["completed", "completed"]
    assert [(run["dream_model_calls"], run["dream_requests"]) for run in runs] == [
        (1, 1),
        (1, 1),
    ]
    _artifact(
        scene,
        "X17",
        {
            "meaning": {labels[i]: MEANING[text] for i, text in contents.items()},
            "similarity": {
                f"{labels[left]}·{labels[right]}": round(
                    _cosine(GEOMETRY[contents[left]], GEOMETRY[contents[right]]), 2
                )
                for left, right in ((older, report), (older, new), (report, new))
            },
            "runs": runs,
            "facts": [{**row, "id": labels[row["id"]]} for row in facts],
            "equivalent": relations,
        },
    )


# ----------------------------------------------------------------- clean-up helpers
async def _write_plan(scene: ResidentScene, fact_ids: list[int]) -> Path:
    """The plan file an owner draws up: when, and each fact's ID and current signature."""
    from yuki.memory.dream.repository import fact_signature

    async with scene.database.read_session() as reader:
        facts = await scene.chat._memories.repository.get_facts(tuple(fact_ids), session=reader)
    path = scene.tmp_path / "plan.json"
    path.write_text(
        json.dumps(
            {
                "scanned_at": "2026-12-24T00:00:00Z",
                "facts": [
                    {"fact_id": item.id, "signature": fact_signature(item)} for item in facts
                ],
            }
        ),
        "utf-8",
    )
    return path


async def _cli(scene: ResidentScene, command: str, plan_path: Path, *extra: str):
    return await run_cli(
        scene.database.url,
        "memory",
        "hygiene",
        "task-scoped",
        command,
        "--plan",
        str(plan_path),
        *extra,
    )


async def _state_events(scene: ResidentScene) -> int:
    async with scene.database.read_session() as reader:
        return int(await reader.scalar(select(func.count()).select_from(MemoryFactStateEventModel)))


def _plan_ids(plan_path: Path) -> list[int]:
    return [item["fact_id"] for item in json.loads(plan_path.read_text("utf-8"))["facts"]]


TASK_TEXT = ("PR #31 先别合", "把任务书第三节改完再交", "这个分支今晚推上去")


async def _cleanup_fixture(scene: ResidentScene) -> dict[str, int]:
    """Automatic task-scoped facts plus every kind of fact the clean-up must never touch."""
    ids: dict[str, int] = {}
    a = await scene.event("private:A", "A", "PR #31 先别合，任务书第三节改完再交")
    b = await scene.event("private:B", "B", "这个分支今晚推上去")
    g = await scene.event("space:G", "B", "群里周五晚上一起打游戏")
    ids["task_a"] = await scene.fact(
        "task_a", "A", TASK_TEXT[0], evidence=(a,), kind=MemoryKind.PREFERENCE
    )
    ids["task_a2"] = await scene.fact("task_a2", "A", TASK_TEXT[1], evidence=(a,))
    ids["task_b"] = await scene.fact("task_b", "B", TASK_TEXT[2], evidence=(b,))
    ids["long_a"] = await scene.fact(
        "long_a", "A", "喜欢喝乌龙茶", evidence=(a,), kind=MemoryKind.PREFERENCE
    )
    ids["group"] = await scene.fact("group", "G", "群里周五晚上一起打游戏", evidence=(g,))
    ids["explicit"] = await scene.fact(
        "explicit", "A", "PR 合并前先看测试", evidence=(a,), kind=MemoryKind.PREFERENCE, **EXPLICIT
    )
    ids["episode"] = await scene.fact(
        "episode", "A", "一起把 PR #31 的任务书改完了", evidence=(a,), kind=MemoryKind.EPISODE
    )
    ids["self"] = await scene.fact("self", "self", "这次要把分支今晚推上去")
    return ids


# -------------------------------------------------------------------------- X11
async def test_x11_apply_rejects_the_whole_plan_when_a_fact_changed(scene):
    """Case 11: one planned fact edited, another retracted -> nothing changes."""
    ids = await _cleanup_fixture(scene)
    path = await _write_plan(scene, [ids["task_a"], ids["task_a2"], ids["task_b"]])
    await scene.set_fact(ids["task_a2"], content="把任务书第三节和第四节改完再交")
    assert await scene.chat._memories.invalidate_fact(
        ids["task_b"], reason=MemoryInvalidationReason.USER_RETRACTED, actor_user_id=QQ["B"]
    )
    before = await _facts(scene, list(ids.values()))
    events_before = await _state_events(scene)
    result = await _cli(scene, "apply", path)

    assert result.returncode != 0, result
    assert await _facts(scene, list(ids.values())) == before
    assert await _state_events(scene) == events_before
    output = json.loads(result.stdout)
    assert sorted(item["fact_id"] for item in output["rejected"]) == sorted(
        [ids["task_a2"], ids["task_b"]]
    )
    _artifact(scene, "X11", {"cli": output, "facts": before})


# -------------------------------------------------------------------------- X12
async def test_x12_revert_restores_only_administrator_invalidations(scene):
    """Case 12: apply, a user re-retracts one planned fact, revert restores the rest."""
    ids = await _cleanup_fixture(scene)
    path = await _write_plan(scene, [ids["task_a"], ids["task_a2"], ids["task_b"]])
    applied = await _cli(scene, "apply", path)
    assert applied.returncode == 0, applied
    after_apply = await _facts(scene, [ids["task_a"], ids["task_a2"], ids["task_b"]])
    memories = scene.chat._memories
    assert await memories.restore_fact(ids["task_b"], actor_user_id=QQ["B"]) is not None
    assert await memories.invalidate_fact(
        ids["task_b"], reason=MemoryInvalidationReason.USER_RETRACTED, actor_user_id=QQ["B"]
    )
    reverted = await _cli(scene, "revert", path)
    after_revert = await _facts(scene, [ids["task_a"], ids["task_a2"], ids["task_b"]])

    assert [(row["status"], row["invalidated_reason"]) for row in after_apply] == [
        ("invalidated", "administrator_invalidated")
    ] * 3
    assert reverted.returncode == 0, reverted
    assert [(row["status"], row["invalidated_reason"]) for row in after_revert] == [
        ("active", None),
        ("active", None),
        ("invalidated", "user_retracted"),
    ]
    _artifact(
        scene,
        "X12",
        {
            "apply": json.loads(applied.stdout),
            "after_apply": after_apply,
            "revert": json.loads(reverted.stdout),
            "after_revert": after_revert,
        },
    )


# -------------------------------------------------------------------------- X15
async def test_x15_no_fact_text_in_cli_stats_or_logs(scene, caplog):
    """Case 15: show/apply/revert output, stats and logs carry IDs and counts only."""
    from yuki.memory.quality.task_scoped import TaskScopedHygiene, TaskScopedPlan

    caplog.set_level(logging.DEBUG)
    ids = await _cleanup_fixture(scene)
    texts = sorted(set(scene.contents.values()), key=len)
    # The CLI logs in its own process; the same steps here put their records in reach.
    plan = TaskScopedPlan.read(await _write_plan(scene, [ids["long_a"]]))
    await TaskScopedHygiene(scene.database).apply(plan)
    await TaskScopedHygiene(scene.database).revert(plan)
    path = await _write_plan(scene, [ids["task_a"], ids["task_a2"], ids["task_b"]])
    show = await _cli(scene, "show", path)
    applied = await _cli(scene, "apply", path)
    reverted = await _cli(scene, "revert", path)
    stats = await run_cli(scene.database.url, "memory", "stats", "--hours", "1")
    # Yuki's own log records (third-party driver debug output is not Yuki's logging).
    logs = "\n".join(
        record.getMessage() for record in caplog.records if record.name.startswith("yuki")
    )

    assert [item.returncode for item in (show, applied, reverted)] == [0, 0, 0]
    assert "memory_task_scoped_applied" in logs and "memory_task_scoped_reverted" in logs
    assert stats.returncode == 0, stats
    stats_payload = json.loads(stats.stdout)
    weekly = stats_payload["automatic_facts_by_week"]
    assert sum(row["count"] for row in weekly) >= 5
    assert sum(row["task_scoped_pattern"] for row in weekly) >= 3
    for surface in (show.stdout, applied.stdout, reverted.stdout, stats.stdout, logs):
        assert not [text for text in texts if text in surface]
    _artifact(
        scene,
        "X15",
        {
            "planned": _plan_ids(path),
            "show": json.loads(show.stdout),
            "apply": json.loads(applied.stdout),
            "revert": json.loads(reverted.stdout),
            "stats_weekly": [
                {key: value for key, value in row.items() if key != "week"} for row in weekly
            ],
        },
    )


# -------------------------------------------------------------------------- X16
async def test_x16_cleaned_fact_leaves_the_resident_segment_and_basis_stays(scene):
    """Case 16: a core-set fact is cleaned; the unplanned basis fact keeps its state."""
    g1 = await scene.event("space:G", "A", "PR #40 今晚合并；本群周五聚餐", key="g1")
    task = await scene.fact("task", "G", "PR #40 今晚合并", evidence=(g1,))
    basis = await scene.fact("basis", "G", "周五聚餐", evidence=(g1,))
    await scene.write_set("G", [task, basis], source="dream")
    await scene.dream_run()
    before = await scene.turn("B", "清理之前", group="G")
    path = await _write_plan(scene, [task])
    applied = await _cli(scene, "apply", path)
    after = await scene.turn("B", "清理之后", group="G")

    assert applied.returncode == 0, applied
    assert _plan_ids(path) == [task]
    assert task in before.fact_ids and basis in before.fact_ids
    assert task not in after.fact_ids and basis in after.fact_ids
    facts = await _facts(scene, [task, basis])
    assert [row["status"] for row in facts] == ["invalidated", "active"]
    _artifact(
        scene,
        "X16",
        {
            "rendered_before": before.fact_ids,
            "rendered_after": after.fact_ids,
            "facts": facts,
        },
    )
