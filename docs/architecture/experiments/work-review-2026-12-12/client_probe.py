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

Use synthetic sessions, devices, prompts and a scripted model. Exercise the real
ASGI routes, gateway, SQLite, WorkResumer and cancellation service. Resume the
original Work explicitly to control the interleaving. No client UI or live
transport. This captures the current implementation, not desired user intent.
"""

import asyncio
import json
import os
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

ARTIFACT = Path(__file__).with_name("client.json")
CASES = ("handoff_prompt", "handoff_work", "supplement_prompt", "before_handoff", "handoff_finish")


@pytest.fixture(scope="module")
def evidence():
    facts = {}
    yield facts
    if set(facts) == set(CASES):
        payload = json.dumps(facts, indent=2, sort_keys=True) + "\n"
        if os.environ.get("RECORD_CLIENT") == "1":
            ARTIFACT.write_text(payload, encoding="utf-8")
        assert ARTIFACT.read_text(encoding="utf-8") == payload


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
            before = await finish_view()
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
        evidence[case] = {
            "first_receipt_also_in_second_request": set(initial["result_event_ids"]).issubset(
                fresh["result_event_ids"]
            ),
            "second_result_count": len(fresh["result_event_ids"]),
            "first_reader_while_B_queued": before,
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
