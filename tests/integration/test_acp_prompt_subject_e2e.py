"""Run two original ACP prompts through HTTP and observe what cancellation targets.

Failures to examine before any product changes:
- A's waiting state absorbs B's original request. The normal admission points at
  A even after the handoff has produced an independent root with B's trigger.
- A later query for B sees only the processor A, loses B, or hides it as ended.
- Cancelling the original prompt B affects A, both, or neither instead of B.
- Cancelling B via its explicit Work ID has the same ambiguity, or an identical
  retry cancels something else or changes the revision twice.
- A second request explicitly supplementing A should not accidentally be treated
  as an independent B. Observe this control independently of the handoff cases.
- A is suspended, B queued or completed. Query B after it delivers. Check for
  a previous answer from A in the API and a failure after a successful delivery
  in the normal adapter finish path. Observations before and after B are fresh
  readers of the same request, not two prompts or a live stdio stream.
- A hosts a temporary B answer, single or split, in A's source turn. The
  adapter and B request may lose physical parts while A's request, Work
  detail and event links wrongly claim them as results. A's own split sends
  must retain each actual successful event in order, including after restart
  or a failed later part. No synthetic parent event or duplicate child.
- B briefly interrupts A. An unquoted business send is stolen by B, so A's
  linked events, Work results and original request all lose the delivery.
- Two explicit sends answer B. The second falls through to A after the
  first closes B. If A moved, either reply can leak into the new session,
  or unquoted business output can go to the old one. Explicitly naming B's
  own conversation must not sever the link or bypass withdrawal.
- A answers B with an unquoted send and closes it. The prompt that wrote B
  ends without any output, or two overlapping prompts show the send twice.
- After a timer wakes A, the same explicit reference to B may lose its
  disposition. A stale quote of a withdrawn request or another session's
  message must not become a valid delivery. A quoted integral JSON number
  can be written as 3.0. Invalid tool arguments, including IDs outside
  SQLite's rowid range, must reach tool validation without failing the Work.

Use synthetic sessions, devices, prompts and a scripted model. Exercise the real
ASGI routes, gateway, SQLite, WorkResumer and cancellation service. Resume the
original Work explicitly to control the interleaving. No client UI or live
transport. This captures the current implementation, not desired user intent.
"""

import asyncio
import json
import time
from pathlib import Path
from uuid import uuid4

import pytest
from acp import RequestError
from sqlalchemy import select
from tests.integration.test_acp_runtime_integration import acp_runtime as acp_runtime
from tests.integration.test_acp_runtime_integration import new_session, selected, settled
from tests.integration.test_acp_work_cancel import prepare_resumable_work, scripted
from tests.unit.test_acp_adapter import Peer
from tests.unit.test_client_api import bearer

from yuki.acp_adapter.agent import YukiAgent, _Prompt
from yuki.conversation.ordinary_admission_db_models import OrdinaryTurnAdmissionModel
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_wait import WorkWaitRepository

OUTPUT = Path("test-results/work-rewrite/acp-request-owner.json")


def save(facts):
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT.write_text(json.dumps(facts, indent=2, sort_keys=True) + "\n", encoding="utf-8")


CASES = ("handoff_prompt", "handoff_work", "supplement_prompt", "before_handoff", "handoff_finish")


@pytest.fixture(scope="module")
def evidence():
    facts = {}
    yield facts
    save(facts)


@pytest.mark.parametrize("case", CASES)
async def test_cancel_subject(case, database, acp_runtime, evidence, tmp_path):
    env = acp_runtime
    if case == "handoff_finish":
        session = await new_session(env)
        first = str(uuid4())
        env.provider._responder = scripted(
            [
                ("manage_task", {"action": "start", "goal": "A"}),
                ("send", {"text": "Only A"}),
                ("wait", {"for": [{"message": True}]}),
            ]
        )
        created = await env.http.post(
            "/client/v1/messages",
            headers=selected(env, session),
            json={"request_id": first, "text": "Answer A and wait."},
        )
        assert created.status_code == 200
        initial = await settled(env, session, first)
        a = initial["work"]["work_id"]
        assert initial["work"]["state"] == "waiting_user"
        assert len(initial["result_event_ids"]) == 1
    else:
        session, first, a = await prepare_resumable_work(env, queue_input=False)
    headers = selected(env, session)
    repo = WorkRepository(database)
    second = str(uuid4())
    split = case != "supplement_prompt"
    text = "Start B separately. Keep A." if split else "Only correct A. Wait for my answer."
    if case == "handoff_finish":
        adapter = YukiAgent("http://test", env.device["token"], tmp_path, http=env.http)
        client = await adapter._session(session["session_id"])
        await client.prepare_message(text, request_id=second)
        await adapter._submit(client, second)
    else:
        result = await env.http.post(
            "/client/v1/messages", headers=headers, json={"request_id": second, "text": text}
        )
        assert result.status_code == 200
    original = await settled(env, session, second)
    queued = await repo.get(a)
    assert queued["state"] == "queued"
    if case != "before_handoff":
        command = (
            ("manage_task", {"action": "start", "goal": "B"})
            if split
            else ("wait", {"for": [{"message": True}]})
        )
        env.provider._responder = scripted([command])
        await env.app.work_resumer.resume(queued)

    async def roots():
        async with database.read_session() as reader:
            return (await reader.execute(select(work))).mappings().all()

    rows = await roots()
    assert len(rows) == (2 if case.startswith("handoff") else 1)
    ids = {r["id"]: "A" if r["id"] == a else "B" for r in rows}
    by_name = {ids[r["id"]]: r for r in rows}
    facts = await settled(env, session, second)
    prior = await settled(env, session, first)
    event = original["event_id"]
    assert prior["event_id"] != event
    async with database.read_session() as reader:
        admission = await reader.get(OrdinaryTurnAdmissionModel, event)
        source = ids.get(admission.work_id) if admission is not None else None
    triggered = [
        ids[r["id"]] for r in rows if json.loads(r["source_json"])["trigger_event_id"] == event
    ]
    if "B" in by_name:
        assert triggered == ["B"] and by_name["B"]["goal"] == "B"
        assert by_name["B"]["parent_work_id"] is None

    def target(request):
        linked = request.get("work")
        return ids[linked["work_id"]] if linked else None

    if case == "handoff_finish":

        async def finish_view():
            peer = Peer()
            adapter.on_connect(peer)
            try:
                async with asyncio.timeout(5):
                    final = await adapter._finish(
                        client, session["session_id"], _Prompt(second, asyncio.current_task())
                    )
                status = final.stop_reason
            except RequestError as exc:
                status = str(exc.code)
            return {
                "adapter_stop_or_error": status,
                "chunks": [u.content.text for _, u in peer.updates],
            }

        try:
            assert target(facts) == "B"
            assert not set(initial["result_event_ids"]) & set(facts["result_event_ids"])
            env.provider._responder = scripted(
                [
                    ("send", {"text": "Only B"}),
                    ("manage_task", {"action": "finish", "result": "done"}),
                ]
            )
            await env.app.work_resumer.resume(dict(by_name["B"]))
            fresh = await settled(env, session, second)
            after_delivery = await finish_view()
        finally:
            await adapter.close()
        final_roots = {ids[r["id"]]: r["state"] for r in await roots()}
        assert final_roots["B"] == "completed"
        assert after_delivery == {"adapter_stop_or_error": "end_turn", "chunks": ["Only B"]}
        assert target(fresh) == "B" and len(fresh["result_event_ids"]) == 1
        evidence[case] = {
            "first_receipt_also_in_second_request": set(initial["result_event_ids"]).issubset(
                fresh["result_event_ids"]
            ),
            "second_result_count": len(fresh["result_event_ids"]),
            "first_reader_while_B_queued": target(facts),
            "fresh_reader_after_B_completed": after_delivery,
            "linked_work_after_B_completed": target(fresh),
            "actual_works": final_roots,
        }
        return

    if case == "handoff_work":
        b = by_name["B"]
        url = f"/client/v1/works/{b['id']}/cancel"
        opts = {
            "headers": bearer(env.device["token"]),
            "json": {"request_id": str(uuid4()), "expected_revision": b["revision"]},
        }
    else:
        url = f"/client/v1/acp/sessions/{session['session_id']}/requests/{second}/cancel"
        opts = {"headers": headers}
    response = await env.http.post(url, **opts)
    assert response.status_code == 200
    after = await roots()
    again = await env.http.post(url, **opts)
    assert again.status_code == 200
    repeated = await roots()

    def states(records):
        return {ids[r["id"]]: (r["state"], r["revision"]) for r in records}

    assert states(after) == states(repeated)
    assert states(after)["A"][0] != "cancelled"
    if "B" in by_name:
        assert target(facts) == "B"
        assert states(after)["B"][0] == "cancelled"
    evidence[case] = {
        "second_turn_outcome": facts["turn"]["outcome"],
        "second_admission_work": source,
        "second_event_triggered_roots": triggered,
        "first_prompt_work": target(prior),
        "second_prompt_work_before_resume": target(original),
        "second_prompt_work_before_cancel": target(facts),
        "second_prompt_work_after_cancel": target(await settled(env, session, second)),
        "before": {k: v[0] for k, v in states(rows).items()},
        "after": {k: v[0] for k, v in states(after).items()},
        "unchanged_on_repeat": True,
    }


async def test_cancel_multi_goal_request(database, acp_runtime):
    """Two operations share a request. Neither may disappear or be cancelled twice."""
    from yuki.domain.messages import ChatResponse, ToolCall, ToolFunction

    env = acp_runtime
    session = await new_session(env)
    rid = str(uuid4())
    env.provider._responder = lambda _: ChatResponse(
        "",
        0,
        tool_calls=tuple(
            ToolCall(
                goal, ToolFunction("manage_task", json.dumps({"action": "start", "goal": goal}))
            )
            for goal in ("first", "second")
        ),
    )
    headers = selected(env, session)
    submitted = await env.http.post(
        "/client/v1/messages",
        headers=headers,
        json={"request_id": rid, "text": "Two independent requests"},
    )
    assert submitted.status_code == 200
    status = await settled(env, session, rid)
    assert status["work"] is None
    assert len(status["works"]) == 2
    url = f"/client/v1/acp/sessions/{session['session_id']}/requests/{rid}/cancel"
    before = await env.http.post(url, headers=headers)
    after = await env.http.post(url, headers=headers)
    assert before.status_code == after.status_code == 200
    original = before.json()["data"]
    assert set(original["cancelled_work_ids"]) == {w["work_id"] for w in status["works"]}
    assert original["cancelled_work_ids"] == after.json()["data"]["cancelled_work_ids"]
    assert all(w["state"] == "cancelled" for w in original["works"])
    OUTPUT.parent.mkdir(exist_ok=True, parents=True)
    OUTPUT.with_name("acp-multiple.json").write_text(
        json.dumps([item["state"] for item in original["works"]])
    )


async def _delivered(env, session, work_id):
    headers = selected(env, session)
    detail = await env.http.get(f"/client/v1/works/{work_id}", headers=headers)
    history = await env.http.get(
        f"/client/v1/conversations/{session['session_id']}/events", headers=headers
    )
    detail.raise_for_status()
    history.raise_for_status()
    return detail.json()["data"]["results"], [
        item for item in history.json()["data"]["items"] if item["direction"] == "outbound"
    ]


@pytest.mark.parametrize("partial", [True, False])
async def test_split_business_results(acp_runtime, monkeypatch, partial, evidence):
    env = acp_runtime
    session = await new_session(env)
    request = str(uuid4())
    if partial:
        send = env.app.social_service._effect

        async def stop_second(name, args, context, *rest, **kwargs):
            if context.sequence_part_index == 1:
                raise RuntimeError("synthetic second part preflight failure")
            return await send(name, args, context, *rest, **kwargs)

        monkeypatch.setattr(env.app.social_service, "_effect", stop_second)
    env.provider._responder = scripted(
        [
            ("manage_task", {"action": "start", "goal": "A"}),
            ("send", {"text": "First line\nSecond line"}),
            ("wait", {"for": [{"message": True}]}),
        ]
    )
    created = await env.http.post(
        "/client/v1/messages",
        headers=selected(env, session),
        json={"request_id": request, "text": "Send both lines"},
    )
    created.raise_for_status()
    result = await settled(env, session, request)
    owner = result["work"]["work_id"]
    detail, sent = await _delivered(env, session, owner)
    ids = [item["event_id"] for item in sent]
    assert [item["text"] for item in sent] == (
        ["First line"] if partial else ["First line", "Second line"]
    )
    assert result["result_event_ids"] == ids
    assert [item["event_id"] for item in detail] == ids
    assert all(item["work_ids"] == [owner] for item in sent)
    evidence[f"split/{partial}"] = {"confirmed": len(ids), "linked": True}


@pytest.mark.parametrize("case", ["temporary", "temporary_split", "withdraw"])
async def test_unassigned_prompt_stays_live(
    case, database, acp_runtime, tmp_path, monkeypatch, evidence
):
    """A queued input may end too early, leak its answer into A or lose a withdrawal."""
    env = acp_runtime
    session, first, a = await prepare_resumable_work(env, queue_input=False)
    answer = "Quick B only\nSecond line" if case == "temporary_split" else "Quick B only"
    second = str(uuid4())
    adapter = YukiAgent("http://test", env.device["token"], tmp_path, http=env.http)
    peer = Peer()
    adapter.on_connect(peer)
    try:
        client = await adapter._session(session["session_id"])
        await client.prepare_message("Quick separate question.", request_id=second)
        await adapter._submit(client, second)
        initial = await settled(env, session, second)
        assert initial["work"] is None
        before = await settled(env, session, first)
        query = client.query
        reads = []

        async def race(request):
            current = await query(request)
            reads.append(current)
            if len(reads) == 1:
                if case == "withdraw":
                    url = (
                        f"/client/v1/acp/sessions/{session['session_id']}/requests/{second}/cancel"
                    )
                    (await env.http.post(url, headers=selected(env, session))).raise_for_status()
                else:
                    env.provider._responder = scripted(
                        [
                            ("send", {"text": answer, "reply_to": initial["event_id"]}),
                            ("wait", {"for": [{"message": True}]}),
                        ]
                    )
                    queued = await WorkRepository(database).get(a)
                    await env.app.work_resumer.resume(queued)
            return current

        monkeypatch.setattr(client, "query", race)
        async with asyncio.timeout(6):
            outcome = await adapter._finish(
                client, session["session_id"], _Prompt(second, asyncio.current_task())
            )
        other = await settled(env, session, first)
        assert len(reads) > 1
        assert other["result_event_ids"] == before["result_event_ids"]
        chunks = [u.content.text for _, u in peer.updates]
        assert chunks == ([] if case == "withdraw" else answer.splitlines())
        detail, sent = await _delivered(env, session, a)
        assert [item["text"] for item in sent] == chunks
        assert not detail and not any(item["work_ids"] for item in sent)
        assert outcome.stop_reason == ("cancelled" if case == "withdraw" else "end_turn")
        evidence[case] = {"chunks": chunks, "status": outcome.stop_reason, "isolated": True}
    finally:
        await adapter.close()


@pytest.mark.parametrize("case", ["business", "separate", "moved", "targeted"])
@pytest.mark.parametrize("after_wait", [False, True])
async def test_followup_and_business_deliveries(database, acp_runtime, case, after_wait, evidence):
    """Check the actual requests, visible histories and linked results, by physical event."""
    env = acp_runtime
    session, first, owner = await prepare_resumable_work(env, queue_input=False)
    headers = selected(env, session)
    second = str(uuid4())
    message = {"request_id": second, "text": "OK" if case == "business" else "One more thing"}
    (await env.http.post("/client/v1/messages", headers=headers, json=message)).raise_for_status()
    admission = await settled(env, session, second)
    assert admission["input_disposition"] == "open"
    event = admission["event_id"]
    destination = session
    if case == "moved":
        destination = await new_session(env)
        moved = await env.http.post(
            f"/client/v1/works/{owner}/move",
            headers=headers,
            json={
                "request_id": str(uuid4()),
                "conversation_id": destination["session_id"],
                "previous_id": None,
            },
        )
        moved.raise_for_status()
    business = ["Report part one", "Report part two"]
    prompts = [("send", {"text": "\n".join(business)})]
    aside = []
    if case in {"separate", "moved", "targeted"}:
        aside = ["First brief answer", "More detail", "Last detail"]
        quote = {"reply_to": event}
        if case == "targeted":
            quote["target"] = {"conversation_id": session["session_id"]}
            quote["reply_to"] = float(event)
        prompts.extend(
            [
                ("send", {"text": aside[0], **quote}),
                ("send", {"text": "\n".join(aside[1:]), **quote}),
            ]
        )
    repo = WorkRepository(database)
    if after_wait:
        # The last send is a new operation in the same Work after a rebase.
        await _sleep_and_wake(env, repo, owner, prompts[:-1])
        prompts = prompts[-1:]
    prompts.append(("manage_task", {"action": "finish", "result": "Done"}))
    env.provider._responder = scripted(prompts)
    await env.app.work_resumer.resume(await repo.get(owner))
    original = await settled(env, session, first)
    followup = await settled(env, session, second)
    detail, source = await _delivered(env, session, owner)
    destination_events = []
    if case == "moved":
        _, destination_events = await _delivered(env, destination, owner)
    events = sorted([*source, *destination_events], key=lambda item: item["event_id"])
    primary = [item["event_id"] for item in events if item["text"] in business]
    temporary = [item["event_id"] for item in events if item["text"] in aside]
    evidence[f"business/{case}" + ("/wake" if after_wait else "")] = {
        "original": original["result_event_ids"],
        "followup": followup["result_event_ids"],
        "disposition": followup["input_disposition"],
        "results": [item["event_id"] for item in detail],
        "links": [item["event_id"] for item in events if owner in item["work_ids"]],
        "source": [item["event_id"] for item in source],
        "destination": [item["event_id"] for item in destination_events],
    }
    assert original["work"]["state"] == "completed"
    assert [item["text"] for item in events] == business + aside
    assert [item["event_id"] for item in detail] == primary
    assert all(item["work_ids"] == ([owner] if item["text"] in business else []) for item in events)
    assert original["result_event_ids"] == ([] if case == "moved" else primary)
    # Nothing else will answer a closed aside: what A sent while it was shown is
    # its outcome too. A later round's business sends are not.
    shared = case == "business" and not after_wait
    assert followup["result_event_ids"] == (primary if shared else temporary)
    for request in (original, followup):
        assert (
            sorted(part["event_id"] for plan in request["deliveries"] for part in plan["parts"])
            == request["result_event_ids"]
        )
    if case == "moved":
        assert [item["event_id"] for item in destination_events] == primary
        assert [item["event_id"] for item in source] == temporary


async def _sleep_and_wake(env, repo, owner, prompts):
    env.provider._responder = scripted([*prompts, ("wait", {"for": [{"seconds": 60}]})])
    await env.app.work_resumer.resume(await repo.get(owner))
    assert (await repo.get(owner))["state"] == "waiting_external"
    assert await WorkWaitRepository(repo).deliver_due(now=time.time() + 61) == 1


@pytest.mark.parametrize(
    "case",
    ["withdrawn", "withdrawn_targeted", "different_session", "different_target", "invalid", "huge"],
)
async def test_stale_quote_after_wake(database, acp_runtime, case, evidence):
    env = acp_runtime
    session, first, owner = await prepare_resumable_work(env, queue_input=False)
    headers = selected(env, session)
    second = str(uuid4())
    posted = await env.http.post(
        "/client/v1/messages",
        headers=headers,
        json={"request_id": second, "text": "Brief aside"},
    )
    posted.raise_for_status()
    event = (await settled(env, session, second))["event_id"]
    repo = WorkRepository(database)
    await _sleep_and_wake(env, repo, owner, [])
    quote = {"reply_to": event}
    if case in {"withdrawn", "withdrawn_targeted"}:
        cancelled = await env.http.post(
            f"/client/v1/acp/sessions/{session['session_id']}/requests/{second}/cancel",
            headers=headers,
        )
        cancelled.raise_for_status()
        assert (await settled(env, session, second))["input_disposition"] == "withdrawn"
        if case == "withdrawn_targeted":
            quote["target"] = {"conversation_id": session["session_id"]}
    elif case == "different_session":
        other, request, _ = await prepare_resumable_work(env, queue_input=False)
        quote["reply_to"] = (await settled(env, other, request))["event_id"]
    elif case == "different_target":
        other = await new_session(env)
        quote["target"] = {"conversation_id": other["session_id"]}
    elif case == "huge":
        quote["reply_to"] = 2**63
    else:
        quote["reply_to"] = {"id": event}
    env.provider._responder = scripted(
        [
            ("send", {"text": "Stale reply", **quote}),
            ("manage_task", {"action": "finish", "result": "Done"}),
        ]
    )
    await env.app.work_resumer.resume(await repo.get(owner))
    detail, source = await _delivered(env, session, owner)
    original = await settled(env, session, first)
    evidence[f"stale/{case}"] = {
        "state": original["work"]["state"],
        "original": original["result_event_ids"],
        "source": [row["event_id"] for row in source],
        "results": [row["event_id"] for row in detail],
    }
    assert not detail and not source and not original["result_event_ids"]
    if case in {"different_session", "different_target"}:
        assert not (await _delivered(env, other, owner))[1]
        # Only the refused answer was meant for the aside, so only it stays open.
        assert (await settled(env, session, second))["input_disposition"] == (
            "open" if case == "different_target" else "closed"
        )
    if case in {"invalid", "huge"}:
        assert original["work"]["state"] == "completed"


@pytest.mark.parametrize("operation", ["move", "cancel"])
async def test_notice_borrowing_source_is_not_a_requested_goal(
    operation, database, acp_runtime, evidence
):
    """An observation notice inherits an event but can neither move nor be cancelled as its goal."""
    from yuki.external_agents.delegation import Delegations

    env = acp_runtime
    session, request, a = await prepare_resumable_work(env, queue_input=False)
    repo = WorkRepository(database)
    original = await repo.get(a)
    async with database.immediate_session() as writer:
        await Delegations(database)._notice(writer, original, "end-of-turn", "Turn ended")
        notice = await writer.scalar(select(work.c.id).where(work.c.id != a))
        assert notice
    if operation == "move":
        destination = (await new_session(env))["session_id"]
        response = await env.http.post(
            f"/client/v1/works/{notice}/move",
            headers=selected(env, session),
            json={"request_id": str(uuid4()), "conversation_id": destination},
        )
        # Notice identifiers are UUID5. The HTTP UUID4 route cannot be the
        # only thing protecting the same domain command used by Main.
        assert response.status_code == 422
        from yuki.client_api.errors import ClientError
        from yuki.runtime.work_moves import prepare_move

        async with database.read_session() as reader:
            with pytest.raises(ClientError, match="not_found"):
                await prepare_move(
                    reader,
                    identity=notice,
                    actor=json.loads(original["source_json"])["actor_person_id"],
                    destination=destination,
                    previous=None,
                    command_key="move-notice",
                )
    else:
        response = await env.http.post(
            f"/client/v1/acp/sessions/{session['session_id']}/requests/{request}/cancel",
            headers=selected(env, session),
        )
        assert response.status_code == 200
        assert response.json()["data"]["cancelled_work_ids"] == [a]
    assert (await repo.get(notice))["state"] == "queued"
    status = await settled(env, session, request)
    assert [item["work_id"] for item in status["works"]] == [a]
    evidence["notice/" + operation] = {"notice": "queued", "requested": 1}


# Before the first confirmed physical event, the plan must already belong to
# the explicit aside. A refusal can reopen the input, and a later answer can
# replace its first effect key. Neither changes the earlier attempt's owner.
# The ordinary unquoted sends in test_followup_and_business_deliveries are
# the control for a closed request and a Work that has moved to another session.
@pytest.mark.parametrize("case", ["sent", "refused", "retry", "partial", "moved"])
async def test_temporary_plan_is_attached_before_confirmation(
    database, acp_runtime, monkeypatch, evidence, case
):
    from yuki.social.models import SocialError

    env = acp_runtime
    session, first, owner = await prepare_resumable_work(env, queue_input=False)
    headers = selected(env, session)
    second = str(uuid4())
    submitted = await env.http.post(
        "/client/v1/messages", headers=headers, json={"request_id": second, "text": "Aside B"}
    )
    submitted.raise_for_status()
    event = (await settled(env, session, second))["event_id"]
    if case == "moved":
        target = await new_session(env)
        move = await env.http.post(
            f"/client/v1/works/{owner}/move",
            headers=headers,
            json={
                "request_id": str(uuid4()),
                "conversation_id": target["session_id"],
                "previous_id": None,
            },
        )
        move.raise_for_status()

    async def states(request):
        result = await settled(env, session, request)
        return [[part["status"] for part in plan["parts"]] for plan in result["deliveries"]]

    before = []
    send = env.app.social_service._effect

    async def pause(name, args, context, *rest, **kwargs):
        if context.sequence_part_index == 0:
            before.append([await states(first), await states(second)])
            if len(before) == 1 and case in {"refused", "retry"}:
                raise SocialError("prepared_route_changed")
        if context.sequence_part_index == 1 and case == "partial":
            raise SocialError("prepared_route_changed")
        return await send(name, args, context, *rest, **kwargs)

    monkeypatch.setattr(env.app.social_service, "_effect", pause)
    steps = [("send", {"text": "first\nsecond", "reply_to": event})]
    if case == "retry":
        steps.append(("send", {"text": "replacement\nanswer", "reply_to": event}))
    steps.append(("wait", {"for": [{"message": True}]}))
    env.provider._responder = scripted(steps)
    repo = WorkRepository(database)
    await env.app.work_resumer.resume(await repo.get(owner))
    after = [await states(first), await states(second)]
    evidence[f"original-plan/{case}"] = {"before": before, "after": after}
    prepared = ["not_sent", "not_sent"]
    completed = ["succeeded", "succeeded"]
    expected = {
        "refused": [prepared],
        "retry": [prepared, completed],
        "partial": [["succeeded", "not_sent"]],
    }.get(case, [completed])
    assert before == [[[], [prepared] * (index + 1)] for index in range(len(expected))]
    assert after == [[], expected]
