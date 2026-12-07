"""Durable recovery must never spend another model request or resend acceptance."""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update
from tests.conftest import build_harness, make_settings
from tests.support.runtime_wire import install_wire
from tests.support.social_identity_cases import social_env
from tests.support.work_session import WorkSession, invoke_tool
from tests.support.work_sources import message_source

from yuki.capabilities.results import ToolExecutionResult, ToolResultBudgeter
from yuki.concurrency import RequestCancelledError
from yuki.conversation.canonical_db_models import CanonicalConversationModel
from yuki.domain.messages import ChatMessage, ChatRequest, ToolCall, ToolFunction
from yuki.gateway.registry import RegistryClosed
from yuki.identity.routing import RouteSendError
from yuki.llm.base import LLMUnavailableError
from yuki.llm.fake import FakeLLMProvider
from yuki.model_runtime.dispatch_guard import model_dispatch_guard
from yuki.model_runtime.models import ModelTask
from yuki.runtime.activation_outcome import ExitReason
from yuki.runtime.delivery_intents import record, reserve
from yuki.runtime.lease_heartbeat import supervise_lease
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_journal import JournalUnavailable
from yuki.runtime.work_recovery_schema import deliveries, recovery
from yuki.runtime.work_repository import WorkConflict, WorkRepository
from yuki.runtime.work_schema_v1 import effects, journal, scope
from yuki.runtime.work_supervisor import recover_failure
from yuki.services.turn_transcript import TurnTranscript
from yuki.tool_results.artifacts import ToolArtifactRepository


async def setup(database, tmp_path):
    env = await social_env(database, tmp_path)
    repo = WorkRepository(database)
    lease = await repo.acquire(env.context.conversation_id, 1)

    async def validate():
        assert await repo.valid(lease)

    control = WorkControl(
        repo,
        lease,
        "delivery-test",
        message_source(trigger_event_id=1),
        validate,
        deployment=WorkDeployment(),
    )
    control.current = await repo.accept(
        lease, source_key="delivery-test", source=message_source(), goal="deliver"
    )
    control.session = WorkSession(control, "contract")
    await control.session.restore(TurnTranscript((ChatMessage("user", "deliver"),)))
    return control


@pytest.mark.asyncio
async def test_disconnected_presence_queues_original_work_without_error_notice(database, tmp_path):
    control = await setup(database, tmp_path)
    try:
        raise RouteSendError("original_presence_unavailable") from RegistryClosed("disconnected")
    except RouteSendError as disconnected:
        outcome = await recover_failure(control, disconnected)
    assert outcome.reason is ExitReason.RETRY
    assert outcome.failure and outcome.failure.code == "gateway_disconnected"
    assert control.current and control.current["state"] == "queued"
    async with database.read_session() as session:
        saved = (
            await session.execute(
                select(recovery.c.exit_reason, recovery.c.attempts).where(
                    recovery.c.work_id == control.current["id"]
                )
            )
        ).one()
        notices = await session.scalar(
            select(deliveries.c.id).where(
                deliveries.c.work_id == control.current["id"], deliveries.c.kind == "notice"
            )
        )
    assert saved == ("retry", 1)
    assert notices is None


@pytest.mark.parametrize(
    "failure", [LLMUnavailableError, asyncio.CancelledError, RequestCancelledError]
)
async def test_repeated_transient_failure_preserves_retained_boundary_and_can_complete(
    database, tmp_path, failure
):
    control = await setup(database, tmp_path)
    identity = control.current["id"]
    await control.repository.checkpoint(control.lease, identity, None, models=1)
    control.current = await control.repository.get(identity)
    await control.session.save("paired")
    for _ in range(5):
        outcome = await recover_failure(control, failure("temporary interruption"))
        assert outcome.reason is ExitReason.RETRY
        assert control.current["id"] == identity
        assert control.current["state"] == "queued"
        assert control.current["model_requests"] == 1
    async with database.read_session() as session:
        assert (
            await session.scalar(select(recovery.c.attempts).where(recovery.c.work_id == identity))
            == 5
        )
        assert (
            await session.scalar(select(deliveries.c.id).where(deliveries.c.work_id == identity))
            is None
        )
    resumed = WorkSession(control, "contract")
    await resumed.restore(TurnTranscript((ChatMessage("user", "current source"),)))
    control.session = resumed
    control.settled = False
    await control.complete_final("finished", "recovered-final")
    await control.settle(pending_inputs=False)
    assert control.current["id"] == identity and control.current["state"] == "completed"
    assert control.current["model_requests"] == 1


@pytest.mark.parametrize("cancel", ["provider", "owner", "lease"])
async def test_model_cancellation_preserves_original_owner_and_lease_failure(
    database, tmp_path, cancel
):
    control = await setup(database, tmp_path)
    identity = control.current["id"]
    await control.repository.checkpoint(control.lease, identity, None, models=1)
    await control.session.save("paired")
    original_work = await control.repository.get(identity)
    async with database.read_session() as reader:
        original_journal = (
            (await reader.execute(select(journal).where(journal.c.work_id == identity)))
            .mappings()
            .one()
        )
    provider = FakeLLMProvider()
    harness = build_harness(database, make_settings(database.url), provider)
    chat = harness.processor._chat
    client, wire = install_wire(chat, provider, "chat_completions")
    preparing, proceed = asyncio.Event(), asyncio.Event()

    async def admit():
        preparing.set()
        await proceed.wait()

    async def invoke():
        async with supervise_lease(
            lambda: control.repository.renew(control.lease),
            lambda: control.repository.lease_expiry(control.lease),
            interval=0.01,
        ):
            with model_dispatch_guard(admit):
                return await harness.concurrency.run_llm(
                    control.lease.conversation_id,
                    lambda: chat.runtime.runner._models.execute(
                        ModelTask.CHAT_AGENT,
                        ChatRequest(messages=(ChatMessage("user", "original task"),)),
                    ),
                )

    running = asyncio.create_task(invoke())
    try:
        await asyncio.wait_for(preparing.wait(), 2)
        if cancel == "provider":
            assert await harness.concurrency.cancel(control.lease.conversation_id)
            expected = RequestCancelledError
        elif cancel == "owner":
            running.cancel("original activation shutdown")
            expected = asyncio.CancelledError
        else:
            await control.repository.release(control.lease)
            expected = WorkConflict
        with pytest.raises(expected) as caught:
            await asyncio.wait_for(running, 2)
        if cancel == "provider":
            assert caught.value.diagnostics["physical_request_count"] == 0
            assert caught.value.diagnostics["unknown_usage_request_count"] == 0
        elif cancel == "owner":
            assert caught.value.args == ("original activation shutdown",)
        else:
            assert caught.value.code == "work_heartbeat_lease_obsolete"
        assert not harness.concurrency.is_processing(control.lease.conversation_id)
        assert wire == provider.requests == []
        assert await control.repository.get(identity) == original_work
        async with database.read_session() as reader:
            assert (
                (await reader.execute(select(journal).where(journal.c.work_id == identity)))
                .mappings()
                .one()
            ) == original_journal
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        await client.aclose()


@pytest.mark.parametrize("failure", ["capacity", "uncertain", "cancel"])
async def test_artifact_publication_failure_preserves_typed_effect_without_replaying_business(
    database, tmp_path, failure
):
    control = await setup(database, tmp_path)
    identity = control.current["id"]
    call = ToolCall("mutate-once", ToolFunction("fixture_mutation", "{}"))
    session = control.session
    session.transcript.append(ChatMessage("assistant", "", tool_calls=(call,)))
    await session.save("response", (call,))
    key = session.call_key(call.id)
    artifacts = ToolArtifactRepository(
        database, tmp_path / "artifacts", retention_seconds=60, max_artifact_bytes=1
    )
    budgeter = ToolResultBudgeter(max_characters=1, artifacts=artifacts)
    executions = 0

    async def business():
        nonlocal executions
        executions += 1
        outcome = ToolExecutionResult(
            ok=True,
            mutation_committed=True,
            uncertain=failure == "uncertain",
            provider_id="fixture",
            tool_name="fixture_mutation",
            data={"actual_result": "already committed"},
        )
        if failure == "cancel":
            from yuki.runtime.effect_outcomes import current_result_capture

            current_result_capture.get().outcome = outcome
            raise asyncio.CancelledError("cancelled after confirmed effect")
        return (await budgeter.render(outcome)).text

    if failure != "cancel":
        result = await invoke_tool(session, call, business)
        assert json.loads(result)["artifact_error"] == "tool_artifact_capacity"
        # The commit state stays typed; an uncertain effect is shown as unknown.
        assert "mutation_committed" not in json.loads(result)
        assert (json.loads(result).get("status") == "unknown") is (failure == "uncertain")
        # Optional storage loss now returns the actual bounded result. Reuse
        # that original accepted response even when the effect is uncertain.
        assert await invoke_tool(session, call, business) == result
    if failure == "capacity":
        session.transcript.append_result(call.id, result)
        await session.save("paired")
        await control.complete_final("business effect completed", "completed-after-artifact-error")
        await control.settle(pending_inputs=False)
        assert control.current["state"] == "completed"
    elif failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await invoke_tool(session, call, business)
    assert executions == 1
    if failure == "cancel":
        replayed = await invoke_tool(session, call, business)
        assert json.loads(replayed)["replay_forbidden"] is True
        assert executions == 1
    async with database.read_session() as reader:
        receipt = (
            await reader.execute(
                select(effects.c.state, effects.c.receipt_json).where(effects.c.effect_key == key)
            )
        ).one()
    assert receipt[0] == "accepted"
    original = json.loads(receipt[1])["outcome"]
    assert original["mutation_committed"] is True
    assert original["uncertain"] is (failure == "uncertain")
    assert (await control.repository.get(identity))["tool_calls"] == 1


async def change_prompt_source(database, conversation_id):
    async with database.immediate_session() as session:
        await session.execute(
            update(CanonicalConversationModel)
            .where(CanonicalConversationModel.id == conversation_id)
            .values(prompt_source_revision=CanonicalConversationModel.prompt_source_revision + 1)
        )


@pytest.mark.asyncio
async def test_source_change_rebases_retained_work_before_any_effect(database, tmp_path):
    control = await setup(database, tmp_path)
    assert control.session is not None and control.current is not None
    original_id = control.current["id"]
    original_chain = control.session.transcript.chain_id
    await control.session.save("paired")
    await control.repository.checkpoint(control.lease, original_id, None, models=1)
    control.current = await control.repository.get(original_id)
    await change_prompt_source(database, control.lease.conversation_id)

    with pytest.raises(WorkConflict, match="work_journal_source_changed") as caught:
        await control.session.save("response")
    outcome = await recover_failure(control, caught.value)
    assert outcome.reason is ExitReason.RETRY
    assert outcome.failure and outcome.failure.code == "work_journal_source_changed"
    assert control.current["id"] == original_id and control.current["state"] == "queued"
    async with database.read_session() as session:
        row = (
            await session.execute(
                select(recovery.c.failure_json, recovery.c.exit_reason).where(
                    recovery.c.work_id == original_id
                )
            )
        ).one()
        notice = await session.scalar(
            select(deliveries.c.id).where(deliveries.c.work_id == original_id)
        )
    assert row[1] == "retry" and json.loads(row[0])["code"] == "work_journal_source_changed"
    assert notice is None

    resumed = WorkSession(control, "contract")
    await resumed.restore(TurnTranscript((ChatMessage("user", "current source"),)))
    assert resumed.transcript.chain_id != original_chain
    assert resumed.progress["chain_links"][0]["reason"] == "source_changed"
    assert resumed.transcript.request().messages[0].content == "current source"


@pytest.mark.asyncio
async def test_source_change_after_accepted_automation_preserves_receipt_without_replay(
    database, tmp_path
):
    control = await setup(database, tmp_path)
    assert control.session is not None and control.current is not None
    original_id = control.current["id"]
    call = ToolCall("create-once", ToolFunction("manage_schedule", '{"action": "create"}'))
    control.session.transcript.append(ChatMessage("assistant", "", tool_calls=(call,)))
    await control.session.save("response", (call,))
    invoke = AsyncMock(return_value='{"ok":true,"automation_id":93}')
    original_key = control.session.call_key(call.id)
    await invoke_tool(control.session, call, invoke)
    await change_prompt_source(database, control.lease.conversation_id)

    with pytest.raises(WorkConflict, match="work_journal_source_changed") as caught:
        await control.session.save("response")
    outcome = await recover_failure(control, caught.value)
    assert outcome.reason is ExitReason.RETRY
    assert outcome.failure and outcome.failure.code == "work_journal_source_changed"
    assert outcome.failure.retryable is True
    assert control.current["id"] == original_id and control.current["state"] == "queued"
    resumed = WorkSession(control, "contract")
    await resumed.restore(TurnTranscript((ChatMessage("user", "current source"),)))
    assert any(
        item.get("ok") and item.get("effect_key") == original_key for item in control.known_effects
    )
    invoke.assert_awaited_once()
    async with database.read_session() as session:
        saved = (
            await session.execute(
                select(recovery.c.failure_json, recovery.c.exit_reason).where(
                    recovery.c.work_id == original_id
                )
            )
        ).one()
        notice = await session.scalar(
            select(deliveries.c.payload_json).where(
                deliveries.c.work_id == original_id, deliveries.c.kind == "notice"
            )
        )
        effect = await session.scalar(
            select(effects.c.state).where(effects.c.effect_key == original_key)
        )
    assert saved[1] == "retry"
    assert json.loads(saved[0])["code"] == "work_journal_source_changed"
    assert notice is None
    assert effect == "accepted"
    control.session = resumed
    control.settled = False
    await control.complete_final("automation created", "recovered-final")
    await control.settle(pending_inputs=False)
    assert control.current["id"] == original_id and control.current["state"] == "completed"
    invoke.assert_awaited_once()


@pytest.mark.asyncio
async def test_source_change_never_lets_expired_owner_commit_recovery(database, tmp_path):
    control = await setup(database, tmp_path)
    assert control.current is not None
    async with database.immediate_session() as session:
        await session.execute(
            update(scope)
            .where(scope.c.conversation_id == control.lease.conversation_id)
            .values(lease_until=0)
        )
    with pytest.raises(WorkConflict, match="work_journal_source_changed"):
        await recover_failure(control, WorkConflict("work_journal_source_changed"))
    async with database.read_session() as session:
        assert (
            await session.scalar(
                select(recovery.c.work_id).where(recovery.c.work_id == control.current["id"])
            )
            is None
        )


@pytest.mark.asyncio
async def test_committed_cancellation_is_read_before_lease_guarded_effects(database, tmp_path):
    control = await setup(database, tmp_path)
    identity = control.current["id"]
    await control.repository.cancel(control.lease.conversation_id)
    assert not await control.repository.valid(control.lease)
    outcome = await recover_failure(control, WorkConflict("work_journal_source_changed"))
    assert outcome.reason is ExitReason.CANCELLED
    assert outcome.work_id == identity
    assert control.current["state"] == "cancelled"
    async with database.read_session() as session:
        assert (
            await session.scalar(select(recovery.c.work_id).where(recovery.c.work_id == identity))
        ) is None
        assert (
            await session.scalar(select(deliveries.c.id).where(deliveries.c.work_id == identity))
        ) is None


@pytest.mark.asyncio
async def test_delivery_reservations_are_idempotent_and_fence_replay(database, tmp_path):
    control = await setup(database, tmp_path)
    await reserve(control, "previous", "final", {}, count=16)
    await reserve(control, "previous", "final", {}, count=16)
    assert control.current["sent_messages"] == 16
    with pytest.raises(WorkConflict, match="intent_conflict"):
        await reserve(control, "previous", "final", {}, count=17)
    for state in ("dispatching", "unknown", "accepted"):
        key = f"guard-{state}"
        await reserve(control, key, "final", {})
        await record(control, key, state, {})
        with pytest.raises(WorkConflict, match="replay_forbidden"):
            await reserve(control, key, "final", {})
    for count in (0, -1, True):
        with pytest.raises(WorkConflict, match="message_count_invalid"):
            await reserve(control, "invalid", "final", {}, count=count)


@pytest.mark.asyncio
async def test_missing_used_history_is_not_a_fresh_chain(database, tmp_path):
    control = await setup(database, tmp_path)
    await control.repository.checkpoint(control.lease, control.current["id"], None, models=1)
    with pytest.raises(JournalUnavailable, match="work_journal_missing"):
        await WorkSession(control, "contract").restore(TurnTranscript(()))


@pytest.mark.asyncio
async def test_prepared_input_wins_race_with_wait_commit(database, tmp_path):
    control = await setup(database, tmp_path)
    identity = control.current["id"]
    await control.repository.enqueue(
        control.lease.conversation_id,
        control.lease.generation,
        "late-ready-input",
        kind="message",
        work_id=identity,
        ready=True,
    )
    # The supervisor inspected the mailbox before preparation completed.
    control.ending = "waiting_external"
    await control.settle(pending_inputs=False)
    assert control.current["state"] == "queued"
    assert control.outcome.reason.value == "waiting_input"


@pytest.mark.parametrize("paid", [3, None])
async def test_pulse_failure_keeps_interrupted_activation_request_count(paid):
    """Failure cases: the pulse error replaces the interrupted activation's
    cancellation and drops its paid request count; or a count is invented
    when the activation recorded none."""
    import time

    from yuki.runtime.activation_outcome import record_model_requests, recorded_model_requests

    async def renew():
        raise RuntimeError("renewal failed")

    async def expiry():
        return time.time() + 60

    async def activation():
        async with supervise_lease(renew, expiry, interval=0.01):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError as exc:
                if paid is not None:
                    record_model_requests(exc, paid)
                raise

    with pytest.raises(RuntimeError) as raised:
        await asyncio.wait_for(activation(), 2)
    assert recorded_model_requests(raised.value) == paid
