"""F13 round 2: B's authorization card against the parent's own timer, through real Main.

Failure cases are listed first in action-plan.md (same directory). Real group ingress,
real Main and WorkScheduler activations with a scripted provider, real SQLite, the
bridge suite's native protocol double for two delegations. No parent state is written
by hand. ``candidate`` only restores an unrelated wait after ``_tell_parent`` inside this
test, to probe whether deleting its ``update(waits)`` alone would be enough; it is not a fix.

Run as a temporary copy: tests/integration/test_research_action.py.
Artifact: test-results/os-interrupt-action/<scenario>.json (labels and counts only).
"""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select, update
from tests.conftest import MemorySender, make_settings
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_external_agent_bridge import NativeComputer, directory, settled
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_work_completion_lookup_e2e import start
from tests.integration.test_work_foreground_e2e import _reopen
from tests.support.runtime_execution import make_work_resumer
from tests.support.work_deployment import redeploy

from yuki.external_agents.db_models import AgentOperationModel
from yuki.external_agents.delegation import Delegations
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_scheduler import WorkScheduler
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "os-interrupt-action"


async def _drain(database, harness, router):
    """tests/integration/test_work_foreground_e2e._drain with the chat's real deployment.

    That helper builds the resumer with an empty WorkDeployment (no external agents);
    the assembled container passes the same deployment its chat uses.
    """
    chat = harness.processor._chat
    resumer = make_work_resumer(
        WorkRepository(database),
        ledger=harness.ledger,
        scopes=chat._conversation_scopes,
        turns=chat._turn_coordinator,
        router=router,
        config=chat._runtime_config,
        generate_self=chat.generate_self_initiative,
        generate_wakeup=chat.generate_main_agent_wakeup,
        bindings=chat.runtime.bindings,
        concurrency=chat._concurrency,
        settings=harness.settings,
        deployment=chat.work_deployment,
    )
    scheduler = WorkScheduler(WorkRepository(database), resumer.resume, chat_admission_enabled=True)
    await scheduler.drain_once()
    await scheduler.drain_once()
    assert scheduler.runtime_status()["last_error_category"] is None


class Responder:
    """Scripted decisions; an exhausted script answers with plain final text."""

    def __init__(self):
        self.steps = []
        self.results = {}
        self.unscripted = 0

    def __call__(self, request):
        self.results.update(scene._tool_results(request))
        if not self.steps:
            self.unscripted += 1
            return "复查完毕。"
        step = self.steps.pop(0)
        value = step(self.results) if callable(step) else step
        return value if isinstance(value, str) else scene._call(*value)


def keep_unrelated_wait(monkeypatch):
    original = Delegations._tell_parent

    async def tell(self, session, record, source_key, card, *, wake=True):
        active = (
            (
                await session.execute(
                    select(waits).where(
                        waits.c.work_id == record["parent_work_id"], waits.c.status == "active"
                    )
                )
            )
            .mappings()
            .first()
        )
        await original(self, session, record, source_key, card, wake=wake)
        conditions = json.loads(active["conditions_json"]) if active is not None else []
        if active is not None and all(c.get("run_id") != record["id"] for c in conditions):
            await session.execute(
                update(waits)
                .where(waits.c.id == active["id"], waits.c.status == "cancelled")
                .values(status="active")
            )

    monkeypatch.setattr(Delegations, "_tell_parent", tell)


class Run:
    def __init__(self, bridge, database, provider, responder, name):
        self.bridge = bridge
        self.database = database
        self.provider = provider
        self.responder = responder
        self.name = name
        self.labels = {}
        self.origin_due = None
        self.steps = []

    async def rows(self, table, *where):
        async with self.database.read_session() as reader:
            return [dict(r) for r in (await reader.execute(select(table).where(*where))).mappings()]

    async def snapshot(self, step, **extra):
        parent = self.labels["P"]
        (row,) = await self.rows(work, work.c.id == parent)
        accepted = json.loads(row["checkpoint_json"]).get("accepted_control") or {}
        bindings = await self.rows(waits, waits.c.work_id == parent)
        bindings.sort(key=lambda item: (item["created"], item["id"]))
        names = {value: key for key, value in self.labels.items()}
        wait_facts = []
        for binding in bindings:
            conditions = []
            for condition in json.loads(binding["conditions_json"]):
                fact = {"kind": condition["kind"], "matched": None}
                if condition.get("run_id"):
                    fact["run"] = names.get(condition["run_id"], "other")
                if condition.get("due") is not None:
                    fact["due_offset"] = round(condition["due"] - self.origin_due, 3)
                if condition.get("matched") is not None:
                    matched = condition["matched"]
                    fact["matched"] = matched.get("status", matched.get("kind"))
                conditions.append(fact)
            wait_facts.append(
                {"status": binding["status"], "mode": binding["mode"], "conditions": conditions}
            )
        mail = await self.rows(inputs, inputs.c.work_id == parent)
        signals = [
            json.loads(json.loads(item["payload_json"])["text"])["reason"]
            for item in mail
            if item["source_key"].startswith("wait:")
        ]
        children = {}
        for name in ("A", "B"):
            (child,) = await self.rows(work, work.c.id == self.labels[name])
            children[name] = {"state": child["state"], "reason": child["reason"]}
        fact = {
            "step": step,
            "parent": {
                "state": row["state"],
                "reason": row["reason"],
                "accepted": accepted.get("action"),
            },
            "waits": wait_facts,
            "wait_signals": signals,
            "model_requests": len(self.provider.entered),
            "unscripted_finals": self.responder.unscripted,
            "children": children,
            **extra,
        }
        self.steps.append(fact)
        return fact

    async def deliver_and_run(self, harness, router, now):
        delivered = await WorkWaitRepository(WorkRepository(self.database)).deliver_due(now)
        await _drain(self.database, harness, router)
        return delivered

    def write(self):
        ARTIFACT.mkdir(parents=True, exist_ok=True)
        (ARTIFACT / f"{self.name}.json").write_text(
            json.dumps({"scenario": self.name, "steps": self.steps}, ensure_ascii=False, indent=1)
        )


def _wait_view(result, origin_due):
    """What the woken Main reads about its own wait through get_tasks(id=self)."""
    wait = ((result or {}).get("data") or result or {}).get("wait")
    if not isinstance(wait, dict):
        return {"ok": (result or {}).get("ok"), "wait": None}
    text = json.dumps(wait, ensure_ascii=False)
    return {
        "status": wait.get("status"),
        "keys": sorted(wait),
        "shows_original_due": any(
            isinstance(c, dict) and abs(float(c.get("due") or 0) - origin_due) < 0.001
            for c in wait.get("for") or []
        ),
        "mentions_time_due": "time_due" in text,
    }


SHAPES = {
    "any_a_timer": lambda a, b: [{"run": a}, {"seconds": 600}],
    "timer_only": lambda a, b: [{"seconds": 600}],
    "w5_b": lambda a, b: [{"run": b}, {"seconds": 600}],
}


@pytest.mark.parametrize(
    ("shape", "ending", "candidate"),
    [
        ("any_a_timer", "final", False),
        ("any_a_timer", "rewait", False),
        ("timer_only", "final", False),
        ("timer_only", "rewait", False),
        ("w5_b", "final", False),
        ("w5_b", "rewait", False),
        ("timer_only", "rewait_at", False),
        ("any_a_timer", "final", True),
        ("timer_only", "final", True),
    ],
)
async def test_card_against_parent_timer(database, bridge, monkeypatch, shape, ending, candidate):
    name = f"{shape}-{ending}{'-candidate' if candidate else ''}"
    if candidate:
        keep_unrelated_wait(monkeypatch)
    env = bridge.env
    responder = Responder()
    provider = scene.ScriptedProvider(responder)
    settings = make_settings(database.url, runtime_work_enabled=True, enabled_groups_csv="20001")
    harness, router = _reopen(database, settings, provider, env)
    redeploy(harness.processor._chat, subagents_enabled=True, external_agents=bridge.service)
    peer = await NativeComputer(bridge).start()
    try:
        instance, _session = await directory(bridge)

        def delegate(goal, cwd):
            return {"goal": goal, "executor": {"agent": instance}, "cwd": cwd}

        def arm(key, at=None):
            def items(r):
                found = SHAPES[shape](r["A"]["id"], r["B"]["id"])
                if at is None:
                    return found
                return [item for item in found if "seconds" not in item] + [{"at": at}]

            return lambda r: ("wait", {"for": items(r)}, key)

        responder.steps = [
            start("巡检两个仓库", "parent"),
            ("start_subtask", delegate("检查A", "/a"), "A"),
            ("start_subtask", delegate("检查B", "/b"), "B"),
            arm("wait-1"),
        ]
        handled = await harness.processor.handle(
            scene._group(env, "巡检两个仓库，十分钟后复查", "parent"), MemorySender()
        )
        assert handled.reason == "chat", handled
        assert not responder.steps
        run = Run(bridge, database, provider, responder, name)
        run.labels = {key: responder.results[key]["id"] for key in ("A", "B")}
        run.labels["P"] = responder.results["parent"]["id"]
        await settled(bridge)
        ops = {}
        for key in ("A", "B"):
            (ops[key],) = await run.rows(
                AgentOperationModel.__table__,
                AgentOperationModel.work_id == run.labels[key],
                AgentOperationModel.action == "prompt",
            )
        (first,) = await run.rows(waits, waits.c.work_id == run.labels["P"])
        run.origin_due = next(
            c["due"] for c in json.loads(first["conditions_json"]) if c["kind"] == "time_due"
        )
        registered = await run.snapshot("registered")
        assert registered["parent"]["state"] == "waiting_external"

        await peer.event(
            ops["B"]["id"],
            "permission",
            {"native_request_id": "req-b", "tool": "Write", "options": ["allow", "deny"]},
        )
        asked = await run.snapshot("b_asked")
        # W5: a wait on the very run that waits for this parent never stays active.
        if shape == "w5_b":
            assert all(w["status"] != "active" for w in asked["waits"])
        assert asked["parent"]["state"] == "queued"
        (card,) = [
            json.loads(json.loads(item["payload_json"])["text"])
            for item in await run.rows(inputs, inputs.c.work_id == run.labels["P"])
            if json.loads(item["payload_json"]).get("child_id") == run.labels["B"]
        ]
        responder.steps = [
            ("get_tasks", {"id": run.labels["P"]}, "read-self"),
            (
                "message_task",
                {
                    "id": run.labels["B"],
                    "reply_to": card["permission_id"],
                    "answer": "allow",
                    "text": "可以写",
                },
                "answer-b",
            ),
            {
                "final": "已允许 B 写入。",
                "rewait": arm("wait-2"),
                # The woken Main keeps the original time it read with get_tasks.
                "rewait_at": arm("wait-2", datetime.fromtimestamp(run.origin_due, UTC).isoformat()),
            }[ending],
        ]
        before = len(provider.entered)
        await _drain(database, harness, router)
        await settled(bridge)
        woken = scene._plain(provider.entered[before]) if len(provider.entered) > before else ""
        answered = await run.snapshot(
            "b_answered",
            woken_prompt={
                "has_card": "external_agent_card" in woken,
                "mentions_600": "600" in woken,
                "mentions_time_due": "time_due" in woken,
            },
            respond_commands=sum(1 for c in peer.commands if c["action"] == "respond"),
            answer_ok=(responder.results.get("answer-b") or {}).get("ok", True),
            self_view=_wait_view(responder.results.get("read-self"), run.origin_due),
        )
        assert not responder.steps

        at_origin = await run.deliver_and_run(harness, router, run.origin_due)
        again = await run.deliver_and_run(harness, router, run.origin_due)
        await run.snapshot("original_due", delivered=at_origin, delivered_again=again)
        bindings = await run.rows(waits, waits.c.work_id == run.labels["P"])
        if ending != "final" and len(bindings) > 1:
            latest = max(bindings, key=lambda b: (b["created"], b["id"]))
            new_due = next(
                c["due"] for c in json.loads(latest["conditions_json"]) if c["kind"] == "time_due"
            )
            at_new = await run.deliver_and_run(harness, router, new_due)
            await run.snapshot("new_due", delivered=at_new)

        for key in ("A", "B"):
            await peer.event(ops[key]["id"], "completed", {"status": "completed", "text": key})
        await _drain(database, harness, router)
        done = await run.snapshot("children_completed")
        later = await run.deliver_and_run(harness, router, run.origin_due + 100000)
        final = await run.snapshot("far_future", delivered=later)
        run.write()
        # Normal completion is never revived: no state change, no model request after it.
        if done["parent"]["state"] == "completed":
            assert final["parent"]["state"] == "completed"
            assert final["model_requests"] == done["model_requests"]
        for binding in final["waits"]:
            assert binding["status"] in {"cancelled", "delivered", "expired", "invalidated"}
        assert answered["respond_commands"] == 1
    finally:
        await peer.close()
