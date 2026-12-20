"""E2E: memory layering P3, extraction tightening (#682).

Authoritative spec: docs/architecture/Yuki-记忆分层P3提取收紧任务书-2026-11-22.md §8
(cases 1-16 = X1-X16); every §9 question follows its 【推荐】 option.

Real SQLite, the real batch extraction worker (``MemoryWorker.process_once``) and the
real write path, the real Rebuild state machine, the real Dream service, repository and
worker loop body, real Main turns, the real ``yuki`` CLI (child process) for
``show/apply/revert`` and the real scan entry. The model is the only stand-in: the
extraction, Dream and scan doubles return fixed structured output. A double cannot
prove that a real model follows the v8 instruction (that is the offline replay of
§11.2); these cases prove the instruction and schema sent, what gets written, and the
deterministic clean-up and Dream behaviour.

v8 is the only extraction contract (no runtime switch, owner decision 2026-11-22), so
the task book's switch cases X2 (switch off is byte-identical to v7), X6 (flip during a
batch) and X7 (the switch never touches Main) have nothing left to prove and are gone.

Each case writes normalized JSON (instruction / schema digests and versions, written
facts with ID, kind, category and status, plan files, Dream clusters and operations;
person/space/conversation IDs replaced by fixture labels, times stripped) to
``test-results/memory-extraction-tightening/<X-case>.json``; identical input gives
byte-identical artifacts.

Failure cases, written before the implementation:
  X1  extraction still sends the old instruction or versions (or the double's single
      long-term claim is not the only fact written);
  X3  one batch writes two facts for one meaning (the v8 "one claim per meaning" line
      is missing);
  X4  a free category is still written, or the output schema still has ``category``
      (an extra ``category`` from the model is not ignored);
  X5  Rebuild and live extraction send different v8 paragraphs, or Rebuild does not
      record the v8 versions;
  X8  two automatic synonyms of an explicit fact still coexist after a Dream merge to it
      (or the explicit anchor changes);
  X9  the per-run cluster cap is still 12 (20 pending clusters are not all planned, the
      run pays more than 24 calls, or the P1 selection step is counted in them);
  X10 the clean-up plan contains an explicit fact, a SELF fact or an episode;
  X11 ``apply`` invalidates anything when a planned fact changed or was retracted;
  X12 the clean-up cannot be reverted, or ``revert`` restores a fact that was later
      invalidated for another reason;
  X13 the Dream backlog is invisible (``DreamHealth.unreviewed_facts`` missing or not
      falling by the reviewed count);
  X14 the scan waits for the model inside a write transaction, or blocks other writers;
  X15 the plan file, the CLI output, the stats output or the logs carry fact text;
  X16 a cleaned fact still renders in the resident segment, or an unplanned fact
      (the evaluation-set basis analogue) changes state.

X17 is the #682 follow-up beyond the task book (production: Dream merges 0 while
extraction keeps creating facts):
  X17 a newly extracted synonym of an already reviewed fact reaches the scheduled
      incremental Dream run without that fact (the reviewed fact is grouped with its
      other reviewed neighbour and the group is dropped), so the duplicate stays active;
      or the run pays more Dream calls than before, changes the older fact, or touches
      the unrelated reviewed fact.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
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
    tool_call,
)
from tests.support.model_executor import HttpBoundaryModelExecutor

from yuki.memory.enums import (
    MemoryAuthority,
    MemoryFactRelationType,
    MemoryInvalidationReason,
    MemoryKind,
    MemorySourceType,
)
from yuki.model_runtime.models import ModelTask, StructuredOutputMode
from yuki.persistence.models import (
    MemoryFactModel,
    MemoryFactRelationModel,
    MemoryFactStateEventModel,
)

RESULTS = Path(__file__).resolve().parents[2] / "test-results" / "memory-extraction-tightening"
EXPLICIT = {"source_type": MemorySourceType.EXPLICIT, "authority": MemoryAuthority.EXPLICIT}

# §4.1, verbatim. The v8 instruction keeps every old sentence and adds these.
V8_SENTENCES = (
    "只为当前这件事给出的要求、决定或安排——指向某个 PR、issue、分支、文件、任务书、"
    "当次交付物或当次会话——是当次任务指令，不提取；它们留在会话历史与任务记录里。",
    "对方表明以后都适用、或描述的是一般做事方式的，才作为长期偏好提取。",
    "同一批里同一个意思只输出一条 claim。",
)


@pytest.fixture
async def scene(database, tmp_path):
    scene = await ResidentScene(database, tmp_path).build(
        memory_batch_trigger_count=1,
        memory_batch_max_wait_seconds=0,
        memory_rebuild_enabled=True,
    )
    # Extraction requests carry their output schema as the function-tool parameters
    # (a production structured mode), so the schema actually sent can be compared.
    models = scene.harness.processor._memory_worker.extractor._models
    plain = models.structured_output_mode
    models.structured_output_mode = lambda task: (
        StructuredOutputMode.FUNCTION_TOOL if task is ModelTask.MEMORY_EXTRACTION else plain(task)
    )
    return scene


# ---------------------------------------------------------------------- helpers
def _sha(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _schema(request) -> dict[str, Any]:
    (tool,) = request.tools
    assert tool.name == "emit_result"
    return dict(tool.parameters)


def _emit(payload: dict[str, Any]):
    """The structured result as the one ``emit_result`` call of a function-tool reply."""
    return tool_call("emit_result", payload, f"emit-{_sha(json.dumps(payload))[:12]}")


def _schema_sha(request) -> str:
    return _sha(json.dumps(_schema(request), ensure_ascii=False, sort_keys=True))


def _instruction(request) -> str:
    return str(request.messages[0].content or "")


def _claim_properties(schema: dict[str, Any]) -> dict[str, Any]:
    """The claim object of the output schema, wherever pydantic placed it."""
    for definition in schema.get("$defs", {}).values():
        if "evidence_quote" in definition.get("properties", {}):
            return definition
    raise AssertionError("no claim definition in the output schema")


def _artifact(scene: ResidentScene, case: str, payload: dict[str, Any]) -> Path:
    RESULTS.mkdir(parents=True, exist_ok=True)
    path = RESULTS / f"{case}.json"
    path.write_text(normalize(payload, scene.labels()) + "\n", encoding="utf-8")
    return path


def _batch_reply(request, claims: list[dict[str, Any]]):
    """Raw structured output: claims anchored to the event whose text holds the quote."""
    payload = json.loads(request.messages[-1].content)
    return _emit(
        {
            "claims": [
                {
                    "source_event_id": next(
                        item["source_event_id"]
                        for item in payload["events"]
                        if claim["evidence_quote"] in item["content"]
                    ),
                    "claim": claim,
                }
                for claim in claims
            ]
        }
    )


async def _extract(
    scene: ResidentScene, event_keys: list[str], claims: list[dict[str, Any]]
) -> tuple[list[Any], list[int]]:
    """One real live batch over ``event_keys``; returns its requests and new fact IDs."""
    requests: list[Any] = []

    def respond(request):
        requests.append(request)
        return _batch_reply(request, claims)

    worker = scene.harness.processor._memory_worker
    before = max(await scene.fact_ids_after(0), default=0)
    scene.extraction_responder = respond
    try:
        for key in event_keys:
            event = scene.records[key]
            await worker.enqueue(event.id, event.scope.key)
        assert await worker.process_once() == len(event_keys)
    finally:
        scene.extraction_responder = None
    return requests, await scene.fact_ids_after(before)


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


def _claim(content: str, quote: str, *, kind: str = "preference", **extra: Any) -> dict[str, Any]:
    return {
        "subject_ref": "speaker",
        "scope_type": "person",
        "kind": kind,
        "memory_key": f"habit:{_sha(content)[:8]}",
        "content": content,
        "evidence_quote": quote,
        "importance": 4,
        "confidence": 0.9,
        "source_type": "automatic",
        **extra,
    }


MIXED = "这次 PR #12 先别合，等我看完任务书再说；另外以后汇报都先写结论再写过程"
LONG_TERM_QUOTE = "以后汇报都先写结论再写过程"


# --------------------------------------------------------------------------- X1
async def test_x01_extraction_sends_v8_and_writes_only_the_long_term_claim(scene):
    """Case 1: v8 instruction and versions; the double's one long-term claim is all."""
    from yuki.memory.event_extractor import BATCH_EXTRACTION_INSTRUCTION
    from yuki.memory.extraction import EXTRACTION_PROMPT_VERSION, EXTRACTION_SCHEMA_VERSION

    await scene.event("private:A", "A", MIXED, key="mixed")
    requests, written = await _extract(
        scene, ["mixed"], [_claim("汇报先写结论再写过程", LONG_TERM_QUOTE)]
    )

    (request,) = requests
    assert _instruction(request) == BATCH_EXTRACTION_INSTRUCTION.strip()
    assert all(sentence in _instruction(request) for sentence in V8_SENTENCES)
    assert (EXTRACTION_PROMPT_VERSION, EXTRACTION_SCHEMA_VERSION) == (
        "memory-v2-extraction-v8",
        "8",
    )
    facts = await _facts(scene, written)
    assert [(row["kind"], row["category"]) for row in facts] == [("preference", "preference")]
    _artifact(
        scene,
        "X1",
        {
            "instruction_sha256": _sha(_instruction(request)),
            "schema_sha256": _schema_sha(request),
            "prompt_version": EXTRACTION_PROMPT_VERSION,
            "facts": facts,
        },
    )


# --------------------------------------------------------------------------- X3
async def test_x03_one_meaning_in_one_batch_is_one_fact(scene):
    """Case 3: two synonymous events in one batch; the v8 double answers once."""
    await scene.event("private:A", "A", "以后回我消息先说结论", key="s1")
    await scene.event("private:A", "A", "记得先给结论再展开讲", key="s2")
    requests, written = await _extract(
        scene, ["s1", "s2"], [_claim("回复先给结论再展开", "以后回我消息先说结论")]
    )

    (request,) = requests
    events = json.loads(request.messages[-1].content)["events"]
    assert len(events) == 2
    assert "同一批里同一个意思只输出一条 claim。" in _instruction(request)
    facts = await _facts(scene, written)
    assert len(facts) == 1
    _artifact(
        scene,
        "X3",
        {
            "batch_events": len(events),
            "instruction_sha256": _sha(_instruction(request)),
            "facts": facts,
        },
    )


# --------------------------------------------------------------------------- X4
async def test_x04_category_comes_from_kind(scene):
    """Case 4: no category in the output schema; an extra one from the model is ignored."""
    await scene.event(
        "private:A", "A", "我在杭州上班；我喜欢喝乌龙茶；昨天我们一起看了烟火", key="three"
    )
    requests, written = await _extract(
        scene,
        ["three"],
        [
            _claim("在杭州上班", "我在杭州上班", kind="fact", category="自由类别一"),
            _claim("喜欢喝乌龙茶", "我喜欢喝乌龙茶", kind="preference", category="自由类别二"),
            _claim(
                "和 Yuki 一起看了烟火",
                "昨天我们一起看了烟火",
                kind="episode",
                category="自由类别三",
            ),
        ],
    )

    (request,) = requests
    claim_schema = _claim_properties(_schema(request))
    assert "category" not in claim_schema["properties"]
    assert "category" not in claim_schema.get("required", [])
    facts = await _facts(scene, written)
    assert [(row["kind"], row["category"]) for row in facts] == [
        ("fact", "fact"),
        ("preference", "preference"),
        ("episode", "episode"),
    ]
    _artifact(
        scene,
        "X4",
        {
            "claim_schema_properties": sorted(claim_schema["properties"]),
            "schema_sha256": _schema_sha(request),
            "facts": facts,
        },
    )


# --------------------------------------------------------------------------- X5
def _v8_paragraph(instruction: str) -> str:
    start = instruction.index(V8_SENTENCES[0][:12])
    end = instruction.index(V8_SENTENCES[-1]) + len(V8_SENTENCES[-1])
    return instruction[start:end]


async def test_x05_rebuild_and_live_send_the_same_v8_paragraph(scene):
    """Case 5: the same event through Rebuild and live; Rebuild records the v8 versions."""
    from yuki.memory.rebuild.models import MemoryRebuildSelection
    from yuki.memory.rebuild.repository import MemoryRebuildRepository
    from yuki.memory.rebuild.service import MemoryRebuildService, extraction_fingerprint

    event_id = await scene.event("private:A", "A", MIXED, key="mixed")
    worker = scene.harness.processor._memory_worker
    rebuild = MemoryRebuildService(
        settings=scene.settings,
        repository=MemoryRebuildRepository(scene.database),
        ledger=scene.harness.ledger,
        extractor=worker.extractor,
        processor=worker.processor,
    )
    rebuild_requests: list[Any] = []

    def respond(request):
        rebuild_requests.append(request)
        if MIXED not in request.messages[-1].content:
            return _emit({"claims": []})
        return _emit(
            {"claims": [_claim("汇报先写结论再写过程", LONG_TERM_QUOTE, category="多给的类别")]}
        )

    previous, scene.responder = scene.responder, respond
    try:
        run = await rebuild.plan(
            MemoryRebuildSelection(event_ids=(event_id,)), actor_user_id=scene.persons["A"]
        )
        await rebuild.start(run.public_id, actor_user_id=scene.persons["A"])
        while await rebuild.process_extraction_once(
            await rebuild.repository.get_run(run.public_id)
        ):
            pass
    finally:
        scene.responder = previous
    # Rebuild skips events live extraction already processed, so it goes first.
    live_requests, _ = await _extract(
        scene, ["mixed"], [_claim("汇报先写结论再写过程", LONG_TERM_QUOTE)]
    )

    (live,) = live_requests
    (rebuilt,) = rebuild_requests
    assert _v8_paragraph(_instruction(live)) == _v8_paragraph(_instruction(rebuilt))
    assert "category" not in _claim_properties(_schema(rebuilt))["properties"]
    model_name = worker.extractor.model_name
    stored = (await rebuild.repository.get_run(run.public_id)).extraction_fingerprint
    assert stored == extraction_fingerprint(scene.settings, model_name=model_name)
    async with scene.database.read_session() as reader:
        from yuki.persistence.models import MemoryRebuildProposalModel

        proposals = [
            json.loads(value)
            for value in await reader.scalars(select(MemoryRebuildProposalModel.claim_json))
        ]
    assert [item["category"] for item in proposals] == ["preference"]
    _artifact(
        scene,
        "X5",
        {
            "v8_paragraph_sha256": _sha(_v8_paragraph(_instruction(live))),
            "rebuild_instruction_sha256": _sha(_instruction(rebuilt)),
            "rebuild_schema_sha256": _schema_sha(rebuilt),
            "rebuild_records_v8": True,
            "staged_categories": [item["category"] for item in proposals],
        },
    )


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
    """Fake embedding with one-hot vectors: every fact is its own singleton cluster."""

    def __new__(cls):
        from yuki.memory.embedding.fake import FakeEmbeddingProvider
        from yuki.memory.embedding.models import EmbeddingVector

        class Provider(FakeEmbeddingProvider):
            def __init__(self) -> None:
                super().__init__(dimensions=256)
                self._slots: dict[str, int] = {}

            def _vector(self, text: str) -> EmbeddingVector:
                slot = self._slots.setdefault(text, len(self._slots))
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


async def test_x09_one_run_plans_twenty_clusters(scene):
    """Case 9: 20 pending singleton clusters, default settings -> all 20 in one run."""
    await _pending_facts(scene, 20)
    repository, service, worker = await _scheduled_dream(scene, _OrthogonalEmbedding())
    scene.dream_responder = _keep_all
    scene.selection_responder = lambda request: json.dumps({"selected": []})
    run = await service.plan_incremental(scheduled_slot="x9")
    # A scheduled incremental run is created running, as the worker loop plans it.
    await worker._drain_active()
    finished = await repository.get_run(run.public_id)

    assert scene.settings.memory_dream_max_clusters_per_run == 24
    assert scene.settings.memory_dream_max_model_calls_per_run == 24
    assert finished.statistics.candidate_clusters >= 20
    assert finished.completed_clusters == 20
    assert len(scene.dream_requests) == finished.model_calls == 20 <= 24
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
    """Case 13: 30 unreviewed facts; one run reviews 24 of them."""
    await _pending_facts(scene, 30)
    repository, service, worker = await _scheduled_dream(scene, _OrthogonalEmbedding())
    scene.dream_responder = _keep_all
    scene.selection_responder = lambda request: json.dumps({"selected": []})
    before = (await worker.health()).unreviewed_facts
    run = await service.plan_incremental(scheduled_slot="x13")
    # A scheduled incremental run is created running, as the worker loop plans it.
    await worker._drain_active()
    finished = await repository.get_run(run.public_id)
    after = (await worker.health()).unreviewed_facts

    reviewed = finished.completed_clusters
    assert before == 30
    assert reviewed == 24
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
      F5 a changed fact with no neighbour no longer gets its singleton cluster;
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

    # Day 1: two related but different preferences are extracted and reviewed together.
    await scene.event("private:A", "A", f"以后{REPLY}", key="reply")
    await scene.event("private:A", "A", f"以后{REPORT}", key="report")
    _, (older, report) = await _extract(
        scene, ["reply", "report"], [_claim(REPLY, REPLY), _claim(REPORT, REPORT)]
    )
    scene.dream_responder = _keep_all
    first, first_page, first_calls = await scheduled("x17-day-1")

    # Day 2: the same meaning as A arrives again through live extraction.
    await scene.event("private:A", "A", f"{NEW_REPLY}，其他都好说", key="new")
    _, (new,) = await _extract(scene, ["new"], [_claim(NEW_REPLY, NEW_REPLY)])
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
def _scan_reply(predicate):
    """Alias-only scan output: every offered alias whose text satisfies ``predicate``."""

    def respond(request):
        payload = json.loads(request.messages[-1].content)
        return json.dumps(
            {
                "task_scoped": [
                    row["ref"] for row in _refs(payload) if predicate(str(row["content"]))
                ]
            },
            ensure_ascii=False,
        )

    return respond


def _scan_provider(responder):
    from tests.integration.test_execution_continuity_e2e import ScriptedProvider

    return ScriptedProvider(responder)


async def _scan(scene: ResidentScene, responder, *, provider=None):
    from tests.support.model_executor import InjectedModelExecutor

    from yuki.concurrency import ConcurrencyManager
    from yuki.memory.quality.task_scoped import TaskScopedHygiene

    provider = provider or _scan_provider(responder)
    return await TaskScopedHygiene(scene.database).scan(
        models=InjectedModelExecutor(provider), concurrency=ConcurrencyManager()
    )


async def _write_plan(scene: ResidentScene, plan, name: str = "plan.json") -> Path:
    path = scene.tmp_path / name
    plan.write(path)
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


def _everything(_text: str) -> bool:
    return True


def _task_scoped(text: str) -> bool:
    return text in TASK_TEXT


# -------------------------------------------------------------------------- X10
async def test_x10_plan_never_holds_explicit_self_or_episode(scene):
    """Case 10: the double marks everything; candidates exclude the protected kinds."""
    ids = await _cleanup_fixture(scene)
    plan = await _scan(scene, _scan_reply(_everything))
    path = await _write_plan(scene, plan)
    planned = _plan_ids(path)

    assert planned == sorted(
        [ids["task_a"], ids["task_a2"], ids["task_b"], ids["long_a"], ids["group"]]
    )
    assert not {ids["explicit"], ids["episode"], ids["self"]} & set(planned)
    _artifact(scene, "X10", {"planned": planned, "fixture": ids})


# -------------------------------------------------------------------------- X11
async def test_x11_apply_rejects_the_whole_plan_when_a_fact_changed(scene):
    """Case 11: one planned fact edited, another retracted -> nothing changes."""
    ids = await _cleanup_fixture(scene)
    path = await _write_plan(scene, await _scan(scene, _scan_reply(_task_scoped)))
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
    path = await _write_plan(scene, await _scan(scene, _scan_reply(_task_scoped)))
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


# -------------------------------------------------------------------------- X14
async def test_x14_scan_holds_no_write_transaction_while_waiting(scene):
    """Case 14: the scan's model call is held open; another writer goes through."""
    await _cleanup_fixture(scene)
    provider = _scan_provider(_scan_reply(_task_scoped))
    provider.arrived[1] = asyncio.Event()
    provider.release[1] = asyncio.Event()
    database = scene.database
    original = database.immediate_session
    scan_writers: list[str] = []

    @contextlib.asynccontextmanager
    async def counted():
        task = asyncio.current_task()
        if task is not None and task.get_name() == "x14-scan":
            scan_writers.append("writer")
        async with original() as session:
            yield session

    database.immediate_session = counted
    try:
        scan = asyncio.create_task(_scan(scene, None, provider=provider), name="x14-scan")
        await provider.wait(1)
        writer_free = not database._writer.locked()
        c = await scene.event("private:C", "C", "我最近在学吉他")
        written = await asyncio.wait_for(
            scene.fact("during_scan", "C", "最近在学吉他", evidence=(c,)), 5
        )
        provider.release[1].set()
        plan = await scan
    finally:
        database.immediate_session = original

    assert writer_free
    assert written > 0
    assert scan_writers == []
    assert len(plan.facts) == 3
    _artifact(
        scene,
        "X14",
        {
            "writer_free_during_model_call": writer_free,
            "scan_writer_admissions": 0,
            "concurrent_write_completed": True,
            "planned": len(plan.facts),
        },
    )


# -------------------------------------------------------------------------- X15
async def test_x15_no_fact_text_in_plan_cli_stats_or_logs(scene, caplog):
    """Case 15: plan, scan/apply/show output, stats and logs carry IDs and counts only."""
    from yuki.cli import _memory_command

    caplog.set_level(logging.DEBUG)
    ids = await _cleanup_fixture(scene)
    texts = sorted(set(scene.contents.values()), key=len)
    path = scene.tmp_path / "cli-plan.json"
    provider = _scan_provider(_scan_reply(_task_scoped))

    @contextlib.asynccontextmanager
    async def scripted_models(settings, database):
        from tests.support.model_executor import InjectedModelExecutor

        yield settings, InjectedModelExecutor(provider)

    import yuki.cli as cli

    original = cli._cli_models
    cli._cli_models = scripted_models
    try:
        code = await _memory_command(
            scene.settings,
            argparse.Namespace(
                memory_command="hygiene",
                hygiene_command="task-scoped",
                task_scoped_command="scan",
                output=path,
                limit=None,
                database_url=scene.database.url,
            ),
        )
    finally:
        cli._cli_models = original
    assert code == 0
    plan_text = path.read_text("utf-8")
    plan = json.loads(plan_text)
    show = await _cli(scene, "show", path)
    applied = await _cli(scene, "apply", path)
    stats = await run_cli(scene.database.url, "memory", "stats", "--hours", "1")
    # Yuki's own log records (third-party driver debug output is not Yuki's logging).
    logs = "\n".join(
        record.getMessage() for record in caplog.records if record.name.startswith("yuki")
    )

    assert set(plan) == {"scanned_at", "facts"}
    assert all(set(item) == {"fact_id", "signature"} for item in plan["facts"])
    assert [item["fact_id"] for item in plan["facts"]] == sorted(
        [ids["task_a"], ids["task_a2"], ids["task_b"]]
    )
    assert show.returncode == 0 and applied.returncode == 0, (show, applied)
    assert stats.returncode == 0, stats
    stats_payload = json.loads(stats.stdout)
    weekly = stats_payload["automatic_facts_by_week"]
    assert sum(row["count"] for row in weekly) >= 5
    assert sum(row["task_scoped_pattern"] for row in weekly) >= 3
    for surface in (plan_text, show.stdout, applied.stdout, stats.stdout, logs):
        assert not [text for text in texts if text in surface]
    _artifact(
        scene,
        "X15",
        {
            "plan_keys": sorted(plan),
            "plan_entry_keys": sorted({key for item in plan["facts"] for key in item}),
            "planned": [item["fact_id"] for item in plan["facts"]],
            "show": json.loads(show.stdout),
            "apply": json.loads(applied.stdout),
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
    path = await _write_plan(scene, await _scan(scene, _scan_reply(lambda t: "PR #40" in t)))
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
