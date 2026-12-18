"""E2E (#794): background memory model work never preempts or delays SELF reflection.

Production fact (audit 2026-12, issue #794): extraction, Dream and the Dream selection
step (core sets, profiles, episode comparisons) called the shared model executor
without a priority, so they ran as FOREGROUND. Every extraction batch then cancelled the
in-flight SELF reflection request (best-effort, up to 180 s and 32k output; the
disconnected request is not refunded, the batch is recorded ``preempted`` and the next
cycle buys it again against the daily cap), restarted the reflection's quiet interval,
and competed with real chat for provider slots.

Real SQLite, one shared real ``TaskModelExecutor`` (production default
``global_llm_concurrency=4``) with the real Chat Completions adapter, the real
``SelfReflectionWorker`` cycle, the real ``MemoryWorker`` extraction batch and a real
Dream run drained through ``DreamWorker`` (cluster call, then the selection step). Each
model task has its own Profile, as production may configure, so the scripted upstream
(an in-process ``httpx.MockTransport``) knows the task from the wire ``model`` field
alone. The upstream can hold a request open; a held request the client abandons is
recorded as ``cancelled``. Chat enters the executor exactly as the processor and the
Main runner do (``foreground_activity()`` and ``execute(CHAT_AGENT)`` at FOREGROUND).

Failure cases, written before the change:

P1 an extraction batch started while a reflection request is in flight cancels it: the
   upstream sees the reflection request abandoned, the run ends ``preempted`` and a
   later cycle buys the batch again (a second reserved daily request);
P2 a Dream run (cluster call and the resident/profile/episode selection step) does the
   same;
P3 extraction restarts the reflection quiet interval: after real chat ends, a
   reflection waits ``quiet`` past the end of the extraction instead of ``quiet`` past
   the chat;
P4 with every provider slot taken, an extraction batch that arrives while a chat request
   is already waiting overtakes it and takes the next freed slot;
P5 (control) real chat no longer preempts an in-flight reflection, or the preempted
   batch is not recorded ``preempted``;
P6 memory work cannot complete while a reflection is in flight (it would wait up to
   the 180 s reflection timeout), or the released reflection does not complete.

Facts go to ``test-results/memory-background-priority-e2e.json``: request labels in
upstream order, reflection run states, reserved daily requests and the logical model
invocations; no times or IDs, so identical input gives a byte-identical artifact.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import select
from tests.support.memory_resident_scene import ResidentScene, build_dream_worker, build_selection

from yuki.concurrency import ConcurrencyManager
from yuki.domain.messages import ChatMessage, ChatRequest
from yuki.memory.repository import MemoryFactRepository, MemoryJobRepository
from yuki.memory.self_reflection.repository import SelfReflectionRepository
from yuki.memory.self_reflection.service import SelfReflectionService
from yuki.memory.self_reflection.worker import SelfReflectionWorker
from yuki.memory.service import MemoryFactService
from yuki.memory.worker import MemoryWorker
from yuki.model_runtime.db_models import ModelInvocationModel
from yuki.model_runtime.executor import TaskModelExecutor
from yuki.model_runtime.models import (
    ModelCapability,
    ModelProfile,
    ModelProtocol,
    ModelRoute,
    ModelTask,
    StructuredOutputMode,
)
from yuki.model_runtime.pool import ModelClientPool, create_model_provider
from yuki.model_runtime.profiles import ModelProfileCatalog
from yuki.model_runtime.repository import ModelInvocationRepository
from yuki.model_runtime.routes import ModelRouter
from yuki.persistence.models import MemorySelfReflectionRunModel
from yuki.persistence.repositories import EventLedgerRepository

ARTIFACT = (
    Path(__file__).resolve().parents[2] / "test-results" / "memory-background-priority-e2e.json"
)
RESULTS: dict[str, Any] = {}
KEY_ENV = "MEMORY_PRIORITY_E2E_KEY"
KIND = {
    "m-chat": "chat",
    "m-extraction": "extraction",
    "m-reflection": "reflection",
    "m-dream": "dream",
}
MODEL = {
    ModelTask.CHAT_AGENT: "m-chat",
    ModelTask.PLUGIN_AGENT_SESSION: "m-chat",
    ModelTask.MEMORY_EXTRACTION: "m-extraction",
    ModelTask.MEMORY_SELF_REFLECTION: "m-reflection",
    ModelTask.MEMORY_DREAM: "m-dream",
}
# A scheduled reflection hour in the default Asia/Shanghai zone.
SCHEDULED = datetime(2026, 12, 17, 20, tzinfo=ZoneInfo("Asia/Shanghai"))
# Production default global_llm_concurrency.
CONCURRENCY = 4
CHAT = ChatRequest(messages=(ChatMessage("user", "前台聊天"),), model="", max_output_tokens=16)


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "suite": "tests/integration/test_memory_background_priority_e2e.py",
                "cases": RESULTS,
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


class _Upstream:
    """Chat Completions upstream; ``hold`` kinds wait until released by label."""

    def __init__(
        self, *, hold: frozenset[str] = frozenset(), delay: dict[str, float] | None = None
    ):
        self.hold = hold
        self.delay = delay or {}
        self.log: list[str] = []
        self.counts: dict[str, int] = {}
        self._arrived: dict[str, asyncio.Event] = {}
        self._release: dict[str, asyncio.Event] = {}
        self.arrival_time: dict[str, float] = {}

    def _event(self, table: dict[str, asyncio.Event], label: str) -> asyncio.Event:
        return table.setdefault(label, asyncio.Event())

    async def arrived(self, label: str) -> None:
        await asyncio.wait_for(self._event(self._arrived, label).wait(), 10)

    def release(self, label: str) -> None:
        self._event(self._release, label).set()

    async def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        kind = KIND[body["model"]]
        payload = _payload(body)
        # The Dream route also serves its selection step: core sets and profiles.
        if kind == "dream" and {"kept", "pinned", "new"} <= set(payload):
            kind = "selection"
        elif kind == "dream" and "current" in payload:
            kind = "profile"
        self.counts[kind] = self.counts.get(kind, 0) + 1
        label = f"{kind}-{self.counts[kind]}"
        self.log.append(f"arrive:{label}")
        self.arrival_time[label] = time.monotonic()
        self._event(self._arrived, label).set()
        try:
            if kind in self.hold:
                await self._event(self._release, label).wait()
            if kind in self.delay:
                await asyncio.sleep(self.delay[kind])
        except asyncio.CancelledError:
            # The client abandoned an in-flight (already paid) request.
            self.log.append(f"cancelled:{label}")
            raise
        self.log.append(f"done:{label}")
        return httpx.Response(
            200,
            json={
                "id": f"chatcmpl-{label}",
                "object": "chat.completion",
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": _reply(kind, payload)},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )


def _payload(body: dict[str, Any]) -> dict[str, Any]:
    try:
        value = json.loads(body["messages"][-1]["content"])
    except (ValueError, TypeError, KeyError):
        return {}
    return value if isinstance(value, dict) else {}


def _reply(kind: str, payload: dict[str, Any]) -> str:
    if kind == "chat":
        return "好的"
    if kind == "extraction":
        return '{"claims": []}'
    if kind == "reflection":
        return '{"proposals": [], "episodes": []}'
    if kind == "selection":
        return json.dumps({"selected": [row["ref"] for row in payload["new"]]})
    if kind == "profile":
        return '{"entries": [], "topics": [], "reason": "不变"}'
    return '{"actions": []}'


def _executor(database, upstream: _Upstream, *, quiet: float = 0.0) -> TaskModelExecutor:
    client = httpx.AsyncClient(
        base_url="http://upstream.test/v1", transport=httpx.MockTransport(upstream.handle)
    )
    profiles = {
        model: ModelProfile(
            id=model,
            provider="openai",
            protocol=ModelProtocol.CHAT_COMPLETIONS,
            base_url="http://upstream.test/v1",
            api_key_env=KEY_ENV,
            model=model,
            timeout_seconds=30.0,
            max_retries=0,
            default_temperature=0.1,
            default_max_output_tokens=256,
            capabilities=frozenset({ModelCapability.TOOLS, ModelCapability.STRUCTURED_OUTPUT}),
            structured_output_mode=StructuredOutputMode.TEXT_JSON,
        )
        for model in sorted(set(MODEL.values()))
    }
    catalog = ModelProfileCatalog(
        profiles=profiles,
        routes={task: ModelRoute(task=task, profile_id=MODEL[task]) for task in ModelTask},
    )
    return TaskModelExecutor(
        router=ModelRouter(catalog),
        pool=ModelClientPool(
            secret_overrides={KEY_ENV: "synthetic"},
            injected_profiles={
                profile.id: create_model_provider(profile, "synthetic", client=client)
                for profile in profiles.values()
            },
        ),
        invocations=ModelInvocationRepository(database),
        max_concurrency=CONCURRENCY,
        self_reflection_quiet_seconds=quiet,
    )


async def _scene(database, tmp_path) -> ResidentScene:
    scene = await ResidentScene(database, tmp_path).build(
        memory_self_reflection_event_threshold=1,
        memory_self_reflection_max_batches_per_run=1,
        memory_batch_trigger_count=1,
        memory_batch_max_events=1,
        memory_batch_max_wait_seconds=0,
    )
    # The worker's first scan sets its baseline (``start()`` in production).
    await SelfReflectionRepository(database).scan_new_events()
    event = await scene.event("private:A", "A", "我周末常去爬山，也喜欢乌龙茶", key="hike")
    await scene.fact("hike", "A", "A 周末常去爬山", evidence=(event,))
    await scene.fact("tea", "A", "A 喜欢喝乌龙茶", evidence=(event,))
    # A group fact makes the selection step choose the group's core set too.
    group_event = await scene.event("space:G", "B", "本群每周五晚上一起打羽毛球")
    await scene.fact("badminton", "G", "本群每周五晚上一起打羽毛球", evidence=(group_event,))
    return scene


def _workers(scene: ResidentScene, executor: TaskModelExecutor) -> SimpleNamespace:
    """Wire the memory workers to the one shared executor, as the container does."""
    from yuki.memory.dream.repository import DreamRepository
    from yuki.memory.dream.service import DreamService
    from yuki.memory.embedding.fake import FakeEmbeddingProvider
    from yuki.memory.embedding.runtime import MemoryEmbeddingRuntime
    from yuki.memory.fts import SQLiteMemoryFTSIndex
    from yuki.memory.retrieval import MemoryRetriever

    database, settings = scene.database, scene.settings
    reflection_repository = SelfReflectionRepository(database)
    reflection = SelfReflectionWorker(
        settings=settings,
        repository=reflection_repository,
        service=SelfReflectionService(
            settings=settings,
            repository=reflection_repository,
            mutations=scene.harness_mutations(),
            models=executor,
        ),
        social=scene.env.service,
    )
    jobs = MemoryJobRepository(database)
    extraction = MemoryWorker(
        settings=settings,
        jobs=jobs,
        facts=MemoryFactService(MemoryFactRepository(database)),
        ledger=EventLedgerRepository(database),
        model_executor=executor,
        concurrency=ConcurrencyManager(),
    )
    memories = scene.chat._memories
    dream_repository = DreamRepository(database)
    service = DreamService(
        settings=settings,
        repository=dream_repository,
        facts=memories,
        mutations=scene.harness_mutations(),
        embeddings=MemoryEmbeddingRuntime(
            settings=settings,
            database=database,
            facts=memories,
            retriever=MemoryRetriever(
                repository=memories.repository,
                lexical_index=SQLiteMemoryFTSIndex(database),
            ),
            provider=FakeEmbeddingProvider(),
        ),
        models=executor,
        concurrency=ConcurrencyManager(),
    )
    selection = build_selection(scene, executor)
    # ``ResidentScene.dream_run`` drains the real worker loop body over this wiring.
    scene._dream = SimpleNamespace(
        repository=dream_repository,
        service=service,
        worker=build_dream_worker(scene, dream_repository, service, selection),
        selection=selection,
    )
    return SimpleNamespace(reflection=reflection, extraction=extraction, jobs=jobs)


async def _extract(scene: ResidentScene, workers: SimpleNamespace, text: str) -> bool:
    event = await scene.event("private:B", "B", text, key=text)
    assert await workers.jobs.enqueue(event, scene.records[text].scope.key)
    return await workers.extraction.process_once()


async def _chat(executor: TaskModelExecutor) -> None:
    async with executor.foreground_activity():
        await executor.execute(ModelTask.CHAT_AGENT, CHAT)


async def _until(predicate) -> None:
    async with asyncio.timeout(10):
        while not predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.005)
    # Only in-loop condition handoffs remain; let them settle.
    for _ in range(20):
        await asyncio.sleep(0)


async def _facts(database, workers: SimpleNamespace, upstream: _Upstream) -> dict[str, Any]:
    async with database.read_session() as reader:
        runs = (
            await reader.scalars(
                select(MemorySelfReflectionRunModel).order_by(MemorySelfReflectionRunModel.id)
            )
        ).all()
        invocations = (await reader.scalars(select(ModelInvocationModel))).all()
    snapshot = await workers.reflection.control.snapshot()
    return {
        "upstream": list(upstream.log),
        "reflection_runs": [
            {"status": run.status, "error_category": run.error_category} for run in runs
        ],
        "reflection_requests_reserved_today": snapshot["calls_today"],
        # Concurrent completions are recorded in any order; the upstream log keeps order.
        "invocations": sorted(
            (
                {
                    "task": row.task,
                    "success": row.success,
                    "error_category": row.error_category,
                    "physical_request_count": row.physical_request_count,
                }
                for row in invocations
            ),
            key=lambda item: json.dumps(item, sort_keys=True),
        ),
    }


async def test_memory_work_runs_beside_an_inflight_reflection(database, tmp_path):
    """P1, P2, P6."""
    scene = await _scene(database, tmp_path)
    upstream = _Upstream(hold=frozenset({"reflection"}))
    executor = _executor(database, upstream)
    workers = _workers(scene, executor)
    cycle = asyncio.create_task(workers.reflection.process_once(SCHEDULED))
    try:
        await upstream.arrived("reflection-1")
        extracted = await asyncio.wait_for(_extract(scene, workers, "我下周去杭州出差"), 10)
        dream = await asyncio.wait_for(scene.dream_run(clusters=(("hike", "tea"),)), 10)
        reflection_open = "cancelled:reflection-1" not in upstream.log and not cycle.done()
        upstream.release("reflection-1")
        completed = await asyncio.wait_for(cycle, 10)
    finally:
        cycle.cancel()
        await asyncio.gather(cycle, return_exceptions=True)
        await executor.close()
    facts = await _facts(database, workers, upstream)
    facts["extraction_batch_processed"] = extracted
    facts["dream_run_status"] = dream.status.value
    facts["reflection_open_after_memory_work"] = reflection_open
    facts["reflection_batches_completed"] = completed
    RESULTS["P1_P2_P6_memory_work_beside_reflection"] = facts
    assert extracted and facts["dream_run_status"] == "completed", facts
    assert reflection_open and completed == 1, facts
    assert facts["upstream"][0] == "arrive:reflection-1", facts
    assert facts["upstream"][-1] == "done:reflection-1", facts
    assert not any(item.startswith("cancelled:") for item in facts["upstream"]), facts
    assert {
        "done:extraction-1",
        "done:dream-1",
        "done:selection-1",
        "done:profile-1",
    } <= set(facts["upstream"]), facts
    assert facts["reflection_runs"] == [{"status": "completed", "error_category": None}], facts
    assert facts["reflection_requests_reserved_today"] == 1, facts
    assert all(row["success"] for row in facts["invocations"]), facts


async def test_memory_work_does_not_restart_the_reflection_quiet_interval(database, tmp_path):
    """P3: quiet counts from the last real chat, not from the end of extraction."""
    quiet, extraction_seconds = 1.0, 0.8
    scene = await _scene(database, tmp_path)
    upstream = _Upstream(delay={"extraction": extraction_seconds})
    executor = _executor(database, upstream, quiet=quiet)
    workers = _workers(scene, executor)
    tasks: list[asyncio.Task[Any]] = []
    try:
        await _chat(executor)
        chat_ended = time.monotonic()
        tasks.append(asyncio.create_task(_extract(scene, workers, "我下周去杭州出差")))
        tasks.append(asyncio.create_task(workers.reflection.process_once(SCHEDULED)))
        await upstream.arrived("reflection-1")
        waited = upstream.arrival_time["reflection-1"] - chat_ended
        assert await asyncio.wait_for(asyncio.gather(*tasks), 10) == [True, 1]
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await executor.close()
    facts = await _facts(database, workers, upstream)
    facts["reflection_waited_the_quiet_interval_after_chat"] = waited >= quiet * 0.9
    facts["quiet_interval_restarted_by_extraction"] = waited >= quiet + extraction_seconds / 2
    RESULTS["P3_quiet_interval"] = facts
    assert facts["upstream"].index("done:extraction-1") < facts["upstream"].index(
        "arrive:reflection-1"
    ), facts
    assert facts["reflection_waited_the_quiet_interval_after_chat"], (waited, facts)
    assert not facts["quiet_interval_restarted_by_extraction"], (waited, facts)
    assert facts["reflection_runs"] == [{"status": "completed", "error_category": None}], facts


async def test_memory_work_does_not_overtake_a_waiting_chat(database, tmp_path):
    """P4: all four provider slots are taken; a chat request queues, then extraction."""
    scene = await _scene(database, tmp_path)
    upstream = _Upstream(hold=frozenset({"chat"}))
    executor = _executor(database, upstream)
    workers = _workers(scene, executor)
    tasks: list[asyncio.Task[Any]] = []
    try:
        tasks += [asyncio.create_task(_chat(executor)) for _ in range(CONCURRENCY)]
        for index in range(1, CONCURRENCY + 1):
            await upstream.arrived(f"chat-{index}")
        # A fifth chat request waits for a provider slot ...
        tasks.append(asyncio.create_task(_chat(executor)))
        await _until(lambda: executor._ordinary_active == CONCURRENCY + 1)
        # ... then an extraction batch enters the executor and waits as well.
        tasks.append(asyncio.create_task(_extract(scene, workers, "我下周去杭州出差")))
        await _until(lambda: executor._ordinary_active == CONCURRENCY + 2)
        upstream.release("chat-1")
        # Four arrivals, "done:chat-1", then exactly one dispatch into the freed slot.
        await _until(lambda: len(upstream.log) >= CONCURRENCY + 2)
        first_after_release = upstream.log[CONCURRENCY + 1]
        for index in range(2, CONCURRENCY + 2):
            upstream.release(f"chat-{index}")
        await asyncio.wait_for(asyncio.gather(*tasks), 10)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await executor.close()
    facts = await _facts(database, workers, upstream)
    facts["first_dispatch_after_a_slot_freed"] = first_after_release
    RESULTS["P4_memory_work_does_not_overtake_waiting_chat"] = facts
    assert first_after_release == f"arrive:chat-{CONCURRENCY + 1}", facts
    assert "done:extraction-1" in facts["upstream"], facts


async def test_chat_still_preempts_an_inflight_reflection(database, tmp_path):
    """P5 (control): a real chat turn still makes the best-effort reflection yield."""
    scene = await _scene(database, tmp_path)
    upstream = _Upstream(hold=frozenset({"reflection"}))
    executor = _executor(database, upstream)
    workers = _workers(scene, executor)
    cycle = asyncio.create_task(workers.reflection.process_once(SCHEDULED))
    try:
        await upstream.arrived("reflection-1")
        # Admission of the turn comes first; its model call follows.
        async with executor.foreground_activity():
            await _until(lambda: "cancelled:reflection-1" in upstream.log)
            await executor.execute(ModelTask.CHAT_AGENT, CHAT)
        assert await asyncio.wait_for(cycle, 10) == 0
    finally:
        cycle.cancel()
        await asyncio.gather(cycle, return_exceptions=True)
        await executor.close()
    facts = await _facts(database, workers, upstream)
    RESULTS["P5_chat_preempts_reflection"] = facts
    assert facts["upstream"] == [
        "arrive:reflection-1",
        "cancelled:reflection-1",
        "arrive:chat-1",
        "done:chat-1",
    ], facts
    assert [run["error_category"] for run in facts["reflection_runs"]] == ["preempted"], facts
