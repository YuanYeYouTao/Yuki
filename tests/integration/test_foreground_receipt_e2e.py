"""Foreground delivery across the Social commit -> tool journal gap.

Failure matrix, before implementation:
* A temporary answer reaches the real Social ledger. Power is lost before
  the agent records the send outcome. Reopening the database recovers the
  result but still waits forever on the independent input's "sending".
* The first, quoted part of a multi-part answer has its own operation ID.
  Settling the input under the child instead of its original command loses
  the association or resends the already visible part.
* Unknown gateway delivery must stay unresolved. Neither a lookup nor a
  redelivered inbound may open the input for an automatic retry.
* A different, explicitly quoted follow-up may be confirmed even when the
  first delivery is unknown. Its success belongs to B. Its failure cannot
  erase the original uncertainty or reopen B for a retry.
* A definitive rejection reopens B but rejection of a later part cannot
  erase the successful answer already attributed to the original call.
* Running the normal handler to completion, reading receipts twice, and
  restarting the scheduler must leave each answer attached only to B.

Use SQLite backups taken after a real Social settlement, before projecting
any result. The original processor continues normally. The copy tests the
durable interruption boundary, without killing a process or using a gateway.
"""

import asyncio
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import select
from tests.conftest import MemorySender
from tests.integration import test_execution_continuity_e2e as scene
from tests.integration import test_work_foreground_e2e as foreground

from yuki.persistence.database import Database
from yuki.runtime.work_journal import WorkJournal
from yuki.runtime.work_reply_receipts import temporary_answers
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import effects, inputs, work
from yuki.social.db_models import SocialOperationModel


def _checkpoint(source, destination):
    with closing(sqlite3.connect(source)) as db, closing(sqlite3.connect(destination)) as backup:
        db.backup(backup)


async def _observe(database, event):
    (row,) = await scene._rows(database, inputs, inputs.c.event_id == event)
    key = row["effect_key"]
    where = effects.c.effect_key == key
    (before,) = await scene._rows(database, effects, where)
    journal = WorkJournal(WorkRepository(database))
    original = await journal.effect_result(key)
    assert await journal.effect_result(key) == original
    assert [before] == await scene._rows(database, effects, where)
    assert [row] == await scene._rows(database, inputs, inputs.c.event_id == event)
    async with database.read_session() as reader:
        delivered = await temporary_answers(reader, (row["work_id"],))
    assert all(value == event for value in delivered.values())
    receipt = json.loads(original)
    return {
        "disposition": row["disposition"],
        "answers": len(delivered),
        "effect": before["state"],
        "social": receipt["data"]["status"],
        "replay_forbidden": receipt["replay_forbidden"],
    }


@pytest.mark.parametrize(
    "case", ["single", "split", "partial", "unknown", "failed", "unknown_sent", "unknown_rejected"]
)
async def test_foreground_social_boundary(database, tmp_path, monkeypatch, case):
    followup = case in {"unknown_sent", "unknown_rejected"}

    def respond(_):
        match len(provider.entered):
            case 1:
                return scene._call("manage_task", {"action": "start", "goal": foreground.A}, "open")
            case 2:
                return scene._call("get_tasks", {}, "check")
            case 3:
                args = {"text": foreground.ANSWER, "reply_to": event}
                if case in {"split", "partial"}:
                    args.update(text="第一句\n第二句")
                return scene._call("send", args, "answer")
            case 4 if followup:
                return scene._call("send", {"text": "More details", "reply_to": event}, "extra")
            case _:
                return "done"

    provider = scene.ScriptedProvider(respond, pauses={2})
    env, harness, _, settings = await scene._private_scene(database, tmp_path, provider)
    if case in {"unknown", "failed", "partial"} or followup:
        api = env.bot.call_api

        class Rejected(RuntimeError):
            uncertain = False

        async def lose_confirmation(action, **params):
            result = await api(action, **params)
            if action == "send_private_msg":
                if case == "unknown" or (followup and foreground._outbound(env) == 1):
                    raise TimeoutError
                if case == "failed" or (case != "unknown_sent" and foreground._outbound(env) > 1):
                    raise Rejected
            return result

        monkeypatch.setattr(env.bot, "call_api", lose_confirmation)

    path = tmp_path / "after-social.db"
    project = env.service._receipt_result

    async def capture(receipt, context):
        if not path.exists():
            await asyncio.to_thread(_checkpoint, database.engine.url.database, path)
        return await project(receipt, context)

    monkeypatch.setattr(env.service, "_receipt_result", capture)
    inbound = scene._private(env, foreground.B, "B")
    first = asyncio.create_task(
        harness.processor.handle(scene._private(env, foreground.A, "A"), MemorySender())
    )
    try:
        await provider.wait(2)
        second = await harness.processor.handle(inbound, MemorySender())
        event = await scene._event_id(database, "B")
        assert second.reason == "work_input_queued"
    finally:
        provider.release[2].set()
        await asyncio.wait_for(first, 15)
    assert path.exists()
    interrupted = Database(f"sqlite+aiosqlite:///{path.as_posix()}")
    try:
        gap = await _observe(interrupted, event)
    finally:
        await interrupted.close()

    await database.close()
    resumed = Database(database.url)
    try:
        processor, router = foreground._reopen(resumed, settings, provider, env)
        await foreground._drain(resumed, processor, router)
        duplicate = await processor.processor.handle(inbound, MemorySender())
        (row,) = await scene._rows(resumed, inputs, inputs.c.event_id == event)
        (owner,) = await scene._rows(resumed, work)
        assert owner["id"] == row["work_id"]
        async with resumed.read_session() as reader:
            answers = await temporary_answers(reader, (owner["id"],))
        assert all(value == event for value in answers.values())
        facts = {
            "before_journal": gap,
            "after_restart": row["disposition"],
            "confirmed": len(answers),
            "gateway_calls": foreground._outbound(env),
            "duplicate": duplicate.reason,
        }
        if followup:
            async with resumed.read_session() as reader:
                facts["receipts"] = sorted(
                    await reader.scalars(select(SocialOperationModel.status))
                )
    finally:
        await resumed.close()
    output = Path(os.environ.get("YUKI_FOREGROUND_RECEIPTS", tmp_path))
    await asyncio.to_thread(output.mkdir, parents=True, exist_ok=True)
    (output / f"{case}.json").write_text(json.dumps(facts, sort_keys=True, indent=2) + "\n")
    expected = {"failed": "open", "unknown": "sending"}.get(case, "answered")
    if followup:
        expected = "sending"
        assert facts["receipts"] == [
            "succeeded" if case == "unknown_sent" else "failed",
            "uncertain",
        ]
    assert gap["effect"] != "accepted" and gap["replay_forbidden"]
    assert gap["answers"] == int(expected == "answered")
    assert gap["disposition"] == expected
    if case == "unknown_sent":
        assert facts["after_restart"] == "answered"
    elif case != "failed":
        assert facts["after_restart"] == expected
    assert facts["duplicate"] == "duplicate_delivery"
    assert facts["gateway_calls"] == (2 if case in {"split", "partial"} or followup else 1)
    assert facts["confirmed"] == {"single": 1, "split": 2, "partial": 1, "unknown_sent": 1}.get(
        case, 0
    )
