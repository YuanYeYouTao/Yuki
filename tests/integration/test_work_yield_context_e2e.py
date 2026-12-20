"""A paired QQ yield across Dream publication, a cold restart and two other roots."""

import asyncio
import hashlib
import json
import time
from pathlib import Path

from tests.integration import test_execution_continuity_e2e as scene
from tests.integration import test_group_work_attribution_e2e as group
from tests.integration.test_work_three_root_trace_e2e import (
    CHECKPOINT,
    COVERED,
    MARK,
    TriggerContext,
    _note,
    oracle,
)
from tests.integration.test_work_turn_yield_e2e import DispatchGate
from tests.support.memory_episode_scene import EpisodeScene, capture_episodes

import yuki.admin.config_service as config_service
from yuki.domain.messages import ChatResponse
from yuki.runtime.work_schema_v1 import effects, journal, work
from yuki.services.turn_execution import TurnExecution

room = group.room


async def test_paired_yield_context(database, room, monkeypatch, tmp_path):
    async def reuse_room(database, tmp_path):
        return room

    monkeypatch.setattr("tests.support.memory_resident_scene.social_env", reuse_room)
    memory = await EpisodeScene(database, tmp_path).build()
    event = await memory.event("space:G", "A", COVERED)
    fact = await memory.episode(
        "club", "G", "周五在科技楼开会", title="算法小组的会议", evidence=(event,)
    )
    # Reuse the three-root trace trigger. Only the first cold request crosses it.
    monkeypatch.setattr(TriggerContext, "armed", False)
    monkeypatch.setattr(TriggerContext, "prepared", 0)
    monkeypatch.setattr(config_service, "ContextRuntimeConfig", TriggerContext)
    prepare = TurnExecution._prepare_capacity

    def prepared(execution, request):
        result = prepare(execution, request)
        TriggerContext.prepared = result.input_tokens
        return result

    monkeypatch.setattr(TurnExecution, "_prepare_capacity", prepared)
    script = []
    for label in "BCA":
        script.append(group._start(label))
        script.append(
            scene._call(
                "manage_task", {"action": "update", "note": _note(label, 1, 160)}, "note-" + label
            )
        )
        if label != "A":
            script.append(scene._call("wait", {"for": [{"seconds": 3600}]}, "timer-" + label))
    script.extend([scene._call("send", {"text": "正在核对"}, "probe"), "guest"])

    def respond(request):
        if oracle(request) == "public_compact":
            TriggerContext.armed = False
            return ChatResponse(CHECKPOINT.format(n=1), 0)
        return script.pop(0) if script else "done"

    provider = scene.ScriptedProvider(respond)
    app = await room.start(provider)
    for i, label in enumerate("BC", 1):
        assert await room.receive(group._qq(i, 10001, " 开始 " + label, at=True)) == "chat"
    gate = DispatchGate(monkeypatch, app, "probe")
    async with asyncio.timeout(12), asyncio.TaskGroup() as tasks:
        tasks.create_task(room.receive(group._qq(3, 10001, " 开始 A", at=True)))
        await gate.arrived.wait()
        await gate.queue(tasks, room, 4)
        gate.release.set()
    roots = await scene._rows(database, work)
    assert {r["goal"]: r["state"] for r in roots} == {
        "A": "queued",
        "B": "waiting_external",
        "C": "waiting_external",
    }
    (checkpoint,) = await scene._rows(
        database, journal, journal.c.work_id == next(r["id"] for r in roots if r["goal"] == "A")
    )
    assert checkpoint["phase"] == "paired"
    assert not script and provider.ownership[-1] is None
    labels = {r["id"]: r["goal"] for r in roots}
    assert not await app.lifecycle._close_entries(app.lifecycle._entries)
    before = len(provider.entered)
    assert await memory.advance() >= fact
    app = await room.start(provider)
    TriggerContext.armed = True
    await group._drain(app)
    assert await app.work_scheduler._waits.deliver_due(time.time() + 10000) == 2
    await group._drain(app)
    report = []
    for owner, req in zip(provider.ownership, provider.entered, strict=True):
        text = scene._plain(req)
        captured = capture_episodes([req])
        prefix, marker, _ = text.partition("PUBLIC_CHECKPOINT_1")
        report.append(
            dict(
                root=labels.get(owner),
                kind=oracle(req),
                notes=[r for r in MARK if MARK[r] in text],
                episodes=captured.index_ids,
                head=hashlib.sha256(captured.system.encode()).hexdigest()[:12],
                public=hashlib.sha256(prefix.encode()).hexdigest()[:12] if marker else None,
                covered="COVERED_HISTORY_FACT" in text,
            )
        )
    _evidence(before, fact, checkpoint["phase"], report)
    old, (compact, first, *others) = report[:before], report[before:]
    assert all(not r["episodes"] and r["covered"] for r in old)
    assert not old[-1]["notes"] and old[-1]["root"] is None
    assert sum(r["kind"] == "public_compact" for r in report) == 1
    assert compact["kind"] == "public_compact" and compact["covered"] and not compact["notes"]
    assert compact["root"] == first["root"] == "A"
    assert sorted(r["root"] for r in others) == ["B", "C"]
    assert first["public"] and old[-1]["head"] != first["head"]
    for r in (first, *others):
        assert r["head"] == first["head"] and r["episodes"] == [fact]
        assert r["kind"] == "main" and r["public"] == first["public"] and not r["covered"]
        assert r["notes"] == [r["root"]]
    assert len(await scene._rows(database, effects, effects.c.effect_key.like("%:probe"))) == 1
    assert all(r["state"] == "completed" for r in await scene._rows(database, work))


def _evidence(before, fact, phase, report):
    Path("test-results").mkdir(exist_ok=True)
    Path("test-results/work-yield-context.json").write_text(
        json.dumps(dict(before=before, fact=fact, phase=phase, requests=report), indent=2) + "\n",
        encoding="utf-8",
    )
