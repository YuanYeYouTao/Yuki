"""Cancellation joins the original scheduler activation's admitted local delivery."""

import asyncio
import json
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from tests.integration.test_acp_runtime_integration import acp_runtime as acp_runtime
from tests.integration.test_acp_runtime_integration import new_session, selected, settled
from tests.unit.test_client_api import bearer

import yuki.client_api.prompts as prompt_service
from yuki.domain.messages import ChatResponse, ToolCall, ToolFunction
from yuki.runtime.subagent_repository import SubagentRepository
from yuki.runtime.work_management import manage_work
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import work


def scripted(steps):
    responses = iter(steps)

    def respond(_request):
        name, arguments = next(responses)
        return ChatResponse(
            content="",
            latency_seconds=0,
            tool_calls=(ToolCall(str(uuid4()), ToolFunction(name, json.dumps(arguments))),),
        )

    return respond


async def prepare_resumable_work(env, *, queue_input=True):
    session = await new_session(env)
    request_id = str(uuid4())
    env.provider._responder = scripted(
        [
            ("manage_task", {"action": "start", "goal": "Preserve original ACP cancellation"}),
            ("wait", {"for": [{"message": True}]}),
        ]
    )
    submitted = await env.http.post(
        "/client/v1/messages",
        headers=selected(env, session),
        json={"request_id": request_id, "text": "Start the original ACP Work"},
    )
    assert submitted.status_code == 200, submitted.text
    original = await settled(env, session, request_id)
    work_id = original["work"]["work_id"]
    assert original["work"]["state"] == "waiting_user"
    if queue_input:
        accepted = await env.http.post(
            f"/client/v1/works/{work_id}/inputs",
            headers=selected(env, session),
            json={"request_id": str(uuid4()), "text": "Use Taipei"},
        )
        assert accepted.status_code == 200, accepted.text
    env.provider._responder = scripted(
        [
            ("send", {"text": "Already claimed ACP result"}),
            ("manage_task", {"action": "finish", "result": "Done"}),
        ]
    )
    return session, request_id, work_id


async def parent_ending(repository, lease, work_id, child_id, *, completed):
    """Exercise both histories without manufacturing a terminal state.

    A paused child can be resumed independently after a real parent completion.
    That is also the shape an older server may leave before its first worker
    claim. A child still queued today instead defers that same parent decision.
    """
    if completed:
        child = await repository.get(child_id)
        async with repository.database.immediate_session() as writer:
            version, _ = await manage_work(writer, child_id, child["revision"], "pause")
    await repository.accept_control(
        lease, work_id, {"action": "complete", "call_key": "parent-done", "result": "retained"}
    )
    parent = await repository.get(work_id)
    parent = await repository.transition(lease, work_id, parent["revision"], "completed")
    if completed:
        assert parent["state"] == "completed"
        assert json.loads(parent["checkpoint_json"])["sync_result"] == "retained"
        async with repository.database.immediate_session() as writer:
            await manage_work(writer, child_id, version, "resume")
    else:
        assert parent["state"] == "waiting_external"
        assert parent["reason"] == "work_owned_execution_pending"
    assert (await repository.get(child_id))["state"] == "queued"
    return parent


@pytest.mark.parametrize("cancel_waiter", [False, True])
@pytest.mark.parametrize("work_kind", ["root", "child", "completed_parent", "deferred_parent"])
async def test_cancel_joins_original_work_tree_and_flushes_already_claimed_send(
    acp_runtime, database, monkeypatch, cancel_waiter, work_kind
):
    env = acp_runtime
    session, request_id, work_id = await prepare_resumable_work(
        env, queue_input=work_kind in {"root", "child"}
    )
    claimed, release = asyncio.Event(), asyncio.Event()
    receipt_result = env.app.social_service._receipt_result

    async def wait_after_local_commit(receipt, context):
        result = await receipt_result(receipt, context)
        assert receipt.status == "succeeded" and receipt.event_id is not None
        # The local publication and delivery intent have committed. Keep the
        # original activation alive while cancellation joins its completion.
        claimed.set()
        await release.wait()
        return result

    monkeypatch.setattr(env.app.social_service, "_receipt_result", wait_after_local_commit)
    cancelled = asyncio.Event()
    manage, commit = prompt_service.manage_work, AsyncSession.commit

    async def mark_cancel(writer, *args, **kwargs):
        result = await manage(writer, *args, **kwargs)
        writer.info["original_acp_work_cancelled"] = True
        return result

    async def committed(writer):
        await commit(writer)
        if writer.info.pop("original_acp_work_cancelled", False):
            cancelled.set()

    monkeypatch.setattr(prompt_service, "manage_work", mark_cancel)
    monkeypatch.setattr(AsyncSession, "commit", committed)
    execution_id = work_id
    repository = WorkRepository(database)
    if work_kind != "root":
        parent = await repository.get(work_id)
        lease = await repository.acquire(parent["conversation_id"], parent["generation"])
        execution_id = await SubagentRepository(repository).start(
            lease,
            work_id,
            str(uuid4()),
            {"goal": "Send the original ACP child result"},
            admission_enabled=True,
        )
        if work_kind in {"completed_parent", "deferred_parent"}:
            parent = await parent_ending(
                repository, lease, work_id, execution_id, completed=work_kind == "completed_parent"
            )
        await repository.release(lease)
        await env.app.subagent_execution.prepare()
        owners = [asyncio.create_task(env.app.subagent_execution.run(execution_id))]
    else:
        owners = await env.app.work_scheduler.dispatch_once()
    assert len(owners) == 1
    cancellation = None
    try:
        async with asyncio.timeout(15):
            await claimed.wait()
            if work_kind != "root":
                assert not env.app.runtime.bindings.completions(work_id)
                assert env.app.runtime.bindings.completions(execution_id)
            cancellation = asyncio.create_task(
                env.http.post(
                    f"/client/v1/acp/sessions/{session['session_id']}/requests/{request_id}/cancel",
                    headers=bearer(env.device["token"]),
                )
            )
            await cancelled.wait()
            pending = await env.http.get(
                f"/client/v1/requests/{request_id}", headers=selected(env, session)
            )
            facts = pending.json()["data"]
            assert facts["turn"]["state"] == "ended"
            expected_state = "completed" if work_kind == "completed_parent" else "cancelled"
            assert facts["work"]["state"] == expected_state
            assert facts["work"]["active"] is True
            assert not cancellation.done()
            assert len(facts["result_event_ids"]) == 1
            completions = env.app.runtime.bindings.completions(execution_id)
            if cancel_waiter:
                cancellation.cancel()
            assert all(not completed.done() for completed in completions)
            release.set()
            if cancel_waiter:
                with pytest.raises(asyncio.CancelledError):
                    await cancellation
                response = await env.http.post(
                    f"/client/v1/acp/sessions/{session['session_id']}/requests/{request_id}/cancel",
                    headers=bearer(env.device["token"]),
                )
            else:
                response = await cancellation
            assert response.status_code == 200, response.text
            finished = response.json()["data"]
            assert finished["cancelled"]
            assert finished["work"]["state"] == expected_state
            assert finished["work"]["active"] is False
            assert len(finished["result_event_ids"]) == 1
            await asyncio.gather(*owners)
            assert all(completed.done() and not completed.cancelled() for completed in completions)
            assert not env.app.runtime.bindings.completions(work_id)
            assert not env.app.runtime.bindings.completions(execution_id)
            assert (await repository.get(execution_id))["state"] == "cancelled"
            if work_kind == "completed_parent":
                unchanged = await repository.get(work_id)
                assert unchanged["state"] == parent["state"]
                assert unchanged["revision"] == parent["revision"]
            repeated = await env.http.post(
                f"/client/v1/acp/sessions/{session['session_id']}/requests/{request_id}/cancel",
                headers=bearer(env.device["token"]),
            )
            assert repeated.json()["data"] == finished
    finally:
        release.set()
        await asyncio.gather(*owners)
        if cancellation is not None and not cancellation.cancelled():
            await cancellation


@pytest.mark.parametrize("completed", [True, False])
async def test_cancel_completed_parent_stops_only_its_child_model(
    acp_runtime, database, monkeypatch, completed
):
    env = acp_runtime
    repository = WorkRepository(database)
    prompts = []
    for _ in range(2):
        session, request_id, work_id = await prepare_resumable_work(env, queue_input=False)
        parent = await repository.get(work_id)
        lease = await repository.acquire(parent["conversation_id"], parent["generation"])
        child_id = await SubagentRepository(repository).start(
            lease,
            work_id,
            str(uuid4()),
            {"goal": "Keep this original child's model separate"},
            admission_enabled=True,
        )
        parent = await parent_ending(repository, lease, work_id, child_id, completed=completed)
        await repository.release(lease)
        prompts.append((session, request_id, parent, child_id))
    entered = {child_id: asyncio.Event() for _, _, _, child_id in prompts}
    cancelled = {child_id: asyncio.Event() for _, _, _, child_id in prompts}
    release = asyncio.Event()

    async def wait_in_model(request):
        env.provider.requests.append(request)
        child_id = next(identity for identity in entered if identity in str(request.messages))
        entered[child_id].set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled[child_id].set()
            raise
        return ChatResponse(content="Completed the independent child model", latency_seconds=0)

    monkeypatch.setattr(env.provider, "complete", wait_in_model)
    await env.app.subagent_execution.prepare()
    owners = [
        asyncio.create_task(env.app.subagent_execution.run(child_id))
        for _, _, _, child_id in prompts
    ]
    try:
        async with asyncio.timeout(15):
            await asyncio.gather(*(event.wait() for event in entered.values()))
            request_count = len(env.provider.requests)
            session, request_id, parent, child_id = prompts[0]
            response = await env.http.post(
                f"/client/v1/acp/sessions/{session['session_id']}/requests/{request_id}/cancel",
                headers=bearer(env.device["token"]),
            )
            assert response.status_code == 200, response.text
            facts = response.json()["data"]
            assert facts["cancelled"]
            assert facts["work"]["state"] == ("completed" if completed else "cancelled")
            assert facts["work"]["active"] is False
            assert not facts["result_event_ids"]
            assert cancelled[child_id].is_set()
            assert len(env.provider.requests) == request_count
            assert (await repository.get(child_id))["state"] == "cancelled"
            after = await repository.get(parent["id"])
            if completed:
                assert after["state"] == parent["state"]
                assert after["revision"] == parent["revision"]
                assert after["checkpoint_json"] == parent["checkpoint_json"]
            else:
                assert after["state"] == "cancelled"
                assert after["revision"] > parent["revision"]
                assert "accepted_control" not in json.loads(after["checkpoint_json"])
            other_session, other_request_id, _, other_child = prompts[1]
            assert not owners[1].done() and not cancelled[other_child].is_set()
            assert (await repository.get(other_child))["state"] == "running"
            other = await env.http.get(
                f"/client/v1/requests/{other_request_id}", headers=selected(env, other_session)
            )
            assert other.json()["data"]["work"]["active"] is True
            assert not release.is_set()
            release.set()
            await asyncio.gather(*owners)
            assert (await repository.get(other_child))["state"] == "completed"
    finally:
        release.set()
        await asyncio.gather(*owners)


async def test_results_use_a_new_snapshot_after_the_original_activation_exits(
    acp_runtime, monkeypatch
):
    env = acp_runtime
    session, request_id, work_id = await prepare_resumable_work(env)
    claimed, release = asyncio.Event(), asyncio.Event()
    append_delivery = env.app.social_service._append_delivery

    async def wait_before_local_append(*args, **kwargs):
        # Retain a reader snapshot before the original atomic publication.
        claimed.set()
        await release.wait()
        return await append_delivery(*args, **kwargs)

    monkeypatch.setattr(env.app.social_service, "_append_delivery", wait_before_local_append)
    owners = await env.app.work_scheduler.dispatch_once()
    assert len(owners) == 1
    projection = env.app.client_api.prompts.projection

    async def finish_after_snapshot(*args, **kwargs):
        # Exercise an actual retained WAL snapshot before the send can commit.
        reader = args[0]
        assert await reader.scalar(select(work.c.state).where(work.c.id == work_id)) == "running"
        release.set()
        await asyncio.gather(*owners)
        facts = await projection(*args, **kwargs)
        assert facts["work"]["work_id"] == work_id
        assert facts["work"]["active"] is False
        return facts

    try:
        async with asyncio.timeout(15):
            await claimed.wait()
            monkeypatch.setattr(env.app.client_api.prompts, "projection", finish_after_snapshot)
            response = await env.http.get(
                f"/client/v1/requests/{request_id}", headers=selected(env, session)
            )
            assert response.status_code == 200, response.text
            facts = response.json()["data"]
            assert facts["work"]["active"] is False
            assert len(facts["result_event_ids"]) == 1
    finally:
        release.set()
        await asyncio.gather(*owners)
