"""E2E: a Main that can only speak through ``send`` is told so at the tail of its runtime context.

Production 2026-12-18 11:32 UTC (IDs and counts only): a group Work (7c52b55b) failed on a
truncated output; the watchdog opened ``work_failed:7c52b55b…:2`` and started proactive turn
e61eea9d in the owner's private chat. Its third request called no tool and wrote all 377
output tokens as final text; turn_end recorded ``has_final_text: true, messages_sent: 0``
and the turn was settled failed / ``no_delivery`` (2 of 58 watchdog reports so far). #905
had put ``reply_hint`` only into ordinary private and group chat; the proactive turn and
message Work wakes (continuation, wait due, subtask result; Work 051d's background
continuation) carried none.

The stand-in model below calls ``send`` only when the runtime context's last key is
``reply_hint``; otherwise it writes final text, as production did. Main, Work,
WorkScheduler, the watchdog's proactive turn entry, Social, the route and SQLite are real;
the model is scripted at the ChatRequest boundary and the production Gemini and Chat
Completions adapters serialize the captured requests offline. No paid request.

Failure cases, written before the fix:

H1  A proactive turn whose stand-in writes only final text: the first request of attempt 1
    or of attempt 2 lacks ``reply_hint`` as the last runtime-context key, its hint is not
    the ordinary chat's text, or the watchdog instruction after it does not say to tell the
    owner with send; or an attempt is settled other than failed / ``no_delivery`` with
    ``messages_sent`` 0 and turn_end ``has_final_text`` true.
H2  With the hint the stand-in calls send: the turn is not finished, its ``messages_sent``
    is below 1, the Social receipt's ``source_turn_id`` is not this proactive turn's key, or
    the owner gets anything but exactly that one message.
H3  send refused or route missing: still failed with the original code. Covered by
    test_watchdog_capacity_incident_e2e S18 (``refused_send``: failed / ``no_delivery``,
    one retry), S7 (route paused) and S20 (route Presence gone: pending, no model call).
H4  send result unknown: settled unknown and never resent. Covered by the same suite's S14.
H5  The recipient loses superuser before the retry: the retry pays a model request or
    sends, or the turn is not finished / ``recipient_not_superuser``.
H6  The owner writes while the turn's request is out: the stand-in's send reaches the
    owner, the turn is not failed / ``superseded``, or the owner's own turn gets no answer.
H7  A group message Work wakes from its wait: the wake's runtime context lacks the hint as
    its last key (the stand-in then only writes final text and the group gets nothing), or
    the hint does not share the ordinary chat's text from "你写在最终正文里的话" on; with the
    hint the stand-in's send does not reach the group once; the wake hint appears in the
    ledger or in the next group request outside that request's own runtime context.
H8  Two consecutive requests of one conversation (proactive attempts 1 and 2, the first and
    follow-up requests of an ordinary turn, of a proactive turn and of a wake) differ in any
    byte before ``<runtime_context>`` under the production Gemini or Chat Completions serializer,
    or the same request without the hint differs there.

The artifact ``test-results/send-hint/send-hint-e2e.json`` records, per scenario, where the
hint sits (message index, key order, bytes from its end to ``</runtime_context>`` in
the Gemini body), the normalized prefix hashes and the settlement. It has no wall-clock
field: two runs of the same source write the same file.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import re
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select, update
from tests.conftest import MemorySender, build_harness, make_settings
from tests.integration.test_model_invocation_request_kind_e2e import chained
from tests.integration.test_watchdog_capacity_incident_e2e import (
    MIN_INTERVAL,
    Scene,
    _call,
)
from tests.support.correctness_wire import KINDS
from tests.support.fixed_contract_fixture import bind_main_contract
from tests.support.runtime_execution import make_work_resumer
from tests.support.social_identity_cases import social_env

from yuki.application.watchdog import CONTENT
from yuki.domain.messages import ChatRequest, ChatResponse
from yuki.execution_trace.db_models import ExecutionTraceEntryModel
from yuki.execution_trace.recorder import TraceRecorder
from yuki.identity.db_models import CanonicalPersonModel
from yuki.llm.fake import FakeLLMProvider
from yuki.persistence.models import ChatEventModel
from yuki.runtime.proactive_schema import proactive_turns
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_scheduler import WorkScheduler
from yuki.runtime.work_schema_v1 import work
from yuki.runtime.work_wait import WorkWaitRepository
from yuki.services.proactive_turns import turn_source_key
from yuki.social.db_models import SocialOperationModel

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "send-hint" / "send-hint-e2e.json"
RESULTS: dict[str, Any] = {}
EXPECTED = (
    "H1_proactive_final_text_twice",
    "H2_proactive_send",
    "H5_recipient_revoked_before_retry",
    "H6_owner_message_supersedes",
    "H7_group_work_wake",
)
COVERED = {
    "H3": [
        "test_watchdog_capacity_incident_e2e.py::test_a_turn_without_a_delivered_send_is_not_told"
        "[refused_send] (S18)",
        "test_watchdog_capacity_incident_e2e.py::test_paused_route_pays_nothing_and_resumes (S7)",
        "test_watchdog_capacity_incident_e2e.py::test_a_route_whose_presence_is_gone_is_not_rerouted"
        " (S20)",
    ],
    "H4": [
        "test_watchdog_capacity_incident_e2e.py::test_unknown_send_then_model_failure_is_not_resent"
        " (S14)"
    ],
}
# The block itself as the JSON bodies encode it; the system contract only names the tag.
OPEN = b"<runtime_context>\\n{"
CLOSE = b"}\\n</runtime_context>"
# The shared tail every variant of the hint ends with (one source, checked behaviorally).
TAIL = "你写在最终正文里的话"
VOLATILE = (
    (re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"), "<uuid>"),
    (re.compile(r"\b[0-9a-f]{32}\b"), "<hex>"),
    (re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[+-]\d{2}:\d{2}|Z)?"), "<t>"),
    (re.compile(r"\d{2}:\d{2}:\d{2}"), "<hms>"),
    (re.compile(r"\d{4}-\d{2}-\d{2}"), "<date>"),
    (re.compile(r"\b1\d{9}(?:\.\d+)?\b"), "<epoch>"),
)


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    scenarios = json.dumps(RESULTS, ensure_ascii=False, indent=2, sort_keys=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "suite": "tests/integration/test_send_hint_e2e.py",
                "suite_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                "covered_elsewhere": COVERED,
                "scenarios": RESULTS,
                "scenarios_passed": sorted(RESULTS),
                "scenarios_missing": sorted(set(EXPECTED) - set(RESULTS)),
                "all_scenarios_passed": sorted(RESULTS) == sorted(EXPECTED),
                "results_sha256": hashlib.sha256(scenarios.encode()).hexdigest(),
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


# --------------------------------------------------------------------------- request facts


def _context_index(request: ChatRequest) -> int | None:
    for index, message in enumerate(request.messages):
        if "<runtime_context>\n" in (message.content or ""):
            return index
    return None


def _context(request: ChatRequest) -> dict[str, Any] | None:
    index = _context_index(request)
    if index is None:
        return None
    text = request.messages[index].content or ""
    start = text.index("<runtime_context>\n") + len("<runtime_context>\n")
    return json.loads(text[start : text.index("\n</runtime_context>", start)])


def _hint(request: ChatRequest) -> str | None:
    """The hint only when it is the runtime context's last key (the tail)."""
    context = _context(request)
    if not context or next(reversed(context)) != "reply_hint":
        return None
    return str(context["reply_hint"])


def _plain(request: ChatRequest) -> str:
    return "\n".join(str(message.content or "") for message in request.messages)


def _first(requests: list[ChatRequest]) -> ChatRequest:
    """The composed first request of an activation (no tool round yet)."""
    (first,) = [r for r in requests if not any(m.role == "tool" for m in r.messages)][:1]
    return first


def _normalized(raw: bytes) -> str:
    text = raw.decode()
    for pattern, placeholder in VOLATILE:
        text = pattern.sub(placeholder, text)
    return hashlib.sha256(text.encode()).hexdigest()


async def _raw(kind: str, request: ChatRequest) -> bytes:
    """The production adapter's HTTP body for this request, built offline."""
    cls, _, _ = KINDS[kind]
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(500)))
    try:
        adapter = cls(
            base_url="https://wire.invalid",
            api_key="synthetic",
            timeout_seconds=2,
            max_retries=0,
            client=client,
            **({"provider_name": "openai"} if kind == "chat" else {}),
        )
        payload = adapter._build_payload(request)
        return client.build_request("POST", "/", json=payload).content
    finally:
        await client.aclose()


def _without_hint(request: ChatRequest) -> ChatRequest:
    index = _context_index(request)
    assert index is not None
    state = _context(request)
    assert state is not None and "reply_hint" in state
    state.pop("reply_hint")
    content = (
        "\n\n<runtime_context>\n"
        + json.dumps(state, ensure_ascii=False, separators=(",", ":"))
        + "\n</runtime_context>\n\n"
    )
    messages = list(request.messages)
    messages[index] = replace(messages[index], content=content)
    return replace(request, messages=tuple(messages))


def _encoded(raw: bytes, text: str) -> bytes:
    for candidate in (json.dumps(text, ensure_ascii=False), json.dumps(text)):
        encoded = candidate[1:-1].encode()
        if encoded in raw:
            return encoded
    raise AssertionError("hint not found in the serialized body")


async def _position(request: ChatRequest) -> dict[str, Any]:
    """Where the hint sits: message order, key order and the Gemini body bytes."""
    index = _context_index(request)
    context = _context(request)
    assert index is not None and context is not None
    hint = _hint(request)
    position: dict[str, Any] = {
        "messages": len(request.messages),
        "runtime_context_index": index,
        "messages_after_runtime_context": len(request.messages) - index - 1,
        "keys": list(context),
        "hint_is_last_key": hint is not None,
        "hint_count_in_request": _plain(request).count(hint) if hint else 0,
    }
    if hint is not None:
        raw = await _raw("gemini", request)
        encoded = _encoded(raw, hint)
        start = raw.index(encoded)
        end = start + len(encoded)
        assert raw.count(encoded) == 1 and raw.rfind(OPEN, 0, start) >= 0
        position["gemini_hint_end_to_close_bytes"] = raw.index(CLOSE, end) - end
    return position


async def _prefixes(pairs: dict[str, tuple[ChatRequest, ChatRequest]]) -> dict[str, Any]:
    """H8: bytes before ``<runtime_context>`` of consecutive requests, with and without hint."""
    out: dict[str, Any] = {}
    for label, (before, after) in pairs.items():
        for kind in ("gemini", "chat"):
            first, second = await _raw(kind, before), await _raw(kind, after)
            cut = first.index(OPEN)
            assert second.index(OPEN) == cut, (label, kind)
            assert first[:cut] == second[:cut], (label, kind)
            fact: dict[str, Any] = {
                "prefix_bytes": cut,
                "prefix_sha256_normalized": _normalized(first[:cut]),
                "consecutive_equal": True,
            }
            if _hint(before) is not None:
                bare = await _raw(kind, _without_hint(before))
                assert bare.index(OPEN) == cut and bare[:cut] == first[:cut], (label, kind)
                fact["equal_without_hint"] = True
            out[f"{label}:{kind}"] = fact
    return out


# --------------------------------------------------------------------------- proactive scene


class HintScene(Scene):
    """The watchdog scene, with a stand-in that speaks only when told to use send."""

    obey = True

    def respond(self, request):
        context = _context(request)
        if context is not None and "watchdog" in context:
            self.notice_requests.append(request)
            if any(message.role == "tool" for message in request.messages):
                return ""
            if self.obey and _hint(request) is not None:
                keys = ",".join(issue["key"] for issue in context["watchdog"]["issues"])
                return _call("send", {"text": f"看门狗提醒：{keys}"}, "notice")
            return "看门狗发现 runtime_work 停了，建议检查。"  # final text only
        self.other_requests.append(request)
        return self.ordinary(request)

    def ordinary(self, request):
        if any(message.role == "tool" for message in request.messages):
            return ""
        if _hint(request) is not None and "主人插话" in _plain(request):
            return _call("send", {"text": "USER-ANSWER"}, "answer")
        return "好"


async def _proactive_scene(database, tmp_path) -> HintScene:
    scene = await HintScene(database, tmp_path).build()
    scene.chat.runtime.runner._models.traces = TraceRecorder(database)
    scene.loops = {"runtime_work": {"running": False, "errors": {}}}
    return scene


async def _turn_rows(scene: Scene) -> list[dict[str, Any]]:
    return [
        {
            key: (json.loads(row[key]) if key == "result_json" and row[key] else row[key])
            for key in ("state", "reason", "attempts", "result_json")
        }
        for row in await scene.rows(proactive_turns)
    ]


async def _turn_ends(database, execution_id: str) -> list[dict[str, Any]]:
    async with database.read_session() as reader:
        entries = (
            await reader.scalars(
                select(ExecutionTraceEntryModel)
                .where(
                    ExecutionTraceEntryModel.kind == "turn_end",
                    ExecutionTraceEntryModel.execution_id == execution_id,
                )
                .order_by(ExecutionTraceEntryModel.id)
            )
        ).all()
    results = []
    for entry in entries:
        result = json.loads(gzip.decompress(entry.payload_gzip).decode())["data"]["result"]
        results.append({key: result[key] for key in ("has_final_text", "messages_sent")})
    return results


# --------------------------------------------------------------------------- H1, H8


async def test_proactive_final_text_attempts_both_carry_the_hint(database, tmp_path):
    """H1, H8 (attempts 1 and 2 of one proactive turn)."""
    scene = await _proactive_scene(database, tmp_path)
    scene.obey = False  # production shape: final text only, whatever the context says
    ordinary_hint = _hint(scene.other_requests[0])
    assert ordinary_hint is not None and TAIL in ordinary_hint
    assert await scene.tick() == ["failed"]
    assert await scene.tick(MIN_INTERVAL) == ["failed"]  # the one retry
    assert len(scene.notice_requests) == 2 and scene.sends() == []
    attempts = scene.notice_requests
    hints = [_hint(request) for request in attempts]
    assert hints == [ordinary_hint, ordinary_hint], hints
    instructions = [request.messages[-1].content or "" for request in attempts]
    assert "send" in CONTENT
    assert all(CONTENT in text for text in instructions), instructions
    rows = await _turn_rows(scene)
    assert rows == [
        {
            "state": "failed",
            "reason": "no_delivery",
            "attempts": 2,
            "result_json": {
                "deliveries": [],
                "messages_sent": 0,
                "model_requests": 1,
                "tool_calls": 0,
            },
        }
    ], rows
    (turn,) = await scene.rows(proactive_turns)
    ends = await _turn_ends(database, f"proactive:{turn['id']}")
    assert ends == [{"has_final_text": True, "messages_sent": 0}] * 2, ends
    RESULTS["H1_proactive_final_text_twice"] = {
        "hint_positions": [await _position(request) for request in attempts],
        "instruction_names_send": True,
        "turn": rows,
        "turn_end": ends,
        "H8_prefix": await _prefixes({"attempt1->attempt2": (attempts[0], attempts[1])}),
    }


# --------------------------------------------------------------------------- H2, H8


async def test_proactive_send_is_finished_from_its_own_receipt(database, tmp_path):
    """H2, H8 (first and follow-up request of one proactive turn)."""
    scene = await _proactive_scene(database, tmp_path)
    assert await scene.tick() == ["finished"]
    first, follow = scene.notice_requests
    assert _hint(first) == _hint(scene.other_requests[0])
    (turn,) = await scene.rows(proactive_turns)
    rows = await _turn_rows(scene)
    assert rows[0]["state"] == "finished" and rows[0]["reason"] is None, rows
    assert rows[0]["result_json"]["messages_sent"] >= 1, rows
    receipts = await scene.rows(
        SocialOperationModel.__table__,
        SocialOperationModel.source_turn_id
        == turn_source_key(await scene.conversation(), turn["id"]),
    )
    assert [(row["action"], row["status"]) for row in receipts] == [("send_message", "succeeded")]
    assert len(scene.sends()) == 1 and "loop_stopped:runtime_work" in scene.sends()[0]
    ends = await _turn_ends(database, f"proactive:{turn['id']}")
    RESULTS["H2_proactive_send"] = {
        "hint_position": await _position(first),
        "turn": rows,
        "turn_end": ends,
        "receipts": [
            {
                "action": row["action"],
                "status": row["status"],
                "source_turn_id_is_turn_key": True,
            }
            for row in receipts
        ],
        "private_sends": len(scene.sends()),
        "H8_prefix": await _prefixes({"request1->request2": (first, follow)}),
    }


# --------------------------------------------------------------------------- H5


async def test_recipient_revoked_before_the_retry(database, tmp_path):
    """H5."""
    scene = await _proactive_scene(database, tmp_path)
    scene.obey = False
    assert await scene.tick() == ["failed"]
    async with database.immediate_session() as writer:
        await writer.execute(
            update(CanonicalPersonModel)
            .where(CanonicalPersonModel.id == scene.env.person)
            .values(is_superuser=False)
        )
    scene.obey = True
    assert await scene.tick(MIN_INTERVAL) == ["recipient_not_superuser"]
    assert len(scene.notice_requests) == 1 and scene.sends() == []
    rows = await _turn_rows(scene)
    assert [(row["state"], row["reason"], row["attempts"]) for row in rows] == [
        ("finished", "recipient_not_superuser", 1)
    ], rows
    RESULTS["H5_recipient_revoked_before_retry"] = {
        "turn": rows,
        "model_requests_after_revoke": 0,
        "private_sends": 0,
    }


# --------------------------------------------------------------------------- H6


async def test_owner_message_supersedes_the_turn(database, tmp_path, monkeypatch):
    """H6: the owner writes while the proactive request is out."""
    scene = await _proactive_scene(database, tmp_path)
    out = asyncio.Event()
    admitted = asyncio.Event()
    original = scene.provider._complete
    notify = scene.chat._turn_coordinator.notify_message

    async def complete(request):
        response = await original(request)
        if len(scene.notice_requests) == 1 and not out.is_set():
            out.set()
            await admitted.wait()
        return response

    async def observe(*args, **kwargs):
        token = await notify(*args, **kwargs)
        admitted.set()
        return token

    monkeypatch.setattr(scene.provider, "_complete", complete)
    monkeypatch.setattr(scene.chat._turn_coordinator, "notify_message", observe)
    report = asyncio.create_task(scene.tick())
    try:
        await asyncio.wait_for(out.wait(), 10)
        owner = scene.message("主人插话：在吗", "owner-input")
        await asyncio.wait_for(scene.harness.processor.handle(owner, MemorySender()), 10)
    finally:
        admitted.set()
        outcome = await asyncio.wait_for(report, 10)
    texts = [json.loads(s)["message"][0]["data"]["text"] for s in scene.sends()]
    rows = await _turn_rows(scene)
    assert outcome == ["failed"], outcome
    assert [(row["state"], row["reason"]) for row in rows] == [("failed", "superseded")], rows
    assert texts == ["USER-ANSWER"], texts
    RESULTS["H6_owner_message_supersedes"] = {
        "notice_hint_position": await _position(scene.notice_requests[0]),
        "turn": [{key: row[key] for key in ("state", "reason", "attempts")} for row in rows],
        "private_sends": texts,
    }


# --------------------------------------------------------------------------- H7, H8


class WakeModel:
    """Group stand-in: start a Work, wait; on the wake speak only when told to use send."""

    def __init__(self) -> None:
        self.phase = "start"
        self.requests: dict[str, list[ChatRequest]] = {}

    def __call__(self, request: ChatRequest) -> ChatResponse | str:
        seen = self.requests.setdefault(self.phase, [])
        seen.append(request)
        number = len(seen)
        if self.phase == "start":
            if number == 1:
                return _call("manage_task", {"action": "start", "goal": "WAKE_GOAL 查快递"}, "s")
            due = datetime.fromtimestamp(int(time.time()) + 3600, UTC).isoformat()
            return _call("wait", {"for": [{"at": due}]}, "w")
        if self.phase == "wake":
            if number == 1:
                if _hint(request) is not None:
                    return _call("send", {"text": "WAKE_REPORT 快递到了"}, "report")
                return "WAKE_FINAL_TEXT 快递到了"  # final text only
            if number == 2:
                return _call("manage_task", {"action": "finish"}, "done")
            return ""
        return "NO_REPLY"


async def test_group_work_wake_speaks_through_send(database, tmp_path):
    """H7, H8 (ordinary turn and wake, each first and follow-up request)."""
    model = WakeModel()
    env = await social_env(database, tmp_path)
    settings = make_settings(database.url, runtime_work_enabled=True, enabled_groups_csv="20001")
    harness = build_harness(database, settings, FakeLLMProvider(model))
    bind_main_contract(harness, tmp_path)
    chat = harness.processor._chat
    chat._tools.social_service = env.service
    env.service.runtime_config = chat._runtime_config
    await harness.processor.handle(chained(env, "帮我查一下快递", "start"), MemorySender())
    ordinary = model.requests["start"]
    ordinary_hint = _hint(ordinary[0])
    assert ordinary_hint is not None and len(ordinary) == 2
    repository = WorkRepository(database)
    (root,) = [row for row in await _all(database, work)]
    assert root["state"] == "waiting_external", root["state"]

    model.phase = "wake"
    assert await WorkWaitRepository(repository).deliver_due(now=time.time() + 7200) == 1
    resumer = make_work_resumer(
        repository,
        ledger=harness.ledger,
        scopes=chat._conversation_scopes,
        turns=chat._turn_coordinator,
        router=env.router,
        config=chat._runtime_config,
        generate_self=chat.generate_self_initiative,
        generate_wakeup=chat.generate_main_agent_wakeup,
        bindings=chat.runtime.bindings,
        concurrency=chat._concurrency,
        settings=harness.settings,
    )
    scheduler = WorkScheduler(repository, resumer.resume, chat_admission_enabled=True)
    scheduler._last_reclaim = time.monotonic()
    await scheduler.drain_once()
    wake = model.requests["wake"]
    wake_hint = _hint(wake[0])
    group_sends = [p for action, p in env.bot.calls if action == "send_group_msg"]
    assert wake_hint is not None, _context(wake[0])
    assert wake_hint != ordinary_hint
    assert wake_hint[wake_hint.index(TAIL) :] == ordinary_hint[ordinary_hint.index(TAIL) :]
    assert len(group_sends) == 1 and "WAKE_REPORT" in json.dumps(group_sends, ensure_ascii=False)
    (after,) = await _all(database, work)

    model.phase = "after"
    await harness.processor.handle(chained(env, "收到了吗", "after"), MemorySender())
    (later,) = model.requests["after"]
    later_context = _context(later)
    assert later_context is not None
    assert wake_hint not in _plain(later)
    assert _plain(later).count(ordinary_hint) == 1 and later_context["reply_hint"] == ordinary_hint
    assert "WAKE_REPORT" in _plain(later)  # the delivered message is public history
    async with database.read_session() as reader:
        ledger = " ".join(
            str(text) for text in await reader.scalars(select(ChatEventModel.content))
        )
    assert TAIL not in ledger and "reply_hint" not in ledger
    RESULTS["H7_group_work_wake"] = {
        "ordinary_hint_position": await _position(ordinary[0]),
        "wake_hint_position": await _position(wake[0]),
        "wake_requests": len(wake),
        "group_sends": len(group_sends),
        "work_state_after_wake": after["state"],
        "next_group_request": {
            "wake_hint_count": _plain(later).count(wake_hint),
            "ordinary_hint_count": _plain(later).count(ordinary_hint),
            "delivered_report_in_history": True,
        },
        "ledger_contains_hint": False,
        "H8_prefix": await _prefixes(
            {
                "ordinary1->ordinary2": (ordinary[0], ordinary[1]),
                "wake1->wake2": (wake[0], wake[1]),
            }
        ),
    }


async def _all(database, table) -> list[dict[str, Any]]:
    async with database.read_session() as reader:
        return [dict(row) for row in (await reader.execute(select(table))).mappings()]
