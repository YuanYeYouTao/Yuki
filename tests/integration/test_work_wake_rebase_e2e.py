"""A paired root Work wake starts from the current public composition (option D).

Task book: docs/history/2026-12/Yuki-Work唤醒公共前缀重组任务书-2026-12-02.md §5.1, §7.
Failure cases written before the change (F-numbers from §7):

* F1  the wake's first request still carries a provider continuation or the original
      chain; its prefix is not the public composition a user turn sees at the same
      time; Work material is missing or repeated; the last unobserved round is missing,
      lacks its original effect key, or an old call is executed again;
* F2/F14 the wake buys an execution compact (the original chain's prefix does not
      qualify for P), or several compactions in one wake;
* F10 public chat that arrived during the wait is missing or repeated in any wake
      request (composition plus observation boundary);
* F11 ``model_requests``/``tool_calls`` differ from the requests and calls actually made;
* F15 adopting P inside a wake after the composition was committed fails
      (``ProjectionConflict``) or any paid request fails;
* F17 earlier private rounds keep riding along: the wake's first request still
      contains tool rounds of an earlier activation.

Main, Work, Social, compaction, WorkScheduler, the five production protocol adapters,
executor, diagnostic writer and SQLite are real; only model replies are scripted at
the HTTP boundary. No paid call. Sequence per protocol: seed public history; a user
turn accepts a Work, makes ``ROUNDS`` private tool rounds and waits 1 h; then
``WAKES`` times: a public chat turn grows the shared history (from the second one it
crosses the trigger), the wait is delivered and ``WorkScheduler`` runs the wake.

Artifact: ``test-results/work-wake-rebase-e2e.json`` (per request: phase, kind, local
estimate, chain, continuation, item prefix shared with the latest user turn and with
any earlier request; Work meters and ``chain_links``; source commit and patch digest).
It is written even when an assertion fails and is reproducible run to run.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_model_invocation_request_kind_e2e import Wire, chained, oracle, tool
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.social_identity_cases import social_env
from tests.unit.test_work_owner_recovery import original_scheduler

from yuki.domain.messages import ChatResponse
from yuki.llm.fake import FakeLLMProvider
from yuki.model_runtime.capacity import estimate_request_tokens
from yuki.runtime.work_journal import WorkJournal
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import journal, work
from yuki.runtime.work_wait import WorkWaitRepository

TRIGGER = 30000
WAKES = 4
ROUNDS = 3
HISTORY = "HISTORY_FACT shared earlier discussion; " * 520
CHAT = "CHAT_FACT a later public exchange; " * 180
ROUND = "private round detail; " * 120
PUBLIC_CHECKPOINT = "PUBLIC_CHECKPOINT: the earlier shared discussion is summarised."
EXECUTION_CHECKPOINT = "EXECUTION_CHECKPOINT: rounds done so far, waiting for the next check."
PROTOCOLS = ["responses", "deepseek", "gemini", "anthropic", "chat"]
ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "work-wake-rebase-e2e.json"
RESULTS: dict[str, Any] = {}
MARKERS = {"prompt_cache_breakpoint", "cache_control", "prompt_cache_key"}
EVIDENCE = '{"kind": "work_unobserved_tool_round"'


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "test": "tests/integration/test_work_wake_rebase_e2e.py",
                "task_book": "docs/history/2026-12/Yuki-Work唤醒公共前缀重组任务书-2026-12-02.md",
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


def _common_items(left: list[bytes], right: list[bytes]) -> int:
    count = 0
    for a, b in zip(left, right, strict=False):
        if a != b:
            break
        count += 1
    return count


async def _run(database, tmp_path, kind: str) -> dict[str, Any]:
    state = {"phase": "seed", "label": "seed", "seeded": False, "rounds": 0, "chat": 0}
    labels: list[str] = []
    work_tool_calls = 0

    def respond(request):
        nonlocal work_tool_calls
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
        if phase == "start" and not state["accepted"]:
            state["accepted"] = True
            return tool("manage_task", {"action": "start", "goal": "WORK_GOAL: hourly check"}, "a")
        if state["rounds"] < ROUNDS:
            state["rounds"] += 1
            work_tool_calls += 1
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
        journals = [dict(row) for row in (await reader.execute(select(journal))).mappings()]
    objects = WorkJournal(repository).objects
    links = [
        link
        for row in journals
        for link in (await objects.hydrate(json.loads(row["payload_json"])))
        .get("metadata", {})
        .get("progress", {})
        .get("chain_links", [])
    ]
    items = [_items(item["body"]) for item in wire.sent]
    texts = [json.dumps(item["body"], ensure_ascii=False) for item in wire.sent]
    requests = []
    composition: tuple[Any, ...] = ()
    for index, item in enumerate(wire.sent):
        request = item["request"]
        label = labels[index]
        if label.startswith("chat") and oracle(request) == "main" and request.continuation is None:
            # The public composition this user turn saw: everything before its own
            # per-turn runtime block (the latest chain of the turn, after any P).
            composition = tuple(
                request.messages[
                    : next(
                        i
                        for i, message in enumerate(request.messages)
                        if (message.content or "").lstrip().startswith("<runtime_context>")
                    )
                ]
            )
        runtime = [
            message.content
            for message in request.messages
            if (message.content or "").lstrip().startswith("<runtime_context>")
        ]
        evidence = [
            json.loads(message.content)
            for message in request.messages
            if (message.content or "").lstrip().startswith(EVIDENCE)
        ]
        requests.append(
            {
                "phase": label,
                "kind": oracle(request),
                "estimated_tokens": estimate_request_tokens(request),
                "chain": request.request_chain_id,
                "continuation": request.continuation is not None,
                "items": len(items[index]),
                "user_turn_composition_messages": len(composition),
                "starts_with_user_turn_composition": bool(composition)
                and tuple(request.messages[: len(composition)]) == composition,
                "runtime_context_with_goal": sum("WORK_GOAL" in text for text in runtime),
                "prefix_any_items": max(
                    (_common_items(items[index], items[j]) for j in range(index)), default=0
                ),
                "history_on_wire": "HISTORY_FACT" in texts[index],
                "material": texts[index].count("work_current_material"),
                "unobserved_round": len(evidence),
                "unobserved_calls": [
                    {"call_id": call["call_id"], "effect_key": bool(call.get("effect_key"))}
                    for value in evidence
                    for call in value["calls"]
                ],
                "chat_mentions": {
                    str(n): texts[index].count(f"CHAT_{n} ") for n in range(1, WAKES + 1)
                },
                # Private round bodies (the scripted call arguments), not receipt
                # summaries, which name earlier call IDs by design.
                "private_rounds": sorted(
                    f"{phase}-r{n}"
                    for phase in ("start", *(f"wake{w}" for w in range(1, WAKES + 1)))
                    for n in range(1, ROUNDS + 1)
                    if f"{phase} round {n} private" in texts[index]
                ),
            }
        )
    return {
        "requests": requests,
        "rows": [
            {key: row.get(key) for key in ("request_kind", "request_chain_id", "success")}
            for row in rows
        ],
        "works": [
            {key: row[key] for key in ("state", "model_requests", "tool_calls")} for row in works
        ],
        "work_tool_calls_answered": work_tool_calls,
        "chain_links": links,
    }


def _artifact_view(run: dict[str, Any]) -> dict[str, Any]:
    """Chain IDs are random per run; the artifact keeps their order of first use."""
    order: dict[str, int] = {}
    requests = []
    for request in run["requests"]:
        chain = request["chain"]
        requests.append(
            {**request, "chain": order.setdefault(chain, len(order)) if chain else None}
        )
    links = [
        {
            "from": order.get(link["from"], "other"),
            "to": order.get(link["to"], "other"),
            "reason": link["reason"],
        }
        for link in run["chain_links"]
    ]
    return {**run, "requests": requests, "chain_links": links}


@pytest.mark.parametrize("kind", PROTOCOLS)
async def test_paired_work_wake_starts_from_current_public_composition(database, tmp_path, kind):
    run = await _run(database, tmp_path, kind)
    RESULTS[kind] = _artifact_view(run)
    requests = run["requests"]

    # F15: every paid request succeeded, no projection conflict ended the Work.
    assert all(row["success"] for row in run["rows"]), run["rows"]
    assert [row["request_kind"] for row in run["rows"]] == [r["kind"] for r in requests]
    (accepted,) = run["works"]
    assert accepted["state"] == "waiting_external", accepted

    # F11: meters equal what was actually sent and answered; nothing is replayed.
    work_requests = [r for r in requests if r["phase"].startswith(("start", "wake"))]
    assert accepted["model_requests"] == len(work_requests), (accepted, len(work_requests))
    assert accepted["tool_calls"] == run["work_tool_calls_answered"], accepted

    # F1: one business_resume link per wake, from the previous Work chain.
    resumes = [link for link in run["chain_links"] if link["reason"] == "business_resume"]
    assert len(resumes) == WAKES, run["chain_links"]

    for wake in range(1, WAKES + 1):
        phase = f"wake{wake}"
        previous_phase = "start" if wake == 1 else f"wake{wake - 1}"
        indexes = [i for i, r in enumerate(requests) if r["phase"] == phase]
        main = [i for i in indexes if requests[i]["kind"] == "main"]
        first = requests[main[0]]
        earlier_chains = {r["chain"] for r in requests[: indexes[0]]}

        # F1: a new chain without continuation, prefixed message by message by the
        # public composition the latest user turn saw (before its runtime block).
        assert not first["continuation"], (phase, first)
        assert first["chain"] not in earlier_chains, (phase, first)
        assert first["user_turn_composition_messages"] >= 2, (phase, first)
        assert first["starts_with_user_turn_composition"], (phase, first)
        assert first["material"] == 1, (phase, first)
        # F12: the wake's own current runtime data names the Work's current goal.
        assert first["runtime_context_with_goal"] == 1, (phase, first)
        # The last unobserved round (the previous activation's wait) is portable
        # evidence carrying its original effect key.
        assert first["unobserved_round"] == 1, (phase, first)
        assert first["unobserved_calls"] == [
            {"call_id": f"{previous_phase}-wait", "effect_key": True}
        ], (phase, first)
        # F17: earlier activations' private rounds no longer ride along.
        assert first["private_rounds"] == [], (phase, first)

        # F2/F14: no execution compact in a wake, at most one public compact.
        kinds = [requests[i]["kind"] for i in indexes]
        assert "execution_compact" not in kinds, (phase, kinds)
        assert kinds.count("public_compact") <= 1, (phase, kinds)

        # F10: chat from the wait appears exactly once at the start, never twice later.
        assert requests[indexes[0]]["chat_mentions"][str(wake)] == 1, (phase, requests[indexes[0]])
        for i in indexes:
            assert all(count <= 1 for count in requests[i]["chat_mentions"].values()), (
                phase,
                requests[i],
            )
