"""A child command settles while its parent is assembling the Work receipt window.

Failure matrix (before implementation), using real SQLite and the Work settlement writer:
* Material, 32 recent receipts. A child command was pending outside the window. If it
  settles after the first receipt read, it jumps to the front with its old pending
  status, displacing a recent fact. Neither snapshot ever contained that combination.
* Control, 64 recent receipts. Reading recent before settlement but unresolved after
  it can drop the same child command entirely, although both snapshots contain it.
* Both readers. An overlapping pending fact appears twice, an older pending or
  uncertain fact falls off the second page, tied keys change order, a different root
  leaks in, or the next fresh read still misses the real terminal receipt.
* The material formatter loses a real unresolved key or treats a read-only
  observation of a running process as an outstanding execution.
* The test must perform the intervening commit. Reading through a released lease
  must still fail. Save normalized facts even on a broken projection.
"""

import json
from pathlib import Path

import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession
from tests.integration.test_work_tool_surface_e2e import _running_work

from yuki.domain.messages import ChatMessage
from yuki.runtime.work_repository import WorkConflict
from yuki.runtime.work_schema_v1 import effects
from yuki.runtime.work_session import WorkSession
from yuki.services.turn_transcript import TurnTranscript

ARTIFACTS = Path(__file__).resolve().parents[2] / "test-results" / "work-evidence-snapshot"
RUNNING = {"ok": False, "status": "running", "pending": True, "side_effecting": True}
FINISHED = {"ok": True, "status": "succeeded", "pending": False, "run_id": "job"}


def _receipt(owner, key, updated, outcome):
    return {
        "work_id": owner,
        "effect_key": key,
        "state": "accepted",
        "kind": "tool",
        "receipt_json": json.dumps({"outcome": outcome}),
        "created": 1,
        "updated": updated,
    }


@pytest.mark.parametrize(("consumer", "limit"), [("material", 32), ("control", 64)])
async def test_child_finishes_during_parent_window(
    database, tmp_path, monkeypatch, consumer, limit
):
    _, repository, lease, control = await _running_work(database, tmp_path)
    root = control.current["id"]
    for name, parent in (("child", root), ("other", None)):
        await repository.accept(
            lease,
            identity=name,
            source_key=name,
            source=control.source,
            goal=name,
            parent_work_id=parent,
        )

    older = [f"open-{n:03}" for n in range(129)]
    newest = [f"recent-{n:03}" for n in reversed(range(70))]
    async with database.immediate_session() as writer:
        await writer.execute(
            insert(effects),
            [
                _receipt("child", "command", 1, dict(RUNNING, tool="run_command", run_id="job")),
                _receipt("other", "unrelated", 50, RUNNING),
                *(_receipt("child", key, 1, RUNNING) for key in older),
                _receipt(root, "unknown", 1, {"uncertain": True, "side_effecting": True}),
                _receipt(root, "overlap", 3, RUNNING),
                _receipt(root, "poll", 3, dict(RUNNING, side_effecting=False)),
                *(_receipt(root, key, 2, {"ok": True}) for key in newest),
            ],
        )

    execute = AsyncSession.execute
    committed = False

    async def finish_after_first_read(reader, statement, *args, **kwargs):
        nonlocal committed
        result = await execute(reader, statement, *args, **kwargs)
        if (
            not committed
            and statement.is_select
            and statement.selected_columns.contains_column(effects.c.receipt_json)
        ):
            committed = True
            await repository.resolve_run_effects(lease, "child", "job", FINISHED)
        return result

    unresolved = []

    async def read_window():
        if consumer == "control":
            await control.refresh_effects()
            return control.known_effects
        session = WorkSession(control, "evidence")
        read = session.execution_evidence
        observed = []

        async def capture():
            window, pending = await read()
            observed.append(list(window))
            unresolved.append(pending)
            return window, pending

        session.execution_evidence = capture
        await session.restore(TurnTranscript((ChatMessage("user", "resume"),)))
        return observed[0]

    with monkeypatch.context() as patch:
        patch.setattr(AsyncSession, "execute", finish_after_first_read)
        during = await read_window()
    after = await read_window()

    before_keys = ["poll", "overlap", *newest[: limit - 2], "command", *older, "unknown"]
    after_keys = ["command", "poll", "overlap", *newest[: limit - 3], *older, "unknown"]

    def describe(window, expected):
        keys = [item["effect_key"] for item in window]
        return {
            "count": len(keys),
            "ordered_keys_match": keys == expected,
            "command": [
                [i, item["work_id"], item.get("status"), item.get("pending")]
                for i, item in enumerate(window)
                if item["effect_key"] == "command"
            ],
        }

    facts = {
        "interleaved_commit": committed,
        "during": describe(during, before_keys),
        "after": describe(after, after_keys),
    }
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    (ARTIFACTS / f"{consumer}.json").write_text(
        json.dumps(facts, indent=2) + "\n", encoding="utf-8"
    )
    assert committed
    assert facts["after"]["ordered_keys_match"]
    assert facts["after"]["command"] == [[0, "child", "succeeded", False]]
    assert facts["during"]["command"] == [[limit, "child", "running", True]]
    assert facts["during"]["ordered_keys_match"]
    if consumer == "material":
        remaining = {"overlap", *older, "unknown"}
        assert unresolved == [remaining | {"command"}, remaining]

    await repository.release(lease)
    with pytest.raises(WorkConflict, match="work_activation_obsolete"):
        await read_window()
