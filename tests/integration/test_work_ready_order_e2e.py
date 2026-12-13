"""Compete for a real conversation lease after restarts or simultaneous notices.

If ready time alone decides, a directed amendment sits behind every older
timer. If input always wins, or a pass during a busy lease loses the next
turn's priority, the timer can starve. Do not buy a second request
for a turn already completed or reuse one Work's authorization for another.
"""

import asyncio
import json
import time
from pathlib import Path

import pytest
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.unit.test_work_owner_recovery import original_scheduler

from yuki.domain.messages import ChatResponse
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.runtime.work_wait import WorkWaitRepository


@pytest.mark.parametrize("busy", [False, True])
async def test_directed_input_and_older_wait_both_progress(database, tmp_path, busy):
    call = scene._call
    instructions = []
    selected = []
    names = {}

    def respond(request):
        if instructions:
            return instructions.pop(0)
        name = names[provider.ownership[-1]]
        selected.append(name)
        if name.startswith("draft"):
            assert f"amend {name}" in scene._plain(request)
        return ChatResponse(
            "",
            0,
            tool_calls=(
                call("send", {"text": name}, f"report-{name}").tool_calls[0],
                call("manage_task", {"action": "finish"}, f"finish-{name}").tool_calls[0],
            ),
        )

    provider = scene.ScriptedProvider(respond)
    env, harness, chat, _ = await scene._private_scene(database, tmp_path, provider)
    handle = harness.processor.handle
    repo = WorkRepository(database)
    scheduler = original_scheduler(repo, env, harness, chat)
    for name in ("timer", "draft-A", "draft-B"):
        instructions.extend(
            [
                call("manage_task", {"action": "start", "goal": name}, f"start-{name}"),
                call("wait", {"for": [{"seconds": 60}]}, f"wait-{name}"),
            ]
        )
        await handle(scene._private(env, name, name), MemorySender())
        rows = await scene._rows(database, work)
        entry = next(row for row in rows if row["goal"] == name)
        assert entry["state"] == "waiting_external"
        names[entry["id"]] = name
    assert await WorkWaitRepository(repo).deliver_due(time.time() + 61) == 3
    for identity, name in list(names.items())[1:]:
        text = f"amend {name}"
        # The event is allocated by Processor before the first model request.
        index = len(provider.entered) + 1
        provider.arrived[index] = asyncio.Event()
        provider.release[index] = asyncio.Event()
        inbound = asyncio.create_task(handle(scene._private(env, text, text), MemorySender()))
        try:
            await provider.wait(index)
            event = await scene._event_id(database, text)
            args = {"action": "resume", "id": identity, "event_id": event, "text": text}
            instructions.extend([call("manage_task", args, f"direct-{name}"), "forwarded"])
        finally:
            provider.release[index].set()
            await inbound
        assert not instructions
    pending = await scene._rows(database, inputs)
    assert [names[r["work_id"]] for r in pending if r["kind"] == "message"] == [
        "draft-A",
        "draft-B",
    ]
    await scheduler.drain_once()
    if busy:
        # A human round owns this scope between the two scheduler scans.
        lease = await repo.acquire(entry["conversation_id"], entry["generation"])
        assert lease is not None
        try:
            await scheduler.drain_once()
            assert len(selected) == 1
        finally:
            await repo.release(lease)
    for _ in range(2):
        await scheduler.drain_once()
    _record(selected, scene._private_sends(env), busy)
    assert selected == ["draft-A", "timer", "draft-B"]
    assert all(row["state"] == "completed" for row in await scene._rows(database, work))
    assert len(scene._private_sends(env)) == 3


def _record(selected, sends, busy):
    filename = "scheduling-busy.json" if busy else "scheduling.json"
    path = Path("test-results/work-input-review") / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"selected": selected, "sends": sends}, indent=2) + "\n")
