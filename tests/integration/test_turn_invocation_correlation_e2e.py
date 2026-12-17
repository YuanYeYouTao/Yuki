"""Model invocations join the execution trace of the turn that made them (#887).

Failure cases, written before the change:

* C1 a ``model_invocations`` row recorded inside a trace has ``runtime_turn_id``
  NULL or different from the ``turn_id`` of the same logical call's ``model_phases``;
* C2 a Work wake (scheduler resume, no inbound message) cannot be joined to its own
  ``turn_start`` by turn ID, while a direct message can;
* C3 one logical call yields more or fewer invocation rows than ``model_phases``
  entries (an HTTP retry adds a row, or a row is lost), or ``physical_request_count``
  disagrees with the HTTP posts actually sent;
* C4 a cancelled logical call is given an invocation row, a token count or an ID
  it never had; its ``model_phases`` loses the turn;
* C5 a model call outside any turn is attached to a nearby turn (by time,
  conversation or platform message) instead of keeping its own diagnostic ID;
* C6 the invocation row gains request or response text.

Main, Work, WorkScheduler, Social, the Responses adapter, executor, diagnostic
writer and SQLite are real; model replies are scripted at the HTTP boundary.
No paid call. Artifact: ``test-results/turn-invocation-correlation-e2e.json``
with the aggregation query, its rows and per-call facts (IDs replaced by order of
first use), written even when an assertion fails.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import time
from pathlib import Path
from typing import Any

from sqlalchemy import select, text
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_model_invocation_request_kind_e2e import Wire, chained, oracle, tool
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.social_identity_cases import social_env
from tests.unit.test_work_owner_recovery import original_scheduler

from yuki.domain.messages import ChatMessage, ChatRequest, ChatResponse
from yuki.execution_trace.db_models import ExecutionTraceEntryModel
from yuki.execution_trace.payload import decode_payload
from yuki.llm.fake import FakeLLMProvider
from yuki.model_runtime.models import ModelTask
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_wait import WorkWaitRepository

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "turn-invocation-correlation-e2e.json"

# The reviewable aggregation: one row per trace turn or invocation turn ID.
# ``model_phases`` is the logical-call record (cancelled calls included);
# ``model_invocations`` holds completed and failed logical calls with their
# physical attempt counts. A turn without ``turn_start`` is an independent
# diagnostic call (no Agent turn), not a lost association.
AGGREGATION = """
WITH trace_turns AS (
    SELECT turn_id,
           MAX(CASE WHEN kind = 'turn_start' THEN origin END) AS origin,
           SUM(kind = 'turn_start') AS turn_starts,
           SUM(kind = 'model_phases') AS logical_calls
    FROM execution_trace_entries
    GROUP BY turn_id
),
invocation_turns AS (
    SELECT COALESCE(runtime_turn_id, '<null>') AS turn_id,
           COUNT(*) AS invocations,
           SUM(physical_request_count) AS physical_requests,
           SUM(success) AS successes
    FROM model_invocations
    GROUP BY COALESCE(runtime_turn_id, '<null>')
)
SELECT t.turn_id, t.origin, t.turn_starts, t.logical_calls,
       COALESCE(i.invocations, 0) AS invocations, i.physical_requests, i.successes
FROM trace_turns t LEFT JOIN invocation_turns i ON i.turn_id = t.turn_id
UNION ALL
SELECT i.turn_id, NULL, 0, 0, i.invocations, i.physical_requests, i.successes
FROM invocation_turns i
WHERE NOT EXISTS (SELECT 1 FROM trace_turns t WHERE t.turn_id = i.turn_id)
ORDER BY 1
"""


async def _scenario(database, tmp_path) -> dict[str, Any]:
    state: dict[str, Any] = {"label": "start", "accepted": False, "rounds": 0}
    labels: list[str] = []

    def respond(request: ChatRequest) -> ChatResponse:
        labels.append(state["label"])
        if oracle(request) != "main":
            return ChatResponse("CHECKPOINT", 0)
        if state["label"] == "outside":
            return ChatResponse("independent answer", 0)
        if not state["accepted"]:
            state["accepted"] = True
            return tool("manage_task", {"action": "start", "goal": "hourly check"}, "accept")
        if state["rounds"] < 1:
            state["rounds"] += 1
            return tool(
                "set_short_note",
                {"slot": 1, "text": f"{state['label']} round"},
                f"{state['label']}-round",
            )
        return tool("wait", {"for": [{"seconds": 3600}]}, f"{state['label']}-wait")

    env = await social_env(database, tmp_path)
    provider = FakeLLMProvider(respond)
    settings = make_settings(database.url, runtime_work_enabled=True, enabled_groups_csv="20001")
    harness = build_harness(database, settings, provider)
    bind_main_contract(harness, tmp_path)
    chat = harness.processor._chat
    chat._tools.social_service = env.service
    env.service.runtime_config = chat._runtime_config
    repository = WorkRepository(database)
    sent_by_label: dict[str, int] = {}
    async with Wire(database, provider, "responses", retries=1) as wire:
        chat.runtime.runner._models = wire.executor
        adapter_complete = provider.complete
        blocked = asyncio.Event()

        async def complete(request: ChatRequest) -> ChatResponse:
            if state["label"] == "cancel":
                blocked.set()
                await asyncio.Event().wait()
            return await adapter_complete(request)

        provider.complete = complete
        try:
            # Direct message: accept a Work, one round, wait an hour.
            await harness.processor.handle(
                chained(env, "Check this every hour.", "start"), MemorySender()
            )
            sent_by_label["start"] = len(wire.sent)
            # Cross-wake continuation through WorkScheduler, whose first HTTP
            # attempt is refused once and retried by the adapter.
            state.update(label="wake", rounds=0)
            wire.fail = frozenset({len(wire.sent)})
            delivered = await WorkWaitRepository(repository).deliver_due(now=time.time() + 3700)
            assert delivered == 1
            await original_scheduler(repository, env, harness, chat).drain_once()
            sent_by_label["wake"] = len(wire.sent) - sum(sent_by_label.values())
            # A chat turn cancelled while its model call is in flight.
            state.update(label="cancel")
            task = asyncio.create_task(
                harness.processor.handle(chained(env, "Never mind.", "cancel"), MemorySender())
            )
            await asyncio.wait_for(blocked.wait(), 10)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            # A model call outside any Agent turn.
            state.update(label="outside")
            await wire.executor.execute(
                ModelTask.CHAT_AGENT,
                ChatRequest(messages=(ChatMessage(role="user", content="standalone"),)),
            )
        finally:
            await wire.writer.close()
    async with database.read_session() as reader:
        aggregation = [dict(row) for row in (await reader.execute(text(AGGREGATION))).mappings()]
        invocations = [
            dict(row)
            for row in (
                await reader.execute(text("SELECT * FROM model_invocations ORDER BY id"))
            ).mappings()
        ]
        entries = (
            await reader.scalars(
                select(ExecutionTraceEntryModel).order_by(ExecutionTraceEntryModel.id)
            )
        ).all()
    phases = [
        {
            "turn_id": entry.turn_id,
            **decode_payload(
                entry.payload_gzip, size=entry.payload_bytes, digest=entry.payload_sha256
            )["data"],
        }
        for entry in entries
        if entry.kind == "model_phases"
    ]
    turn_starts = {entry.turn_id: entry.origin for entry in entries if entry.kind == "turn_start"}
    return {
        "labels": labels,
        "sent_by_label": sent_by_label,
        "http_posts": len(wire.sent),
        "aggregation": aggregation,
        "invocations": invocations,
        "phases": phases,
        "turn_starts": turn_starts,
    }


def _ordered(run: dict[str, Any]) -> dict[str, Any]:
    """Random IDs become their order of first use, so the artifact is reproducible."""
    order: dict[str, str] = {}

    def name(value: str | None) -> str | None:
        if value is None or value == "<null>":
            return value
        return order.setdefault(value, f"turn-{len(order)}")

    for turn_id in run["turn_starts"]:
        name(turn_id)
    return {
        "sent_by_label": run["sent_by_label"],
        "http_posts": run["http_posts"],
        "aggregation": sorted(
            ({**row, "turn_id": name(row["turn_id"])} for row in run["aggregation"]),
            key=lambda row: str(row["turn_id"]),
        ),
        "invocations": [
            {
                "turn": name(row["runtime_turn_id"]),
                **{
                    key: row[key]
                    for key in (
                        "task",
                        "success",
                        "error_category",
                        "physical_request_count",
                        "request_kind",
                    )
                },
            }
            for row in run["invocations"]
        ],
        "logical_calls": [
            {
                "turn": name(phase["turn_id"]),
                "outcome": phase["outcome"],
                "physical_attempt_count": phase["physical_attempt_count"],
                "request_kind": phase.get("request_kind"),
            }
            for phase in run["phases"]
        ],
        "turn_origins": {name(key): value for key, value in run["turn_starts"].items()},
    }


def _write_artifact(run: dict[str, Any]) -> None:
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "test": "tests/integration/test_turn_invocation_correlation_e2e.py",
                "issue": 887,
                "source_revision": subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
                ).strip(),
                "source_patch_sha256": hashlib.sha256(
                    subprocess.check_output(["git", "diff", "HEAD", "--", "src"], cwd=ROOT)
                ).hexdigest(),
                "aggregation_sql": AGGREGATION.strip(),
                "run": _ordered(run) if run else None,
            },
            ensure_ascii=False,
            indent=2,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )


async def test_invocations_join_their_trace_turn_across_wake_retry_and_cancel(database, tmp_path):
    run: dict[str, Any] = {}
    try:
        run = await _scenario(database, tmp_path)
    finally:
        _write_artifact(run)
    invocations, phases, starts = run["invocations"], run["phases"], run["turn_starts"]
    # C6: metadata only.
    assert not {"content", "request", "response", "payload"} & set(invocations[0])
    # C3: completed/failed logical calls are one row each; cancelled calls have none.
    finished = [phase for phase in phases if phase["outcome"] != "cancelled"]
    assert len(invocations) == len(finished), (len(invocations), len(finished))
    # C1: the row and its model_phases name the same turn, in call order.
    assert [row["runtime_turn_id"] for row in invocations] == [
        phase["turn_id"] for phase in finished
    ]
    assert (
        sum(row["physical_request_count"] for row in invocations)
        + sum(
            phase["physical_attempt_count"] for phase in phases if phase["outcome"] == "cancelled"
        )
        == run["http_posts"]
    )
    origins = {row["runtime_turn_id"]: starts.get(row["runtime_turn_id"]) for row in invocations}
    # C2: the direct message and the scheduler wake each have their own joined turn.
    main_turns = [turn for turn, origin in origins.items() if origin == "user_message"]
    assert len(main_turns) == 2, origins
    retried = [row for row in invocations if row["physical_request_count"] == 2]
    assert len(retried) == 1 and retried[0]["success"], retried
    assert (
        retried[0]["runtime_turn_id"] in main_turns
        and retried[0]["runtime_turn_id"] != (invocations[0]["runtime_turn_id"])
    )
    # C4: the cancelled call keeps its trace turn and gets no invocation row.
    cancelled = [phase for phase in phases if phase["outcome"] == "cancelled"]
    assert len(cancelled) == 1 and cancelled[0]["turn_id"] in starts
    assert cancelled[0]["turn_id"] not in origins
    # C5: the call outside any turn keeps its own ID, never a turn_start's.
    outside = invocations[-1]
    assert outside["runtime_turn_id"] is not None and outside["runtime_turn_id"] not in starts
    # The aggregation reports no invocation without a trace turn.
    assert not [row for row in run["aggregation"] if row["turn_id"] == "<null>"]
