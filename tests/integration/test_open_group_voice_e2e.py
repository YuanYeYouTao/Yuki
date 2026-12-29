"""#800: a passive ASR failure cannot initiate a public reply.

Before implementation: three unaddressed voice events send three errors even
with implicit replies disabled. Suppressing them must retain the source events
and failure categories, leave explicit calls alone, never admit empty turns,
and preserve successful voice observations for later history and reflection.
Also run test_auto_reply_merge for the original wait and merged Main boundaries.
"""

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from tests.conftest import MemorySender
from tests.unit.test_auto_reply_merge import (
    VOICE_REQUIREMENT,
    _admissions,
    _asr,
    _open_group_scene,
    _voice,
)

from yuki.asr.service import AudioInput
from yuki.llm.fake import FakeLLMProvider
from yuki.persistence.models import ChatEventModel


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


@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize("semantic", [False, True])
async def test_observation_cannot_announce_asr_failure(database, tmp_path, automatic, semantic):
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
    asr = AsyncMock(side_effect=[AudioInput(error=e) for e in [*errors, "not_configured"]])
    harness.processor._asr.prepare = asr
    seeded = len(await originals(database))
    try:
        passive = [
            await harness.processor.handle(_voice(message(i, "")), sender) for i in range(1, 4)
        ]
        before = sender.calls
        direct = await harness.processor.handle(_voice(message(4, "", mention=True)), sender)
        facts = dict(
            originals=len(await originals(database)) - seeded,
            prepared=asr.await_count,
            errors=[result.reason for result in passive],
            passive_sends=before,
            direct_sends=sender.calls - before,
            admissions=len(await _admissions(database)),
            requests=len(model.requests),
        )
        save(f"auto-{automatic}-semantic-{semantic}", **facts)
        assert facts["originals"] == facts["prepared"] == 4
        assert facts["errors"] == ["asr_" + e for e in errors]
        assert facts["requests"] == facts["admissions"] == 0
        assert direct.reason == "asr_not_configured"
        assert facts["direct_sends"] == direct.sent_messages == 1
        assert facts["passive_sends"] == sum(item.sent_messages for item in passive) == 0
    finally:
        await worker.close()


async def test_success_remains_on_the_original_when_reply_is_off(database, tmp_path):
    model, sender = FakeLLMProvider(), MemorySender()
    _, harness, worker, message = await _open_group_scene(
        database, tmp_path, model, debounce=0, conversation_auto_reply_enabled=False
    )
    asr = _asr(harness.processor)
    seeded = len(await originals(database))
    try:
        result = await harness.processor.handle(_voice(message(1, "")), sender)
        (audio,) = (await originals(database))[seeded:]
        save(
            "observed",
            transcript=VOICE_REQUIREMENT in audio,
            sends=sender.calls,
            requests=len(model.requests),
            prepared=asr.prepare.await_count,
        )
        assert result.reason == "group_observed" and VOICE_REQUIREMENT in audio
        assert not sender.calls and not model.requests and not await _admissions(database)
        asr.prepare.assert_awaited_once()
    finally:
        await worker.close()
