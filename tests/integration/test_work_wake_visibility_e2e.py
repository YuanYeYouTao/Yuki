"""Rebuilding two roots in one room, from each provider's actual HTTP input.

Failure cases before implementation:
* A or B never owns a distinct child, a child did not publish its result, or a
  wake duplicated the start. Empty private data would make isolation vacuous.
* An unrelated conversation turn sees a private note or child result, or a
  wake misses that public turn. A public correction is visible to both roots.
* A wake adopts the other root's note, child result or effect key, or omits
  its own. Both directions matter even if the children finish in reverse.
* A stale draft replaces a newer input or masquerades as a tool receipt.
  The correction must reach A under its own event ID, never as B's input.
* Provider serialization drops or duplicates the correction, or reuses the
  other root's active identity. No assumptions about shared message boundaries.

Use the real processor, SQLite, worker executor, scheduler and adapters over
scripted HTTP. Write normalized observations under test-results/work-wake-visibility/.
"""

import json
from pathlib import Path

import pytest
from sqlalchemy import select
from tests.integration.test_work_wake_cache_layout_e2e import Story, _shown_event, _start
from tests.integration.test_work_wake_rule_e2e import _calls, _facts
from tests.support.correctness_wire import KINDS

from yuki.runtime.work_schema_v1 import inputs

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results/work-wake-visibility"
CHAT = "SIDE_CHAT: where is the library?"
CHANGE = "CORRECTION_A: use the certified value, not the provisional one."
DRAFT = {"A": "DRAFT_A: provisional weight 4kg", "B": "DRAFT_B: provisional time 9am"}
RESULT = {"A": "REPORT_A: certified weight 7kg", "B": "REPORT_B: certified time 3pm"}


async def _delegate(story, root, number):
    label = f"start{root}"
    goal = f"Verify {root} and report the certified value"
    note = {"unresolved": [{"text": DRAFT[root], "refs": ["goal"]}]}
    spawn = {"goal": f"CHILD_GOAL_{number} obtain the certificate for {root}"}
    await story.turn(
        label,
        number / 10,
        goal,
        _start(label, goal),
        _calls(("manage_task", {"action": "update", "note": note}, f"{label}-draft")),
        _calls(("start_subtask", spawn, f"{label}-spawn")),
        story.wait(5 - number, f"{label}-wait"),
    )
    rows = await story.works()
    (parent,) = [r for r in rows if r["parent_work_id"] is None and r["goal"] == goal]
    (child,) = [r for r in rows if r["parent_work_id"] == parent["id"]]
    story.roots[root] = parent["id"]
    story.children[number] = child["id"]
    finish = {"action": "finish", "result": RESULT[root]}
    story.scripts[f"child{number}"] = [_calls(("manage_task", finish, f"child{number}-finish"))]


def _texts(value):
    """All text parts, including merged user messages, in the serialized wire request."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _texts(item)


@pytest.mark.parametrize("kind", KINDS)
async def test_rebased_roots_share_chat_but_keep_their_own_evidence(
    database, tmp_path, kind, monkeypatch
):
    story = Story(database, tmp_path, kind, monkeypatch)
    await story.open()
    try:
        await _delegate(story, "A", 1)
        await _delegate(story, "B", 2)
        await story.child(2, 0.3)
        await story.child(1, 0.4)
        await story.turn("chat", 0.5, CHAT)
        forwarded = []

        def forward(request):
            event = _shown_event(request.messages, CHANGE)
            forwarded.append(event)
            arguments = {"action": "resume", "id": story.roots["A"], "event_id": event}
            return _calls(("manage_task", arguments, "correct-A"))

        await story.turn("correct", 1, CHANGE, forward)
        await story.drain("A", 1.1, story.wait(9, "A-wait"))
        await story.wake("B", 3, story.wait(10, "B-wait"))
    finally:
        await story.close()

    (event,) = forwarded
    async with database.read_session() as reader:
        assignment = (
            await reader.execute(
                select(inputs.c.id, inputs.c.work_id).where(
                    inputs.c.event_id == event, inputs.c.kind == "message"
                )
            )
        ).one()
    assert assignment.work_id == story.roots["A"]
    steps = await story.subtask_steps()
    receipts = {}
    reports = {}
    rows = await story.works()
    for root, parent in story.roots.items():
        (child,) = [r["id"] for r in rows if r["parent_work_id"] == parent]
        child_facts = await _facts(database, child)
        assert child_facts["result"] == {
            "child_id": child,
            "state": "completed",
            "text": RESULT[root],
        }
        reports[child] = child_facts["result"]["text"]
        (receipts[root],) = [s["effect_key"] for s in steps if s["subtask_id"] == child]

    sent = list(zip(story.labels, story.sent, strict=True))
    observed = {}
    for label in ("chat", "correct", "A", "B"):
        bodies = [item["body"] for name, item in sent if name == label]
        first = bodies[0]
        parts = list(_texts(first.get("input") or first.get("contents") or first["messages"]))
        text = "\n".join(parts)
        payload = json.dumps(bodies)
        observed[label] = {
            "foreign_private_markers": [
                root
                for root in story.roots
                if root != label
                and any(marker in payload for marker in (DRAFT[root], RESULT[root], receipts[root]))
            ]
        }
        if label in story.roots:
            observed[label].update(
                shared_chat=CHAT in text,
                public_corrections=text.count(CHANGE),
                correction_assigned=f"input_id={assignment.id} event_id={event}" in text,
                active_root=[
                    root
                    for root, identity in story.roots.items()
                    if any(
                        "<runtime_context>" in part and f'"work_id":"{identity}"' in part
                        for part in parts
                    )
                ],
                # The other root is one line of the runtime context (#930), never evidence.
                other_roots=[
                    root
                    for root, identity in story.roots.items()
                    if any(
                        "<runtime_context>" in part and f'"{identity}｜' in part for part in parts
                    )
                ],
                saved_drafts=[
                    draft
                    for draft in DRAFT.values()
                    if any('"context_note"' in part and draft in part for part in parts)
                ],
                start_receipt_owners=[root for root, key in receipts.items() if key in text],
                child_results=[
                    result
                    for child, result in reports.items()
                    if any(child in part and result in part for part in parts)
                ],
            )

    ARTIFACT.mkdir(parents=True, exist_ok=True)
    (ARTIFACT / f"{kind}.json").write_text(
        json.dumps(observed, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    for label in ("chat", "correct"):
        assert not observed[label]["foreign_private_markers"]
    for root in story.roots:
        assert observed[root] == {
            "foreign_private_markers": [],
            "shared_chat": True,
            "public_corrections": 1,
            "correction_assigned": root == "A",
            "active_root": [root],
            "other_roots": [other for other in story.roots if other != root],
            "saved_drafts": [DRAFT[root]],
            "start_receipt_owners": [root],
            "child_results": [RESULT[root]],
        }
