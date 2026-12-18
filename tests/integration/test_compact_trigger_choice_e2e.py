"""E2E: at the soft trigger, buy only a compact that brings the request below it.

Production evidence (2026-12-17 DeepSeek Work trace, 29 activations, 290
model calls; ``docs/architecture/conversation-compact.md``):

* P first: whenever an uncovered public fragment remained, the soft trigger
  bought the public compact (P) without asking whether it could bring the
  request below the trigger. The three P in the trace covered 1.4–2.9k tokens of
  public history, cost 32–42k miss-equivalent tokens each (the next request
  misses everything after system and tools), and two were followed by an
  execution compact (E) one request later. #746's precheck exists only for E.
* Premature trigger: the local estimate counts every non-ASCII character as one
  token; DeepSeek V4 measures 0.59–0.61 token per Chinese character. The 96000
  trigger fired at 50–59k real input tokens in 5 of 6 activations
  (estimate / real 1.63–1.91).

Owner decision: P gets the same precheck as E (the #746 task book §9 trade-off
that accepted a P saving little is reversed); the soft trigger compares the
provider's real input of the chain's previous Main request plus the local
estimate of what was added since; no new persistent state, coefficient or
ratio. Hard capacity, manual compact and paid recovery keep their paths.

Failure cases written before the change (expected behaviour after it):

T1 #746 counterexample: public history just under the trigger, small private
   tail, tool rounds cross it. Exactly one P and no E in the round; every later
   Main request of the round and the following turn's first request stay below
   the trigger (no E after the P, no compaction in the following turn).
T2 large private tail, small uncovered public history: the request after P
   would still be above the trigger, so P is skipped and E is bought. The
   round has no P; every compaction is followed by a Main request below the
   trigger (no "P, then E one request later"); the uncovered public events
   stay in every later request exactly once, so the observation watermark
   neither drops nor repeats them (#824), and the following turn still reads
   them. The old code buys P first, the next request is still above the
   trigger, and E follows.
T3 neither precheck passes (the round the normal Main has not observed yet is
   above the trigger by itself): nothing is bought, the round keeps its chain
   and delivers every part. The old code buys a P that cannot bring the
   request below the trigger.
T4 manual ``/ai compact`` with a trigger the automatic precheck would refuse
   (below the fixed prefix itself): the manual P is still bought and its
   checkpoint published.
T5 known hard capacity: the provider's real usage, far below the local
   estimate, does not relax the hard capacity. A request whose estimate is
   above the capacity is still compacted before it is sent.
T6 premature trigger: the provider reports 0.6x the local estimate. While
   the previous Main's real input plus the estimated growth stays below the
   trigger, nothing is bought, although the raw estimate is already above it
   (the old code compacts there). Once that value reaches the trigger, the
   compaction runs. A request on a new chain (first of an activation, after a
   compaction) has no previous usage and uses the local estimate, as T1–T3
   (whose provider reports no usage) show.
T7 paid compact recovery reads the paid receipt and never plans a new
   candidate; the precheck cannot block it. Covered by the existing
   ``test_current_context_compaction.py`` (paid response reused after
   publication failure, unknown dispatch not repeated, ordinary paid response
   recovers without rebuy), ``test_work_current_compact_recovery.py``,
   ``test_work_invalid_compact_receipt.py`` and
   ``test_compact_observation_watermark_e2e.py`` F3/F4, run unchanged.

Main, Work, Social, compaction, the DeepSeek Responses and Chat Completions
adapters, the executor, hot runtime configuration and SQLite are real; only
model replies (and their usage) are scripted at the HTTP boundary. Each trigger
is set through the hot configuration relative to the measured fixed prefix, so
prompt or tool description growth does not move the scenarios. Evidence is
written to ``test-results/compact-trigger-choice-e2e.json``.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
import tests.integration.test_model_invocation_request_kind_e2e as wire_module
from sqlalchemy import select, text
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_model_invocation_request_kind_e2e import Wire, chained, oracle, tool
from tests.support.commands_and_chat_helpers import inbound
from tests.support.event_seed import seed_scoped_event
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.social_identity_cases import social_env

from yuki.conversation.projection_models import PromptProjectionModel
from yuki.domain.conversations import ConversationScope
from yuki.domain.messages import ChatMessage, ChatResponse
from yuki.identity.db_models import CanonicalPersonModel
from yuki.llm.fake import FakeLLMProvider
from yuki.model_runtime.capacity import ModelCapacity, estimate_request_tokens
from yuki.runtime.work_activation import current_work_control

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "compact-trigger-choice-e2e.json"
RESULTS: dict[str, Any] = {}
PUBLIC_CHECKPOINT = "PUBLIC_CHECKPOINT: the earlier shared discussion is summarised."
EXECUTION_CHECKPOINT = "EXECUTION_CHECKPOINT: parts delivered so far."
GOAL = "WORK_GOAL: deliver every part, then wait for review."
KINDS = ["deepseek", "chat"]
ENTRIES = ["ordinary", "work"]


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    patch = subprocess.check_output(["git", "diff", "HEAD", "--", "src", "tests"], cwd=ROOT)
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "suite": "tests/integration/test_compact_trigger_choice_e2e.py",
                "generated_at": datetime.now(UTC).isoformat(),
                "source_revision": subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
                ).strip(),
                "source_patch_sha256": hashlib.sha256(patch).hexdigest(),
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


def _usage_body(original):
    """The scripted reply's usage on the wire, in each dialect's own fields."""

    def build(kind, reply, index=0):
        payload = original(kind, reply, index)
        if reply.prompt_tokens is not None:
            if kind == "chat":
                payload["usage"] = {
                    "prompt_tokens": reply.prompt_tokens,
                    "completion_tokens": 1,
                    "total_tokens": reply.prompt_tokens + 1,
                }
            else:
                payload["usage"] = {"input_tokens": reply.prompt_tokens, "output_tokens": 1}
        return payload

    return build


def _text(request) -> str:
    return "\n".join(
        item.content or ""
        for item in (*request.messages, *request.continuation_items)
        if isinstance(item, ChatMessage)
    )


async def _run(
    database,
    tmp_path,
    monkeypatch,
    *,
    kind,
    entry,
    history,
    sends,
    offset,
    usage_ratio=None,
    capacity_offset=None,
    manual=False,
    private=False,
):
    """Probe turn (measures the fixed prefix), then the round, then one more turn."""
    phase = "probe"
    parts = 0

    def respond(request):
        nonlocal parts
        usage = (
            int(usage_ratio * estimate_request_tokens(request)) if usage_ratio is not None else None
        )
        request_kind = oracle(request)
        if request_kind == "execution_compact":
            return ChatResponse(EXECUTION_CHECKPOINT, 0, prompt_tokens=usage)
        if request_kind == "public_compact":
            return ChatResponse(PUBLIC_CHECKPOINT, 0, prompt_tokens=usage)
        if phase != "round":
            return ChatResponse("NO_REPLY", 0, prompt_tokens=usage)
        if entry == "work":
            control = current_work_control.get()
            if control is None or control.current is None:
                reply = tool("manage_task", {"action": "start", "goal": GOAL}, "accept-work")
                return replace(reply, prompt_tokens=usage)
        if parts < len(sends):
            parts += 1
            # A private round: arguments the tool rejects stay in the private tail
            # only; a send also becomes public history.
            reply = (
                tool("get_tasks", {"note": sends[parts - 1]}, f"part-{parts}")
                if private
                else tool("send", {"text": sends[parts - 1]}, f"part-{parts}")
            )
            return replace(reply, prompt_tokens=usage)
        if entry == "work":
            reply = tool("wait", {"for": [{"seconds": 3600}]}, f"wait-{len(provider.requests)}")
            return replace(reply, prompt_tokens=usage)
        return ChatResponse("NO_REPLY", 0, prompt_tokens=usage)

    if usage_ratio is not None:
        monkeypatch.setattr(wire_module, "body", _usage_body(wire_module.body))
    env = await social_env(database, tmp_path)
    async with database.immediate_session() as writer:
        (await writer.get(CanonicalPersonModel, env.person)).is_superuser = True
    provider = FakeLLMProvider(respond)
    settings = make_settings(
        database.url,
        runtime_work_enabled=entry == "work",
        enabled_groups_csv="20001",
        context_compact_trigger_tokens=10**9,
    )
    harness = build_harness(database, settings, provider)
    bind_main_contract(harness, tmp_path)
    chat = harness.processor._chat
    chat._tools.social_service = env.service
    env.service.runtime_config = chat._runtime_config
    history_ids = []
    for index, content in enumerate(history):
        event = await seed_scoped_event(
            harness.scoped_events,
            scope=ConversationScope.group("80001", "20001"),
            origin_key=f"trigger-choice-history-{index}",
            sender_user_id="10001",
            direction="inbound",
            content=content,
        )
        history_ids.append(event.event.id)
    async with Wire(database, provider, kind) as wire:
        chat.runtime.runner._models = wire.executor
        try:
            await harness.processor.handle(
                chained(env, "PROBE: no reply needed.", "probe"), MemorySender()
            )
            probe = estimate_request_tokens(wire.sent[-1]["request"])
            trigger = probe + offset
            capacity = probe + capacity_offset if capacity_offset is not None else None
            if capacity is not None:
                wire.executor.capacity = lambda _: ModelCapacity(input_tokens=capacity)
            changed = await chat._runtime_config.set_override(
                "context.compact_trigger_tokens",
                trigger,
                scope_type="global",
                scope_id="",
                actor_user_id="operator",
                trigger_message_id="trigger-choice-e2e",
            )
            assert changed.success, changed
            probed = len(wire.sent)
            if manual:
                command = replace(
                    inbound("/ai compact", message_id="manual", user_id="10001", group_id="20001"),
                    bot_user_id="80001",
                    person_id=env.person,
                    space_id=env.space,
                    conversation_id=env.context.conversation_id,
                    presence_id=env.presence,
                )
                result = await harness.processor.handle(command, MemorySender())
                rounded = len(wire.sent)
            else:
                phase = "round"
                result = await harness.processor.handle(chained(env, GOAL, "round"), MemorySender())
                rounded = len(wire.sent)
                phase = "next"
                await harness.processor.handle(
                    chained(env, "Anything else?", "next-turn"), MemorySender()
                )
        finally:
            await wire.writer.close()
            rows = await wire.rows()
    async with database.read_session() as reader:
        checkpoints = list(
            await reader.scalars(select(PromptProjectionModel.selected_summary_text))
        )
        delivered = [
            value.split()[0]
            for value in await reader.scalars(
                text("SELECT content FROM chat_events WHERE direction = 'outbound' ORDER BY id")
            )
            if value.startswith("PART_")
        ]
    facts = []
    for item in wire.sent:
        request = item["request"]
        text_ = _text(request)
        facts.append(
            {
                "kind": oracle(request),
                "estimated_tokens": estimate_request_tokens(request),
                "usage": None,
                "request_chain_id": request.request_chain_id,
                "continuation": request.continuation is not None,
                "history_lines": {
                    event_id: len(re.findall(rf"#{event_id}>", text_)) for event_id in history_ids
                },
                "parts_in_text": len(set(re.findall(r"PART_\d+ ", text_))),
                "text": text_,
            }
        )
    if usage_ratio is not None:
        for fact, item in zip(facts, wire.sent, strict=True):
            fact["usage"] = int(usage_ratio * estimate_request_tokens(item["request"]))
    return {
        "trigger": trigger,
        "capacity": capacity,
        "probe_estimate": probe,
        "probe_turn": facts[:probed],
        "round_turn": facts[probed:rounded],
        "next_turn": facts[rounded:],
        "result": result.reason,
        "delivered": delivered,
        "checkpoints": checkpoints,
        "rows": [row.get("request_kind") for row in rows],
    }


def _kinds(facts):
    return [fact["kind"] for fact in facts]


def _trace(facts):
    """Kind, estimate and part count of each request, for assertion messages."""
    return [
        (fact["kind"], fact["estimated_tokens"], fact["parts_in_text"])
        for key in ("probe_turn", "round_turn", "next_turn")
        for fact in facts[key]
    ], facts["trigger"]


def _summary(facts):
    """Counts and sizes only; the scripted request text stays out of the artifact."""
    return {
        key: [{name: value for name, value in fact.items() if name != "text"} for fact in value]
        if key in {"probe_turn", "round_turn", "next_turn"}
        else value
        for key, value in facts.items()
    }


def _compaction_followed_by_main_below(facts, trigger):
    """Every bought compaction is followed by a Main request below the trigger."""
    round_ = facts["round_turn"]
    for index, fact in enumerate(round_):
        if fact["kind"] != "main":
            assert index + 1 < len(round_), round_
            following = round_[index + 1]
            assert following["kind"] == "main", _kinds(round_)
            assert following["estimated_tokens"] < trigger, (index, following)


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("kind", KINDS)
async def test_public_history_near_trigger_buys_one_public_compact(
    database, tmp_path, monkeypatch, kind, entry
):
    """T1: the #746 counterexample keeps P once and no E."""
    history = [f"HISTORY_{index} earlier discussion; " + "fact; " * 1200 for index in range(8)]
    sends = [f"PART_{index} " + "round detail; " * 300 for index in range(1, 7)]
    facts = await _run(
        database,
        tmp_path,
        monkeypatch,
        kind=kind,
        entry=entry,
        history=history,
        sends=sends,
        offset=6000,
    )
    RESULTS[f"T1-{kind}-{entry}"] = _summary(facts)
    trigger = facts["trigger"]
    round_ = facts["round_turn"]
    kinds = _kinds(round_)
    # Precondition: the round starts below the trigger with the public history.
    assert round_[0]["estimated_tokens"] < trigger, _trace(facts)
    # The crossing request is replaced by the compaction, so it is not on the wire.
    assert kinds.count("public_compact") == 1, _trace(facts)
    assert kinds.count("execution_compact") == 0, kinds
    compact = kinds.index("public_compact")
    assert all(fact["estimated_tokens"] < trigger for fact in round_[compact + 1 :])
    _compaction_followed_by_main_below(facts, trigger)
    assert _kinds(facts["next_turn"]) == ["main"]
    assert facts["next_turn"][0]["estimated_tokens"] < trigger
    assert facts["checkpoints"] == [PUBLIC_CHECKPOINT]
    assert facts["delivered"] == [part.split()[0] for part in sends]
    assert facts["rows"] == _kinds(facts["probe_turn"] + round_ + facts["next_turn"])


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("kind", KINDS)
async def test_large_private_tail_skips_public_compact_for_execution_compact(
    database, tmp_path, monkeypatch, kind, entry
):
    """T2: P cannot reach below the trigger, E can: E only, never P then E."""
    history = ["HISTORY_0 a short earlier remark."]
    sends = [f"PART_{index} " + "long private detail; " * 1500 for index in range(1, 7)]
    facts = await _run(
        database,
        tmp_path,
        monkeypatch,
        kind=kind,
        entry=entry,
        history=history,
        sends=sends,
        offset=25000,
        private=True,
    )
    RESULTS[f"T2-{kind}-{entry}"] = _summary(facts)
    trigger = facts["trigger"]
    round_ = facts["round_turn"]
    kinds = _kinds(round_)
    assert kinds.count("public_compact") == 0, _trace(facts)
    assert kinds.count("execution_compact") >= 1, _trace(facts)
    _compaction_followed_by_main_below(facts, trigger)
    # #824: the uncovered public event stays in view exactly once, never dropped
    # or repeated by a later observation boundary, and in the following turn.
    for fact in round_[1:] + facts["next_turn"]:
        if fact["kind"] == "main":
            assert list(fact["history_lines"].values()) == [1], fact["history_lines"]
    assert PUBLIC_CHECKPOINT not in facts["checkpoints"], facts["checkpoints"]
    # Private rounds are never sent to the group.
    assert facts["delivered"] == []
    assert facts["rows"] == _kinds(facts["probe_turn"] + round_ + facts["next_turn"])


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("kind", KINDS)
async def test_no_compaction_when_neither_can_reach_below_trigger(
    database, tmp_path, monkeypatch, kind, entry
):
    """T3: the unobserved round alone is above the trigger: nothing is bought."""
    history = ["HISTORY_0 a short earlier remark."]
    sends = ["PART_1 " + "one very large private detail; " * 4000]
    facts = await _run(
        database,
        tmp_path,
        monkeypatch,
        kind=kind,
        entry=entry,
        history=history,
        sends=sends,
        offset=20000,
        private=True,
    )
    RESULTS[f"T3-{kind}-{entry}"] = _summary(facts)
    trigger = facts["trigger"]
    round_ = facts["round_turn"]
    assert any(fact["estimated_tokens"] >= trigger for fact in round_ if fact["kind"] == "main"), (
        _trace(facts)
    )
    assert _kinds(round_) == ["main"] * len(round_), _trace(facts)
    first_chain = round_[1 if entry == "work" else 0]["request_chain_id"]
    assert {fact["request_chain_id"] for fact in round_[1 if entry == "work" else 0 :]} == {
        first_chain
    }
    assert facts["delivered"] == []


@pytest.mark.parametrize("kind", KINDS)
async def test_manual_compact_ignores_the_automatic_precheck(database, tmp_path, monkeypatch, kind):
    """T4: a trigger below the fixed prefix refuses every automatic P; manual still buys."""
    history = [f"HISTORY_{index} shared earlier discussion." for index in range(3)]
    facts = await _run(
        database,
        tmp_path,
        monkeypatch,
        kind=kind,
        entry="ordinary",
        history=history,
        sends=[],
        offset=-(10**4),
        manual=True,
    )
    RESULTS[f"T4-{kind}"] = _summary(facts)
    assert facts["result"] == "command_compact"
    assert _kinds(facts["round_turn"]) == ["public_compact"]
    assert facts["checkpoints"] == [PUBLIC_CHECKPOINT]


@pytest.mark.parametrize("kind", KINDS)
async def test_real_usage_does_not_relax_hard_capacity(database, tmp_path, monkeypatch, kind):
    """T5: estimate above the hard capacity is compacted although real usage is lower."""
    history = [f"HISTORY_{index} earlier discussion; " + "fact; " * 1200 for index in range(8)]
    sends = [f"PART_{index} " + "round detail; " * 600 for index in range(1, 5)]
    facts = await _run(
        database,
        tmp_path,
        monkeypatch,
        kind=kind,
        entry="ordinary",
        history=history,
        sends=sends,
        offset=10**8,
        usage_ratio=0.5,
        capacity_offset=4000,
    )
    RESULTS[f"T5-{kind}"] = _summary(facts)
    capacity = facts["capacity"]
    round_ = facts["round_turn"]
    kinds = _kinds(round_)
    compact = next(index for index, kind_ in enumerate(kinds) if kind_ != "main")
    mains = [fact for fact in round_ if fact["kind"] == "main"]
    # Every request sent fits the known capacity by the local estimate.
    assert all(fact["estimated_tokens"] <= capacity for fact in mains), mains
    # The provider's real input plus the largest round's growth would have fit.
    growth = max(
        later["estimated_tokens"] - earlier["estimated_tokens"]
        for earlier, later in pairwise(mains)
        if earlier["request_chain_id"] == later["request_chain_id"]
    )
    assert round_[compact - 1]["usage"] + growth < capacity, (round_[compact - 1], growth)
    assert facts["delivered"] == [part.split()[0] for part in sends]


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("kind", KINDS)
async def test_trigger_uses_previous_real_usage_on_the_same_chain(
    database, tmp_path, monkeypatch, kind, entry
):
    """T6: no compaction while previous real usage plus growth stays below."""
    history = ["HISTORY_0 先前的一句简短讨论。"]
    sends = [f"PART_{index} " + "中文工作细节记录，" * 200 for index in range(1, 11)]
    facts = await _run(
        database,
        tmp_path,
        monkeypatch,
        kind=kind,
        entry=entry,
        history=history,
        sends=sends,
        offset=12000,
        usage_ratio=0.6,
        private=True,
    )
    RESULTS[f"T6-{kind}-{entry}"] = _summary(facts)
    trigger = facts["trigger"]
    round_ = facts["round_turn"]
    # The value the soft trigger reads for each Main request that was sent.
    measured = {}
    previous = None
    for index, fact in enumerate(round_):
        if fact["kind"] != "main":
            continue
        measured[index] = (
            previous["usage"] + fact["estimated_tokens"] - previous["estimated_tokens"]
            if previous is not None and previous["request_chain_id"] == fact["request_chain_id"]
            else fact["estimated_tokens"]
        )
        previous = fact
    compactions = [index for index, fact in enumerate(round_) if fact["kind"] != "main"]
    assert compactions, (_trace(facts), measured)
    first = compactions[0]
    # Precondition: the raw estimate crossed several requests before the compaction
    # (the old code compacts at the first of them).
    raw = [index for index in measured if round_[index]["estimated_tokens"] >= trigger]
    assert raw and raw[0] < first - 1, (_trace(facts), measured)
    # Every request sent before the compaction read below the trigger by real usage.
    assert all(value < trigger for index, value in measured.items() if index < first), measured
    # The request the compaction replaced read at or above it: its previous
    # request's real input plus the round it added.
    last = round_[first - 1]
    growth = max(
        round_[index]["estimated_tokens"] - round_[index - 1]["estimated_tokens"]
        for index in measured
        if index < first and index - 1 in measured
    )
    assert last["usage"] + growth >= trigger, (last, growth, trigger)
    _compaction_followed_by_main_below(facts, trigger)
    assert facts["delivered"] == []
