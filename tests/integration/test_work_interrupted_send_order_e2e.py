"""QQ ordering when a real second Main interrupts B between two delivered posts.

Risk cases: the guest takes B's next send, a resumed root repeats its first
post, or the public projection drops, duplicates or reorders the guest.
The shared room fixture also writes the underlying events and receipts.
"""

import asyncio
import json
import re
import time
from pathlib import Path

import pytest
from sqlalchemy import select
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration import test_group_work_attribution_e2e as group
from tests.integration.test_turn_drop_e2e import _replies
from tests.integration.test_work_turn_yield_e2e import DispatchGate

from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_schema_v1 import work

room = group.room


def _visible(request):
    return [
        (int(number), message.role)
        for message in request.messages
        for number in re.findall(r"(?m)^#(\d+)(?:\|[^>\n]*)?>", message.content or "")
    ]


def _write(case, **facts):
    folder = Path("test-results/work-interrupted-send-order")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{case}.json").write_text(json.dumps(facts, indent=2) + "\n", encoding="utf-8")


@pytest.mark.parametrize("case", ["start", "wake"])
async def test_interrupted_send_order(database, room, monkeypatch, case):
    # Scripts follow the actual owner. A guest cannot silently consume B's next
    # model reply just because the original wake is still being awaited.
    steps = []
    if case == "wake":
        steps.append(scene._call("wait", {"for": [{"seconds": 3600}]}, "timer"))
    steps.extend(
        [
            scene._call("send", {"text": "SEND_b0"}, "b0"),
            scene._call("read_chat", {"limit": 1}, "peek"),
            scene._call("send", {"text": "SEND_b1"}, "b1"),
            "done",
        ]
    )
    guest = []

    def respond(request):
        if len(provider.entered) == 1:
            return group._start("B")
        if provider.ownership[-1]:
            return steps.pop(0)
        if not guest:
            guest.append(request)
            return scene._call("send", {"text": "在的"}, "greet")
        return "done"

    provider = scene.ScriptedProvider(respond)
    app = await room.start(provider)
    # Hold the next tool after b0's receipt. At the yield point the guest is
    # already admitted, and its own direct turn is really waiting on B's lock.
    gate = DispatchGate(monkeypatch, app, "peek")
    first = group._qq(1, 10001, " 跟进 B", at=True)
    if case == "wake":
        assert await room.receive(first) == "chat"
        assert await app.work_scheduler._waits.deliver_due(time.time() + 7200) == 1
    async with asyncio.timeout(20), asyncio.TaskGroup() as tasks:
        tasks.create_task(
            app.work_scheduler.drain_once() if case == "wake" else room.receive(first)
        )
        await gate.arrived.wait()
        assert _replies(room) == ["SEND_b0"]
        other = await gate.queue(tasks, room, 2)
        gate.release.set()
    assert other.result() == "chat"
    (paused,) = await scene._rows(database, work)
    assert paused["state"] == "queued"
    assert _replies(room) == ["SEND_b0", "在的"]
    await group._drain(app)
    assert await room.receive(group._qq(3, 10001, " 看看记录", at=True)) == "chat"
    (final,) = await scene._rows(database, work)
    async with database.read_session() as reader:
        events = list(await reader.scalars(select(ChatEventModel).order_by(ChatEventModel.id)))
    deliveries = [tuple(row) for row in await group._deliveries(database, room)]
    guest_view = _visible(guest[0])
    later = _visible(provider.entered[-1])
    _write(
        case,
        owners=provider.ownership,
        deliveries=deliveries,
        sends=_replies(room),
        guest=guest_view,
        later=later,
        events=[(r.id, r.direction) for r in events],
        states=[paused["state"], final["state"]],
    )
    assert paused["id"] == final["id"] and final["state"] == "completed"
    group._assert_source(final, room.events[1])
    assert not steps and provider.ownership[-1] is None
    assert _replies(room) == ["SEND_b0", "在的", "SEND_b1"]
    assert deliveries == [
        (final["id"], "SEND_b0"),
        (final["id"], "SEND_b1"),
    ]
    seed, start, b0, mid, greet, b1, end = events
    assert start.author_person_id != mid.author_person_id
    assert [start.id, mid.id, end.id] == [room.events[i].id for i in (1, 2, 3)]
    assert [b0.content, greet.content, b1.content] == ["SEND_b0", "在的", "SEND_b1"]
    assert guest_view == [
        (seed.id, "user"),
        (start.id, "user"),
        (b0.id, "assistant"),
        (mid.id, "user"),
    ]
    assert later == [*guest_view, (greet.id, "assistant"), (b1.id, "assistant"), (end.id, "user")]
