"""E2E: a parent woken early by B's card re-waits at its original time read from get_tasks.

The parent waits for A, B or the timer. B's permission request wakes the parent while A
is still running. Main answers B and waits again for A or the original time. It copies
the earlier ``time_due`` field ``at`` from ``get_tasks(id=parent)`` without epoch arithmetic.

Real group ingress, real Main and WorkScheduler activations with a scripted provider, real
SQLite, the bridge suite's native protocol double for delegations A and B. Every model argument
is copied from a tool result or the request the model saw; the stored binding is read only to
check the view, never to compute an argument for the model.

The ``at`` case uses ``for=[{run:A},{run:B},{at:T0}]`` with T0 at a non-whole second.
The ``seconds`` case uses ``for=[{run:A},{run:B},{seconds:600.25},{seconds:1e12},{seconds:1e300}]``.
The last two are finite but beyond what datetime can represent (ValueError and OverflowError).

Failure cases, written before the implementation:

V1  ``get_tasks(id=parent)`` fails or lacks ``wait``; a finite but huge ``seconds`` breaks it;
V2  a representable ``time_due`` shows no ``at``, or an ``at`` without a timezone;
V3  ``at`` is not the stored ``due`` at datetime's microsecond precision (truncated to the
    second, read in the wrong zone, or T0 lost in the round trip);
V4  an out-of-range ``time_due`` gets an invented ``at``;
V5  a stored fact changes in the view: ``due``, ``run_id``, ``matched`` or a non-time condition;
V6  the copied ``at`` is refused, or the new binding's due is another instant;
V7  delivery 1 ms before the original time; none at it; or it wakes the parent more than once;
V8  B's answer does not reach the device as one respond command.

Artifact: ``test-results/os-time/<shape>.json`` (labels, booleans and counts only).
"""

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from tests.conftest import MemorySender, make_settings
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_external_agent_bridge import NativeComputer, directory, settled
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_work_completion_lookup_e2e import start
from tests.integration.test_work_foreground_e2e import _reopen
from tests.support.runtime_execution import make_work_resumer
from tests.support.work_deployment import redeploy

from yuki.external_agents.db_models import AgentOperationModel
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_scheduler import WorkScheduler
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.runtime.work_wait_schema import waits

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "os-time"
HUGE = (1e12, 1e300)
PERMISSION = re.compile(r'permission_id\\?"\s*:\s*\\?"([^"\\]+)')


async def _drain(database, harness, router):
    """test_work_foreground_e2e._drain with the chat's own deployment, as the container passes."""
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


def _data(result):
    return (result or {}).get("data") or result or {}


def _representable(due):
    """The stored due at datetime's precision; None when datetime cannot hold it."""
    try:
        return datetime.fromtimestamp(due, UTC)
    except (OverflowError, ValueError, OSError):
        return None


@pytest.mark.parametrize("shape", ["at", "seconds"])
async def test_rewait_at_original_time_from_get_tasks(database, bridge, shape):
    env = bridge.env
    results = {}
    steps = []

    def respond(request):
        results.update(scene._tool_results(request))
        if not steps:
            return "复查完毕。"
        step = steps.pop(0)
        value = step(request) if callable(step) else step
        return value if isinstance(value, str) else scene._call(*value)

    provider = scene.ScriptedProvider(respond)
    settings = make_settings(database.url, runtime_work_enabled=True, enabled_groups_csv="20001")
    harness, router = _reopen(database, settings, provider, env)
    redeploy(harness.processor._chat, subagents_enabled=True, external_agents=bridge.service)
    peer = await NativeComputer(bridge).start()
    facts = {"shape": shape}
    try:
        instance, _session = await directory(bridge)

        def delegate(goal, cwd):
            return {"goal": goal, "executor": {"agent": instance}, "cwd": cwd}

        origin = (datetime.now(UTC) + timedelta(seconds=600)).replace(microsecond=123457)
        timers = (
            [{"at": origin.isoformat()}]
            if shape == "at"
            else [{"seconds": 600.25}, *({"seconds": value} for value in HUGE)]
        )
        steps[:] = [
            start("巡检两个仓库", "parent"),
            ("start_subtask", delegate("检查A", "/a"), "A"),
            ("start_subtask", delegate("检查B", "/b"), "B"),
            lambda _r: (
                "wait",
                {"for": [{"run": results["A"]["id"]}, {"run": results["B"]["id"]}, *timers]},
                "wait-1",
            ),
        ]
        handled = await harness.processor.handle(
            scene._group(env, "巡检两个仓库，十分钟后复查", "parent"), MemorySender()
        )
        assert handled.reason == "chat", handled
        assert not steps
        parent, child_a, child_b = (results[key]["id"] for key in ("parent", "A", "B"))
        await settled(bridge)
        (op_b,) = await scene._rows(
            database,
            AgentOperationModel.__table__,
            AgentOperationModel.work_id == child_b,
            AgentOperationModel.action == "prompt",
        )
        await peer.event(
            op_b["id"],
            "permission",
            {"native_request_id": "req-b", "tool": "Write", "options": ["allow", "deny"]},
        )

        def answer_b(request):
            (permission,) = set(PERMISSION.findall(scene._plain(request)))
            return (
                "message_task",
                {"id": child_b, "reply_to": permission, "answer": "allow", "text": "可以写"},
                "answer-b",
            )

        def rewait(_request):
            # Copy each original time exactly as get_tasks showed it; nothing is recomputed.
            shown = _data(results["read-self"]).get("wait") or {}
            copied = [{"at": c["at"]} for c in shown.get("for") or [] if c.get("at")]
            return ("wait", {"for": [{"run": child_a}, *copied]}, "wait-2")

        steps[:] = [("get_tasks", {"id": parent}, "read-self"), answer_b, rewait]
        await _drain(database, harness, router)
        await settled(bridge)
        assert not steps
        facts["respond_commands"] = sum(1 for c in peer.commands if c["action"] == "respond")

        read = results["read-self"]
        view = _data(read).get("wait") or {}
        shown = view.get("for") or []
        # The binding get_tasks showed, replaced by wait-2 since; read only to check the view.
        (original,) = await scene._rows(
            database, waits, waits.c.work_id == parent, waits.c.status == "cancelled"
        )
        stored = json.loads(original["conditions_json"])
        pairs = list(zip(stored, shown, strict=False))
        timers_seen = [
            (_representable(s["due"]), v.get("at")) for s, v in pairs if s["kind"] == "time_due"
        ]
        facts["view"] = {
            "ok": read.get("ok", True) is not False if isinstance(read, dict) else False,
            "wait_status": view.get("status"),
            "stored_facts_kept": len(shown) == len(stored)
            and all(v.get(key) == value for s, v in pairs for key, value in s.items()),
            "timers": [
                {
                    "representable": due is not None,
                    "has_at": isinstance(at, str),
                    "at_has_timezone": isinstance(at, str)
                    and datetime.fromisoformat(at).tzinfo is not None,
                    "at_is_stored_due": isinstance(at, str)
                    and due is not None
                    and datetime.fromisoformat(at) == due,
                }
                for due, at in timers_seen
            ],
        }
        (moment,) = [due for due, _at in timers_seen if due is not None]
        latest = await WorkWaitRepository(WorkRepository(database)).describe(parent)
        renewed = [
            _representable(c["due"]) for c in latest["conditions"] if c["kind"] == "time_due"
        ]
        facts["rewait"] = {
            "ok": (results.get("wait-2") or {}).get("ok", True) is not False,
            "status": latest["status"],
            "at_original_time": renewed == [moment],
        }

        deliveries = {}
        for label, now in (("early_1ms", -0.001), ("at", 0.0), ("again", 0.0)):
            requests = len(provider.entered)
            delivered = await WorkWaitRepository(WorkRepository(database)).deliver_due(
                moment.timestamp() + now
            )
            await _drain(database, harness, router)
            deliveries[label] = {
                "delivered": delivered,
                "woke_main": len(provider.entered) > requests,
            }
        facts["deliveries"] = deliveries
    finally:
        ARTIFACT.mkdir(parents=True, exist_ok=True)
        (ARTIFACT / f"{shape}.json").write_text(json.dumps(facts, ensure_ascii=False, indent=1))
        await peer.close()

    view_facts = facts["view"]
    # V8: B's answer reached the device once.
    assert facts["respond_commands"] == 1
    # V1: the query succeeds, finite seconds beyond datetime's range included.
    assert view_facts["ok"] and view_facts["wait_status"] == "cancelled"
    # V5: every stored fact of every condition is shown unchanged.
    assert view_facts["stored_facts_kept"], (stored, shown)
    for timer in view_facts["timers"]:
        if timer["representable"]:
            # V2, V3: a timezone-aware at that is the stored due to the microsecond.
            assert timer["has_at"] and timer["at_has_timezone"], timers_seen
            assert timer["at_is_stored_due"], timers_seen
        else:
            # V4: no invented time for a due datetime cannot hold.
            assert not timer["has_at"], timers_seen
    if shape == "at":
        assert moment == origin
    # V6: the copied at is accepted and registers the same instant.
    assert facts["rewait"] == {"ok": True, "status": "active", "at_original_time": True}
    # V7: not early; delivered and woken once at the original time; never again.
    assert deliveries == {
        "early_1ms": {"delivered": 0, "woke_main": False},
        "at": {"delivered": 1, "woke_main": True},
        "again": {"delivered": 0, "woke_main": False},
    }


@pytest.mark.parametrize("decision", ["rewait", "finish"])
async def test_message_before_reminder(database, tmp_path, decision):
    """Reproduce with pytest -q tests/integration/test_wait_time_view_e2e.py.

    Failure cases: an unrelated direct message is taken over by the reminder, the
    signal lacks the original instant or fabricates an out-of-range one, any leaves
    a second timer behind, a new chat breaks a time-only wait, or the original at
    cannot be copied straight from the wake to deliver exactly once.
    """
    signals = []
    facts = {"decision": decision}

    def respond(request):
        if len(provider.entered) == 1:
            return scene._call(*start("十分钟后提醒，期间留意消息", "reminder"))
        if len(provider.entered) == 2:
            conditions = [{"message": True}, {"seconds": 600.25}, {"seconds": HUGE[1]}]
            return scene._call("wait", {"for": conditions}, "observe")
        for message in reversed(request.messages):
            if (message.content or "").startswith("[Work 信号 "):
                signal = json.loads(message.content.split("\n", 1)[1])
                signals.append(signal)
                if len(signals) == 1 and decision == "rewait":
                    at = signal["conditions"][1].get("at")
                    if at:
                        return scene._call("wait", {"for": [{"at": at}]}, "remind")
                return "已处理"
        return "普通聊天"

    provider = scene.ScriptedProvider(respond)
    env, harness, _, _ = await scene._private_scene(database, tmp_path, provider)
    timer = WorkWaitRepository(WorkRepository(database))
    try:
        await harness.processor.handle(scene._private(env, "十分钟后提醒", "A"), MemorySender())
        (binding,) = await scene._rows(database, waits)
        owner = binding["work_id"]
        original = json.loads(binding["conditions_json"])
        moment = _representable(original[1]["due"])
        for key in ("B", "C"):
            await harness.processor.handle(scene._private(env, "在吗？", key), MemorySender())
            admission = await harness.processor.ordinary_admissions.get(
                await scene._event_id(database, key)
            )
            assert admission is not None and admission.work_id != owner
            await _drain(database, harness, env.router)
            assert len(signals) == 1
        signal = signals[0]
        message, reminder, huge = signal["conditions"]
        assert signal["wait_id"] == binding["id"]
        assert message["matched"]["kind"] == "direct_request" and not signal["events"]
        assert reminder["matched"] is None and reminder["due"] == original[1]["due"]
        assert huge == original[2]
        facts["signal_has_at"] = "at" in reminder
        assert facts["signal_has_at"], reminder
        assert datetime.fromisoformat(reminder["at"]) == moment
        latest = await timer.describe(owner)
        facts["after_chat"] = latest["status"]
        assert latest["status"] == ("active" if decision == "rewait" else "delivered")
        if decision == "rewait":
            assert latest["wait_id"] != binding["id"]
            (renewed,) = latest["conditions"]
            assert _representable(renewed["due"]) == moment
        due = moment.timestamp()
        facts["deliveries"] = [await timer.deliver_due(t) for t in (due - 0.001, due, due)]
        assert facts["deliveries"] == [0, int(decision == "rewait"), 0]
        await _drain(database, harness, env.router)
        facts["wakes"] = len(signals)
        assert len(signals) == (2 if decision == "rewait" else 1)
        if decision == "rewait":
            (fired,) = signals[-1]["conditions"]
            assert fired["matched"]["kind"] == "time_due" and fired["at"] == reminder["at"]
    finally:
        ARTIFACT.mkdir(parents=True, exist_ok=True)
        (ARTIFACT / f"message-{decision}.json").write_text(json.dumps(facts, indent=2) + "\n")
