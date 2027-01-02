"""Failed Work recovery through Processor, the scheduler, SQLite, ModelRouter and Social.

Failure cases before implementation:
* An old activation with one staged instruction is scheduled twice after refusal.
* Hot apply silently changes a sleeping root, or explicit migration changes only the
  foreground chat, buys a settled action twice, loses the result or resets its budget.
* A previous message forwarded again reports queued after the receiver failed.
* An unrelated actor can use a stale event to learn a Work's state, or a changed
  route bypasses the authority required to resume the target.
* A pause, unpaired response or unrecorded dispatch is transferred as fresh input.
* A new arrival during refusal is consumed with the old batch and never wakes it.
* An old receipt is confused with permission to recreate a deleted deliverable.

Run this module with pytest. Evidence under test-results/failed-work-route/.
"""

import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import update
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration import test_model_fallback_chain_e2e as models
from tests.integration.test_work_explicit_handoff_e2e import batch, handoff, task
from tests.integration.test_work_explicit_handoff_e2e import lab as shared_lab
from tests.unit.test_work_owner_recovery import original_scheduler

from yuki.llm.base import LLMError
from yuki.model_runtime.pool import ModelClientPool
from yuki.runtime.protocol_store import ProtocolStore
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, journal, work

lab = shared_lab


@pytest.fixture
def evidence(request):
    facts = {}
    yield facts
    directory = Path("test-results/failed-work-route")
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"{request.node.name}.json").write_text(
        json.dumps(facts, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
    )


async def root(lab):
    (row,) = await scene._rows(lab.db, work, work.c.parent_work_id.is_(None))
    return row


async def outage(lab):
    first = models._profile("retained", "https://old.invalid")
    live = models._profile("active", "https://new.invalid", protocol="responses")
    providers = {"retained": lab.provider, "active": lab.provider}
    executor = models._executor(lab.db, first, injected=providers)
    lab.runner._models = executor

    def rejected(_):
        raise LLMError("provider refused the request", diagnostics={"http_status": 402})

    lab.script.extend(
        [
            task("start", "open", goal="verify the deliverable"),
            scene._call("send", {"text": "initial receipt"}, "once"),
            rejected,
        ]
    )
    await lab.handle(scene._private(lab.env, "Prepare the package", "open"))
    before = await root(lab)
    assert before["state"] == "failed"
    catalog = models._catalog(live)
    catalog = catalog.model_copy(update={"profiles": {first.id: first, live.id: live}})
    executor.apply_catalog(catalog, ModelClientPool(injected_profiles=providers))
    lab.evidence["before"] = [before["id"], before["state"], before["model_requests"]]
    return before["id"], rejected


async def drain(lab):
    scheduler = original_scheduler(
        WorkRepository(lab.db), lab.env, lab.harness, lab.harness.processor._chat
    )
    await scheduler.drain_once()
    await scheduler.drain_once()
    row = await root(lab)
    lab.evidence.update(
        models=[
            (r.model, who)
            for r, who in zip(lab.provider.entered, lab.provider.ownership, strict=True)
        ],
        work=[row["id"], row["state"], row["reason"], row["model_requests"]],
        sends=scene._private_sends(lab.env),
        inputs=[
            (r["id"], r["kind"], r["event_id"], r["state"])
            for r in await scene._rows(lab.db, inputs)
        ],
    )
    return row


async def test_staged_is_not_fresh_input(lab):
    target, refusal = await outage(lab)
    lab.script.extend([lambda _: handoff(target), refusal, refusal])
    await lab.handle(scene._private(lab.env, "continue the same work", "transfer"))
    offset = len(lab.provider.entered)
    after = await drain(lab)
    assert after["state"] == "failed"
    assert [r.model for r in lab.provider.entered[offset:]] == ["model-retained"]
    (entry,) = await scene._rows(
        lab.db, inputs, inputs.c.event_id == await scene._event_id(lab.db, "transfer")
    )
    assert entry["state"] == "consumed"
    assert len(scene._private_sends(lab.env)) == 1


@pytest.mark.parametrize("with_event", [True, False])
async def test_explicit_current_chain(lab, with_event):
    target, _ = await outage(lab)

    def use_current(_):
        if with_event:
            return handoff(target, model_route="current")
        return task("resume", "transfer", id=target, model_route="current")

    lab.script.extend(
        [
            use_current,
            batch(scene._call("send", {"text": "finished"}, "final"), task("finish", "end")),
        ]
    )
    await lab.handle(scene._private(lab.env, "use the active connection", "migrate"))
    after = await drain(lab)
    assert lab.results["transfer"].get("model_route") == "current", lab.results
    assert (after["id"], after["state"]) == (target, "completed")
    assert lab.provider.entered[-1].model == "model-active"
    assert "initial receipt" in scene._plain(lab.provider.entered[-1])
    assert len(scene._private_sends(lab.env)) == 2
    (budget,) = await scene._rows(lab.db, budgets)
    assert (
        budget["models"] == after["model_requests"] and budget["models"] > lab.evidence["before"][2]
    )


async def test_already_transferred_receipt(lab):
    target, refusal = await outage(lab)
    lab.script.extend([lambda _: handoff(target), refusal, refusal])
    await lab.handle(scene._private(lab.env, "continue", "transfer"))
    await drain(lab)
    event = await scene._event_id(lab.db, "transfer")
    lab.script[:] = [task("resume", "again", id=target, event_id=event), ""]
    await lab.handle(scene._private(lab.env, "what happened?", "followup"))
    outcome = lab.results["again"]
    assert outcome.get("status") == "already_transferred" and outcome["work_state"] == "failed", (
        outcome
    )
    assert outcome["reason"] == "LLMError"
    assert len(await scene._rows(lab.db, inputs, inputs.c.event_id == event)) == 1
    assert (await root(lab))["state"] == "failed"


@pytest.mark.parametrize("phase", ["response", "dispatched", "pause"])
async def test_unsettled_model_cannot_be_migrated(lab, phase):
    target, _ = await outage(lab)
    if phase == "pause":
        (snapshot,) = await scene._rows(lab.db, journal)
        manifest = json.loads(snapshot["payload_json"])
        objects = ProtocolStore(lab.db)
        metadata = await objects.get(manifest["metadata_ref"])
        metadata["progress"]["provider_pause_replay"] = True
        manifest["metadata_ref"] = await objects.put(metadata)
        change = {"payload_json": json.dumps(manifest)}
    else:
        change = {"phase": phase}
    async with lab.db.immediate_session() as writer:
        await writer.execute(update(journal).where(journal.c.work_id == target).values(**change))
    lab.script.extend([lambda _: handoff(target, model_route="current"), ""])
    await lab.handle(scene._private(lab.env, "switch while unpaired", "blocked"))
    assert lab.results["transfer"].get("error") == "work_route_requires_paired_failure", lab.results
    assert (await root(lab))["state"] == "failed"
    assert not await scene._rows(
        lab.db, inputs, inputs.c.event_id == await scene._event_id(lab.db, "blocked")
    )


async def test_later_input_keeps_its_wake(lab):
    target, refusal = await outage(lab)
    lab.script.extend([lambda _: handoff(target), refusal, task("finish", "finish")])
    await lab.handle(scene._private(lab.env, "continue", "first"))
    owner = await root(lab)
    n = len(lab.provider.entered) + 1
    lab.provider.arrived[n] = asyncio.Event()
    lab.provider.release[n] = asyncio.Event()
    running = asyncio.create_task(drain(lab))
    try:
        await lab.provider.wait(n)
        await WorkRepository(lab.db).enqueue(
            owner["conversation_id"],
            owner["generation"],
            "later",
            kind="message",
            work_id=target,
            payload={"text": "new requirement"},
        )
    finally:
        lab.provider.release[n].set()
        after = await running
    assert after["state"] == "completed"
    assert "new requirement" in scene._plain(lab.provider.entered[-1])
    assert len(scene._private_sends(lab.env)) == 1


async def test_failed_work_visible_before_choosing_route(lab):
    """The next turn must not infer progress from successful handoff or old tool steps."""
    target, _ = await outage(lab)
    lab.script.extend([scene._call("get_tasks", {"id": target}, "detail"), ""])
    await lab.handle(scene._private(lab.env, "Where did the run stop?", "status"))
    detail = lab.results["detail"]
    view = scene._runtime_context(lab.provider.entered[3])
    lab.evidence["resume_view"] = detail
    lab.evidence["visible_before_decision"] = view.get("recent_work")
    assert detail.get("failure", {}).get("stage") == "provider", detail
    assert detail["failure"]["http_status"] == 402
    assert view["recent_work"]["failure"] == detail["failure"]
    assert "body_sha256" not in detail["failure"]


@pytest.mark.parametrize("missing", ["reference", "object"])
async def test_incomplete_checkpoint_does_not_transfer_or_lose_message(lab, missing):
    target, _ = await outage(lab)
    (snapshot,) = await scene._rows(lab.db, journal)
    manifest = json.loads(snapshot["payload_json"])
    if missing == "reference":
        del manifest["pending_ref"]
    else:
        manifest["metadata_ref"] = "0" * 64
    async with lab.db.immediate_session() as writer:
        await writer.execute(
            update(journal)
            .where(journal.c.work_id == target)
            .values(payload_json=json.dumps(manifest))
        )
    lab.script.extend([lambda _: handoff(target, model_route="current"), ""])
    await lab.handle(scene._private(lab.env, "switch with missing data", "incomplete"))
    assert lab.results["transfer"].get("error") == "work_journal_corrupt", lab.results
    assert (await root(lab))["state"] == "failed"
    assert not await scene._rows(
        lab.db, inputs, inputs.c.event_id == await scene._event_id(lab.db, "incomplete")
    )
    (after,) = await scene._rows(lab.db, journal)
    assert json.loads(after["payload_json"]) == manifest
