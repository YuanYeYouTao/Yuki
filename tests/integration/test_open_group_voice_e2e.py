"""#800: pay for speech only once an input has a consumer.

Before implementation the open floor transcribes every recording. Moving ASR
must not swallow a direct answer, publish an unprepared wait, lose a merged
voice, silently promote a failed implicit input or let an old invitation
authorize a changed source. See docs/history/2026-12/voice-admission.md.
"""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select, update
from tests.conftest import MemorySender
from tests.support.event_seed import seed_scoped_event
from tests.support.semantic_participation_host_helpers import _host, _item
from tests.unit.test_auto_reply_merge import (
    VOICE_REQUIREMENT,
    _admissions,
    _hold_worker_window,
    _open_group_scene,
    _original_wait,
    _voice,
    _wait_for_worker,
)
from yuki_participation.self_report import SelfDelta, SelfReport

from yuki.asr.provider import ASRError
from yuki.conversation.initiative_sources import source_revision
from yuki.identity.db_models import CanonicalSpaceModel
from yuki.llm.fake import FakeLLMProvider
from yuki.persistence.models import ChatEventModel
from yuki.services.participation_feedback import admission_unit_binding


async def originals(database):
    async with database.read_session() as reader:
        return list(
            await reader.scalars(
                select(ChatEventModel.audio_transcript)
                .where(ChatEventModel.direction == "inbound")
                .order_by(ChatEventModel.id)
            )
        )


def save(name, **facts):
    path = Path("test-results/speed") / f"voice-{name}.json"
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(json.dumps(facts, sort_keys=True, indent=2) + "\n")


def provider_calls(processor, monkeypatch):
    """Exercise actual ASR selection, queue and errors with local audio and provider."""
    transcribe = AsyncMock(return_value=VOICE_REQUIREMENT)
    monkeypatch.setattr("yuki.asr.service.prepare_audio", AsyncMock(return_value=b"normalized"))
    service = processor._asr
    service._provider = SimpleNamespace(container="mp3", transcribe=transcribe)
    service._resolver.resolve_audio = AsyncMock(return_value=SimpleNamespace(content=b"source"))
    return transcribe


@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("semantic", [False, True])
async def test_observation_cannot_announce_asr_failure(
    database, tmp_path, monkeypatch, automatic, semantic
):
    model, sender = FakeLLMProvider(), MemorySender()
    _, harness, worker, message = await _open_group_scene(
        database,
        tmp_path,
        model,
        debounce=0,
        conversation_auto_reply_enabled=automatic,
        conversation_semantic_participation_enabled=semantic,
    )
    errors = ["not_configured", "timeout", "no_speech"]
    calls = provider_calls(harness.processor, monkeypatch)
    calls.side_effect = [ASRError(e) for e in [*errors, "not_configured"]]
    seeded = len(await originals(database))
    try:
        passive = [
            await harness.processor.handle(_voice(message(i, "")), sender) for i in range(1, 4)
        ]
        before = sender.calls
        direct = await harness.processor.handle(_voice(message(4, "", mention=True)), sender)
        facts = dict(
            originals=len(await originals(database)) - seeded,
            provider_calls=calls.await_count,
            reasons=[result.reason for result in passive],
            passive_sends=before,
            direct_sends=sender.calls - before,
            admissions=len(await _admissions(database)),
            requests=len(model.requests),
        )
        save(f"auto-{automatic}-semantic-{semantic}", **facts)
        assert facts["originals"] == 4
        if automatic and not semantic:
            # The open floor has selected all three as ordinary reply inputs.
            assert facts["provider_calls"] == 4
            assert facts["reasons"] == ["asr_" + e for e in errors]
        else:
            assert facts["provider_calls"] == 1
            assert facts["reasons"] == ["group_observed"] * 3
        assert facts["requests"] == facts["admissions"] == 0
        assert direct.reason == "asr_not_configured"
        assert facts["direct_sends"] == direct.sent_messages == 1
        assert facts["passive_sends"] == sum(item.sent_messages for item in passive) == 0
    finally:
        await worker.close()


@pytest.mark.parametrize("status", ["no_wait", "ready", "timeout"])
async def test_only_a_matched_wait_needs_speech_when_replies_are_off(
    database, tmp_path, monkeypatch, status
):
    model, sender = FakeLLMProvider(), MemorySender()
    env, harness, worker, message = await _open_group_scene(
        database, tmp_path, model, debounce=0, conversation_auto_reply_enabled=False
    )
    calls = provider_calls(harness.processor, monkeypatch)
    seeded = len(await originals(database))
    if status != "no_wait":
        _, control, _ = await _original_wait(database, env)
    if status == "timeout":
        calls.side_effect = ASRError("timeout")
    try:
        incoming = _voice(message(1, ""))
        result = await harness.processor.handle(incoming, sender)
        replay = await harness.processor.handle(incoming, sender)
        (audio,) = (await originals(database))[seeded:]
        admissions = await _admissions(database)
        save(
            f"wait-{status}",
            reason=result.reason,
            replay=replay.reason,
            transcript=VOICE_REQUIREMENT in (audio or ""),
            sends=sender.calls,
            requests=len(model.requests),
            admissions=len(admissions),
            provider_calls=calls.await_count,
        )
        assert replay.reason == "duplicate_delivery"
        assert not sender.calls and not model.requests
        assert calls.await_count == int(status != "no_wait")
        if status == "ready":
            assert result.reason == "work_input_queued" and VOICE_REQUIREMENT in audio
            assert admissions[0].work_id == control.current["id"]
            assert VOICE_REQUIREMENT in (await control.take_inputs("voice-signal"))[0].content
        else:
            assert not audio and not admissions
            assert result.reason == ("group_observed" if status == "no_wait" else "asr_timeout")
    finally:
        await worker.close()


@pytest.mark.parametrize("engage", ["quiet", "stay"])
async def test_open_floor_classifies_the_original_voice_before_paying(
    database, tmp_path, monkeypatch, engage
):
    model, sender = FakeLLMProvider(lambda _: "NO_REPLY"), MemorySender()
    env, harness, worker, message = await _open_group_scene(
        database, tmp_path, model, debounce=0, conversation_semantic_participation_enabled=True
    )
    release = _hold_worker_window(worker, monkeypatch)
    calls = provider_calls(harness.processor, monkeypatch)
    host, _ = await _host(database, tmp_path)
    harness.processor.set_participation(host)
    host.validate_turn_snapshot = harness.processor._chat.validate_turn_snapshot
    try:
        async with database.immediate_session() as writer:
            await writer.execute(
                update(CanonicalSpaceModel)
                .where(CanonicalSpaceModel.id == env.space)
                .values(autonomous_enabled=True)
            )
        prior = await seed_scoped_event(
            env.service.writer,
            scope=message(0, "").scope(),
            origin_key="prior-participation-source",
            sender_user_id="10001",
            direction="inbound",
            content="synthetic original exchange",
        )
        item = await _item(host, prior.event)
        binding = await host.binding_for_event(prior.event.id)
        original = host.ordinary.prepare(
            prior.event, item.scene.generation, 1, binding, reason="mention"
        )
        assert await host.ordinary.commit(original)
        await host.on_ordinary_admitted(binding, original.admission)
        unit = admission_unit_binding(original.admission)
        source = item.controller.state.events[f"event:{prior.event.id}"]
        assert item.controller.observe_unit_hint(
            unit,
            SelfReport(
                run_ref=original.admission.activation_id,
                sequence=1,
                response_id="original-response",
                at=source.at,
                source=source.ref,
                delta=SelfDelta(engage=engage),
            ),
        )
        classify = host.continuation_for_event
        calls_at_classification = []

        async def trace(event_id):
            calls_at_classification.append(calls.await_count)
            return await classify(event_id)

        monkeypatch.setattr(host, "continuation_for_event", trace)
        result = await harness.processor.handle(_voice(message(1, "")), sender)
        observed = next(iter(harness.processor._observed_human_turns.values()))
        release.set()
        await _wait_for_worker(worker, observed.snapshot.scope_key)
        event = await harness.ledger.get_event(observed.record.id)
        admitted = await host.ordinary.get(event.id)
        save(
            f"continuation-{engage}",
            calls_at_classification=calls_at_classification,
            provider_calls=calls.await_count,
            reason=result.reason,
            admission=admitted.reason if admitted else None,
            transcript=VOICE_REQUIREMENT in (event.audio_transcript or ""),
            requests=len(model.requests),
            sends=sender.calls,
        )
        assert calls_at_classification[0] == 0
        assert not sender.calls
        if engage == "quiet":
            assert result.reason == "group_observed"
            assert not calls.await_count and not event.audio_transcript
            assert admitted is None and not model.requests
        else:
            assert result.reason == "ordinary_deferred"
            assert calls.await_count == 1 and VOICE_REQUIREMENT in event.audio_transcript
            assert admitted.reason == "continuation"
            assert admitted.source_revision == str(source_revision(event))
            (request,) = model.requests
            assert any(VOICE_REQUIREMENT in (part.content or "") for part in request.messages)
    finally:
        await worker.close()
        await host.close()
