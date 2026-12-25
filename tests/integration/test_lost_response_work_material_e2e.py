"""E2E: a Work whose paid response was lost keeps its private compact checkpoint (#772).

``main-agent-runtime.md``: the latest private compact checkpoint stays with the
original Work and enters a new chain with the Work material. A request that was
dispatched but whose response never persisted (journal ``dispatched``: the process was
killed mid-request) is never bought again. With a pending business input
the Work continues on a new chain (``lost_response``); that chain dropped
``progress.task_material``, so the execution checkpoint the Work had paid for was
gone and the model saw only the goal, the inputs and the receipts.

Failure cases written before the change:

L1 the first Main request on the recovered chain has no execution checkpoint in
   its ``work_current_material`` (``task_material`` is ``{}``), or the journal
   saved after recovery no longer holds it, so the next wake loses it again;
L2 recovery revives or re-buys the lost request: a recovered request reuses the
   lost request's chain, carries a provider continuation or a private tool round,
   or ``model_requests`` differs from the Work requests actually sent;
L3 the pending business input is missing from the recovered request, appears in
   it more than once, or stays unconsumed;
L4 the chain change is not recorded: ``chain_links`` has no ``lost_response`` link
   from the lost chain to the recovered one;
L5 a conversation revision that leaves the lost request's read set intact (an
   unrelated source change) turns the dispatched record into an exact resume
   that re-buys it, or drops the checkpoint;
L6 the checkpoint survives a real source invalidation: when an event the lost
   request read was edited, the Work material must not cross into the new chain,
   the same as for a paired Work whose source guard fails;
L7 without a pending business input the dispatched record buys anything, or the
   Work ends other than ``failed`` with ``work_response_not_persisted``;
L8 the bounded public search observations the Work recorded before the loss are
   dropped instead of entering the new chain the way a contract change presents
   them (and, as for the checkpoint, they must not cross an invalidated source).
L9 a private checkpoint is dated at response or recovery time, or its original
   input preparation time is lost or changed on another chain.
L10 an old compact with no input time borrows another checkpoint's date or
    the recovery time, or a revoked source leaks the checkpoint's date.

L11 the business input already sent on the lost dispatch is left staged at process
    death. On its own or with an unrelated completion notice, it authorizes a new
    request or keeps immediate requeueing the failed Work.
L12 a genuine later business instruction is ignored, or the dispatched input appears
    twice (as the Work's material and as newly pending mail) on its fresh chain.

L13 an older journal without input IDs lets staged mail buy the lost response or
    incorrectly marks it consumed without evidence. A second interruption after
    staging a later instruction but before its dispatch must still preserve that one.

L14 a hard stop leaves a running orphan. Resolving its interruption without reading
    dispatch evidence cancels the original input rather than retaining it as material.

L16 a graceful shutdown (``shutdown*``) that Yuki performs herself is treated like a kill:
    the Work fails or loses its chain instead of asking again from the same boundary, the
    checkpoint, the search observation or a staged or later instruction is lost or doubled.

L15 a missing protocol metadata file after dispatch leaves staged mail requeueing
    the same unreadable journal indefinitely. Do not consume unverified input.

Main, Work, Social, compaction, WorkScheduler, the Responses adapter, executor,
diagnostic writer and SQLite are real; only model replies are scripted at the HTTP
boundary. No paid call. Sequence: a user turn accepts a Work that delivers a long
part, runs one private execution compact and waits 1 h (the R2 shape of
``test_execution_compact_retrigger_e2e``); the wait is delivered and WorkScheduler
starts the wake; its Main request reaches the provider and the process is killed before
the response is persisted; the journal stays ``dispatched`` and the Work ``running``. A
new WorkScheduler then recovers the Work. ``shutdown*`` cancels the activation instead.

Artifact: ``test-results/lost-response-work-material-e2e.json`` (per scenario:
requests with phase, kind, chain order, continuation, carried task material and
input mentions; Work state and meters; journal phases; ``chain_links``; source
commit and patch digest). It is written even when an assertion fails.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import time
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_model_invocation_request_kind_e2e import Wire, chained, oracle, tool
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.social_identity_cases import social_env
from tests.unit.test_history_dispatch_ownership import retry_due_now
from tests.unit.test_work_owner_recovery import original_scheduler

from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.domain.messages import ChatMessage, ChatResponse, ResponseCitation
from yuki.llm.fake import FakeLLMProvider
from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_journal import WorkJournal
from yuki.runtime.work_recovery_schema import recovery
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, journal, work
from yuki.runtime.work_session import WorkSession
from yuki.runtime.work_wait import WorkWaitRepository

TRIGGER = 30000
# About 33k estimated tokens: one such part alone exceeds the trigger.
LARGE = "long part; " * 9000
SENDS = ["PART_1 " + LARGE, "PART_2 short", "PART_3 short", "PART_4 short"]
GOAL = "WORK_GOAL: deliver every part, then wait for review."
CHECKPOINT = "EXECUTION_CHECKPOINT: the parts delivered so far are recorded."
STAGED_INPUT = "ALREADY_DISPATCHED: keep the old heading."
LATE_INPUT = "LATE_BUSINESS_INPUT: also add a closing note."
SOURCE = "https://example.org/part-source"
ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "lost-response-work-material-e2e.json"
RESULTS: dict[str, Any] = {}
SCENARIOS = [
    "input",
    "input_unrelated_revision",
    "input_edited_source",
    "no_input",
    "legacy",
    "staged",
    "staged_notice",
    "staged_new",
    "staged_orphan",
    "staged_unknown",
    "staged_missing",
    "staged_late_before_dispatch",
    "shutdown",
    "shutdown_staged",
    "shutdown_input",
]


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "test": "tests/integration/test_lost_response_work_material_e2e.py",
                "issue": "#772",
                "source_revision": subprocess.check_output(
                    ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
                ).strip(),
                "source_patch_sha256": hashlib.sha256(
                    subprocess.check_output(["git", "diff", "HEAD", "--", "src"], cwd=ROOT)
                ).hexdigest(),
                "trigger_tokens": TRIGGER,
                "scenarios": RESULTS,
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


def _inputs(request) -> list[ChatMessage]:
    return [
        item
        for item in (*request.messages, *request.continuation_items)
        if isinstance(item, ChatMessage)
    ]


def _material(request) -> dict[str, Any] | None:
    """The wake material; on a rebased wake its checkpoint block is folded back in."""
    blocks = {}
    for message in _inputs(request):
        content = (message.content or "").strip()
        if content.startswith('{"kind"'):
            value = json.loads(content)
            if value["kind"] in {"work_current_material", "work_checkpoint"}:
                assert value["kind"] not in blocks, value["kind"]
                blocks[value["kind"]] = value
    if "work_current_material" not in blocks:
        return None
    material = blocks["work_current_material"]
    if "work_checkpoint" in blocks:
        material["task_material"] = blocks["work_checkpoint"]["task_material"]
    return material


async def _journal(database) -> tuple[str, dict[str, Any]]:
    async with database.read_session() as reader:
        row = (await reader.execute(select(journal))).mappings().one()
    payload = await WorkJournal(WorkRepository(database)).objects.hydrate(
        json.loads(row["payload_json"])
    )
    return row["phase"], payload["metadata"].get("progress", {})


async def _run(database, tmp_path, scenario: str) -> dict[str, Any]:
    state = {"phase": "turn", "parts": 0}
    phases: list[str] = []
    compact_received = []

    def respond(request):
        phases.append(state["phase"])
        kind = oracle(request)
        if kind == "execution_compact":
            compact_received.append(time.time())
            return ChatResponse(CHECKPOINT, 0)
        if kind == "public_compact":
            return ChatResponse("PUBLIC_CHECKPOINT: earlier parts delivered.", 0)
        if state["phase"] == "turn":
            control = current_work_control.get()
            if control is None or control.current is None:
                return tool("manage_task", {"action": "start", "goal": GOAL}, "accept-work")
            if state["parts"] < len(SENDS):
                state["parts"] += 1
                return tool("send", {"text": SENDS[state["parts"] - 1]}, f"part-{state['parts']}")
        if state["phase"] == "wake":
            # The paid answer that never becomes durable.
            return tool("send", {"text": "LOST_REPLY never persisted"}, "lost-send")
        wait = tool("wait", {"for": [{"seconds": 3600}]}, f"{state['phase']}-wait")
        if state["phase"] == "turn":
            # A public source cited before the wait: a portable search observation.
            return replace(
                wait, content="Parts are out.", citations=(ResponseCitation(SOURCE, "Part source"),)
            )
        return wait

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
    facts: dict[str, Any] = {}
    async with Wire(database, provider, "responses") as wire:
        chat.runtime.runner._models = wire.executor
        complete = provider.complete
        lost = asyncio.Event()
        never = asyncio.Event()

        async def complete_then_die(request):
            response = await complete(request)
            if state["phase"] == "wake" and oracle(request) == "main" and not lost.is_set():
                # The response arrived; the process stops before it is persisted.
                lost.set()
                await never.wait()
            return response

        provider.complete = complete_then_die
        try:
            started_at = time.time()
            await harness.processor.handle(chained(env, GOAL, "long-round"), MemorySender())
            async with database.read_session() as reader:
                original = dict((await reader.execute(select(work))).mappings().one())
            turn_progress = (await _journal(database))[1]
            facts["after_turn"] = {
                "state": original["state"],
                "task_material": turn_progress.get("task_material"),
                "portable_search": turn_progress.get("portable_search"),
            }
            assert original["state"] == "waiting_external", original
            material = turn_progress["task_material"]
            assert material["execution_checkpoint"] == CHECKPOINT
            stamp = material.get("execution_checkpoint_input_prepared_at")
            if stamp is not None:
                prepared = datetime.fromisoformat(stamp)
                facts["after_turn"]["dated_before_response"] = (
                    prepared.utcoffset() == timedelta(hours=8)
                    and started_at <= prepared.timestamp() <= compact_received[-1]
                )
            assert [item["url"] for item in turn_progress["portable_search"]] == [SOURCE]

            state["phase"] = "wake"
            assert await WorkWaitRepository(repository).deliver_due(now=time.time() + 3660) == 1
            if "staged" in scenario:
                old_id = await repository.enqueue(
                    original["conversation_id"],
                    original["generation"],
                    "business-before-dispatch",
                    kind="message",
                    work_id=original["id"],
                    payload={"text": STAGED_INPUT},
                )
            started = await original_scheduler(repository, env, harness, chat).dispatch_once()
            waiter = asyncio.create_task(lost.wait())
            done, _ = await asyncio.wait(
                {waiter, *started}, timeout=60, return_when="FIRST_COMPLETED"
            )
            assert waiter in done, [task for task in started if task.done()]
            if "staged" in scenario:
                async with database.read_session() as reader:
                    assert (
                        await reader.scalar(select(inputs.c.state).where(inputs.c.id == old_id))
                        == "staged"
                    )
            if scenario == "staged_notice":
                await repository.enqueue(
                    original["conversation_id"],
                    original["generation"],
                    "late-completion",
                    kind="completion",
                    work_id=original["id"],
                    payload={"text": "notice only"},
                )
            if scenario not in {
                "no_input",
                "staged",
                "staged_notice",
                "staged_unknown",
                "staged_missing",
                "staged_orphan",
                "shutdown",
                "shutdown_staged",
            }:
                # The user writes again while the paid request is in flight.
                input_id = await repository.enqueue(
                    original["conversation_id"],
                    original["generation"],
                    "late-business-input",
                    kind="message",
                    work_id=original["id"],
                    ready=False,
                )
                assert await repository.prepare_input(input_id, {"text": LATE_INPUT})
            # Shutdown cancels the activation mid-request; nothing persists the answer.
            for task in started:
                task.cancel()
            await asyncio.gather(*started, return_exceptions=True)
            if not scenario.startswith("shutdown"):
                # A killed process cannot publish that graceful cancellation: put back
                # what it leaves, the running owner and its dispatched record.
                async with database.immediate_session() as writer:
                    await writer.execute(
                        update(work)
                        .where(work.c.id == original["id"])
                        .values(state="running", reason=None)
                    )
                    await writer.execute(update(journal).values(phase="dispatched"))
            lost_chain = wire.sent[-1]["request"].request_chain_id
            shutdown_phase, shutdown_progress = await _journal(database)
            facts["after_shutdown"] = {
                "journal_phase": shutdown_phase,
                "task_material": shutdown_progress.get("task_material"),
                "work": {
                    key: (await repository.get(original["id"]))[key] for key in ("state", "reason")
                },
            }
            assert shutdown_phase == ("paired" if scenario.startswith("shutdown") else "dispatched")

            await database.engine.dispose()  # restart: no pooled state survives
            if scenario == "staged_late_before_dispatch":
                # A second activation stages the new instruction, then stops before
                # its own dispatch. The persisted request still names only old_id.
                lease = await repository.acquire(
                    original["conversation_id"], original["generation"]
                )
                await repository.stage(lease, [input_id], "stopped-before-dispatch")
                await repository.release(lease)
            if scenario == "input_unrelated_revision":
                # The conversation revision advances without touching the read set.
                async with database.immediate_session() as writer:
                    await writer.execute(
                        update(CanonicalConversationModel)
                        .where(CanonicalConversationModel.id == original["conversation_id"])
                        .values(
                            prompt_source_revision=CanonicalConversationModel.prompt_source_revision
                            + 1
                        )
                    )
            if scenario == "input_edited_source":
                # The original request event the lost request read is edited.
                trigger = json.loads(original["source_json"])["trigger_event_id"]
                async with database.immediate_session() as writer:
                    await writer.execute(
                        update(ChatEventModel)
                        .where(ChatEventModel.id == trigger)
                        .values(content="WORK_GOAL edited after the lost request")
                    )
            async with database.read_session() as reader:
                facts["source_revision"] = {
                    "dispatched": await reader.scalar(select(journal.c.source_revision)),
                    "recovery": await reader.scalar(
                        select(CanonicalConversationModel.prompt_source_revision).where(
                            CanonicalConversationModel.id == original["conversation_id"]
                        )
                    ),
                }
            await retry_due_now(database)
            state["phase"] = "recovered"
            sent_before = len(wire.sent)
            scheduler = original_scheduler(repository, env, harness, chat)
            if scenario == "staged_missing":
                async with database.read_session() as reader:
                    payload = json.loads(await reader.scalar(select(journal.c.payload_json)))
                metadata = WorkJournal(repository).objects._path(payload["metadata_ref"])
                missing = metadata.rename(tmp_path / "unavailable-metadata")
                try:
                    for _ in range(2):
                        await scheduler.drain_once()
                finally:
                    missing.rename(metadata)
            else:
                for _ in range(2):
                    await scheduler.drain_once()
        finally:
            await wire.writer.close()
    final = await repository.get(original["id"])
    async with database.read_session() as reader:
        failure = await reader.scalar(
            select(recovery.c.failure_json).where(recovery.c.work_id == original["id"])
        )
        input_states = list(await reader.scalars(select(inputs.c.state).order_by(inputs.c.id)))
    final_phase, final_progress = await _journal(database)
    chain_order: dict[str, int] = {}
    requests = []
    for index, item in enumerate(wire.sent):
        request = item["request"]
        material = _material(request)
        texts = json.dumps([message.content for message in _inputs(request)], ensure_ascii=False)
        requests.append(
            {
                "phase": phases[index],
                "kind": oracle(request),
                "chain": chain_order.setdefault(request.request_chain_id, len(chain_order)),
                "continuation": request.continuation is not None,
                "tool_call_messages": sum(bool(m.tool_calls) for m in _inputs(request)),
                "task_material": material["task_material"] if material else None,
                "late_input_mentions": texts.count("LATE_BUSINESS_INPUT"),
                "old_input_mentions": texts.count("ALREADY_DISPATCHED"),
                "lost_reply_mentions": texts.count("LOST_REPLY"),
                "search_observations": sum(
                    "[跨模型搜索观察" in (message.content or "") and SOURCE in message.content
                    for message in _inputs(request)
                ),
            }
        )
    facts.update(
        {
            "requests": requests,
            "recovered_from": sent_before,
            "lost_chain": chain_order[lost_chain],
            "final": {
                "state": final["state"],
                "reason": final["reason"],
                "model_requests": final["model_requests"],
                "failure_code": json.loads(failure).get("code") if failure else None,
                "journal_phase": final_phase,
                "task_material": final_progress.get("task_material"),
                "portable_search": [
                    item["url"] for item in final_progress.get("portable_search", [])
                ],
                "chain_links": [
                    {
                        "from": chain_order.get(link["from"], "other"),
                        "to": chain_order.get(link["to"], "other"),
                        "reason": link["reason"],
                    }
                    for link in final_progress.get("chain_links", [])
                ],
            },
            "input_states": input_states,
        }
    )
    return facts


@pytest.mark.parametrize("scenario", SCENARIOS)
async def test_lost_response_recovery_keeps_the_work_checkpoint(
    database, tmp_path, scenario, monkeypatch
):
    if scenario == "legacy":
        prepare = WorkSession.prepare_context_compaction

        async def legacy_prepare(self, *args, **kwargs):
            await prepare(self, *args, **kwargs)
            self.progress["context_compaction"].pop("input_prepared_at", None)

        monkeypatch.setattr(WorkSession, "prepare_context_compaction", legacy_prepare)
    if scenario == "staged_unknown":
        save = WorkJournal.save

        async def legacy_save(self, *args, **kwargs):
            if kwargs.get("phase") == "dispatched":
                kwargs["metadata"].pop("input_ids")
            await save(self, *args, **kwargs)

        monkeypatch.setattr(WorkJournal, "save", legacy_save)
    facts = await _run(database, tmp_path, scenario)
    RESULTS[scenario] = facts
    requests = facts["requests"]
    recovered = requests[facts["recovered_from"] :]
    final = facts["final"]
    # Precondition: the wake's Main request was the lost one, on its own chain.
    lost = [r for r in requests if r["phase"] == "wake" and r["kind"] == "main"]
    assert len(lost) == 1 and lost[0]["chain"] == facts["lost_chain"], requests
    original = facts["after_turn"]["task_material"]
    if scenario == "legacy":
        assert original == {"execution_checkpoint": CHECKPOINT}
    else:
        assert facts["after_turn"].get("dated_before_response"), facts["after_turn"]
    assert lost[0]["task_material"] == facts["after_shutdown"]["task_material"] == original
    # L2: meters equal the requests actually sent (the lost one counts once).
    assert final["model_requests"] == len(requests), (final, len(requests))

    if "staged" in scenario:
        assert lost[0]["old_input_mentions"] == 1, lost
    if scenario in {
        "no_input",
        "staged",
        "staged_notice",
        "staged_unknown",
        "staged_orphan",
        "staged_missing",
    }:
        # L7: nothing is bought; the original record stays the evidence.
        assert recovered == [], recovered
        assert final["state"] == "failed", final
        expected = (
            "work_journal_corrupt"
            if scenario == "staged_missing"
            else "work_response_not_persisted"
        )
        assert final["reason"] == final["failure_code"] == expected
        assert final["journal_phase"] == "dispatched", final
        if scenario in {"staged_unknown", "staged_missing"}:
            # Normal failed-Work cleanup withdraws unproven mail. Do not
            # manufacture a consumption receipt from the mere staged state.
            assert set(facts["input_states"]) == {"cancelled"}
        elif scenario.startswith("staged"):
            assert facts["input_states"][:2] == ["consumed", "consumed"]
        return

    mains = [r for r in recovered if r["kind"] == "main"]
    assert mains, recovered
    first = mains[0]
    # L2: a new chain without continuation, private rounds or the lost answer.
    assert first["chain"] > facts["lost_chain"], (first, facts["lost_chain"])
    assert not first["continuation"] and first["tool_call_messages"] == 0, first
    assert all(r["lost_reply_mentions"] == 0 for r in recovered), recovered
    assert final["state"] == "waiting_external", final
    # L3/L16: the late input is presented exactly once and consumed.
    late = scenario not in {"shutdown", "shutdown_staged"}
    assert first["late_input_mentions"] == int(late), first
    if scenario in {"staged_new", "staged_late_before_dispatch", "shutdown_staged"}:
        assert first["old_input_mentions"] == 1, first
        assert set(facts["input_states"]) == {"consumed"}
    assert all(r["late_input_mentions"] <= 1 for r in recovered), recovered
    assert facts["input_states"][-1] == "consumed", facts["input_states"]
    if scenario.startswith("shutdown"):
        # L16: the same Work asks once more from its own boundary.
        assert len(lost) + len(mains) == 2 and final["failure_code"] is None, (mains, final)

    # The recovered activation opens one chain after the lost one (a public
    # compact of the new composition, when taken, links onward from it).
    opened = {"from": facts["lost_chain"], "to": recovered[0]["chain"]}
    if scenario == "input_edited_source":
        # L6/L8: the invalidated read set keeps the Work material out of the new chain.
        assert first["task_material"] == {}, first
        assert not final["task_material"], final
        assert all(r["search_observations"] == 0 for r in recovered), recovered
        assert final["portable_search"] == [], final
        assert final["chain_links"][0] == {**opened, "reason": "source_changed"}, final
        return

    # L1/L5: the Work's own checkpoint enters the new chain and stays in its journal.
    assert first["task_material"] == original, first
    assert final["task_material"] == original, final
    # L8: the search observation is presented once on the new chain and kept. An ordinary
    # resume (L16) shows what the cut request showed; the journal keeps the observation.
    shown = lost[0]["search_observations"] if scenario.startswith("shutdown") else 1
    assert first["search_observations"] == shown, first
    assert final["portable_search"] == [SOURCE], final
    # L4: the chain change is recorded from the lost chain to the recovered one.
    reason = "business_resume" if scenario.startswith("shutdown") else "lost_response"
    link = final["chain_links"][-1 if scenario.startswith("shutdown") else 0]
    assert link == {**opened, "reason": reason}, final
