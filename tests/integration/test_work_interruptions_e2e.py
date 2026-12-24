"""Competing inputs through the ordinary and proactive private entry points.

A late question used to refuse the same private read repeatedly. Conversely an
old watchdog response could keep sending after the user's turn arrived.
Race the second send at model return and at Social preparation, including a
multipart answer and a standalone sticker. A stale plan must never be created.
An accepted sticker intent must remain queued, and committed text must finish
exactly once, even across the same interruption.
A call stopped by the new message used to read only "工具执行失败" on one of its three
paths, as if the tool had failed; every path must say a new message came and it did not run.
No network or real characters are involved. Compare actual sends, read receipts
and the watchdog's recovery decision under test-results/work-input-review/.
"""

import asyncio
import json
from pathlib import Path

import pytest
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration import test_watchdog_capacity_incident_e2e as notices

from yuki.capabilities.results import NEW_INPUT_REFUSAL
from yuki.runtime.work_schema_v1 import work
from yuki.social.db_models import SocialEmojiIntentModel


def record(name, **facts):
    folder = Path("test-results/work-input-review")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.json").write_text(json.dumps(facts, indent=2, sort_keys=True) + "\n")


async def test_local_read_and_mutation_with_mailbox_interrupt(database, tmp_path):
    def respond(_request):
        n = len(provider.entered)
        if n == 1:
            return scene._call("manage_task", {"action": "start", "goal": "Draft"}, "start")
        if n == 2:
            return scene._call("read_chat", {"limit": 2}, "read")
        if n == 3:
            return scene._call("set_short_note", {"slot": 1, "text": "outdated"}, "old")
        return "done"

    provider = scene.ScriptedProvider(respond, pauses=(2, 3))
    env, harness, _, _ = await scene._private_scene(database, tmp_path, provider)
    handle = harness.processor.handle
    first = asyncio.create_task(handle(scene._private(env, "Draft", "draft"), MemorySender()))
    try:
        for n in (2, 3):
            await provider.wait(n)
            second = await handle(scene._private(env, f"Change {n}", f"add-{n}"), MemorySender())
            assert second.reason == "work_input_queued"
            provider.release[n].set()
    finally:
        for gate in provider.release.values():
            gate.set()
        await asyncio.wait_for(first, 10)
    read = scene._tool_results(provider.entered[2])["read"]
    write = scene._tool_results(provider.entered[3])["old"]
    roots = await scene._rows(database, work)
    record("read", roots=len(roots), read=list(read), write=write.get("error"))
    assert "events" in read
    assert write["error"] == "new_input_before_execution" and write["executed"] is False
    assert write["message"] == NEW_INPUT_REFUSAL
    assert len(roots) == 1
    for n in (2, 3):
        assert f"Change {n}" in scene._plain(provider.entered[n])


class NoticeScene(notices.Scene):
    def respond(self, request):
        context = notices._runtime_context(request)
        if context and "watchdog" in context:
            self.notice_requests.append(request)
            n = len(self.notice_requests)
            if n == 1:
                return notices._call("send", {"text": "NOTICE"}, "notice")
            if n == 2:
                return notices._call("send", self.second, "old")
            return "done"
        self.other_requests.append(request)
        if len(self.other_requests) == 2:  # first is the private route bootstrap
            return notices._call("send", {"text": "USER-ANSWER"}, "answer")
        return "done"


@pytest.mark.parametrize(
    "stage",
    [
        "model",
        "before_single",
        "after_single",
        "before_sequence",
        "after_sequence",
        "before_sticker",
        "after_sticker",
    ],
)
async def test_notice_yields_to_real_input_after_delivery(database, tmp_path, monkeypatch, stage):
    case = await NoticeScene(database, tmp_path).build()
    case.second = {"text": "STALE"}
    if stage.endswith("sequence"):
        case.second = {"text": "LINE ONE\nLINE TWO"}
    case.loops = {"runtime_work": {"running": False, "errors": {}}}
    paid = asyncio.Event()
    incoming = asyncio.Event()
    target, method = case.provider, "_complete"
    if stage.endswith("sticker"):
        case.second = {"sticker": {"goal": "concern"}}
        target, method = case.env.service, "_admit_emoji"
    elif stage != "model":
        target = case.env.service.receipts
        method = "prepare_sequence" if stage.endswith("sequence") else "prepare"
    original = getattr(target, method)
    notify = case.chat._turn_coordinator.notify_message

    async def pause():
        if len(case.notice_requests) == 2 and not paid.is_set():
            paid.set()
            await incoming.wait()

    async def pause_response(*args, **kwargs):
        if stage.startswith("before"):
            await pause()
        result = await original(*args, **kwargs)
        if not stage.startswith("before"):
            await pause()
        return result

    async def observe_admission(*args, **kwargs):
        token = await notify(*args, **kwargs)
        incoming.set()
        return token

    monkeypatch.setattr(target, method, pause_response)
    monkeypatch.setattr(case.chat._turn_coordinator, "notify_message", observe_admission)
    report = asyncio.create_task(case.tick())
    try:
        await asyncio.wait_for(paid.wait(), 10)
        message = case.message("Is the report ready?", "real-question")
        await asyncio.wait_for(case.harness.processor.handle(message, MemorySender()), 10)
    finally:
        incoming.set()
        status = await asyncio.wait_for(report, 10)
    case.restart()
    after = await case.tick(notices.MIN_INTERVAL)
    sends = [json.loads(s)["message"][0]["data"]["text"] for s in case.sends()]
    label = "proactive" if stage == "model" else f"proactive-{stage}"
    queued = await case.count(SocialEmojiIntentModel)
    record(
        label,
        sends=sends,
        status=status,
        restart=after,
        calls=len(case.notice_requests),
        stickers=queued,
    )
    assert status == ["finished"] and not after
    accepted = case.second.get("text", "").splitlines() if stage.startswith("after") else []
    assert queued == int(stage == "after_sticker")
    assert sends == ["NOTICE", *accepted, "USER-ANSWER"]
    assert len(case.notice_requests) == 2
