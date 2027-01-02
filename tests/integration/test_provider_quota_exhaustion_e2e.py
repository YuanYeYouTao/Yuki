"""E2E: an exhausted account quota is a permanent refusal, a rate limit stays retryable.

2026-11-26 00:32-05:30 the OpenAI account ran out of credits. Every request was answered
HTTP 429 ``{"error": {"type": "insufficient_quota", "code": "credit_balance_exhausted"}}``;
the adapter mapped every 429 to the retryable rate-limit category and one Work retried
about every 35 seconds for five hours (1,040 failed invocations). Real loopback
upstreams reach the production adapters of every protocol through ``ModelClientPool``;
the Work scenarios run the real Main runner, Work admission, journal and recovery. Facts
go to ``test-results/provider-quota-exhaustion-e2e.json`` without timings, ports or IDs.

Only documented structured fields decide (never the message prose):

- OpenAI: 429 with ``error.type`` or ``error.code`` ``insufficient_quota``;
- DeepSeek: 402 "Insufficient Balance"; OpenRouter: 402 insufficient credits;
- Anthropic: 402 ``billing_error`` (a low credit balance also arrives as 400
  ``invalid_request_error``); its 429 is always ``rate_limit_error``;
- Gemini: 402 for depleted prepayment credits; its 429 ``RESOURCE_EXHAUSTED`` is a
  per-minute/per-day quota that resets, so it stays a rate limit.

Failure cases written before the implementation:

Q1  OpenAI 429 ``type=insufficient_quota`` (the production body, ``code`` is
    ``credit_balance_exhausted``) is retryable, or is not its own category;
Q2  OpenAI 429 ``code=insufficient_quota`` (the documented body) is retryable;
Q3  OpenAI 429 ``rate_limit_exceeded`` is no longer retryable or loses ``Retry-After``;
Q4  a 429 without a body (or with a non-JSON body) is no longer a retryable rate limit;
Q5  Gemini 429 ``RESOURCE_EXHAUSTED`` (no quota identifier) is no longer a rate limit;
Q6  Anthropic 429 ``rate_limit_error`` is no longer a rate limit;
Q7  a generic 402 or Anthropic's 400 becomes retryable, or Gemini's structured
    prepayment refusal loses its quota category;
Q8  in a Work, the quota refusal is queued for another attempt instead of failing the
    Work once with the recorded category (one physical request, budget kept);
Q9  in a Work, a genuine rate limit stops being re-queued after ``Retry-After``;
Q10 a 429 quota refusal or native Gemini prepaid rejection cannot switch, or
    a generic 402, positive usage, output, or contradictory status switches;
Q11 the Admin connection test does not report ``quota`` for the production body.
Q12 a non-HTTP date, decimal or exponent delays Work; a legal zero, multi-day or HTTP
    date is lost; trace omits a single or final hop's retry evidence.
Q13 a scheduled Main's first refusal obscures a known non-dispatch, a failed
    fallback loses its budget, or unknown acceptance is called a certain failure;
Q14 a later occurrence replays the missed reminder, loses its own slot, or
    delivers more than once after a refusal on the head;
Q15 a refusal after a real send hides or duplicates that send.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from tests.conftest import build_harness, make_settings
from tests.support.agent_backend import StubAgentBackend
from tests.support.automation_unified_delivery_helpers import sent, setup_run
from tests.support.social_identity_cases import social_env
from tests.support.work_sources import message_source

from yuki.admin.model_connections import error_category
from yuki.automation.repository import failing_automations
from yuki.domain.messages import ChatMessage, ChatRequest, ChatTool
from yuki.execution_trace.db_models import ExecutionTraceEntryModel as Entry
from yuki.execution_trace.recorder import TraceRecorder, trace_span
from yuki.llm.base import LLMError
from yuki.llm.fake import FakeLLMProvider
from yuki.model_runtime.db_models import ModelInvocationModel
from yuki.model_runtime.executor import TaskModelExecutor
from yuki.model_runtime.models import (
    ModelCapability,
    ModelProfile,
    ModelProtocol,
    ModelRoute,
    ModelTask,
)
from yuki.model_runtime.pool import ModelClientPool
from yuki.model_runtime.profiles import ModelProfileCatalog
from yuki.model_runtime.repository import ModelInvocationRepository
from yuki.model_runtime.routes import ModelRouter
from yuki.runtime.activation_outcome import classify_failure
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_recovery_schema import recovery
from yuki.runtime.work_repository import WorkRepository
from yuki.services.agent_runner import AgentRuntime
from yuki.services.commands.ops_trace import _events

pytestmark = pytest.mark.usefixtures("loopback_provider")

ARTIFACT = (
    Path(__file__).resolve().parents[2] / "test-results" / "provider-quota-exhaustion-e2e.json"
)
RESULTS: dict[str, Any] = {}
KEY_ENV = "PROVIDER_QUOTA_E2E_KEY"
QUOTA = "LLMQuotaExhaustedError"
RATE = "LLMRateLimitError"
OPENAI_QUOTA_PRODUCTION = {
    "error": {
        "code": "credit_balance_exhausted",
        "message": "You have no credits remaining.",
        "param": None,
        "type": "insufficient_quota",
    }
}
OPENAI_QUOTA_DOCUMENTED = {
    "error": {
        "code": "insufficient_quota",
        "message": "You exceeded your current quota.",
        "param": None,
        "type": "insufficient_quota",
    }
}
OPENAI_RATE = {
    "error": {
        "code": "rate_limit_exceeded",
        "message": "Rate limit reached.",
        "param": None,
        "type": "requests",
    }
}
GEMINI_429 = {"error": {"code": 429, "message": "Quota exceeded.", "status": "RESOURCE_EXHAUSTED"}}
GEMINI_402 = {
    "error": {
        "code": 402,
        "message": "Your prepayment credits are depleted.",
        "status": "RESOURCE_EXHAUSTED",
    }
}


def gemini_reply(part):
    return {"candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": "STOP"}]}


GEMINI_SEND = gemini_reply({"functionCall": {"name": "send", "args": {"text": "one reminder"}}})
DEEPSEEK_402 = {
    "error": {
        "message": "Insufficient Balance",
        "type": "unknown_error",
        "param": None,
        "code": "invalid_request_error",
    }
}
OPENROUTER_402 = {"error": {"code": 402, "message": "Insufficient credits."}}
ANTHROPIC_402 = {"type": "error", "error": {"type": "billing_error", "message": "Billing."}}
ANTHROPIC_400 = {
    "type": "error",
    "error": {"type": "invalid_request_error", "message": "Your credit balance is too low."},
}
ANTHROPIC_429 = {"type": "error", "error": {"type": "rate_limit_error", "message": "Slow down."}}

# case: (protocol, status, body, headers, category, Work-retryable)
CASES: dict[str, tuple[str, int, Any, dict[str, str], str, bool]] = {
    "Q1_openai_429_quota_production": (
        "chat_completions",
        429,
        OPENAI_QUOTA_PRODUCTION,
        {},
        QUOTA,
        False,
    ),
    "Q1_openai_429_quota_production_responses": (
        "responses",
        429,
        OPENAI_QUOTA_PRODUCTION,
        {},
        QUOTA,
        False,
    ),
    "Q2_openai_429_quota_documented": (
        "chat_completions",
        429,
        OPENAI_QUOTA_DOCUMENTED,
        {},
        QUOTA,
        False,
    ),
    "Q3_openai_429_rate_limit": (
        "chat_completions",
        429,
        OPENAI_RATE,
        {"retry-after": "20"},
        RATE,
        True,
    ),
    "Q4_429_without_body": ("chat_completions", 429, None, {}, RATE, True),
    "Q4_429_non_json_body": ("chat_completions", 429, "busy", {}, RATE, True),
    "Q5_gemini_429_resource_exhausted": ("gemini", 429, GEMINI_429, {}, RATE, True),
    "Q6_anthropic_429_rate_limit": ("anthropic_messages", 429, ANTHROPIC_429, {}, RATE, True),
    "Q7_deepseek_402": ("chat_completions", 402, DEEPSEEK_402, {}, "LLMError", False),
    "Q7_openrouter_402": ("chat_completions", 402, OPENROUTER_402, {}, "LLMError", False),
    "Q7_gemini_402": ("gemini", 402, GEMINI_402, {}, QUOTA, False),
    "Q7_gemini_gateway": ("gemini", 402, OPENROUTER_402, {}, "LLMError", False),
    "Q7_gemini_conflict": ("gemini", 402, GEMINI_429, {}, "LLMError", False),
    "Q7_other_wire": ("responses", 402, GEMINI_402, {}, "LLMError", False),
    "Q7_gemini_billed": (
        "gemini",
        402,
        {**GEMINI_402, "usageMetadata": {"thoughtsTokenCount": 1}},
        {},
        QUOTA,
        False,
    ),
    "Q7_gemini_output": (
        "gemini",
        402,
        {**GEMINI_402, **GEMINI_SEND},
        {},
        "LLMError",
        False,
    ),
    "Q7_anthropic_402_billing": ("anthropic_messages", 402, ANTHROPIC_402, {}, "LLMError", False),
    "Q7_anthropic_400_low_balance": (
        "anthropic_messages",
        400,
        ANTHROPIC_400,
        {},
        "LLMInvalidRequestError",
        False,
    ),
}
PROVIDERS = {
    "chat_completions": "openai",
    "responses": "openai",
    "anthropic_messages": "anthropic",
    "gemini": "gemini",
}
CHAT_REPLY = {
    "id": "chat-1",
    "choices": [
        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}
    ],
    "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
}
REQUEST = ChatRequest(messages=(ChatMessage("user", "ping"),), model="", max_output_tokens=16)


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    scenarios = json.dumps(RESULTS, ensure_ascii=False, indent=2, sort_keys=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "suite": "tests/integration/test_provider_quota_exhaustion_e2e.py",
                "suite_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                "scenarios": RESULTS,
                "results_sha256": hashlib.sha256(scenarios.encode()).hexdigest(),
            },
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


class _Upstream:
    """Loopback model endpoint answering one fixed status, body and headers."""

    def __init__(self, status: int, body: Any, headers: dict[str, str] | None = None) -> None:
        self.status = status
        self.body = (
            b""
            if body is None
            else body.encode()
            if isinstance(body, str)
            else json.dumps(body).encode()
        )
        self.headers = headers or {}
        self.requests = 0
        self.next_response: _Upstream | None = None
        self.server: asyncio.Server | None = None

    async def handle(self, reader, writer):
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                length = next(
                    int(line.split(b":", 1)[1])
                    for line in head.split(b"\r\n")
                    if line.lower().startswith(b"content-length:")
                )
                await reader.readexactly(length)
                self.requests += 1
                extra = "".join(f"{key}: {value}\r\n" for key, value in self.headers.items())
                writer.write(
                    f"HTTP/1.1 {self.status} X\r\nContent-Type: application/json\r\n{extra}"
                    f"Content-Length: {len(self.body)}\r\n\r\n".encode()
                    + self.body
                )
                await writer.drain()
                if self.next_response is not None:
                    self.status, self.body = self.next_response.status, self.next_response.body
                    self.next_response = self.next_response.next_response
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()

    async def __aenter__(self) -> str:
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        return f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}/v1"

    async def __aexit__(self, *exc_info: object) -> None:
        assert self.server is not None
        self.server.close()


def _profile(profile_id: str, protocol: str, base_url: str) -> ModelProfile:
    return ModelProfile(
        id=profile_id,
        provider=PROVIDERS[protocol],
        protocol=ModelProtocol(protocol),
        base_url=base_url,
        api_key_env=KEY_ENV,
        model=f"model-{profile_id}",
        timeout_seconds=30.0,
        # The transport retry budget must not be spent on an explicit refusal.
        max_retries=2,
        default_temperature=0.5,
        default_max_output_tokens=64,
        capabilities=frozenset({ModelCapability.TOOLS}),
    )


def _executor(database, *profiles: ModelProfile) -> TaskModelExecutor:
    head, *rest = profiles
    return TaskModelExecutor(
        router=ModelRouter(
            ModelProfileCatalog(
                profiles={profile.id: profile for profile in profiles},
                routes={
                    task: ModelRoute(
                        task=task,
                        profile_id=head.id,
                        fallback_profile_ids=tuple(profile.id for profile in rest),
                    )
                    for task in ModelTask
                },
            )
        ),
        pool=ModelClientPool(secret_overrides={KEY_ENV: "synthetic"}),
        invocations=ModelInvocationRepository(database),
    )


async def _rows(database) -> list[tuple[str, bool, str | None, int]]:
    async with database.read_session() as reader:
        rows = (
            await reader.scalars(select(ModelInvocationModel).order_by(ModelInvocationModel.id))
        ).all()
    return [
        (row.profile_id, row.success, row.error_category, row.physical_request_count)
        for row in rows
    ]


# --------------------------------------------------------------------------- Q1-Q7


@pytest.mark.parametrize("case", sorted(CASES))
async def test_refusal_category_per_provider(database, case):
    protocol, status, body, headers, category, retryable = CASES[case]
    upstream = _Upstream(status, body, headers)
    async with upstream as url:
        executor = _executor(database, _profile("head", protocol, url))
        try:
            with pytest.raises(LLMError) as raised:
                await executor.execute(ModelTask.CHAT_AGENT, REQUEST)
        finally:
            await executor.close()
    error = raised.value
    failure = classify_failure(error)
    assert type(error).__name__ == category
    assert (failure.code, failure.retryable) == (category, retryable)
    # An explicit refusal is answered once; the transport retry is not spent on it.
    assert upstream.requests == 1
    if case == "Q3_openai_429_rate_limit":
        assert failure.diagnostics["retry_after_seconds"] == 20.0
    RESULTS[case] = {
        "http_status": status,
        "category": type(error).__name__,
        "work_retryable": failure.retryable,
        "diagnostics": {
            key: error.diagnostics[key]
            for key in ("code", "type", "retry_after_seconds")
            if key in error.diagnostics
        },
        "upstream_requests": upstream.requests,
    }


# --------------------------------------------------------------------------- Q8-Q9


@pytest.mark.parametrize(
    "case", ["Q1_openai_429_quota_production", "Q3_openai_429_rate_limit", "Q7_gemini_402"]
)
async def test_work_activation_stops_on_quota_and_requeues_rate_limit(database, tmp_path, case):
    protocol, status, body, headers, category, retryable = CASES[case]
    upstream = _Upstream(status, body, headers)
    env = await social_env(database, tmp_path)
    repository = WorkRepository(database)
    lease = await repository.acquire(env.context.conversation_id, 1)

    async def validate():
        assert await repository.valid(lease)

    control = WorkControl(
        repository, lease, "quota", message_source(), validate, deployment=WorkDeployment()
    )
    control.current = await repository.accept(
        lease, source_key="quota", source=control.source, goal="audit sources"
    )
    harness = build_harness(database, make_settings(database.url), FakeLLMProvider())
    chat = harness.processor._chat
    backend = StubAgentBackend()
    backend.execute_call = AsyncMock(side_effect=AssertionError("no tool execution"))
    async with upstream as url:
        chat.runtime.runner._models = _executor(database, _profile("head", protocol, url))
        runtime = AgentRuntime(
            origin=TurnOrigin.USER_MESSAGE,
            actor_user_id="1001",
            actor_is_superuser=False,
            conversation_key="quota",
            current_group_id=None,
            bot_user_id="9999",
            gateway=None,
            runtime_config=await chat._runtime_config.snapshot(),
            allowed_capabilities=frozenset({"web"}),
            fixed_tools=(ChatTool("read_fixture", "read", {"type": "object"}),),
            work_control=control,
        )
        started = time.time()
        try:
            result = await chat.runtime.runner.run(
                (ChatMessage("system", "fixed"), ChatMessage("user", "audit sources")),
                runtime,
                backend,
            )
        finally:
            await chat.runtime.runner._models.close()
    persisted = await repository.get(control.current["id"])
    async with database.read_session() as reader:
        saved = (
            (await reader.execute(select(recovery).where(recovery.c.work_id == persisted["id"])))
            .mappings()
            .one()
        )
    failure = result.outcome.failure
    recorded = json.loads(saved["failure_json"])
    assert (failure.code, failure.retryable) == (category, retryable)
    assert (recorded["code"], recorded["retryable"]) == (category, retryable)
    assert upstream.requests == 1 and persisted["model_requests"] == 1
    if retryable:
        # Q9: re-queued, not before the upstream's Retry-After.
        assert result.work_state == persisted["state"] == "queued"
        assert saved["not_before"] >= started + 20
    else:
        # Q8: the Work fails once with the category; nothing re-queues it.
        assert result.work_state == persisted["state"] == "failed"
        assert persisted["reason"] == category
        assert saved["not_before"] == 0
    await repository.release(lease)
    RESULTS[f"Q8_Q9_work[{case}]"] = {
        "failure_code": failure.code,
        "retryable": failure.retryable,
        "work_state": persisted["state"],
        "exit_reason": saved["exit_reason"],
        "upstream_requests": upstream.requests,
        "model_requests": persisted["model_requests"],
    }


# --------------------------------------------------------------------------- Q10


@pytest.mark.parametrize(
    "case,switches",
    [
        ("Q1_openai_429_quota_production", True),
        ("Q7_deepseek_402", False),
        ("Q7_gemini_402", True),
        ("Q7_gemini_gateway", False),
        ("Q7_gemini_conflict", False),
        ("Q7_gemini_billed", False),
        ("Q7_gemini_output", False),
        ("Q7_other_wire", False),
    ],
)
async def test_only_confirmed_refusals_reach_fallback(database, case, switches):
    protocol, status, body, headers, category, _retryable = CASES[case]
    head = _Upstream(status, body, headers)
    fallback = _Upstream(200, gemini_reply({"text": "ok"}))
    async with head as head_url, fallback as fallback_url:
        executor = _executor(
            database,
            _profile("head", protocol, head_url),
            _profile("fallback", "gemini", fallback_url),
        )
        try:
            response = await executor.execute(ModelTask.CHAT_AGENT, REQUEST)
            error = None
        except LLMError as exc:
            response, error = None, exc
        finally:
            await executor.close()
    rows = await _rows(database)
    if switches:
        assert error is None and response is not None and response.content == "ok"
        assert rows == [("head", False, category, 1), ("fallback", True, None, 1)]
    else:
        assert type(error).__name__ == category and fallback.requests == 0
        assert error.diagnostics["not_accepted_request_count"] == 0
        assert rows == [("head", False, category, 1)]
    RESULTS[f"Q10_fallback[{case}]"] = {
        "rows": rows,
        "fallback_requests": fallback.requests,
    }


# --------------------------------------------------------------------------- Q11


async def test_admin_connection_test_reports_quota_for_the_production_body(database):
    upstream = _Upstream(429, OPENAI_QUOTA_PRODUCTION)
    async with upstream as url:
        executor = _executor(database, _profile("head", "chat_completions", url))
        try:
            with pytest.raises(LLMError) as raised:
                await executor.execute(ModelTask.CHAT_AGENT, REQUEST)
        finally:
            await executor.close()
    assert error_category(raised.value) == "quota"
    RESULTS["Q11_admin_quota"] = {"category": error_category(raised.value)}


@pytest.mark.parametrize(
    ("header", "seconds"),
    [
        ("0", 0),
        ("172800", 172800),
        ("Sun, 06 Nov 1994 08:49:37 GMT", 0),
        ("Sunday, 06-Nov-94 08:49:37 GMT", 0),
        ("Sun Nov  6 08:49:37 1994", 0),
        ("1e10", None),
        ("1.25", None),
        ("Jan 5 2037 05:49", None),
    ],
)
async def test_retry_after_trace(database, header, seconds):
    upstream = _Upstream(429, OPENAI_RATE, {"retry-after": header})
    async with upstream as url:
        executor = _executor(database, _profile("head", "chat_completions", url))
        try:
            async with trace_span("turn", {}, recorder=TraceRecorder(database)):
                with pytest.raises(LLMError) as raised:
                    await executor.execute(ModelTask.CHAT_AGENT, REQUEST)
        finally:
            await executor.close()
    failure = classify_failure(raised.value)
    async with database.read_session() as reader:
        entries = list(await reader.scalars(select(Entry).order_by(Entry.id)))
    steps = [s.what for s in _events(entries, time.time(), False, {}) if s.category == "模型"]
    RESULTS[f"Q12_{header}"] = {"steps": steps, "requests": upstream.requests}
    assert failure.retryable and upstream.requests == 1
    assert failure.diagnostics.get("retry_after_seconds") == seconds
    assert len(steps) == 1
    if seconds is None:
        assert "秒后重试" not in steps[0]
    else:
        assert f"{seconds} 秒后重试" in steps[0]


async def test_retry_after_final_hop(database):
    first = _Upstream(429, OPENAI_RATE, {"retry-after": "15"})
    last = _Upstream(429, OPENAI_RATE, {"retry-after": "31"})
    async with first as head, last as backup:
        executor = _executor(
            database,
            _profile("head", "chat_completions", head),
            _profile("backup", "chat_completions", backup),
        )
        try:
            async with trace_span("turn", {}, recorder=TraceRecorder(database)):
                with pytest.raises(LLMError) as raised:
                    await executor.execute(ModelTask.CHAT_AGENT, REQUEST)
        finally:
            await executor.close()
    async with database.read_session() as reader:
        entries = list(await reader.scalars(select(Entry).order_by(Entry.id)))
    (step,) = [s.what for s in _events(entries, time.time(), False, {}) if s.category == "模型"]
    RESULTS["Q12_final"] = {"step": step, "requests": [first.requests, last.requests]}
    assert first.requests == last.requests == 1
    assert classify_failure(raised.value).diagnostics["retry_after_seconds"] == 31
    assert step.index("15 秒后重试") < step.index("31 秒后重试")


# --------------------------------------------------------------------------- Q13-Q15


@pytest.mark.parametrize(
    ("case_id", "confirmed"),
    [("Q7_gemini_402", True), ("Q7_gemini_gateway", False), ("Q7_gemini_billed", False)],
)
async def test_schedule_first_provider_refusal(database, tmp_path, case_id, confirmed):
    case = await setup_run(database, tmp_path)
    protocol, status, body, _, category, _ = CASES[case_id]
    head = _Upstream(status, body)
    case.clock.advance(2)
    async with head as url:
        executor = case.chat.runtime.runner._models = _executor(
            database, _profile("head", protocol, url)
        )
        try:
            run = await case.dispatch()
            assert await case.dispatch() == run
        finally:
            await executor.close()
    task, (history,) = await case.service.history(case.row.id, actor=case.actor)
    async with database.read_session() as reader:
        (alarm,) = await failing_automations(reader)
    assert head.requests == run.llm_calls == 1
    assert not sent(case.env) and run.tool_calls == 0
    assert task.run_count == 1 and task.next_run_at is None
    assert run.error_category == category
    assert run.id == history.id == alarm["run_id"]
    assert run.status.value == alarm["run_status"] == ("failed" if confirmed else "uncertain")
    if confirmed:
        assert (
            history.result_summary["provider_outcome"]
            == alarm["provider_outcome"]
            == "not_accepted"
        )
        assert history.delivery["evidence"] == alarm["delivery_evidence"] == "no_send_recorded"
    else:
        assert history.delivery["evidence"] != "no_send_recorded"
        assert "provider_outcome" not in alarm and "delivery_evidence" not in alarm
    RESULTS[f"Q13_{case_id}"] = {
        "run": run.status.value,
        "provider_outcome": alarm.get("provider_outcome"),
        "watchdog_delivery": alarm.get("delivery_evidence"),
        "delivery": history.delivery["evidence"],
        "rows": await _rows(database),
        "run_count": task.run_count,
        "gateway_sends": len(sent(case.env)),
    }


async def test_schedule_distinguishes_exhausted_chain_from_later_delivery(database, tmp_path):
    case = await setup_run(
        database, tmp_path, trigger={"type": "interval", "seconds": 600}, max_runs=2
    )
    head = _Upstream(402, GEMINI_402)
    backup = _Upstream(402, {"error": {"code": 402, "status": "RESOURCE_EXHAUSTED"}})
    backup.next_response = _Upstream(200, GEMINI_SEND)
    backup.next_response.next_response = _Upstream(200, gemini_reply({"text": "done"}))
    case.clock.advance(601)
    async with head as first_url, backup as second_url:
        executor = case.chat.runtime.runner._models = _executor(
            database,
            _profile("head", "gemini", first_url),
            _profile("backup", "gemini", second_url),
        )
        try:
            first = await case.dispatch()
            assert first.status.value == "failed" and first.error_category == QUOTA
            assert first.llm_calls == 2 and not sent(case.env)
            task = await case.repository.get(case.row.id)
            assert task.run_count == 1 and task.next_run_at > first.scheduled_for
            assert await case.dispatch() == first
            next_slot = case.clock.value = task.next_run_at
            second = await case.dispatch()
            assert second.id != first.id and second.scheduled_for == task.next_run_at
            assert second.status.value == "succeeded" and second.llm_calls == 3
            assert len(sent(case.env)) == 1
        finally:
            await executor.close()
    task, (latest, prior) = await case.service.history(case.row.id, actor=case.actor)
    assert task.run_count == 2 and task.next_run_at is None
    assert latest.delivery["confirmed_parts"] == 1
    assert prior.delivery["evidence"] == "no_send_recorded"
    rows = await _rows(database)
    assert rows == [
        ("head", False, QUOTA, 1),
        ("backup", False, QUOTA, 1),
        ("head", False, QUOTA, 1),
        ("backup", True, None, 1),
        ("backup", True, None, 1),  # continue the private response on its original profile
    ]
    RESULTS["Q14_schedule"] = {
        "rows": rows,
        "slots": [first.status.value, second.status.value],
        "run_count": task.run_count,
        "gateway_sends": len(sent(case.env)),
        "delivery": [prior.delivery["evidence"], latest.delivery["evidence"]],
        "later_on_original_schedule": second.scheduled_for == next_slot,
    }


async def test_later_refusal_cannot_hide_earlier_send(database, tmp_path):
    case = await setup_run(database, tmp_path)
    head = _Upstream(
        200, gemini_reply({"functionCall": {"name": "send", "args": {"text": "progress"}}})
    )
    head.next_response = _Upstream(402, GEMINI_402)
    case.clock.advance(2)
    async with head as url:
        executor = case.chat.runtime.runner._models = _executor(
            database, _profile("head", "gemini", url)
        )
        try:
            run = await case.dispatch()
        finally:
            await executor.close()
    _, (history,) = await case.service.history(case.row.id, actor=case.actor)
    assert run.status.value == "uncertain" and run.llm_calls == head.requests == 2
    assert len(sent(case.env)) == history.delivery["confirmed_parts"] == 1
    assert "provider_outcome" not in run.result_summary
    RESULTS["Q15_after_send"] = {
        "run": run.status.value,
        "confirmed_parts": history.delivery["confirmed_parts"],
        "rows": await _rows(database),
        "gateway_sends": len(sent(case.env)),
    }
