"""Private handoff racing an actual send. Synthetic QQ and Telegram only.

Before implementation: moving before preparation must change the destination,
but not split or duplicate a batch after acceptance. An accepted direct send, a
file in flight, a partly confirmed sequence, an unknown result and a completed
batch must be distinguishable at the new entry. A stopped sequence can still
have a prepared caption, and cannot be described as waiting for dispatch.
A later query must see final receipts. Moving back must not claim older sends
again. Only the named root's personal delivery
belongs in the receipt, without private contents, paths or transport references.
"""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration.test_native_social_delivery import request_parts
from tests.integration.test_work_move_e2e import telegram_target
from tests.integration.test_work_reply_ownership_e2e import _control
from tests.support.workspace_snapshots import snapshot_bytes

from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import work


@pytest.mark.parametrize(
    "stage", ["before", "accepted", "single", "sending", "partial", "done", "lost", "stopped"]
)
async def test_move_during_delivery(database, tmp_path, monkeypatch, stage):
    telegram = []
    arrived, proceed = asyncio.Event(), asyncio.Event()

    def endpoint(request):
        method = request.url.path.rsplit("/", 1)[-1]
        params, files = request_parts(request)
        if method == "getMe":
            result = {"id": 80001, "is_bot": True, "username": "offline"}
        else:
            assert method in {"sendDocument", "sendMessage"}
            telegram.append((method, files, params))
            result = {"message_id": 201 + len(telegram), "chat": {"id": params["chat_id"]}}
        return httpx.Response(200, json={"ok": True, "result": result})

    steps = [scene._call("manage_task", {"action": "start", "goal": "Expand report"}, "start")]
    provider = scene.ScriptedProvider(lambda request: steps.pop(0))
    env, harness, _, _ = await scene._private_scene(database, tmp_path, provider)
    report = snapshot_bytes(env.store, "paper.md", b"# statistics")
    args = {"text": "private caption"}
    if stage != "single":
        args["file"] = {"artifact_id": report["artifact_id"]}
    steps.extend([scene._call("send", args, "report"), "All done"])
    receipts = env.service.receipts

    async def pause():
        if not arrived.is_set():
            arrived.set()
            await proceed.wait()

    method = "prepare" if stage == "single" else "prepare_sequence"
    if stage in {"partial", "done", "lost"}:
        receipts, method = env.service, "_effect"
    if stage == "stopped":
        method = "stop_sequence"
        prepare = receipts.prepare

        async def stop_caption(**kw):
            if qq:
                raise RuntimeError("caption preflight stopped")
            return await prepare(**kw)

        monkeypatch.setattr(receipts, "prepare", stop_caption)
    original = getattr(receipts, method)
    finished = 0

    async def intercept(*a, **kw):
        nonlocal finished
        if stage == "before":
            await pause()
        result = await original(*a, **kw)
        finished += 1
        if stage in {"accepted", "single", "partial", "lost", "stopped"} or (
            stage == "done" and finished == 2
        ):
            await pause()
        return result

    monkeypatch.setattr(receipts, method, intercept)
    call = env.bot.call_api
    qq = []

    async def transport(action, **params):
        if action == "send_private_msg":
            qq.extend(segment["type"] for segment in params["message"])
            if stage == "sending":
                await pause()
            if stage == "lost":
                raise TimeoutError("lost confirmation")
        return await call(action, **params)

    monkeypatch.setattr(env.bot, "call_api", transport)
    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as tg:
        target = await telegram_target(
            database, SimpleNamespace(gateway_registry=env.registry), env.person, tg
        )
        async with database.read_session() as reader:
            marker = await reader.scalar(
                select(ChatEventModel).where(ChatEventModel.canonical_conversation_id == target)
            )
        source = asyncio.create_task(
            harness.processor.handle(scene._private(env, "Send the report", "task"), MemorySender())
        )
        try:
            await asyncio.wait_for(arrived.wait(), 6)
            (root,) = await scene._rows(database, work)
            control = await _control(WorkRepository(database), marker, "move", start=False)
            try:

                async def move(key, destination, previous=None):
                    state = {"id": root["id"], "action": "move", "conversation_id": destination}
                    if previous:
                        state["previous_id"] = previous
                    return json.loads(await control.execute("manage_task", state, key))

                receipt = await move("transfer", target)
                assert receipt["conversation_id"] == target
                assert await move("transfer", target) == receipt
                if stage == "done":
                    back = await move("return", root["conversation_id"], receipt["id"])
                    assert back["accepted_deliveries"] == []
            finally:
                await control.repository.release(control.lease)
        finally:
            proceed.set()
            await asyncio.wait_for(source, 10)
        if stage == "sending":
            control = await _control(WorkRepository(database), marker, "follow-up", start=False)
            try:
                queried = json.loads(await control.execute("get_tasks", {"id": root["id"]}, "look"))
                assert queried["move"]["id"] == receipt["id"]
                (final,) = queried["move"]["accepted_deliveries"]
                assert [part["status"] for part in final["parts"]] == ["succeeded", "succeeded"]
            finally:
                await control.repository.release(control.lease)

    plans = receipt["accepted_deliveries"]
    if stage == "before":
        assert not plans and not qq
        assert telegram[0][1]["document"] == b"# statistics"
        assert len(telegram) == 1 and telegram[0][2]["caption"] == args["text"]
    else:
        assert not telegram
        (plan,) = plans
        assert plan["platform"] == "qq" and plan["conversation_id"] == root["conversation_id"]
        assert "private caption" not in json.dumps(plans)
        assert bool(plan.get("stopped")) == (stage == "stopped")
        parts = plan["parts"]
        assert [p["status"] for p in parts] == {
            "single": ["prepared"],
            "accepted": ["prepared", "prepared"],
            "sending": ["executing", "prepared"],
            "partial": ["succeeded", "prepared"],
            "stopped": ["succeeded", "prepared"],
            "done": ["succeeded", "succeeded"],
            "lost": ["uncertain", "prepared"],
        }[stage]
        if stage != "single":
            assert sum(part.get("attachment_kind") == "file" for part in parts) == 1
        assert qq == {"single": ["text"], "lost": ["file"], "stopped": ["file"]}.get(
            stage, ["file", "text"]
        )
        for part in parts:
            assert bool(part.get("event_id")) == (part["status"] == "succeeded")
    path = Path("test-results/work-rewrite") / f"move-delivery-{stage}.json"
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(
        json.dumps({"qq": qq, "telegram": [t[0] for t in telegram], "plans": plans}, indent=2)
    )
