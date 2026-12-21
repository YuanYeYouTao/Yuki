"""Hermetic experiment: Work wakes on the original chain vs. on the current composition.

Task book: ``docs/architecture/Yuki-Work唤醒公共前缀重组任务书-2026-12-02.md``.
Run on top of PR #746 (``fix/compact-thrash``), from the repository root::

    uv run pytest -p tests.conftest -q \
        docs/architecture/experiments/work-wake-prefix-2026-12-02/wake_prefix_e2e.py

No paid call: Main, Work, Social, compaction, WorkScheduler, the production protocol
adapters, executor, diagnostic writer and SQLite are real; only model replies are
scripted at the HTTP boundary (``Wire``). Sequence, per protocol and variant:

1. seed: one turn puts public history in place (below the trigger);
2. start: a turn accepts a Work, makes ``ROUNDS`` private tool rounds, waits 1 h;
3. ``WAKES`` times: one public chat turn grows the shared history (the chat turns
   eventually cross the trigger and #746 buys a public compact P), then the Work's
   time wait is delivered and ``WorkScheduler`` runs the wake: ``ROUNDS`` private
   rounds, then wait again.

Variants:

``append``  current code (#646/#725 + #746): a paired wake appends to the original chain.
``rebase``  every paired wake takes the existing ``WorkSession.rebase_business`` path
            (today used only to adopt a paid public compact): the new chain starts from
            the current public composition, plus Work material and the last unobserved
            round as portable evidence. No new code: the experiment only routes the
            wake into that existing method.

Per request the artifact records kind, phase, local token estimate, chain, and the
longest item prefix shared with any earlier request / with the previous request of
the same chain (cache markers removed). Provider cache lifetime is applied in the
cost model, not here. Output: ``results.json`` next to this file.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_model_invocation_request_kind_e2e import Wire, chained, oracle, tool
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.social_identity_cases import social_env
from tests.unit.test_work_owner_recovery import original_scheduler

from yuki.domain.messages import ChatResponse
from yuki.llm.fake import FakeLLMProvider
from yuki.model_runtime.capacity import estimate_request_tokens
from yuki.runtime import context_preparation
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_session import WorkSession
from yuki.runtime.work_wait import WorkWaitRepository

TRIGGER = 30000
WAKES = 4
ROUNDS = 3
HISTORY = "HISTORY_FACT shared earlier discussion; " * 520
CHAT = "CHAT_FACT a later public exchange; " * 180
ROUND = "private round detail; " * 120
PUBLIC_CHECKPOINT = "PUBLIC_CHECKPOINT: the earlier shared discussion is summarised."
EXECUTION_CHECKPOINT = "EXECUTION_CHECKPOINT: rounds done so far, waiting for the next check."
PROTOCOLS = ["responses", "deepseek", "gemini", "anthropic"]
HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[3]
ARTIFACT = HERE / "results.json"
RESULTS: dict[str, Any] = {}
MARKERS = {"prompt_cache_breakpoint", "cache_control", "prompt_cache_key"}


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.write_text(
        json.dumps(
            {
                "experiment": "docs/architecture/experiments/work-wake-prefix-2026-12-02/"
                "wake_prefix_e2e.py",
                "source_revision": subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
                ).strip(),
                "source_patch_sha256": hashlib.sha256(
                    subprocess.check_output(["git", "diff", "HEAD", "--", "src"], cwd=ROOT)
                ).hexdigest(),
                "trigger_tokens": TRIGGER,
                "wakes": WAKES,
                "rounds_per_activation": ROUNDS,
                "runs": RESULTS,
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


def _strip(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _strip(item) for key, item in value.items() if key not in MARKERS}
    if isinstance(value, list):
        return [_strip(item) for item in value]
    return value


def _items(body: dict[str, Any]) -> list[bytes]:
    """The request as an ordered item list, the unit providers cache by prefix."""
    body = _strip(body)
    head = [
        body.get(key)
        for key in ("model", "instructions", "system", "systemInstruction", "tools", "toolConfig")
        if key in body
    ]
    sequence = body.get("input") or body.get("messages") or body.get("contents") or []
    return [
        json.dumps(item, ensure_ascii=False, sort_keys=True).encode() for item in (*head, *sequence)
    ]


def _common(left: list[bytes], right: list[bytes]) -> int:
    count = 0
    for a, b in zip(left, right, strict=False):
        if a != b:
            break
        count += len(a)
    return count


def _route_wakes_to_rebase(monkeypatch) -> None:
    """Variant ``rebase``: every paired wake uses the existing business rebase."""

    async def no_exact_recovery(control, contract):
        return None

    monkeypatch.setattr(context_preparation, "select_protocol_recovery", no_exact_recovery)
    restore = WorkSession.restore

    async def restore_on_current_composition(self, initial, **kwargs):
        transcript = await restore(self, initial, **kwargs)
        if (
            self.uses_recovery_transcript
            and not self.pending
            and not self.progress.get("provider_pause_replay")
            and "context_compaction" not in self.progress
        ):
            await self.rebase_business(initial)
            await self._append_business_material()
            return self.transcript
        return transcript

    monkeypatch.setattr(WorkSession, "restore", restore_on_current_composition)


async def _run(database, tmp_path, monkeypatch, kind: str, variant: str) -> dict[str, Any]:
    if variant == "rebase":
        _route_wakes_to_rebase(monkeypatch)
    state = {"phase": "seed", "label": "seed", "seeded": False, "rounds": 0, "chat": 0}
    labels: list[str] = []

    def respond(request):
        labels.append(state["label"])
        kind_ = oracle(request)
        if kind_ == "execution_compact":
            return ChatResponse(EXECUTION_CHECKPOINT, 0)
        if kind_ == "public_compact":
            return ChatResponse(PUBLIC_CHECKPOINT, 0)
        phase = state["phase"]
        if phase == "seed":
            if not state["seeded"]:
                state["seeded"] = True
                return tool("send", {"text": HISTORY}, "seed-history")
            return ChatResponse("NO_REPLY", 0)
        if phase == "chat":
            if not state["chatted"]:
                state["chatted"] = True
                state["chat"] += 1
                return tool("send", {"text": f"CHAT_{state['chat']} " + CHAT}, state["label"])
            return ChatResponse("NO_REPLY", 0)
        # start / wake: the Work's private rounds, then a 1 h wait.
        if phase == "start" and not state["accepted"]:
            state["accepted"] = True
            return tool("manage_task", {"action": "start", "goal": "WORK_GOAL: hourly check"}, "a")
        if state["rounds"] < ROUNDS:
            state["rounds"] += 1
            return tool(
                "set_short_note",
                {"slot": 1, "text": f"{state['label']} round {state['rounds']} " + ROUND},
                f"{state['label']}-r{state['rounds']}",
            )
        return tool("wait", {"for": [{"seconds": 3600}]}, f"{state['label']}-wait")

    env = await social_env(database, tmp_path)
    provider = FakeLLMProvider(respond)
    settings = make_settings(
        database.url,
        runtime_work_enabled=True,
        enabled_groups_csv="20001",
        context_compact_trigger_tokens=TRIGGER,
    )
    harness = build_harness(database, settings, provider)
    bind_main_contract(harness, tmp_path)
    chat = harness.processor._chat
    chat._tools.social_service = env.service
    env.service.runtime_config = chat._runtime_config
    repository = WorkRepository(database)
    async with Wire(database, provider, kind) as wire:
        chat.runtime.runner._models = wire.executor
        try:
            await harness.processor.handle(
                chained(env, "Please record this.", "seed"), MemorySender()
            )
            state.update(phase="start", label="start", accepted=False, rounds=0)
            await harness.processor.handle(
                chained(env, "Check this every hour.", "start"), MemorySender()
            )
            for wake in range(1, WAKES + 1):
                state.update(phase="chat", label=f"chat{wake}", chatted=False)
                await harness.processor.handle(
                    chained(env, f"Unrelated question {wake}.", f"chat-{wake}"), MemorySender()
                )
                state.update(phase="wake", label=f"wake{wake}", rounds=0)
                delivered = await WorkWaitRepository(repository).deliver_due(
                    now=time.time() + 3600 * wake + 60
                )
                assert delivered == 1, (wake, delivered)
                await original_scheduler(repository, env, harness, chat).drain_once()
        finally:
            await wire.writer.close()
            rows = await wire.rows()
    async with database.read_session() as reader:
        works = [dict(row) for row in (await reader.execute(work.select())).mappings()]
    sent = []
    items = [_items(item["body"]) for item in wire.sent]
    last_on_chain: dict[str, int] = {}
    for index, item in enumerate(wire.sent):
        request = item["request"]
        total = sum(len(part) for part in items[index])
        tokens = estimate_request_tokens(request)
        best = max((_common(items[index], items[j]) for j in range(index)), default=0)
        previous = last_on_chain.get(request.request_chain_id)
        same = _common(items[index], items[previous]) if previous is not None else 0
        last_on_chain[request.request_chain_id] = index
        sent.append(
            {
                "phase": labels[index],
                "kind": oracle(request),
                "estimated_tokens": tokens,
                "chain": request.request_chain_id[:8] if request.request_chain_id else None,
                "continuation": request.continuation is not None,
                "prefix_any_tokens": round(tokens * best / total) if total else 0,
                "prefix_same_chain_tokens": round(tokens * same / total) if total else 0,
                "history_on_wire": "HISTORY_FACT" in json.dumps(item["body"], ensure_ascii=False),
            }
        )
    return {
        "requests": sent,
        "rows": [
            {key: row.get(key) for key in ("request_kind", "request_chain_id", "success")}
            for row in rows
        ],
        "works": [
            {key: row[key] for key in ("state", "model_requests", "tool_calls")} for row in works
        ],
    }


def _summary(run: dict[str, Any]) -> dict[str, Any]:
    phases: dict[str, dict[str, Any]] = {}
    for request in run["requests"]:
        entry = phases.setdefault(
            request["phase"],
            {
                "main": 0,
                "execution_compact": 0,
                "public_compact": 0,
                "tokens": 0,
                "prefix_any_tokens": 0,
                "first_tokens": request["estimated_tokens"],
                "first_prefix_any_tokens": request["prefix_any_tokens"],
                "first_history_on_wire": request["history_on_wire"],
            },
        )
        entry[request["kind"]] += 1
        entry["tokens"] += request["estimated_tokens"]
        entry["prefix_any_tokens"] += request["prefix_any_tokens"]
    return phases


@pytest.mark.parametrize("variant", ["append", "rebase"])
@pytest.mark.parametrize("kind", PROTOCOLS)
async def test_work_wake_prefix(database, tmp_path, monkeypatch, kind, variant):
    run = await _run(database, tmp_path, monkeypatch, kind, variant)
    run["phases"] = _summary(run)
    RESULTS[f"{kind}-{variant}"] = run
    assert all(row["success"] for row in run["rows"])
    assert [row["request_kind"] for row in run["rows"]] == [r["kind"] for r in run["requests"]]
    (accepted,) = run["works"]
    # Same Work, same budget accounting in both variants: every paid request counted.
    wake_requests = [r for r in run["requests"] if r["phase"].startswith(("start", "wake"))]
    assert accepted["model_requests"] == len(wake_requests), (accepted, len(wake_requests))
