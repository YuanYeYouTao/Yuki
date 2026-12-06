"""E2E: a late private message that loses the race with Work completion.

Production row 4294 (2026-11-15): a Host-admitted private Work committed
``completed``; 0.1 s later, before its activation released the lease and left
the in-memory binding, the next private message was staged as an unready Work
input for that completed Work. Its preparation was refused (the owner is no
longer live), the processor correctly fell through to a new ordinary Main that
answered the message, but the input row stayed ``pending / ready=0``. After a
restart every ``repair_abandoned_inputs`` pass picked it up, got the same silent
refusal and left it pending again, taking a writer transaction each time.

This module replays both shapes with an isolated SQLite, a fake Provider and the
real processor / Main / Work / repair paths, and writes the observed facts to
``test-results/stuck-abandoned-input/e2e.json``.

Failure cases written before the fix:

F1 the refused input of the late message stays ``pending / ready=0`` on the
   completed Work after the live path has routed the message elsewhere;
F2 the late message is dropped (no ordinary admission, no reply) instead of
   being answered by a new Main;
F3 the late message is published into the completed Work (input becomes ready),
   or the completed Work is requeued, so it could be answered twice;
F4 after a restart, repair leaves such a row pending (it must settle on the
   first pass) or keeps requesting the writer for it on later passes;
F5 repair changes the event's existing ordinary admission (route, work, input),
   the completed Work (state, revision, updated) or the chat event;
F6 health keeps reporting the stuck row as the oldest pending input;
F7 a live owner's unready input stops being published by repair (regression
   guarded by ``test_abandoned_batch_repairs_original_inputs_and_advances_work_once``)
   or a mid-run interjection stops queueing (guarded by
   ``test_interjection_joins_admitted_execution_without_second_main``).
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select, update
from tests.conftest import MemorySender
from tests.integration.test_execution_continuity_e2e import (
    ScriptedProvider,
    _call,
    _event_id,
    _private,
    _private_scene,
    _private_sends,
    _rows,
)

from yuki.conversation.ordinary_admission_db_models import OrdinaryTurnAdmissionModel
from yuki.persistence.models import ChatEventModel
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_scheduler import WorkScheduler
from yuki.runtime.work_schema_v1 import inputs, work

ARTIFACT = (
    Path(__file__).resolve().parents[2] / "test-results" / "stuck-abandoned-input" / "e2e.json"
)
RESULTS: dict[str, Any] = {}
RESTARTED = "restarted-process"


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "suite": "tests/integration/test_stuck_abandoned_input_e2e.py",
                "generated_at": datetime.now(UTC).isoformat(),
                "scenarios": RESULTS,
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
            default=str,
        )
        + "\n",
        encoding="utf-8",
    )


def _writer_transactions(database) -> int:
    return int(database.sqlite_diagnostics.snapshot()["writer_transaction"]["count"])


async def _admission(database, event_id: int) -> dict[str, Any] | None:
    async with database.read_session() as reader:
        row = await reader.get(OrdinaryTurnAdmissionModel, event_id)
        if row is None:
            return None
        return {
            key: getattr(row, key)
            for key in ("event_id", "route", "work_id", "input_id", "activation_id")
        }


async def _event_snapshot(database, event_id: int) -> dict[str, Any]:
    async with database.read_session() as reader:
        row = await reader.get(ChatEventModel, event_id)
        return {
            key: getattr(row, key)
            for key in ("id", "content", "suppression_status", "canonical_conversation_id")
        }


def _input_facts(row: dict[str, Any]) -> dict[str, Any]:
    return {
        key: row[key]
        for key in ("id", "source_key", "work_id", "kind", "state", "ready", "payload_json")
    }


def _work_facts(row: dict[str, Any]) -> dict[str, Any]:
    return {key: row[key] for key in ("id", "state", "reason", "revision", "updated")}


async def _age_inputs(database) -> None:
    """Production row 4294 was 20 days old when found; health reports that age."""
    async with database.immediate_session() as writer:
        await writer.execute(update(inputs).values(created=inputs.c.created - 20 * 86400))


async def _health(repository: WorkRepository) -> dict[str, object]:
    async def resume(*_args: Any, **_kwargs: Any) -> None:
        return None

    return await WorkScheduler(repository, resume, chat_admission_enabled=True).health()


async def _repair_passes(database, repository: WorkRepository, passes: int) -> list[int]:
    """Writer transactions taken by each restarted-process repair pass."""
    taken = []
    for _ in range(passes):
        before = _writer_transactions(database)
        await repository.repair_abandoned_inputs(RESTARTED)
        taken.append(_writer_transactions(database) - before)
    return taken


async def test_late_message_after_work_completion_leaves_no_stuck_input(database, tmp_path):
    def respond(request):
        number = len(provider.requests)
        if number == 1:
            return _call("set_short_note", {"slot": 1, "text": "first"}, "first")
        if number == 2:
            return _call("send", {"text": "第一条已完成"}, "deliver")
        if number == 4:
            # The late message's own ordinary Main (request 3 ends the first turn).
            return _call("send", {"text": "第二条已回复"}, "late")
        return "done"

    provider = ScriptedProvider(respond)
    env, harness, chat, _ = await _private_scene(database, tmp_path, provider)
    repository: WorkRepository = chat._work_repository
    original_release = repository.release
    late: dict[str, Any] = {}

    async def release(lease):
        # The first activation has settled through the Work writer but still holds
        # its lease and in-memory binding: the production 0.1 s window.
        async with database.read_session() as reader:
            completed = await reader.scalar(select(work.c.id).where(work.c.state == "completed"))
        if completed is not None and "task" not in late:
            late["work_id"] = completed
            late["task"] = asyncio.create_task(
                harness.processor.handle(
                    _private(env, "第二条：顺便再看一下", "late-2"), MemorySender()
                )
            )
            for _ in range(500):
                async with database.read_session() as reader:
                    staged = await reader.scalar(
                        select(inputs.c.id).where(inputs.c.work_id == completed)
                    )
                event = await _event_id_or_none(database, "late-2")
                if staged is not None and event is not None and await _admission(database, event):
                    break
                if late["task"].done():
                    break
                await asyncio.sleep(0.01)
        await original_release(lease)

    repository.release = release  # type: ignore[method-assign]
    first = await asyncio.wait_for(
        harness.processor.handle(_private(env, "第一条：把报告整理好", "first-1"), MemorySender()),
        20,
    )
    assert "task" in late, "the completed Work never released through the hooked writer"
    second = await asyncio.wait_for(late["task"], 20)
    repository.release = original_release  # type: ignore[method-assign]

    first_event = await _event_id(database, "first-1")
    late_event = await _event_id(database, "late-2")
    staged = await _rows(database, inputs, inputs.c.event_id == late_event)
    owner_before = (await _rows(database, work, work.c.id == late["work_id"]))[0]
    admission_before = await _admission(database, late_event)
    event_before = await _event_snapshot(database, late_event)
    sends = [params.get("message") for params in _private_sends(env)]
    live_state = _input_facts(staged[0]) if staged else None
    await _age_inputs(database)
    # A restart: another process id repairs whatever the live path left behind.
    passes = await _repair_passes(database, repository, 3)
    after = (await _rows(database, inputs, inputs.c.event_id == late_event))[0]
    owner_after = (await _rows(database, work, work.c.id == late["work_id"]))[0]
    admission_after = await _admission(database, late_event)
    health = await _health(repository)
    RESULTS["late_message_after_completion"] = {
        "first_event": first_event,
        "late_event": late_event,
        "first_reason": first.reason,
        "late_reason": second.reason,
        "completed_work": _work_facts(owner_before),
        "staged_input_after_live_path": live_state,
        "late_admission": admission_before,
        "private_sends": len(sends),
        "restart_repair_writer_transactions": passes,
        "input_after_repair": _input_facts(after),
        "health_pending_oldest_seconds": health["pending_oldest_seconds"],
    }

    # The race really happened: the late message was staged on the completed Work.
    assert first.reason == "chat", first
    assert len(staged) == 1 and staged[0]["work_id"] == late["work_id"]
    assert owner_before["state"] == "completed"
    # F2: answered by a new ordinary Main, not dropped.
    assert second.reason == "chat", second
    assert admission_before is not None and admission_before["route"] == "ordinary"
    assert admission_before["work_id"] is None and admission_before["input_id"] is None
    assert len(sends) == 2, sends
    # F1/F3: the refused input is settled, never published into the completed Work.
    assert staged[0]["ready"] in (0, False)
    assert staged[0]["state"] == "cancelled", live_state
    # F4: a restart finds nothing to retry and takes no writer for it.
    assert after["state"] == "cancelled" and after["ready"] in (0, False)
    assert passes == [0, 0, 0], passes
    # F5: original facts untouched.
    assert _work_facts(owner_after) == _work_facts(owner_before)
    assert admission_after == admission_before
    assert await _event_snapshot(database, late_event) == event_before
    # F6: no pending input left behind.
    assert health["pending_oldest_seconds"] == 0


async def _event_id_or_none(database, key: str) -> int | None:
    async with database.read_session() as reader:
        return await reader.scalar(
            select(ChatEventModel.id).where(ChatEventModel.origin_key == key)
        )


async def test_existing_stuck_row_settles_through_repair(database, tmp_path):
    """The deployed fix must settle a row the old code already left behind (row 4294)."""

    def respond(request):
        number = len(provider.requests)
        if number == 1:
            return _call("set_short_note", {"slot": 1, "text": "first"}, "first")
        if number == 2:
            return _call("send", {"text": "已完成"}, "deliver")
        if number == 4:
            return _call("send", {"text": "第二条已回复"}, "late")
        return "done"

    provider = ScriptedProvider(respond)
    env, harness, chat, _ = await _private_scene(database, tmp_path, provider)
    repository: WorkRepository = chat._work_repository
    first = await harness.processor.handle(_private(env, "第一条", "legacy-1"), MemorySender())
    assert first.reason == "chat", first
    completed = (await _rows(database, work))[0]
    assert completed["state"] == "completed"
    # The later message was answered by its own ordinary Main...
    second = await harness.processor.handle(_private(env, "第二条", "legacy-2"), MemorySender())
    assert second.reason == "chat", second
    late_event = await _event_id(database, "legacy-2")
    admission_before = await _admission(database, late_event)
    assert admission_before is not None and admission_before["route"] == "ordinary"
    # ...while the old code had left its unready input on the completed Work,
    # owned by a process that no longer exists (the production row's exact shape).
    identity = await repository.enqueue(
        completed["conversation_id"],
        completed["generation"],
        f"event:{completed['conversation_id']}:{late_event}",
        kind="message",
        event_id=late_event,
        work_id=completed["id"],
        ready=False,
    )
    async with database.immediate_session() as writer:
        await writer.execute(
            update(inputs).where(inputs.c.id == identity).values(prepare_owner="old-process")
        )
    before = (await _rows(database, inputs, inputs.c.id == identity))[0]
    assert before["state"] == "pending" and before["payload_json"] == "{}"
    owner_before = (await _rows(database, work, work.c.id == completed["id"]))[0]
    event_before = await _event_snapshot(database, late_event)
    sends_before = len(_private_sends(env))
    await _age_inputs(database)

    passes = await _repair_passes(database, repository, 3)
    after = (await _rows(database, inputs, inputs.c.id == identity))[0]
    owner_after = (await _rows(database, work, work.c.id == completed["id"]))[0]
    admission_after = await _admission(database, late_event)
    health = await _health(repository)
    RESULTS["existing_stuck_row"] = {
        "late_event": late_event,
        "input_before_repair": _input_facts(before),
        "input_after_repair": _input_facts(after),
        "restart_repair_writer_transactions": passes,
        "completed_work": _work_facts(owner_after),
        "late_admission": admission_before,
        "private_sends": len(_private_sends(env)),
        "health_pending_oldest_seconds": health["pending_oldest_seconds"],
    }

    # F4: the first pass settles it; later passes find nothing and take no writer.
    assert after["state"] == "cancelled" and after["ready"] in (0, False), _input_facts(after)
    assert passes[0] >= 1 and passes[1:] == [0, 0], passes
    # F3/F5: not published, Work not requeued, admission/event untouched, no resend.
    assert _work_facts(owner_after) == _work_facts(owner_before)
    assert admission_after == admission_before
    assert await _event_snapshot(database, late_event) == event_before
    assert len(_private_sends(env)) == sends_before
    # F6
    assert health["pending_oldest_seconds"] == 0
