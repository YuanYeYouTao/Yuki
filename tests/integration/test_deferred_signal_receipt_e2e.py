"""A signal deferred behind a large result remains invisible until shown.

Failure cases before the change:
* Group message: resolving the ledger body marks the event as presented or
  attaches it to the session even though only the prior result fit.
* Quoted answer from the person the Work asked in another conversation: looking
  up their answer adds its event ID to the session before showing the evidence.
* With room for both messages, a fixed byte cutoff still separates them
  or changes their order.
* A deferred signal is consumed with the result, repeated, stripped of its
  original event or lost on the following request. An answer that belongs to
  another conversation becomes an ordinary message of this Work.

Use the real event ledger, Work wait and input writers, activation lease and
session. The synthetic oversized result is the only buffer filler. The artifact
contains booleans and counts only, including on a failed comparison.
"""

import json
from pathlib import Path

import pytest
from tests.integration.test_asked_person_answers_e2e import ASKED, BYSTANDER, REQUESTER, Cast

from yuki.domain.messages import ChatMessage, ChatRequest
from yuki.model_runtime.capacity import RequestTokenCounter, message_token_cost
from yuki.runtime.work_repository import deliver_notices
from yuki.runtime.work_session import WorkSession
from yuki.runtime.work_wait import WorkWaitRepository


@pytest.mark.parametrize("case", ["conversation", "answer"])
@pytest.mark.parametrize("room", ["limited", "ample"])
async def test_deferred_signal_receipt_tracks_only_presented_input(database, case, room):
    cast = await Cast(database).open()
    private = cast.scope(ASKED)
    if case == "answer":
        await cast.say(ASKED, "available", private)
    original = await cast.say(REQUESTER, "start")
    control = await cast.control(original, start=True)
    if case == "answer":
        question = await cast.ask(control, "ready?", private)
        owner = await cast.park(control, question)
    else:
        owner = await cast.park(control, **{"for": [{"message": True}]})

    result = {"child_id": "child", "state": "completed", "text": "x" * 13500}
    async with database.immediate_session() as writer:
        await deliver_notices(
            writer,
            [
                {
                    "work_id": owner,
                    "conversation_id": original.canonical_conversation_id,
                    "generation": control.lease.generation,
                    "source_key": "worker-result:child:1",
                    "kind": "subagent",
                    "payload_json": json.dumps({"text": json.dumps(result)}),
                }
            ],
            run_result=True,
        )
    if case == "answer":
        event = await cast.say(ASKED, "decision made", private, quote=question)
        assert await cast.hear(event) is None
    else:
        event = await cast.say(BYSTANDER, "decision made")
        assert await WorkWaitRepository(cast.repo).match_input(event.id)
    assert await cast.matched(owner) == [event.id]

    row = await cast.repo.get(owner)
    control = await cast.control(original, current=row)
    frames = []
    try:
        control.current = await cast.repo.transition(
            control.lease, owner, row["revision"], "running"
        )
        await control.retire_fulfilled_wait()
        session = control.session = WorkSession(control, "deferred-signal")
        pending = await control.pending()
        assert [item["kind"] for item in pending] == ["subagent", "control"]
        # One body leaves no room for the following signal. A single large
        # input is still presented intact. Twice that budget admits both.
        body_cost = message_token_cost(ChatMessage("user", json.dumps(result))).interior.tokens
        budget = body_cost if room == "limited" else 2 * body_cost
        attempts = ("first", "second") if room == "limited" else ("first",)

        async def capacity():
            counter = RequestTokenCounter(ChatRequest(messages=()))
            limit = counter.estimate() + budget

            def fits(message):
                counter.append(message)
                return counter.estimate() <= limit

            return fits

        for attempt in attempts:
            shown = await control.take_inputs(attempt, input_budget=capacity)
            bodies = [json.loads(message.content.split("\n", 1)[1]) for message in shown]
            visible = any(
                body.get("answers", {}).get(str(event.id)) == event.content
                if case == "answer"
                else {"event_id": event.id, "text": event.content} in body.get("events", [])
                for body in bodies
            )
            await control.confirm_inputs()
            frames.append(
                {
                    "result_visible": bool(bodies) and bodies[0] == result,
                    "event_visible": visible,
                    "event_presented": event.id in control.presented_events,
                    "event_in_session": event.id in session.event_ids,
                    "signal_in_session": pending[1]["id"] in session.input_ids,
                    "remaining": len(await control.pending()),
                }
            )
        assert session.input_ids == [item["id"] for item in pending]
        assert [frame["result_visible"] for frame in frames] == [True] + [False] * (len(frames) - 1)
        expected = [False, True] if room == "limited" else [True]
        assert [frame["event_visible"] for frame in frames] == expected
        assert [frame["remaining"] for frame in frames] == [int(not seen) for seen in expected]
        for frame in frames:
            assert frame["signal_in_session"] == frame["event_visible"]
            assert frame["event_in_session"] == frame["event_visible"]
            assert frame["event_presented"] == (case == "conversation" and frame["event_visible"])
    finally:
        await cast.repo.release(control.lease)
        path = Path("test-results/deferred-signal-receipt") / f"{case}-{room}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(frames, indent=2) + "\n")
