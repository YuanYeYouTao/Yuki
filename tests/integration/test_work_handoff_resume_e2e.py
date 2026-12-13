"""An already resumed A registers B, then yields to it and keeps its own execution.

Risks: only first admissions continue, an old handoff marker yields forever,
the post-commit retry buys the same response or sends again, an unrelated
root gets charged, or the implicit yield overrides an actual pause/wait/end.
Replay through Processor, timer, Scheduler and a fresh SQLite owner. Inspect
test-results/work-handoff/*.json for the observed states and send order.
"""

import asyncio
import json
import time
from pathlib import Path

import pytest
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_work_foreground_e2e import _drain, _reopen
from tests.unit.test_history_dispatch_ownership import retry_due_now
from tests.unit.test_work_owner_recovery import original_scheduler

from yuki.domain.messages import ChatResponse
from yuki.llm.base import LLMUnavailableError
from yuki.persistence.database import Database
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import effects, inputs, work
from yuki.runtime.work_wait import WorkWaitRepository


def batch(*calls):
    return ChatResponse("", 0, tool_calls=tuple(c.tool_calls[0] for c in calls))


@pytest.mark.parametrize("case", ["resume", "lost_receipt", "finish", "pause", "wait"])
async def test_handoff_after_wake(case, database, tmp_path, monkeypatch):
    call = scene._call
    script = iter(
        [
            call("manage_task", {"action": "start", "goal": "A"}, "accept-A"),
            call("send", {"text": "A started"}, "progress-A"),
            call("wait", {"for": [{"seconds": 60}]}, "defer-A"),
            call("set_short_note", {"slot": 1, "text": "stale"}, "interrupted"),
        ]
    )
    resumed = []

    def respond(request):
        if (step := next(script, None)) is not None:
            return step
        if not reopened:
            assert scene._tool_results(request)["interrupted"]["executed"] is False
            args = {"action": "start", "goal": "B", "event_id": event}
            split = call("manage_task", args, "assign-B")
            if case == "wait":
                return batch(split, call("wait", {"for": [{"message": True}]}, "ask-A"))
            if case in {"finish", "pause"}:
                return batch(split, call("manage_task", {"action": case}, "end-A"))
            return split
        name = names[provider.ownership[-1]]
        resumed.append(name)
        return batch(
            call("send", {"text": f"Result {name}"}, f"send-{name}"),
            call("manage_task", {"action": "finish"}, f"finish-{name}"),
        )

    reopened = False
    provider = scene.ScriptedProvider(respond, pauses={4})
    env, harness, chat, settings = await scene._private_scene(database, tmp_path, provider)
    execute = chat.runtime.runner._execute_control_call

    async def interrupt(call, *args, **kwargs):
        result = await execute(call, *args, **kwargs)
        if call.id == "assign-B":
            raise LLMUnavailableError("interrupted after committed assignment")
        return result

    if case == "lost_receipt":
        monkeypatch.setattr(chat.runtime.runner, "_execute_control_call", interrupt)
    processor = harness.processor
    await processor.handle(scene._private(env, "Prepare A", "A"), MemorySender())
    (original,) = await scene._rows(database, work)
    assert original["state"] == "waiting_external"
    repository = WorkRepository(database)
    assert await WorkWaitRepository(repository).deliver_due(now=time.time() + 61) == 1
    scheduler = original_scheduler(repository, env, harness, chat)
    wake = asyncio.create_task(scheduler.drain_once())
    try:
        await provider.wait(4)
        await processor.handle(scene._private(env, "Also do B", "B"), MemorySender())
        event = await scene._event_id(database, "B")
    finally:
        provider.release[4].set()
        await asyncio.wait_for(wake, 10)
    rows = await scene._rows(database, work)
    names = {row["id"]: row["goal"] for row in rows}
    assert sorted(names.values()) == ["A", "B"]
    (entry,) = await scene._rows(database, inputs, inputs.c.event_id == event)
    assert entry["disposition"] == "transferred"
    assert entry["work_id"] == original["id"]
    paid = len(provider.entered)
    await database.close()
    reopened = Database(database.url)
    try:
        if case == "lost_receipt":
            await retry_due_now(reopened)
        harness, router = _reopen(reopened, settings, provider, env)
        await _drain(reopened, harness, router)
        await _drain(reopened, harness, router)
        final = {row["goal"]: row for row in await scene._rows(reopened, work)}
        receipts = await scene._rows(reopened, effects, effects.c.effect_key == entry["effect_key"])
    finally:
        await reopened.close()

    output = Path("test-results/work-handoff") / f"{case}.json"
    output.parent.mkdir(parents=True, exist_ok=True)
    evidence = {
        "after_handoff": {r["goal"]: r["state"] for r in rows},
        "after_restart": {key: row["state"] for key, row in final.items()},
        "resumed": resumed,
        "sends": len(scene._private_sends(env)),
        "paid_before_restart": paid,
        "models": {key: row["model_requests"] for key, row in final.items()},
    }
    output.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    assert final["A"]["id"] == original["id"]
    assert json.loads(final["B"]["source_json"])["trigger_event_id"] == event
    assert len(receipts) == 1 and receipts[0]["work_id"] == original["id"]
    assert final["B"]["state"] == "completed"
    assert final["A"]["state"] == {"pause": "suspended", "wait": "waiting_user"}.get(
        case, "completed"
    )
    assert resumed == (["B", "A"] if case in {"resume", "lost_receipt"} else ["B"])
    assert evidence["sends"] == 1 + len(resumed)
    assert len(provider.entered) == paid + len(resumed)
    assert final["A"]["model_requests"] == paid + resumed.count("A")
    assert final["B"]["model_requests"] == resumed.count("B")
    assert final["A"]["sent_messages"] == 1 + resumed.count("A")
    assert final["B"]["sent_messages"] == 1
