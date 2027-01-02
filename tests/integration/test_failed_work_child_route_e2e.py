"""#1050. Replay the external handoff over a local protocol-5 connection.

Failure cases: a settled child is delegated again, its result wakes a refused
root twice, disappears during consecutive route changes, leaks to the
foreground turn or is presented again after the first successful answer.
A new root or a reset budget would also hide the failed attempt.
Reproduce with pytest on this file and inspect
test-results/failed-work-route/test_completed_child_survives_route_change.json.
"""

import json
from unittest.mock import AsyncMock

import pytest
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration import test_external_agent_bridge as external
from tests.integration import test_failed_work_route_e2e as route
from tests.integration import test_model_fallback_chain_e2e as models
from tests.integration.test_work_explicit_handoff_e2e import batch, handoff, task
from tests.support.work_deployment import redeploy

from yuki.llm.base import LLMQuotaExhaustedError
from yuki.model_runtime.pool import ModelClientPool
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_wait import WorkWaitRepository

bridge = external.bridge
lab = route.lab
evidence = route.evidence

REPORT = "SIGNED_REPORT: 37 files verified, release 13 ready."


@pytest.fixture(autouse=True)
def shared_identity(bridge, monkeypatch):
    """Seed the shared SQLite person and gateway once for both fixtures."""
    monkeypatch.setattr(scene, "social_env", AsyncMock(return_value=bridge.env))


async def test_completed_child_survives_route_change(lab, bridge):
    chat = lab.harness.processor._chat
    redeploy(chat, subagents_enabled=True, external_agents=bridge.service)
    old = models._profile("retained", "https://old.invalid")
    interim = models._profile("interim", "https://interim.invalid", protocol="responses")
    live = models._profile("active", "https://new.invalid", protocol="responses")
    profiles = {profile.id: profile for profile in (old, interim, live)}
    providers = dict.fromkeys(profiles, lab.provider)
    executor = models._executor(lab.db, old, injected=providers)
    lab.runner._models = executor

    def refuse(_):
        raise LLMQuotaExhaustedError(
            "provider refused the request",
            diagnostics={
                "http_status": 402,
                "physical_request_count": 1,
                "not_accepted_request_count": 1,
            },
        )

    peer = await external.NativeComputer(bridge).start()
    try:
        instance, session = await external.directory(bridge)
        delegate = {
            "goal": "Inspect the build",
            "executor": {"agent": instance},
            "session": session,
        }
        lab.script.extend(
            [
                task("start", "open", goal="Verify the release"),
                scene._call("start_subtask", delegate, "child"),
                lambda req: scene._call(
                    "wait", {"for": [{"run": scene._tool_results(req)["child"]["id"]}]}, "watch"
                ),
            ]
        )
        await lab.handle(scene._private(lab.env, "Run the build check", "open"))
        await external.settled(bridge)
        parent = await route.root(lab)
        assert parent["state"] == "waiting_external", lab.results
        target = parent["id"]
        child = lab.results["child"]["id"]
        (prompt,) = [command for command in peer.commands if command["action"] == "prompt"]
        payload = {"status": "completed", "text": REPORT}
        event = await peer.event(prompt["id"], "completed", payload)
        await external.settled(bridge)
        await WorkWaitRepository(WorkRepository(lab.db)).deliver_due()
        (completed,) = await scene._rows(lab.db, work, work.c.parent_work_id == target)
        assert (completed["id"], completed["state"]) == (child, "completed")

        offset = len(lab.provider.entered)
        lab.script.append(refuse)
        failed = await route.drain(lab)
        assert failed["state"] == "failed" and failed["reason"] == "LLMQuotaExhaustedError"
        (attempt,) = lab.provider.entered[offset:]
        assert lab.provider.ownership[offset] == target and attempt.model == old.model
        assert scene._plain(attempt).count(REPORT) == 1
        (notice,) = await scene._rows(lab.db, inputs, inputs.c.kind == "subagent")
        assert notice["work_id"] == target and notice["state"] == "consumed"
        receipt = json.loads(json.loads(notice["payload_json"])["text"])
        assert receipt["child_id"] == child and receipt["state"] == "completed"
        card = json.loads(receipt["text"])
        assert card["operation_id"] == prompt["id"] and card["summary"] == REPORT
        (before,) = await scene._rows(lab.db, budgets, budgets.c.root_id == target)
        lab.evidence.update(failed=lab.evidence["work"], child_result=receipt, budget_before=before)

        activations = lab.evidence["activations"] = []

        async def resume(profile, decision, *, migrate):
            if migrate:
                catalog = models._catalog(profile).model_copy(update={"profiles": profiles})
                executor.apply_catalog(catalog, ModelClientPool(injected_profiles=providers))
            options = {"model_route": "current"} if migrate else {}
            lab.script.extend([lambda _: handoff(target, **options), decision])
            await lab.handle(
                scene._private(lab.env, "Continue the release check", f"resume-{len(activations)}")
            )
            transfer = lab.results["transfer"]
            assert transfer["id"] == target and transfer["status"] == "queued"
            if migrate:
                assert transfer.get("model_route") == "current"
            assert REPORT not in scene._plain(lab.provider.entered[-1])
            start = len(lab.provider.entered)
            row = await route.drain(lab)
            (request,) = lab.provider.entered[start:]
            assert lab.provider.ownership[start] == target and request.model == profile.model
            text = scene._plain(request)
            activations.append(
                {
                    "work": lab.evidence["work"],
                    "transfer": transfer,
                    "model": request.model,
                    "result_cards": text.count(REPORT),
                    "child": child in text,
                    "operation": prompt["id"] in text,
                }
            )
            return row

        again = await resume(interim, refuse, migrate=True)
        assert again["state"] == "failed" and again["reason"] == "LLMQuotaExhaustedError"
        wait = scene._call("wait", {"for": [{"seconds": 3600}]}, "hold")
        observed = await resume(live, wait, migrate=True)
        assert observed["state"] == "waiting_external"
        await peer.event(prompt["id"], "completed", payload, event_id=event["event_id"])
        await external.settled(bridge)
        finish = batch(
            scene._call("send", {"text": "Release verified"}, "report"), task("finish", "end")
        )
        after = await resume(live, finish, migrate=False)
        await external.settled(bridge)
        prompts = [command["id"] for command in peer.commands if command["action"] == "prompt"]
        (budget,) = await scene._rows(lab.db, budgets, budgets.c.root_id == target)
        lab.evidence.update(prompt_ids=prompts, budget_after=budget)
        assert prompts == [prompt["id"]]
        assert await scene._rows(lab.db, work, work.c.parent_work_id == target) == [completed]
        assert await scene._rows(lab.db, inputs, inputs.c.kind == "subagent") == [notice]
        assert (after["id"], after["state"]) == (target, "completed")
        assert budget["models"] == before["models"] + len(activations)
        assert len(scene._private_sends(lab.env)) == 1
        assert [row["result_cards"] for row in activations] == [1, 1, 0]
        assert all(row["operation"] and row["child"] for row in activations[:2])
    finally:
        await peer.close()
