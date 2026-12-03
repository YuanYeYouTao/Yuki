"""E2E: a SELF wake survives a person-scoped tool and the trace counts its sends.

Replays 2026-12-01 07:53: a timer SELF wake in the owner's private chat waits for the
owner's next message; the owner writes, the waiting SELF Work resumes with that message
and the model first calls ``get_tasks(agents={})``. SELF has no Person, the directory
lookup raised ``ClientError("unauthenticated")`` and the whole Work failed, so the owner's
message was never answered. The same production turns traced ``messages_sent: 0`` after a
successful ``send``. Real owner private chat, Main, Social, ``PresenceRouter``, the SELF
host and its outbox, the WorkScheduler, the external-agent service with the owner's
paired connector and the execution trace recorder; only model replies and the timer
clock are scripted. Facts (IDs replaced by labels) go to
``test-results/self-wake-person-scope-e2e.json``.

Failure cases written before the implementation:

E1  the SELF ``get_tasks(agents={})`` call fails the Work (state ``failed``, recovery
    ``ClientError``) instead of returning that call's failed result;
E2  the owner's merged message is not answered after that tool failure (no ``send``
    reaches the owner, the model gets no further request);
E3  the failed result is the misleading ``unauthenticated`` ("reconnect the Desktop")
    rather than the missing Person source;
E4  ``turn_end.messages_sent`` is 0 for a turn with one delivered ``send``;
E5  ``turn_end.messages_sent`` does not equal the delivered sends for two sends in one
    turn, or is not 0 for a turn without ``send`` or with a refused ``send``.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from tests.conftest import MemorySender
from tests.integration.test_self_timed_wakeup_e2e import (
    INTERVAL,
    WakeScene,
    _calls,
    _tool_results,
)

from yuki.execution_trace.db_models import ExecutionTraceEntryModel
from yuki.execution_trace.recorder import TraceRecorder
from yuki.external_agents.service import ExternalAgentService
from yuki.runtime.work_recovery_schema import recovery
from yuki.sandbox.task_repository import SandboxTaskRepository

pytestmark = pytest.mark.asyncio

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "self-wake-person-scope-e2e.json"
RESULTS: dict[str, Any] = {}
OWNER_TEXT = "在吗，帮我看看电脑上的任务"


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    source = Path(__file__).read_bytes()
    ARTIFACT.write_text(
        json.dumps(
            {
                "suite": "tests/integration/test_self_wake_person_scope_e2e.py",
                "generated_at": datetime.now(UTC).isoformat(),
                "suite_sha256": hashlib.sha256(source).hexdigest(),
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


async def _scene(database, tmp_path) -> WakeScene:
    scene = await WakeScene(database, tmp_path).build()
    # As the container wires them: the device directory and the trace recorder.
    database.external_agents = ExternalAgentService(database, SandboxTaskRepository(database))
    scene.chat.runtime.runner._models.traces = TraceRecorder(database)
    await scene.switch("self_wakeup_interval_seconds", INTERVAL)
    return scene


async def _turn_ends(database) -> list[dict[str, Any]]:
    async with database.read_session() as reader:
        rows = (
            await reader.scalars(
                select(ExecutionTraceEntryModel)
                .where(ExecutionTraceEntryModel.kind == "turn_end")
                .order_by(ExecutionTraceEntryModel.id)
            )
        ).all()
    return [
        {
            "origin": row.origin,
            **json.loads(gzip.decompress(row.payload_gzip))["data"]["result"],
        }
        for row in rows
    ]


async def _recovery(database, work_id: str) -> dict[str, Any] | None:
    async with database.read_session() as reader:
        row = (
            (await reader.execute(select(recovery).where(recovery.c.work_id == work_id)))
            .mappings()
            .first()
        )
    return None if row is None else {**row, "failure": json.loads(row["failure_json"])}


async def test_self_wake_answers_the_owner_after_a_person_scoped_tool(database, tmp_path):
    scene = await _scene(database, tmp_path)
    seen: dict[str, Any] = {}

    def script(request):
        results = _tool_results(request)
        if OWNER_TEXT not in "\n".join(str(m.content or "") for m in request.messages):
            # The wake itself: wait for the owner's next message.
            if not results:
                return _calls(("w1", "wait", {"for": [{"message": True}]}))
            return "等主人"
        if "agents" not in results:
            return _calls(("agents", "get_tasks", {"agents": {}}))
        if "reply" not in results:
            seen["agents"] = results["agents"]
            return _calls(("reply", "send", {"text": "在的，电脑上的任务我现在看不了"}))
        seen["reply"] = results["reply"]
        return "完成"

    scene.script = script
    await scene.wake()
    [waiting] = await scene.works_rows()
    assert waiting["state"] == "waiting_user", waiting
    result = await scene.harness.processor.handle(
        scene.message(OWNER_TEXT, "owner-follow-up"), MemorySender()
    )
    await scene.scheduler.drain_once()
    await scene.host.tick()
    [settled] = await scene.works_rows()
    failure = await _recovery(database, settled["id"])
    sends = [json.loads(sent)["message"][0]["data"]["text"] for sent in scene.sends()]
    ends = [end for end in await _turn_ends(database) if end["origin"] == "self_initiative"]
    RESULTS["E1_E4"] = {
        "owner_message": result.reason,
        "work_state": settled["state"],
        "recovery_code": (failure or {}).get("failure", {}).get("code"),
        "agents_result": seen.get("agents"),
        "reply_status": (seen.get("reply") or {}).get("status"),
        "owner_sends": sends,
        "self_turn_ends": [
            {"messages_sent": end["messages_sent"], "work_state": end["work_state"]} for end in ends
        ],
    }
    # E1: the Work did not fail on the tool's refusal.
    assert settled["state"] != "failed", failure
    # E3: the result names the missing Person source, not an expired credential.
    assert seen["agents"]["ok"] is False
    assert seen["agents"]["error"] == "external_agent_person_source_required"
    # E2: the owner's message is answered.
    assert seen["reply"]["status"] == "succeeded"
    assert "在的，电脑上的任务我现在看不了" in sends
    # E4: the turn that delivered the reply counts it.
    assert [end["messages_sent"] for end in ends] == [0, 1]


async def test_turn_end_counts_delivered_sends(database, tmp_path):
    scene = await _scene(database, tmp_path)

    def script(request):
        results = _tool_results(request)
        if not results:
            return _calls(
                ("one", "send", {"text": "第一条"}),
                ("two", "send", {"text": "第二条"}),
                # Refused before delivery: an unknown target space.
                ("bad", "send", {"text": "发不出去", "target": {"space_id": "no-such-space"}}),
            )
        return "完成"

    scene.script = script
    await scene.wake()
    ends = [end for end in await _turn_ends(database) if end["origin"] == "self_initiative"]
    sends = [json.loads(sent)["message"][0]["data"]["text"] for sent in scene.sends()]
    # E5: two delivered sends, the refused one is not counted.
    RESULTS["E5_counts"] = {
        "owner_sends": sends,
        "messages_sent": [end["messages_sent"] for end in ends],
    }
    assert sends == ["第一条", "第二条"]
    assert [end["messages_sent"] for end in ends] == [2]

    # E5: a later wake with no send counts zero.
    scene.script = lambda request: "完成"
    scene.timer.now += INTERVAL
    await scene.wake()
    ends = [end for end in await _turn_ends(database) if end["origin"] == "self_initiative"]
    RESULTS["E5_counts"]["messages_sent"] = [end["messages_sent"] for end in ends]
    assert [end["messages_sent"] for end in ends] == [2, 0]
