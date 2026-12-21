"""E2E: a round that crosses the soft trigger compacts the public history once.

Production shape (2026-12-02, private conversation ``3a45e0``; task book
``docs/history/2026-12/Yuki-执行压缩反复触发修复任务书-2026-12-02.md``): the public
history alone stays just under ``compact_trigger_tokens``, so a turn starts
without compaction. A few tool rounds push the request over the trigger; every
Responses/DeepSeek/Gemini/Claude response carries a provider continuation, and
the public compact (P) required ``continuation is None``. Only the execution
compact (E) was left. E covers the turn's small private tail and keeps the
large public history, which lands just under the trigger again, so the #646
precheck passes and the next round buys another E. The following turn starts
from the same uncompacted public history. Prod: 331 E / 1 P on 11-21, 42 E /
0 P on 12-02.

Failure cases written before the change (expected behavior after it):

C1 public history just below the trigger, tool rounds cross it, native
   continuation, ordinary turn and accepted Work: the turn buys exactly one
   public compact and no execution compact; every later request of the turn
   and the following turn's first request are below the trigger, with no
   compaction in the following turn. Old code: one E per round after the
   crossing, no P.
C2 the private tail survives P as portable evidence: the first Main after P
   has no provider continuation and no opaque protocol on the wire (signatures,
   encrypted reasoning), a new request chain, and every earlier round of the
   turn with its call ID, tool, arguments and result; in a Work the round the
   normal Main has not observed yet keeps its original effect keys. No tool is
   executed again; every part is delivered exactly once, in order.
C3 P carries only public material: its request has no continuation, no
   private tool arguments/results or opaque protocol, and the published
   projection checkpoint is P's summary; the following turn reads the
   checkpoint instead of the covered history.
C4 receipts and accounting: an ordinary turn keeps ``dispatched -> response ->
   paired`` under one compact owner; a Work keeps its journal
   ``dispatched/response`` then the paired publication with one ``compact``
   chain link; ``model_invocations`` names the P row ``public_compact`` with
   the pre-compact chain; the Work budget counts P once.
C5 Chat Completions without opaque state (no continuation) is the control: it
   already took P mid-round and must keep doing so.

Main, Work, Social, compaction, the production protocol adapters, the
executor, the diagnostic writer and SQLite are real; only model replies are
scripted at the HTTP boundary. Evidence is written to
``test-results/public-compact-mid-round-e2e.json``.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, text
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_model_invocation_request_kind_e2e import Wire, chained, oracle, tool
from tests.support.compact_trigger import compact_trigger  # noqa: F401
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.social_identity_cases import social_env

from yuki.conversation.projection_models import PromptProjectionModel
from yuki.domain.messages import ChatMessage, ChatResponse
from yuki.llm.fake import FakeLLMProvider
from yuki.model_runtime.capacity import estimate_request_tokens
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_journal import WorkJournal
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import journal, work
from yuki.runtime.work_session import WorkSession

# Set from the measured fixed prefix (tests/support/compact_trigger.py) before each test.
TRIGGER = 0
# The seeded public history; the next turn starts just below the trigger.
HISTORY = "HISTORY_FACT shared earlier discussion; " * 830
ROUND = "round detail; " * 300
PUBLIC_CHECKPOINT = "PUBLIC_CHECKPOINT: the earlier shared discussion is summarised."
EXECUTION_CHECKPOINT = "EXECUTION_CHECKPOINT: parts delivered so far."
SENDS = [f"PART_{index} " + ROUND for index in range(1, 7)]
NATIVE = ["responses", "deepseek", "gemini", "anthropic"]
ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "public-compact-mid-round-e2e.json"
RESULTS: dict[str, Any] = {}


@pytest.fixture(autouse=True)
def _measured_trigger(compact_trigger: int) -> None:  # noqa: F811
    global TRIGGER
    TRIGGER = compact_trigger


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    patch = subprocess.check_output(["git", "diff", "HEAD", "--", "src", "tests"], cwd=ROOT)
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "suite": "tests/integration/test_public_compact_mid_round_e2e.py",
                "generated_at": datetime.now(UTC).isoformat(),
                "source_revision": subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
                ).strip(),
                "source_patch_sha256": hashlib.sha256(patch).hexdigest(),
                "trigger_tokens": TRIGGER,
                "scenarios": RESULTS,
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )


def _text(request) -> str:
    return "\n".join(
        item.content or ""
        for item in (*request.messages, *request.continuation_items)
        if isinstance(item, ChatMessage)
    )


def _calls(request) -> dict[str, dict[str, Any]]:
    """Every tool round the request carries in portable form, by original call ID.

    Raw protocol (assistant tool calls with tool results) and the portable
    ``work_unobserved_tool_round`` evidence are both read; opaque provider
    state is not, since it is not portable.
    """
    calls: dict[str, dict[str, Any]] = {}
    for item in (*request.messages, *request.continuation_items):
        if not isinstance(item, ChatMessage):
            calls.setdefault(item.call_id, {})["result"] = bool(item.output)
            continue
        for call in item.tool_calls:
            calls.setdefault(call.id, {}).update(
                tool=call.function.name, arguments=call.function.arguments
            )
        if item.tool_call_id:
            calls.setdefault(item.tool_call_id, {})["result"] = bool(item.content)
        try:
            value = json.loads(item.content or "")
        except ValueError:
            continue
        if isinstance(value, dict) and value.get("kind") == "work_unobserved_tool_round":
            for call in value["calls"]:
                calls.setdefault(call["call_id"], {}).update(
                    tool=call.get("tool"),
                    arguments=call.get("arguments"),
                    result=bool(call.get("result")),
                    effect_key="effect_key" in call,
                )
    return calls


async def _run(database, tmp_path, monkeypatch, entry, kind):
    journal_saves = []
    save = WorkSession.save

    async def record_save(self, phase, *args, **kwargs):
        await save(self, phase, *args, **kwargs)
        journal_saves.append(
            {
                "phase": phase,
                "compaction": "context_compaction" in self.progress,
                "compact_links": sum(
                    link["reason"] == "compact" for link in self.progress.get("chain_links", ())
                ),
            }
        )

    monkeypatch.setattr(WorkSession, "save", record_save)
    goal = "WORK_GOAL: deliver every part, then wait for review."
    phase = "seed"
    seeded_history = False
    parts = 0

    def respond(request):
        nonlocal parts, seeded_history
        kind_ = oracle(request)
        if kind_ == "execution_compact":
            return ChatResponse(EXECUTION_CHECKPOINT, 0)
        if kind_ == "public_compact":
            return ChatResponse(PUBLIC_CHECKPOINT, 0)
        if phase == "seed":
            if not seeded_history:
                seeded_history = True
                return tool("send", {"text": HISTORY}, "seed-history")
            return ChatResponse("NO_REPLY", 0)
        if phase == "next":
            return ChatResponse("NO_REPLY", 0)
        if entry == "work":
            control = current_work_control.get()
            if control is None or control.current is None:
                return tool("manage_task", {"action": "start", "goal": goal}, "accept-work")
        if parts < len(SENDS):
            parts += 1
            return tool("send", {"text": SENDS[parts - 1]}, f"part-{parts}")
        if entry == "work":
            return tool("wait", {"for": [{"seconds": 3600}]}, f"wait-{len(provider.requests)}")
        return ChatResponse("NO_REPLY", 0)

    env = await social_env(database, tmp_path)
    provider = FakeLLMProvider(respond)
    settings = make_settings(
        database.url,
        runtime_work_enabled=entry == "work",
        enabled_groups_csv="20001",
        context_compact_trigger_tokens=TRIGGER,
    )
    harness = build_harness(database, settings, provider)
    bind_main_contract(harness, tmp_path)
    chat = harness.processor._chat
    chat._tools.social_service = env.service
    env.service.runtime_config = chat._runtime_config
    async with Wire(database, provider, kind) as wire:
        chat.runtime.runner._models = wire.executor
        try:
            await harness.processor.handle(
                chained(env, "Please record this.", "seed"), MemorySender()
            )
            seeded = len(wire.sent)
            phase = "round"
            await harness.processor.handle(chained(env, goal, "long-round"), MemorySender())
            rounded = len(wire.sent)
            async with database.read_session() as reader:
                delivered = list(
                    await reader.scalars(
                        text(
                            "SELECT content FROM chat_events "
                            "WHERE direction = 'outbound' ORDER BY id"
                        )
                    )
                )
                receipts = [
                    {
                        "source_key": row["source_key"],
                        "phase": json.loads(row["payload_json"])["phase"],
                    }
                    for row in (
                        await reader.execute(
                            text(
                                "SELECT source_key, payload_json FROM model_context_observations "
                                "WHERE source_key LIKE 'compact:%' ORDER BY created_at"
                            )
                        )
                    ).mappings()
                ]
                checkpoints = list(
                    await reader.scalars(select(PromptProjectionModel.selected_summary_text))
                )
            first_saves = len(journal_saves)
            phase = "next"
            await harness.processor.handle(
                chained(env, "Anything else?", "next-turn"), MemorySender()
            )
        finally:
            await wire.writer.close()
            rows = await wire.rows()
    async with database.read_session() as reader:
        works = [
            dict(row)
            for row in (await reader.execute(select(work).order_by(work.c.created))).mappings()
        ]
        journals = [dict(row) for row in (await reader.execute(select(journal))).mappings()]
    objects = WorkJournal(WorkRepository(database)).objects
    progress = [
        (await objects.hydrate(json.loads(row["payload_json"])))
        .get("metadata", {})
        .get("progress", {})
        for row in journals
    ]
    facts = [
        {
            "kind": oracle(item["request"]),
            "estimated_tokens": estimate_request_tokens(item["request"]),
            "request_chain_id": item["request"].request_chain_id,
            "continuation": item["request"].continuation is not None,
            "opaque_on_wire": "signature-" in json.dumps(item["body"], ensure_ascii=False),
            "parts_on_wire": [
                part.split()[0]
                for part in SENDS
                if part.split()[0] + " " in json.dumps(item["body"], ensure_ascii=False)
            ],
            "history_on_wire": "HISTORY_FACT" in json.dumps(item["body"], ensure_ascii=False),
            "text": _text(item["request"]),
            "calls": _calls(item["request"]),
        }
        for item in wire.sent
    ]
    return {
        "seed_turn": facts[:seeded],
        "round_turn": facts[seeded:rounded],
        "next_turn": facts[rounded:],
        "delivered": [value.split()[0] for value in delivered if value.startswith("PART_")],
        "rows": [
            {key: row.get(key) for key in ("request_kind", "request_chain_id", "success")}
            for row in rows
        ],
        "works": [
            {key: row[key] for key in ("state", "reason", "model_requests", "tool_calls")}
            for row in works
        ],
        "compact_receipts": receipts,
        "checkpoints": checkpoints,
        "journal_saves": journal_saves[:first_saves],
        "chain_links": [link for value in progress for link in value.get("chain_links", [])],
    }


def _kinds(facts):
    return [fact["kind"] for fact in facts]


def _summary(facts):
    """The artifact keeps counts and sizes, not the scripted request text."""
    return {
        key: [
            {name: value for name, value in fact.items() if name not in {"text", "calls"}}
            for fact in facts[key]
        ]
        if key in {"seed_turn", "round_turn", "next_turn"}
        else facts[key]
        for key in facts
    }


@pytest.mark.parametrize("entry", ["ordinary", "work"])
@pytest.mark.parametrize("kind", [*NATIVE, "chat"])
async def test_round_crossing_the_trigger_compacts_public_history_once(
    database, tmp_path, monkeypatch, entry, kind
):
    facts = await _run(database, tmp_path, monkeypatch, entry, kind)
    RESULTS[f"{kind}-{entry}"] = _summary(facts)
    seed, round_, following = facts["seed_turn"], facts["round_turn"], facts["next_turn"]
    kinds = _kinds(round_)
    mains = [fact for fact in round_ if fact["kind"] == "main"]
    # Precondition: the seed put the public history in place and the round
    # starts just below the trigger with it.
    assert _kinds(seed) == ["main", "main"], _kinds(seed)
    assert round_[0]["history_on_wire"] and round_[0]["estimated_tokens"] < TRIGGER

    # C1: one public compact once the round crosses, no execution compact.
    assert kinds.count("execution_compact") == 0, kinds
    assert kinds.count("public_compact") == 1, kinds
    compact = kinds.index("public_compact")
    assert compact > 0 and all(fact["kind"] == "main" for fact in round_[:compact])
    assert len(mains) == len(SENDS) + (2 if entry == "work" else 1)
    assert all(fact["estimated_tokens"] < TRIGGER for fact in mains)
    after = round_[compact + 1 :]
    assert after and all(fact["kind"] == "main" for fact in after)
    assert _kinds(following) == ["main"]
    assert following[0]["estimated_tokens"] < TRIGGER

    # C2: the private tail continues as portable evidence on a new chain.
    resumed = after[0]
    assert resumed["request_chain_id"] != round_[compact - 1]["request_chain_id"]
    assert not resumed["continuation"] and not resumed["opaque_on_wire"]
    before = SENDS[: compact - (1 if entry == "work" else 0)]
    assert before and resumed["parts_on_wire"] == [part.split()[0] for part in before]
    for index, part in enumerate(before, start=1):
        call = resumed["calls"][f"part-{index}"]
        assert call["tool"] == "send" and call["result"], call
        assert part.split()[0] in call["arguments"], call
    if entry == "work" and kind != "chat":
        # The round the normal Main has not observed keeps its original keys.
        assert resumed["calls"][f"part-{len(before)}"]["effect_key"]
    assert facts["delivered"] == [part.split()[0] for part in SENDS]

    # C3: P sends only public material and publishes its checkpoint.
    public = round_[compact]
    assert not public["continuation"] and not public["opaque_on_wire"]
    assert public["history_on_wire"] and public["parts_on_wire"] == []
    assert facts["checkpoints"] == [PUBLIC_CHECKPOINT]
    assert PUBLIC_CHECKPOINT in following[0]["text"]
    assert not following[0]["history_on_wire"]
    # The round's own events stay in the shared history after the mid-round P.
    assert following[0]["parts_on_wire"] == [part.split()[0] for part in SENDS]
    # The round's trigger message is one history event (Work listings quote
    # the goal separately).
    assert len(re.findall(r"#\d+>WORK_GOAL: deliver every part", following[0]["text"])) == 1

    # C4: receipts and accounting.
    rows = facts["rows"]
    assert [row["request_kind"] for row in rows] == _kinds(seed + round_ + following)
    offset = len(seed)
    assert rows[offset + compact]["request_chain_id"] == round_[compact - 1]["request_chain_id"]
    if entry == "ordinary":
        assert [receipt["phase"] for receipt in facts["compact_receipts"]] == [
            "dispatched",
            "response",
            "paired",
        ]
    else:
        assert facts["compact_receipts"] == []
        compacting = [
            index for index, save in enumerate(facts["journal_saves"]) if save["compaction"]
        ]
        phases = [facts["journal_saves"][index]["phase"] for index in compacting]
        assert phases == ["dispatched", "response"], facts["journal_saves"]
        published = facts["journal_saves"][compacting[-1] + 1]
        assert published == {"phase": "paired", "compaction": False, "compact_links": 1}
        assert {
            "from": round_[compact]["request_chain_id"],
            "to": resumed["request_chain_id"],
            "reason": "compact",
        } in facts["chain_links"]
        (accepted,) = facts["works"]
        assert accepted["model_requests"] == len(round_)
