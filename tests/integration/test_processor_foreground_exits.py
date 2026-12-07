"""Each exit of foreground admission keeps or discards the staged Work input.

Failure cases, written before the #811 refactor of the foreground path (2026-12-06).
Staging returns id 7 for a real unpublished Work input; ``None`` and ``0`` mean
nothing was staged and discarding them is a no-op, so only real ids are recorded.

Direct private message:

- an admission already exists when the event lock is taken: not handled;
- a direct plugin command or an ``/ai`` command is interrupted: ``turn_interrupted``;
- ASR fails on a staged voice-only input: the failure reply is sent, input discarded;
- source preparation after staging is interrupted, or fails otherwise: mapped to
  ``turn_interrupted`` or propagated, input discarded either way;
- a partial wait match (id 0) outside a deferral continues as a new Main;
- staging published the admission of another activation: already admitted, input kept;
- staging published this admission: queued, input kept;
- human-input preparation is interrupted, or fails otherwise: mapped or propagated,
  input discarded either way;
- the prepared content is empty: ``empty``, input discarded;
- re-preparation conflicts: ``ordinary_source_changed``, input discarded;
- nothing was staged and the turn is no longer current: ``turn_interrupted``;
- the Work accepts the input: queued, input kept;
- the Work refuses the input: a new Main answers, input kept (the refusing writer
  already cancelled it);
- the admission commit returns False, conflicts, or conflicts with a committed
  write: already admitted, source changed, or propagated;
- the commit finds the continuation preparation changed and reselection finds no
  continuation, or one that no longer fits the source: continuation closed, or
  source changed.

Observed open-group message offered to its original Work first:

- a partial wait match: ``work_wait_partial``;
- nothing was staged, or the Work refuses the staged input: the observation stays
  with the quiet window, no Main runs;
- an overlong input was staged: the overlong reply is sent, input discarded;
- the Work accepts the input: queued, input kept.

Any other failure between staging and hand-off, written before its fix (2026-12-06):

- the ASR failure reply is delivered but recording it fails;
- reading the admission that staging may have published fails.

Both errors propagate and the staged input is discarded. Before the fix it stayed
pending and unready, so its running Work parked in ``work_input_preparing`` with
nothing left to prepare or discard the input until a process restart.

Each case writes its observed outcome to ``outcome.json`` under its tmp path.
"""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.exc import OperationalError
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_execution_continuity_e2e import (
    ScriptedProvider,
    _call,
    _private_scene,
    _rows,
)
from tests.integration.test_execution_continuity_e2e import _private as _person_private
from tests.unit.test_auto_reply_merge import _open_group_scene, _voice

from yuki.asr.service import AudioInput
from yuki.conversation.ordinary_admission import (
    OrdinaryAdmissionConflict,
    OrdinaryParticipationBinding,
)
from yuki.domain.conversations import ScopeType
from yuki.domain.messages import InboundMessage, SenderIdentity
from yuki.llm.fake import FakeLLMProvider
from yuki.plugin_host.direct_command_router import DirectCommandMatch
from yuki.runtime.work_schema_v1 import inputs, work
from yuki.services.turn_coordinator import TurnInterruptedError, TurnSupersededError

STAGED = 7


def _private(key: str, text: str = "帮我看一下") -> InboundMessage:
    return InboundMessage(
        ingress_key=key,
        native_message_id=key,
        event_type="message:test",
        scope_type=ScopeType.PRIVATE,
        sender=SenderIdentity("1001"),
        bot_user_id="8000",
        text=text,
    )


def _stage(processor, monkeypatch, staged):
    monkeypatch.setattr(processor._chat, "stage_work_input", AsyncMock(return_value=staged))


def _ready(processor, monkeypatch, ready):
    mock = AsyncMock(return_value=ready)
    monkeypatch.setattr(processor._chat, "ready_work_input", mock)
    return mock


def _audio_source(processor, monkeypatch, outcome):
    async def prepare(message, sender, record, snapshot, *, turn_token=None):
        if isinstance(outcome, BaseException):
            raise outcome
        return record, outcome

    monkeypatch.setattr(processor, "_prepare_audio_source", prepare)


def _admitted_by_staging(processor, monkeypatch, *, same_activation):
    """The read after staging finds the admission that staging's delivery published."""
    original = processor.ordinary_admissions.prepare
    prepared = []

    def prepare(*args, **kwargs):
        prepared.append(original(*args, **kwargs))
        return prepared[-1]

    reads = 0

    async def get(event_id, **_):
        nonlocal reads
        reads += 1
        if reads == 1:
            return None
        admission = prepared[-1].admission
        return admission if same_activation else replace(admission, activation_id="other")

    monkeypatch.setattr(processor.ordinary_admissions, "prepare", prepare)
    monkeypatch.setattr(processor.ordinary_admissions, "get", get)


def _third_prepare_conflicts(processor, monkeypatch):
    original = processor.ordinary_admissions.prepare
    calls = 0

    def prepare(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 3:
            raise OrdinaryAdmissionConflict("ordinary_binding_source_changed")
        return original(*args, **kwargs)

    monkeypatch.setattr(processor.ordinary_admissions, "prepare", prepare)


def _committed_conflict() -> OrdinaryAdmissionConflict:
    failure = OrdinaryAdmissionConflict("ordinary_admission_disallowed")
    failure.add_note("database_write_phase:cleanup")
    failure.add_note("database_commit:confirmed")
    return failure


def _fenced(processor, monkeypatch):
    monkeypatch.setattr(
        processor.ordinary_admissions, "get", AsyncMock(return_value=SimpleNamespace())
    )


def _direct_command_interrupted(processor, monkeypatch):
    match = DirectCommandMatch("#", "plugin", "run", "", True, "matched")
    monkeypatch.setattr(processor._direct_plugin_commands, "match", lambda text: match)
    monkeypatch.setattr(
        processor, "_handle_direct_plugin_command", AsyncMock(side_effect=TurnInterruptedError())
    )


def _command_interrupted(processor, monkeypatch):
    monkeypatch.setattr(processor, "_handle_command", AsyncMock(side_effect=TurnSupersededError()))


def _no_longer_current(processor, monkeypatch):
    _stage(processor, monkeypatch, None)
    monkeypatch.setattr(processor._turn_coordinator, "is_current", lambda token: False)


def _human_input(processor, monkeypatch, outcome):
    async def prepare(observed, message, sender, record, snapshot, content, *, audio=None):
        if isinstance(outcome, BaseException):
            raise outcome
        return SimpleNamespace(record=record, content=outcome, audio=audio)

    _stage(processor, monkeypatch, STAGED)
    monkeypatch.setattr(processor, "_prepare_human_input", prepare)


def _staged_voice_fails(processor, monkeypatch):
    _stage(processor, monkeypatch, STAGED)
    _audio_source(processor, monkeypatch, AudioInput(error="no_speech"))


def _continuation_reselected(processor, monkeypatch, selected):
    """The commit finds the continuation preparation changed; reselection decides."""
    changed = OrdinaryAdmissionConflict("ordinary_participation_preparation_changed")
    changed.add_note("database_write_phase:execute")
    changed.add_note("database_rollback:confirmed")
    monkeypatch.setattr(processor.ordinary_admissions, "commit", AsyncMock(side_effect=changed))
    processor.set_participation(
        SimpleNamespace(
            binding_for_event=AsyncMock(return_value=None),
            continuation_for_event=AsyncMock(return_value=selected),
            on_ordinary_admitted=AsyncMock(),
        )
    )


STALE_BINDING = OrdinaryParticipationBinding("other-conversation", 1, -1, "0", "unit", "")


# case: (message kind, setup, expected outcome)
PRIVATE = {
    "fenced": (
        "text",
        _fenced,
        {"result": [False, 0, "ordinary_already_admitted"], "discarded": []},
    ),
    "direct_command_interrupted": (
        "text",
        _direct_command_interrupted,
        {"result": [True, 0, "turn_interrupted"], "discarded": []},
    ),
    "command_interrupted": (
        "command",
        _command_interrupted,
        {"result": [True, 0, "turn_interrupted"], "discarded": []},
    ),
    "asr_failed_after_staging": (
        "voice",
        _staged_voice_fails,
        {"result": [True, 1, "asr_no_speech"], "discarded": [STAGED]},
    ),
    "source_interrupted_after_staging": (
        "text",
        lambda p, m: (
            _stage(p, m, STAGED),
            _audio_source(p, m, TurnInterruptedError("audio_source_changed")),
        ),
        {"result": [True, 0, "turn_interrupted"], "discarded": [STAGED]},
    ),
    "source_failed_after_staging": (
        "text",
        lambda p, m: (_stage(p, m, STAGED), _audio_source(p, m, OSError("source failed"))),
        {"raised": "OSError", "discarded": [STAGED]},
    ),
    "partial_match_outside_deferral": (
        "text",
        lambda p, m: (_stage(p, m, 0), _ready(p, m, True)),
        {"result": [True, 0, "chat"], "discarded": [], "ready": 0},
    ),
    "staging_admitted_other_activation": (
        "text",
        lambda p, m: (
            _stage(p, m, STAGED),
            _admitted_by_staging(p, m, same_activation=False),
        ),
        {"result": [False, 0, "ordinary_already_admitted"], "discarded": []},
    ),
    "staging_admitted_this_activation": (
        "text",
        lambda p, m: (
            _stage(p, m, STAGED),
            _admitted_by_staging(p, m, same_activation=True),
        ),
        {"result": [True, 0, "work_input_queued"], "discarded": []},
    ),
    "human_input_interrupted": (
        "text",
        lambda p, m: _human_input(p, m, TurnSupersededError("superseded")),
        {"result": [True, 0, "turn_interrupted"], "discarded": [STAGED]},
    ),
    "human_input_failed": (
        "text",
        lambda p, m: _human_input(p, m, OSError("media failed")),
        {"raised": "OSError", "discarded": [STAGED]},
    ),
    "human_input_empty": (
        "text",
        lambda p, m: _human_input(p, m, ""),
        {"result": [True, 0, "empty"], "discarded": [STAGED]},
    ),
    "reprepare_conflict": (
        "text",
        lambda p, m: (_stage(p, m, STAGED), _third_prepare_conflicts(p, m)),
        {"result": [False, 0, "ordinary_source_changed"], "discarded": [STAGED]},
    ),
    "no_longer_current": (
        "text",
        _no_longer_current,
        {"result": [True, 0, "turn_interrupted"], "discarded": []},
    ),
    "work_accepts_input": (
        "text",
        lambda p, m: (_stage(p, m, STAGED), _ready(p, m, True)),
        {"result": [True, 0, "work_input_queued"], "discarded": [], "ready": 1},
    ),
    "work_refuses_input": (
        "text",
        lambda p, m: (_stage(p, m, STAGED), _ready(p, m, False)),
        {"result": [True, 0, "chat"], "discarded": [], "ready": 1},
    ),
    "commit_returns_false": (
        "text",
        lambda p, m: m.setattr(p.ordinary_admissions, "commit", AsyncMock(return_value=False)),
        {"result": [False, 0, "ordinary_already_admitted"], "discarded": []},
    ),
    "commit_conflicts": (
        "text",
        lambda p, m: m.setattr(
            p.ordinary_admissions,
            "commit",
            AsyncMock(side_effect=OrdinaryAdmissionConflict("ordinary_admission_disallowed")),
        ),
        {"result": [False, 0, "ordinary_source_changed"], "discarded": []},
    ),
    "commit_continuation_closed": (
        "text",
        lambda p, m: _continuation_reselected(p, m, None),
        {"result": [False, 0, "ordinary_continuation_closed"], "discarded": []},
    ),
    "commit_continuation_source_changed": (
        "text",
        lambda p, m: _continuation_reselected(p, m, (STALE_BINDING, "continuation")),
        {"result": [False, 0, "ordinary_source_changed"], "discarded": []},
    ),
    "commit_conflict_committed": (
        "text",
        lambda p, m: m.setattr(
            p.ordinary_admissions, "commit", AsyncMock(side_effect=_committed_conflict())
        ),
        {"raised": "OrdinaryAdmissionConflict", "discarded": []},
    ),
}


OBSERVED = {
    "partial_match": (
        "text",
        {"stage": 0},
        {"result": [True, 0, "work_wait_partial"], "discarded": [], "requests": 0},
    ),
    "nothing_staged": (
        "text",
        {"stage": None},
        {"result": [False, 0, "ordinary_deferred"], "discarded": [], "requests": 0},
    ),
    "overlong_staged": (
        "overlong",
        {"stage": STAGED},
        {"result": [True, 1, "input_too_long"], "discarded": [STAGED], "requests": 0},
    ),
    "work_accepts_input": (
        "text",
        {"stage": STAGED, "ready": True},
        {"result": [True, 0, "work_input_queued"], "discarded": [], "requests": 0},
    ),
    "work_refuses_input": (
        "text",
        {"stage": STAGED, "ready": False},
        {"result": [False, 0, "ordinary_deferred"], "requests": 0},
    ),
}


async def _outcome(tmp_path, handle, discard, ready, provider):
    outcome: dict[str, object] = {}
    try:
        result = await handle()
    except Exception as exc:
        outcome["raised"] = type(exc).__name__
    else:
        outcome["result"] = [result.handled, result.sent_messages, result.reason]
    outcome["discarded"] = [call.args[0] for call in discard.await_args_list if call.args[0]]
    if ready is not None:
        outcome["ready"] = ready.await_count
    outcome["requests"] = len(provider.requests)
    (tmp_path / "outcome.json").write_text(json.dumps(outcome, ensure_ascii=False))
    return outcome


@pytest.mark.parametrize("case", list(PRIVATE))
async def test_private_foreground_exit(database, monkeypatch, tmp_path, case):
    kind, setup, expected = PRIVATE[case]
    provider = FakeLLMProvider(lambda _: "收到")
    processor = build_harness(database, make_settings(database.url), provider).processor
    discard = AsyncMock()
    monkeypatch.setattr(processor._chat, "discard_work_input", discard)
    setup(processor, monkeypatch)
    ready = processor._chat.ready_work_input if "ready" in expected else None
    message = {
        "text": _private(case),
        "command": _private(case, "/ai ping"),
        "voice": _voice(_private(case)),
    }[kind]

    outcome = await _outcome(
        tmp_path, lambda: processor.handle(message, MemorySender()), discard, ready, provider
    )

    requests = outcome.pop("requests")
    assert outcome == expected
    assert requests == (1 if expected.get("result", [None])[-1] == "chat" else 0)


@pytest.mark.parametrize("case", list(OBSERVED))
async def test_observed_group_input_offered_to_original_work(database, monkeypatch, tmp_path, case):
    kind, staging, expected = OBSERVED[case]
    provider = FakeLLMProvider(lambda _: "收到")
    _env, harness, autonomous, message = await _open_group_scene(
        database, tmp_path, provider, debounce=60
    )
    processor = harness.processor
    discard = AsyncMock()
    monkeypatch.setattr(processor._chat, "discard_work_input", discard)
    _stage(processor, monkeypatch, staging["stage"])
    ready = _ready(processor, monkeypatch, staging["ready"]) if "ready" in staging else None
    text = "x" * (harness.settings.max_input_characters + 1) if kind == "overlong" else "大家好"
    try:
        outcome = await _outcome(
            tmp_path,
            lambda: processor.handle(message(1, text), MemorySender()),
            discard,
            ready,
            provider,
        )
    finally:
        await autonomous.close()

    outcome.pop("ready", None)
    if "discarded" not in expected:
        outcome.pop("discarded")
    assert outcome == expected


def _storage_failure() -> OperationalError:
    return OperationalError("INSERT", {}, Exception("disk I/O error"))


def _reply_recording_fails(processor, monkeypatch):
    _staged_voice_fails(processor, monkeypatch)
    monkeypatch.setattr(
        processor._chat, "record_confirmed_outbound", AsyncMock(side_effect=_storage_failure())
    )


def _admission_read_fails(processor, monkeypatch):
    _stage(processor, monkeypatch, STAGED)
    reads = 0

    async def get(event_id, **_):
        nonlocal reads
        reads += 1
        if reads == 1:
            return None
        raise _storage_failure()

    monkeypatch.setattr(processor.ordinary_admissions, "get", get)


FAILURES_AFTER_STAGING = {
    "asr_reply_recording_fails": ("voice", _reply_recording_fails),
    "admission_read_fails": ("text", _admission_read_fails),
}


@pytest.mark.parametrize("case", list(FAILURES_AFTER_STAGING))
async def test_failure_after_staging_discards_the_staged_input(
    database, monkeypatch, tmp_path, case
):
    kind, setup = FAILURES_AFTER_STAGING[case]
    provider = FakeLLMProvider(lambda _: "收到")
    processor = build_harness(database, make_settings(database.url), provider).processor
    discard = AsyncMock()
    monkeypatch.setattr(processor._chat, "discard_work_input", discard)
    setup(processor, monkeypatch)
    message = _voice(_private(case)) if kind == "voice" else _private(case)

    outcome = await _outcome(
        tmp_path, lambda: processor.handle(message, MemorySender()), discard, None, provider
    )

    assert outcome == {"raised": "OperationalError", "discarded": [STAGED], "requests": 0}


async def test_failed_asr_reply_does_not_strand_the_running_work(database, tmp_path, monkeypatch):
    def respond(request):
        if len(provider.entered) == 1:
            return _call("set_short_note", {"slot": 1, "text": "draft"}, "draft")
        return "完成"

    provider = ScriptedProvider(respond, pauses=(2,))
    env, harness, chat, _ = await _private_scene(database, tmp_path, provider)
    processor = harness.processor
    processor._asr = SimpleNamespace(prepare=AsyncMock(return_value=AudioInput(error="no_speech")))
    record = chat.record_confirmed_outbound

    async def record_outbound(inbound, outbound, receipt):
        if inbound.native_message_id == "strand-voice":
            raise _storage_failure()
        return await record(inbound, outbound, receipt)

    monkeypatch.setattr(chat, "record_confirmed_outbound", record_outbound)
    first = asyncio.create_task(
        processor.handle(_person_private(env, "整理一下草稿", "strand-1"), MemorySender())
    )
    await provider.wait(2)
    with pytest.raises(OperationalError):
        await processor.handle(_voice(_person_private(env, "", "strand-voice")), MemorySender())
    provider.release[2].set()
    await asyncio.wait_for(first, 10)

    works = await _rows(database, work)
    staged = await _rows(database, inputs, inputs.c.kind == "message")
    outcome = {
        "works": [[row["state"], row["reason"]] for row in works],
        "inputs": [[row["state"], bool(row["ready"])] for row in staged],
        "requests": len(provider.requests),
    }
    (tmp_path / "outcome.json").write_text(json.dumps(outcome, ensure_ascii=False))
    assert outcome["inputs"] == [["cancelled", False]], outcome
    assert [state for state, _reason in outcome["works"]] == ["completed"], outcome
