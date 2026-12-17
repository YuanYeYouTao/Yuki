"""Background child executions and staggered parent wakes keep their own trace turns (#894).

Extends #887 (test_turn_invocation_correlation_e2e) to a built-in child Work. Failure
cases, written before the test (plan: docs/architecture/experiments/agent-os-2026-12-17/b/plan.md
T1–T3, T6):

* T1 a child's ``model_invocations.runtime_turn_id`` lands on a parent turn, or a parent
  wake's call lands on the child's turn; the child's logical calls are not joined to the
  child's own trace turn;
* T2 the child's refused-then-retried HTTP attempt adds a second logical row, or
  ``physical_request_count`` disagrees with the HTTP posts actually sent;
* T3 a call outside any trace is attached to a nearby turn instead of keeping its own ID;
* T6 the artifact is missing when an assertion fails.

Main, Work, WorkScheduler, the built-in child executor, Social, the Responses adapter,
the diagnostic writer and SQLite are real; model replies are scripted at the HTTP
boundary. No paid call. Artifact: ``test-results/child-invocation-correlation-e2e.json``
with the #887 aggregation query, its rows and per-call facts (IDs replaced by order of
first use), written even when an assertion fails.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from sqlalchemy import select, text
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_model_invocation_request_kind_e2e import Wire, chained, oracle
from tests.integration.test_turn_invocation_correlation_e2e import AGGREGATION
from tests.integration.test_work_wake_rule_e2e import _calls, _is_worker
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.runtime_execution import make_child_executor
from tests.support.social_identity_cases import social_env
from tests.unit.test_work_owner_recovery import original_scheduler

from yuki.domain.messages import ChatMessage, ChatRequest, ChatResponse
from yuki.execution_trace.db_models import ExecutionTraceEntryModel
from yuki.execution_trace.payload import decode_payload
from yuki.llm.fake import FakeLLMProvider
from yuki.model_runtime.models import ModelTask
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_wait import WorkWaitRepository

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "child-invocation-correlation-e2e.json"


def _subtask(request: ChatRequest) -> str:
    """The child ID from the parent's own start_subtask result in this request."""
    outputs = [
        getattr(item, "output", None) or item.content or "" for item in request.continuation_items
    ]
    text = "\n".join([*outputs, *(message.content or "" for message in request.messages)])
    (identity,) = set(re.findall(r'"status": "running", "id": "([0-9a-f-]{36})"', text))
    return identity


async def _scenario(database, tmp_path) -> dict[str, Any]:
    state: dict[str, Any] = {"label": "start"}
    labels: list[str] = []
    scripts: dict[str, list[Any]] = {
        "start": [
            _calls(("manage_task", {"action": "start", "goal": "PARENT_GOAL"}, "p-begin")),
            _calls(("start_subtask", {"goal": "CHILD_GOAL inspect vendor"}, "p-spawn")),
            # The parent waits on the child's run (its terminal wakes the parent) or an hour.
            lambda request: _calls(
                ("wait", {"for": [{"run": _subtask(request)}, {"seconds": 3600}]}, "p-wait1")
            ),
        ],
        "child": [_calls(("manage_task", {"action": "finish", "result": "CHILD_DONE"}, "c-fin"))],
        "child_return": [_calls(("wait", {"for": [{"seconds": 3600}]}, "p-wait2"))],
        "time_due": [_calls(("manage_task", {"action": "finish", "result": "DONE"}, "p-fin"))],
    }

    def respond(request: ChatRequest) -> ChatResponse:
        if oracle(request) != "main":
            labels.append("checkpoint")
            return ChatResponse("CHECKPOINT", 0)
        label = "child" if _is_worker(request) else state["label"]
        labels.append(label)
        queue = scripts.get(label) or []
        item = queue.pop(0) if queue else ChatResponse("NO_REPLY", 0)
        return item(request) if callable(item) else item

    env = await social_env(database, tmp_path)
    provider = FakeLLMProvider(respond)
    settings = make_settings(
        database.url,
        runtime_work_enabled=True,
        enabled_groups_csv="20001",
        subagents_enabled=True,
    )
    harness = build_harness(database, settings, provider)
    bind_main_contract(harness, tmp_path)
    chat = harness.processor._chat
    chat._tools.social_service = env.service
    env.service.runtime_config = chat._runtime_config
    repository = WorkRepository(database)
    sent_by_label: dict[str, int] = {}

    def mark(label: str) -> None:
        sent_by_label[label] = len(wire.sent) - sum(sent_by_label.values())

    async with Wire(database, provider, "responses", retries=1) as wire:
        chat.runtime.runner._models = wire.executor
        executor = make_child_executor(
            repository,
            chat=chat,
            config=chat._runtime_config,
            runner=chat.runtime.runner,
            load_tools=chat.runtime.runner.main_contract.definitions,
            sandbox_client=chat._tools.sandbox_client,
            sandbox_tasks=chat._tools.sandbox_client.tasks,
        )
        try:
            await harness.processor.handle(
                chained(env, "Inspect the vendor in the background.", "start"), MemorySender()
            )
            mark("start")
            async with database.read_session() as reader:
                rows = (await reader.execute(select(work.c.id, work.c.parent_work_id))).all()
            (parent,) = [row.id for row in rows if row.parent_work_id is None]
            (child,) = [row.id for row in rows if row.parent_work_id == parent]
            # The child's first HTTP attempt is refused once and retried by the adapter.
            wire.fail = frozenset({len(wire.sent)})
            await executor.run(child)
            mark("child")
            # The child's terminal receipt wakes the parent (no inbound message).
            state["label"] = "child_return"
            # A scheduler tick at the present time: only the child's terminal is due.
            delivered_child = await WorkWaitRepository(repository).deliver_due(now=time.time())
            await original_scheduler(repository, env, harness, chat).drain_once()
            mark("child_return")
            # A later, staggered wake of the parent by time.
            state["label"] = "time_due"
            delivered = await WorkWaitRepository(repository).deliver_due(now=time.time() + 3700)
            await original_scheduler(repository, env, harness, chat).drain_once()
            mark("time_due")
            # A model call outside any Agent turn.
            state["label"] = "outside"
            await wire.executor.execute(
                ModelTask.CHAT_AGENT,
                ChatRequest(messages=(ChatMessage(role="user", content="standalone"),)),
            )
            mark("outside")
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
    phases = []
    starts: dict[str, dict[str, Any]] = {}
    for entry in entries:
        data = decode_payload(
            entry.payload_gzip, size=entry.payload_bytes, digest=entry.payload_sha256
        )["data"]
        if entry.kind == "model_phases":
            phases.append({"turn_id": entry.turn_id, **data})
        elif entry.kind == "turn_start":
            starts[entry.turn_id] = {"origin": entry.origin, "work_id": entry.work_id}
    return {
        "labels": labels,
        "sent_by_label": sent_by_label,
        "http_posts": len(wire.sent),
        "delivered": [delivered_child, delivered],
        "parent": parent,
        "child": child,
        "aggregation": aggregation,
        "invocations": invocations,
        "phases": phases,
        "turn_starts": starts,
    }


def _ordered(run: dict[str, Any]) -> dict[str, Any]:
    """Random IDs become their order of first use, so the artifact is reproducible."""
    order: dict[str, str] = {}

    def name(value: str | None) -> str | None:
        if value is None or value == "<null>":
            return value
        return order.setdefault(value, f"id-{len(order)}")

    for turn_id in run["turn_starts"]:
        name(turn_id)
    works = {run["parent"]: "parent", run["child"]: "child"}
    return {
        "labels": run["labels"],
        "sent_by_label": run["sent_by_label"],
        "http_posts": run["http_posts"],
        "aggregation": sorted(
            ({**row, "turn_id": name(row["turn_id"])} for row in run["aggregation"]),
            key=lambda row: str(row["turn_id"]),
        ),
        "turns": {
            name(key): {"origin": value["origin"], "work": works.get(value["work_id"])}
            for key, value in run["turn_starts"].items()
        },
        "invocations": [
            {
                "turn": name(row["runtime_turn_id"]),
                **{
                    key: row[key]
                    for key in ("task", "success", "physical_request_count", "request_kind")
                },
            }
            for row in run["invocations"]
        ],
        "logical_calls": [
            {
                "turn": name(phase["turn_id"]),
                "outcome": phase["outcome"],
                "physical_attempt_count": phase["physical_attempt_count"],
            }
            for phase in run["phases"]
        ],
    }


def _write_artifact(run: dict[str, Any]) -> None:
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "test": "tests/integration/test_child_invocation_correlation_e2e.py",
                "issue": 894,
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


async def test_child_and_parent_wakes_keep_their_own_trace_turns(database, tmp_path):
    run: dict[str, Any] = {}
    try:
        run = await _scenario(database, tmp_path)
    finally:
        _write_artifact(run)
    invocations, phases, starts = run["invocations"], run["phases"], run["turn_starts"]
    labels = [label for label in run["labels"] if label != "checkpoint"]
    assert run["delivered"] == [1, 1]
    assert run["sent_by_label"] == {
        "start": 3,
        "child": 2,
        "child_return": 1,
        "time_due": 1,
        "outside": 1,
    }
    # One logical row per model_phases entry, in call order, on the same turn.
    assert len(invocations) == len(phases) == len(labels)
    assert [row["runtime_turn_id"] for row in invocations] == [p["turn_id"] for p in phases]
    by_label = dict(zip(labels, invocations, strict=True))
    work_of = {turn: start["work_id"] for turn, start in starts.items()}
    # T1: the child's call is on the child's own turn; each parent wake has its own turn.
    child_turn = by_label["child"]["runtime_turn_id"]
    assert work_of[child_turn] == run["child"]
    wakes = [by_label[label]["runtime_turn_id"] for label in ("child_return", "time_due")]
    assert [work_of[turn] for turn in wakes] == [run["parent"], run["parent"]]
    assert len({child_turn, *wakes}) == 3
    assert child_turn not in {row["runtime_turn_id"] for row in invocations[:3]}
    # T2: the refused-then-retried child attempt stays one logical call.
    assert by_label["child"]["physical_request_count"] == 2
    assert phases[labels.index("child")]["physical_attempt_count"] == 2
    assert sum(row["physical_request_count"] for row in invocations) == run["http_posts"]
    # T3: the call outside any turn keeps its own ID and is not attached to a neighbour.
    outside = by_label["outside"]["runtime_turn_id"]
    assert outside is not None and outside not in starts
    assert not [row for row in run["aggregation"] if row["turn_id"] == "<null>"]
