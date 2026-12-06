"""E2E (#764): a failed extraction batch is handled by failure category, never re-bought blind.

Real SQLite, the real ``MemoryJobRepository`` queue and ``MemoryWorker.process_once``, the
real ``TaskModelExecutor`` and the real Gemini adapter. Only the upstream is scripted, on
an in-process transport that counts every physical request: it truncates (``MAX_TOKENS``)
any batch of more than four events, blocks (``SAFETY``) any other batch holding the
poisoned event, returns a schema-invalid result for any other batch holding the malformed
event, and answers ``{"claims": []}`` otherwise. Each round first lets due backoff elapse, so a
batch put back to pending is bought again, as it would be in production 30 s later.
Facts go to ``test-results/memory-extraction-failure-categories-e2e.json``.

Failure cases written before the change:

M1 a deterministic failure (truncated output, schema-invalid result, a safety or
   recitation block) puts the whole batch back to pending, so the same batch is bought
   again after every backoff, without end;
M2 a truncated multi-event batch is retried whole instead of in halves;
M3 one bad event in a multi-event batch keeps its innocent neighbours from completing;
M4 a single event that fails deterministically stays pending, or ends only after a
   count threshold rather than by its failure category;
M5 a transient failure (HTTP 503) is split or ended instead of backing off whole;
M6 a terminal job loses its reason (``error_category``), or queue health does not count
   it as failed.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update
from tests.conftest import make_settings
from tests.support.event_seed import seed_event

from yuki.domain.conversations import ScopeType
from yuki.memory.enums import MemoryJobStatus
from yuki.memory.repository import MemoryFactRepository, MemoryJobRepository
from yuki.memory.service import MemoryFactService
from yuki.memory.worker import MemoryWorker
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
from yuki.persistence.models import MemoryJobModel
from yuki.persistence.repositories import EventLedgerRepository
from yuki.services.concurrency import ConcurrencyManager

ARTIFACT = (
    Path(__file__).resolve().parents[2]
    / "test-results"
    / "memory-extraction-failure-categories-e2e.json"
)
KEY_ENV = "MEMORY_FAILURE_E2E_KEY"
ROUNDS = 6
RESULTS: dict[str, Any] = {}


class _Upstream:
    def __init__(self, *, poisoned: int | None, malformed: int | None, transient: bool) -> None:
        self.poisoned, self.malformed, self.transient = poisoned, malformed, transient
        self.batches: list[list[int]] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        events: list[int] = []
        for content in body["contents"]:
            for part in content.get("parts", ()):
                try:
                    payload = json.loads(part.get("text", ""))
                except ValueError:
                    continue
                if isinstance(payload, dict):
                    events += [item["source_event_id"] for item in payload.get("events", ())]
        self.batches.append(events)
        usage = {"promptTokenCount": 10, "candidatesTokenCount": 5, "totalTokenCount": 15}
        if self.transient:
            return httpx.Response(503, json={"error": {"code": 503}})
        if len(events) > 4:
            text = '{"claims": ['
            candidate = {"finishReason": "MAX_TOKENS", "content": {"parts": [{"text": text}]}}
        elif self.poisoned in events:
            candidate = {"finishReason": "SAFETY", "content": {"role": "model", "parts": []}}
        else:
            text = '{"claims": "not a list"}' if self.malformed in events else '{"claims": []}'
            candidate = {"finishReason": "STOP", "content": {"parts": [{"text": text}]}}
        candidate["content"]["role"] = "model"
        return httpx.Response(200, json={"candidates": [candidate], "usageMetadata": usage})


def _executor(database, upstream: _Upstream) -> TaskModelExecutor:
    profile = ModelProfile(
        id="memory",
        provider="gemini",
        protocol=ModelProtocol.GEMINI,
        base_url="http://gemini.test/v1beta",
        api_key_env=KEY_ENV,
        model="gemini-memory",
        timeout_seconds=30.0,
        max_retries=0,
        default_temperature=0.1,
        default_max_output_tokens=256,
        capabilities=frozenset({ModelCapability.TOOLS, ModelCapability.STRUCTURED_OUTPUT}),
        structured_output_mode=StructuredOutputMode.TEXT_JSON,
    )
    client = httpx.AsyncClient(
        base_url=profile.base_url, transport=httpx.MockTransport(upstream.handle)
    )
    catalog = ModelProfileCatalog(
        profiles={profile.id: profile},
        routes={task: ModelRoute(task=task, profile_id=profile.id) for task in ModelTask},
    )
    return TaskModelExecutor(
        router=ModelRouter(catalog),
        pool=ModelClientPool(
            secret_overrides={KEY_ENV: "synthetic"},
            injected_profiles={
                profile.id: create_model_provider(profile, "synthetic", client=client)
            },
        ),
        invocations=ModelInvocationRepository(database),
    )


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "suite": "tests/integration/test_memory_extraction_failure_categories_e2e.py",
                "scenarios": RESULTS,
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


@pytest.mark.parametrize("scenario", ["deterministic", "transient"])
async def test_failed_batches_follow_their_failure_category(database, scenario):
    ledger = EventLedgerRepository(database)
    jobs = MemoryJobRepository(database)
    events = []
    for index in range(8):
        row, _ = await seed_event(
            ledger,
            bot_user_id="8000",
            origin_key=f"memory-failure-{index}",
            scope_type=ScopeType.PRIVATE,
            sender_user_id="1001",
            direction="inbound",
            content=f"我准备考研，第{index}次说明自己的计划",
            private_peer_user_id="1001",
        )
        assert await jobs.enqueue(row.id, "private:1001")
        events.append(row.id)
    label = {event_id: f"e{index}" for index, event_id in enumerate(events)}
    upstream = _Upstream(poisoned=events[2], malformed=events[6], transient=scenario == "transient")
    executor = _executor(database, upstream)
    worker = MemoryWorker(
        settings=make_settings(
            database.url,
            memory_batch_trigger_count=8,
            memory_batch_max_events=8,
            memory_batch_max_wait_seconds=0,
        ),
        jobs=jobs,
        facts=MemoryFactService(MemoryFactRepository(database)),
        ledger=ledger,
        model_executor=executor,
        concurrency=ConcurrencyManager(),
    )
    rounds: list[int] = []
    try:
        for _round in range(ROUNDS):
            # The backoff of every pending job has elapsed.
            async with database.immediate_session() as writer:
                await writer.execute(
                    update(MemoryJobModel)
                    .where(MemoryJobModel.status == MemoryJobStatus.PENDING.value)
                    .values(next_attempt_at=datetime.now(UTC) - timedelta(seconds=1))
                )
            before = len(upstream.batches)
            while await worker.process_once():
                pass
            rounds.append(len(upstream.batches) - before)
        health = await jobs.batch_health(trigger_count=8, max_characters=10_000, max_wait_seconds=0)
    finally:
        await executor.close()
    async with database.read_session() as reader:
        rows = (await reader.scalars(select(MemoryJobModel).order_by(MemoryJobModel.id))).all()
    states = {label[row.event_id]: (row.status, row.attempts, row.error_category) for row in rows}
    facts = {
        "physical_requests": len(upstream.batches),
        "requests_per_round": rounds,
        "batches": [[label[event_id] for event_id in batch] for batch in upstream.batches],
        "jobs": states,
        "failed_events": health["failed_events"],
    }
    RESULTS[scenario] = facts
    if scenario == "transient":
        # M5: one whole-batch request per elapsed backoff; nothing split or ended.
        assert rounds == [1] * ROUNDS, facts
        assert all(state[0] == "pending" and state[1] == ROUNDS for state in states.values())
        return
    # M1: after the first round nothing is bought again.
    assert rounds[1:] == [0] * (ROUNDS - 1), facts
    # M2/M3: halves, innocent neighbours complete.
    assert facts["batches"][:3] == [
        [f"e{index}" for index in range(8)],
        ["e0", "e1", "e2", "e3"],
        ["e0", "e1"],
    ], facts
    assert {name for name, state in states.items() if state[0] == "done"} == {
        "e0",
        "e1",
        "e3",
        "e4",
        "e5",
        "e7",
    }, facts
    # M4/M6: the single bad events end FAILED with their category.
    assert states["e2"][0] == "failed" and states["e2"][2] == "LLMInvalidResponseError", facts
    assert states["e6"][0] == "failed", facts
    assert states["e6"][2] == "StructuredTaskError:schema_validation", facts
    assert health["failed_events"] == 2, facts
    assert facts["physical_requests"] == 11, facts
