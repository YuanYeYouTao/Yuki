"""E2E: an explicit per-task fallback chain, switched only after a request was not accepted.

Real loopback upstreams reach the production adapters through ``ModelClientPool``;
the executor, invocation repository, Work admission/journal and the real Main runner
run unchanged. Facts go to ``test-results/model-fallback-chain-e2e.json`` without
timings, ports or IDs, so two runs of one commit give the same bytes.

Failure cases written before the implementation (task book 2026-11-23 §8):

F1  an empty chain changes today's failure (exception, rows, diagnostics), including a
    missing key, which records no invocation row without a chain;
F2  the head's connection is refused (retries exhausted) and the fallback is not used,
    or the fallback receives the request more than once;
F3  head HTTP 429 / 503 (after its own retries) / 401 does not switch;
F4  a 0-request head failure (missing key) or a local pool timeout does not switch, or
    its row does not record ``physical_request_count=0`` / the attempt;
F5  a cut reply, a read timeout, HTTP 504 (outcome unknown, owner decision 2026-11-23)
    or HTTP 400/404 (request-shaped) switches: the fallback receives a request;
F6  (removed with #763: an attempt whose outcome is unknown is no longer resent, F33)
F8  a request carrying a fallback's continuation goes to the head (or anywhere else
    when that profile is down);
F9  after a switch, the next request of the same chain tries the head again;
F10 after a restart, a restored continuation of the fallback is refused or rerouted;
F11 the next new chain does not start at the head once it is healthy (sticky state);
F12 a fallback lacking a requested capability, native search or capacity is called
    (a fallback without native search may be configured for a native-search head);
F13 all hops fail and the raised error is not the last dispatched hop's, or its
    diagnostics miss hops or the summed physical count;
F14 a provider-native request whose head was refused cannot switch to a capable hop;
F15 a fallback hop is dispatched beyond the Work root budget;
F16 cancelling while the head waits still reaches the fallback;
F17 a hot catalog change reroutes a pinned activation, or new requests keep the old chain;
F18 the Admin snapshot drops ``fallbacks`` or a Desktop save of the snapshot loses it;
F19 an invalid chain is accepted (unknown task, unknown/duplicate/head profile, missing
    capability, structured mismatch), or a non-native fallback of a native head is refused;
F20 changing the chain or a fallback profile keeps the Profile revision (a persisted
    continuation of the old fallback would be spliced onto a changed one);
F21 a structured task does not send the head's structured mode to the fallback, or a
    repair retry does not start at the head again;
F23 the watchdog does not report a task whose latest success is a fallback, or does
    not clear once the head succeeds again;
F24 a preempted best-effort background request switches to the fallback.

Added after Codex review round 1 (each failed on the first version):

F25 a head HTTP 503 whose body reports token usage still switches (both hops may bill);
F26 a head-owned ``response_item`` carried in ``continuation_items`` (no
    ``request.continuation``) walks the chain and reaches a fallback;
F27 the head was dispatched and failed not-accepted, the last fallback failed without a
    request (missing key): its 0-request error replaces the dispatched head's error;
F28 an Admin save whose document omits ``fallbacks`` (an older client) erases the chain;
    an explicit empty ``fallbacks`` must still clear it;
F29 a misspelled task with an empty list in ``[fallbacks]`` is accepted.

Added after Codex review round 2 (each failed before its fix):

F30 a Claude Messages head's 503 reporting only ``input_tokens`` (no cache counters,
    which the usage decoder leaves unknown) still switches, silently loses the
    uncached count or pretends it knows the total;
F31 after a hot reload removed the fallback that last succeeded, the watchdog leaves the
    task undetermined instead of reporting that the head is not answering;
F32 a Chat Completions fallback is accepted for a head of another protocol: its plain
    tool calls carry no continuation, so the chain's next request returns to the head,
    which (Responses) refuses that tool history (owner decision 2026-11-23: refuse at
    configuration time, no other follow state).

Added for #763 (a resend of a possibly accepted request bills it twice), each protocol
with ``max_retries=2``:

F33 a read timeout, a reply cut mid-body or HTTP 504 (outcome unknown) is resent within
    the hop: more than one physical request reaches the upstream;
F34 a refused connection or HTTP 503 (certainly not accepted) is no longer resent up to
    ``max_retries``;
F35 the surfaced error category of an unknown outcome changes (read timeout stays
    ``LLMTimeoutError``, a cut reply and 504 stay ``LLMUnavailableError``).

F36 a rejection reporting only cache or reasoning usage (including nested details)
    is resent on the same profile or switched, even with a native tool, or its actual
    counter is lost and a missing total treated as zero.

F7 (empty answer, truncation, content rejection) is the same non-switch rule as the
HTTP 400 case of F5; F22 (public compact) has no continuation and follows F2, an
execution compact carries one and follows F8.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any, NamedTuple

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy import select
from tests.conftest import build_harness, make_settings
from tests.support.agent_backend import StubAgentBackend
from tests.support.social_identity_cases import social_env
from tests.support.work_sources import message_source
from tests.unit.test_admin_api import admin as admin_fixture
from tests.unit.test_admin_api import command

import yuki.model_runtime.executor as executor_module
from yuki.domain.messages import (
    ChatImage,
    ChatMessage,
    ChatRequest,
    ChatTool,
    NativeToolDefinition,
    NativeToolType,
    ProviderContinuation,
)
from yuki.llm.base import (
    LLMConfigurationError,
    LLMError,
    LLMInvalidRequestError,
    LLMTimeoutError,
    LLMUnavailableError,
)
from yuki.llm.fake import FakeLLMProvider
from yuki.model_runtime.db_models import ModelInvocationModel
from yuki.model_runtime.executor import BackgroundModelPreempted, TaskModelExecutor
from yuki.model_runtime.health import model_fallback_facts
from yuki.model_runtime.models import (
    ModelCapability,
    ModelExecutionPriority,
    ModelProfile,
    ModelProtocol,
    ModelRoute,
    ModelSearchMode,
    ModelTask,
    StructuredOutputMode,
)
from yuki.model_runtime.pool import ModelClientPool, create_model_provider
from yuki.model_runtime.profiles import (
    ModelProfileCatalog,
    ModelRuntimeConfigurationError,
    parse_model_profile_catalog,
)
from yuki.model_runtime.repository import ModelInvocationRepository
from yuki.model_runtime.routes import ModelRouter
from yuki.model_runtime.structured import StructuredTaskRunner
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_budget import limit
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import journal
from yuki.services.agent_runner import AgentRuntime
from yuki.services.commands import ops_trace

admin = admin_fixture

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "model-fallback-chain-e2e.json"
RESULTS: dict[str, Any] = {}
TRIGGERS = ("refused", "http429", "http503", "http401", "missing_key", "pool_timeout")
NON_TRIGGERS = (
    "cut_reply",
    "read_timeout",
    "http400",
    "http404",
    "http504",
)
PROTOCOLS = ("chat_completions", "responses", "anthropic_messages", "gemini")
RETRY_CASES = ("read_timeout", "cut_reply", "http504", "http503", "refused")
PARTIAL_USAGE_CASES = [
    (
        "chat_completions",
        {"prompt_tokens_details": {"cached_tokens": 7}},
        "cached_prompt_tokens",
        False,
    ),
    (
        "responses",
        {"output_tokens_details": {"reasoning_tokens": 7}},
        "reasoning_tokens",
        False,
    ),
    ("responses", {"input_tokens_details": {"cached_tokens": 7}}, "cached_prompt_tokens", True),
    (
        "anthropic_messages",
        {"cache_creation": {"ephemeral_1h_input_tokens": 7}},
        "cache_creation_1h_input_tokens",
        False,
    ),
    ("gemini", {"thoughtsTokenCount": 7}, "reasoning_tokens", False),
]
EXPECTED = (
    "F1_empty_chain_unchanged",
    *(f"F2_F4_switch[{name}]" for name in TRIGGERS),
    *(f"F5_F6_no_switch[{name}]" for name in NON_TRIGGERS),
    *(f"F33_F35_retry[{protocol}-{case}]" for protocol in PROTOCOLS for case in RETRY_CASES),
    "F8_F9_F10_work_follows_fallback",
    "F11_new_chain_starts_at_head",
    "F12_F14_hop_prechecks",
    "F13_all_hops_fail",
    "F15_fallback_within_work_budget",
    "F16_cancel_stops_chain",
    "F17_pinned_activation_keeps_chain",
    "F18_admin_snapshot_round_trip",
    "F19_invalid_chains_rejected",
    "F20_revision_covers_chain",
    "F21_structured_task",
    "F23_watchdog_fact",
    "F24_preempted_background",
    "F25_usage_reported_no_switch",
    "F26_continuation_items_pinned",
    "F27_last_dispatched_error",
    "F30_partial_usage_no_switch",
    *(f"F36_partial_usage[{protocol},{field}]" for protocol, _, field, _ in PARTIAL_USAGE_CASES),
)
KEY_ENV = "MODEL_FALLBACK_E2E_KEY"
MISSING_KEY_ENV = "MODEL_FALLBACK_E2E_ABSENT_KEY"
CHAT_REPLY = {
    "id": "chat-1",
    "choices": [
        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}
    ],
    "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
}


def _responses(*output: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": "resp_1",
        "status": "completed",
        "output": list(output),
        "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
    }


RESPONSES_TEXT = _responses(
    {
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "status": "completed",
        "content": [{"type": "output_text", "text": "done", "annotations": []}],
    }
)
RESPONSES_CALL = _responses(
    {
        "type": "function_call",
        "id": "fc_1",
        "call_id": "call_1",
        "name": "read_fixture",
        "arguments": "{}",
        "status": "completed",
    }
)


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    scenarios = json.dumps(RESULTS, ensure_ascii=False, indent=2, sort_keys=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "suite": "tests/integration/test_model_fallback_chain_e2e.py",
                "suite_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                "scenarios": RESULTS,
                "scenarios_passed": sorted(RESULTS),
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


@pytest.fixture(autouse=True)
def _direct_network(monkeypatch):
    for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv(MISSING_KEY_ENV, raising=False)


@pytest.fixture
def phases(monkeypatch):
    """Capture the content-free ``model_phases`` facts the executor records."""
    captured: list[dict[str, Any]] = []
    original = executor_module.record_trace

    async def record(kind: str, payload: object) -> None:
        if kind == "model_phases":
            assert isinstance(payload, dict)
            captured.append(payload)
        await original(kind, payload)

    monkeypatch.setattr(executor_module, "record_trace", record)
    return captured


class _Status(NamedTuple):
    status: int
    body: dict[str, Any]


class _Upstream:
    """Scripted HTTP/1.1 model endpoint.

    Each request consumes one step (the last one repeats): an ``int`` answers that HTTP
    status, a ``dict`` answers 200 with that JSON, ``"cut"`` drops the reply mid-body,
    ``("slow", seconds)`` answers the next step late.
    """

    def __init__(self, *script: Any) -> None:
        self.script = list(script)
        self.bodies: list[dict[str, Any]] = []
        self.received = asyncio.Event()
        self.server: asyncio.Server | None = None
        self.handlers: set[asyncio.Task[Any]] = set()

    @property
    def requests(self) -> int:
        return len(self.bodies)

    def _step(self) -> Any:
        return self.script.pop(0) if len(self.script) > 1 else self.script[0]

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        assert task is not None
        self.handlers.add(task)
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                length = next(
                    int(line.split(b":", 1)[1])
                    for line in head.split(b"\r\n")
                    if line.lower().startswith(b"content-length:")
                )
                self.bodies.append(json.loads(await reader.readexactly(length)))
                self.received.set()
                step = self._step()
                if isinstance(step, tuple) and not isinstance(step, _Status):
                    await asyncio.sleep(step[1])
                    step = self._step()
                if isinstance(step, _Status):
                    status, body = step.status, json.dumps(step.body).encode()
                else:
                    body = json.dumps(
                        step if isinstance(step, dict) else {"error": {"code": "synthetic"}}
                    ).encode()
                    status = 200 if isinstance(step, dict) else step
                if step == "cut":
                    status, body = 200, json.dumps(CHAT_REPLY).encode()
                writer.write(
                    f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\n\r\n".encode()
                    + (body[: len(body) // 2] if step == "cut" else body)
                )
                await writer.drain()
                if step == "cut":
                    return
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()
            self.handlers.discard(task)

    async def __aenter__(self) -> str:
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        return f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}/v1"

    async def __aexit__(self, *exc_info: object) -> None:
        assert self.server is not None
        self.server.close()
        # Idle keep-alive connections end with the scenario, not at loop shutdown.
        for task in tuple(self.handlers):
            task.cancel()
        await asyncio.gather(*self.handlers, return_exceptions=True)


async def _refused_url() -> str:
    # Start the scenario's listeners first so none can reuse this port after close.
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()
    return f"http://127.0.0.1:{port}/v1"


def _profile(
    profile_id: str, base_url: str, protocol: str = "chat_completions", **fields: Any
) -> ModelProfile:
    values: dict[str, Any] = {
        "id": profile_id,
        "provider": "openai",
        "protocol": ModelProtocol(protocol),
        "base_url": base_url,
        "api_key_env": KEY_ENV,
        "model": f"model-{profile_id}",
        "timeout_seconds": 30.0,
        "max_retries": 0,
        "default_temperature": 0.5,
        "default_max_output_tokens": 64,
        "capabilities": frozenset({ModelCapability.TOOLS}),
        **fields,
    }
    return ModelProfile(**values)


def _catalog(*profiles: ModelProfile) -> ModelProfileCatalog:
    head, *rest = profiles
    return ModelProfileCatalog(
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


def _executor(
    database,
    *profiles: ModelProfile,
    injected: dict[str, Any] | None = None,
) -> TaskModelExecutor:
    return TaskModelExecutor(
        router=ModelRouter(_catalog(*profiles)),
        pool=ModelClientPool(secret_overrides={KEY_ENV: "synthetic"}, injected_profiles=injected),
        invocations=ModelInvocationRepository(database),
    )


REQUEST = ChatRequest(messages=(ChatMessage("user", "ping"),), model="", max_output_tokens=16)


async def _rows(database) -> list[dict[str, Any]]:
    async with database.read_session() as reader:
        rows = (
            await reader.scalars(select(ModelInvocationModel).order_by(ModelInvocationModel.id))
        ).all()
    return [
        {
            "profile_id": row.profile_id,
            "success": row.success,
            "error_category": row.error_category,
            "physical_request_count": row.physical_request_count,
        }
        for row in rows
    ]


def _hops(captured: list[dict[str, Any]]) -> list[Any]:
    return [item.get("route_hops") for item in captured]


async def _outcome(executor: TaskModelExecutor, request: ChatRequest = REQUEST, **kw: Any):
    try:
        response = await executor.execute(ModelTask.CHAT_AGENT, request, **kw)
    except LLMError as exc:
        return exc, None
    return None, response


# --------------------------------------------------------------------------- F1


async def test_empty_chain_keeps_todays_failure(database, phases):
    url = await _refused_url()
    executor = _executor(database, _profile("head", url))
    error, _ = await _outcome(executor)
    await executor.close()
    assert isinstance(error, LLMUnavailableError)
    assert isinstance(error.__cause__, httpx.ConnectError)
    assert "fallback_hops" not in error.diagnostics
    assert error.diagnostics["physical_request_count"] == 1
    rows = await _rows(database)
    assert rows == [
        {
            "profile_id": "head",
            "success": False,
            "error_category": "LLMUnavailableError",
            "physical_request_count": 1,
        }
    ]
    assert _hops(phases) == [None]
    unconfigured = _executor(database, _profile("head", url, api_key_env=MISSING_KEY_ENV))
    missing, _ = await _outcome(unconfigured)
    await unconfigured.close()
    assert isinstance(missing, LLMConfigurationError)
    assert missing.diagnostics == {}
    assert await _rows(database) == rows  # no row without a chain, as before
    RESULTS["F1_empty_chain_unchanged"] = {
        "error": type(error).__name__,
        "diagnostic_keys": sorted(error.diagnostics),
        "rows": rows,
        "missing_key_error": type(missing).__name__,
        "missing_key_rows_added": 0,
    }


# --------------------------------------------------------------------------- F2-F4


@pytest.mark.parametrize("trigger", TRIGGERS)
async def test_not_accepted_head_failure_switches_once(database, phases, trigger):
    upstream = {
        "http429": _Upstream(429),
        "http503": _Upstream(503),
        "http401": _Upstream(401),
    }.get(trigger)
    fallback = _Upstream(CHAT_REPLY)
    injected: dict[str, Any] = {}
    async with fallback as fallback_url:
        if upstream is not None:
            head_url = await upstream.__aenter__()
        else:
            head_url = await _refused_url()
        # One transport retry on the head: its own bounded retry runs before a switch.
        head = _profile("head", head_url, max_retries=1)
        if trigger == "missing_key":
            head = head.model_copy(update={"api_key_env": MISSING_KEY_ENV})
        if trigger == "pool_timeout":

            def full_pool(request: httpx.Request) -> httpx.Response:
                raise httpx.PoolTimeout("no free connection", request=request)

            injected["head"] = create_model_provider(
                head,
                "synthetic",
                client=httpx.AsyncClient(
                    base_url=head_url, transport=httpx.MockTransport(full_pool)
                ),
            )
        executor = _executor(database, head, _profile("fallback", fallback_url), injected=injected)
        try:
            error, response = await _outcome(executor)
        finally:
            await executor.close()
            if upstream is not None:
                await upstream.__aexit__()
    assert error is None and response is not None
    assert response.content == "ok"
    assert fallback.requests == 1
    assert fallback.bodies[0]["model"] == "model-fallback"
    expected_head_category = {
        "refused": "LLMUnavailableError",
        "http429": "LLMRateLimitError",
        "http503": "LLMUnavailableError",
        "http401": "LLMAuthenticationError",
        "missing_key": "LLMConfigurationError",
        "pool_timeout": "LLMTimeoutError",
    }[trigger]
    head_physical = {"missing_key": 0, "http429": 1, "http401": 1}.get(trigger, 2)
    rows = await _rows(database)
    assert rows == [
        {
            "profile_id": "head",
            "success": False,
            "error_category": expected_head_category,
            "physical_request_count": head_physical,
        },
        {
            "profile_id": "fallback",
            "success": True,
            "error_category": None,
            "physical_request_count": 1,
        },
    ]
    if upstream is not None:
        assert upstream.requests == head_physical
    (hops,) = _hops(phases)
    assert [hop["profile_id"] for hop in hops] == ["head", "fallback"]
    assert [hop["outcome"] for hop in hops] == ["failed_not_accepted", "success"]
    assert phases[0]["profile_id"] == "fallback"
    RESULTS[f"F2_F4_switch[{trigger}]"] = {
        "rows": rows,
        "route_hops": hops,
        "fallback_requests": fallback.requests,
    }


# --------------------------------------------------------------------------- F5-F6


@pytest.mark.parametrize("case", NON_TRIGGERS)
async def test_unknown_or_request_shaped_failure_never_switches(database, phases, case):
    upstream = {
        "cut_reply": _Upstream("cut"),
        "read_timeout": _Upstream(("slow", 2.0), CHAT_REPLY),
        "http400": _Upstream(400),
        "http404": _Upstream(404),
        "http504": _Upstream(504),
    }[case]
    fallback = _Upstream(CHAT_REPLY)
    async with fallback as fallback_url, upstream as head_url:
        executor = _executor(
            database,
            _profile("head", head_url, timeout_seconds=0.5),
            _profile("fallback", fallback_url),
        )
        error, _response = await _outcome(executor)
        await executor.close()
    assert error is not None
    assert fallback.requests == 0
    expected = {
        "cut_reply": LLMUnavailableError,
        "read_timeout": LLMTimeoutError,
        "http400": LLMInvalidRequestError,
        "http404": LLMError,
        "http504": LLMUnavailableError,
    }[case]
    assert type(error) is expected, error
    rows = await _rows(database)
    assert [row["profile_id"] for row in rows] == ["head"]
    (hops,) = _hops(phases)
    assert [hop["outcome"] for hop in hops] == ["failed"]
    RESULTS[f"F5_F6_no_switch[{case}]"] = {
        "error": type(error).__name__,
        "cause": type(error.__cause__).__name__ if error.__cause__ else None,
        "head_requests": upstream.requests,
        "fallback_requests": fallback.requests,
    }


# --------------------------------------------------------------------------- F33-F35


def _protocol_profile(url: str, protocol: str) -> ModelProfile:
    provider = {"anthropic_messages": "anthropic", "gemini": "gemini"}.get(protocol, "openai")
    extra: dict[str, Any] = {"thinking_enabled": False} if protocol == "anthropic_messages" else {}
    return _profile(
        "head",
        url,
        protocol=protocol,
        provider=provider,
        timeout_seconds=0.5,
        max_retries=2,
        **extra,
    )


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("case", RETRY_CASES)
async def test_transport_retry_resends_only_unaccepted_requests(database, case, protocol):
    upstream = {
        # Answers only after the read timeout; a resend would get (and pay for) a reply.
        "read_timeout": _Upstream(("slow", 2.0), CHAT_REPLY),
        "cut_reply": _Upstream("cut"),
        "http504": _Upstream(504),
        "http503": _Upstream(503),
    }.get(case)
    if upstream is None:
        url = await _refused_url()
        executor = _executor(database, _protocol_profile(url, protocol))
        error, _response = await _outcome(executor)
        await executor.close()
    else:
        async with upstream as url:
            executor = _executor(database, _protocol_profile(url, protocol))
            error, _response = await _outcome(executor)
            await executor.close()
    expected_requests = 3 if case in {"http503", "refused"} else 1
    expected_error = {
        "read_timeout": LLMTimeoutError,
        "cut_reply": LLMUnavailableError,
        "http504": LLMUnavailableError,
        "http503": LLMUnavailableError,
        "refused": LLMUnavailableError,
    }[case]
    (row,) = await _rows(database)
    physical = {
        "upstream_requests": upstream.requests if upstream is not None else None,
        "physical_request_count": row["physical_request_count"],
    }
    assert type(error) is expected_error, (error, physical)
    assert row["physical_request_count"] == expected_requests, physical
    if upstream is not None:
        assert upstream.requests == expected_requests, physical
    RESULTS[f"F33_F35_retry[{protocol}-{case}]"] = {
        "error": type(error).__name__,
        **physical,
    }


# --------------------------------------------------------------------------- F8-F10


async def test_work_chain_follows_the_answering_fallback(database, tmp_path, phases):
    head_upstream = _Upstream(503)
    fallback_upstream = _Upstream(RESPONSES_CALL, RESPONSES_TEXT)
    env = await social_env(database, tmp_path)
    repository = WorkRepository(database)
    lease = await repository.acquire(env.context.conversation_id, 1)

    async def validate():
        assert await repository.valid(lease)

    control = WorkControl(
        repository, lease, "fallback-chain", message_source(), validate, deployment=WorkDeployment()
    )
    control.current = await repository.accept(
        lease, source_key="fallback-chain", source=control.source, goal="read fixture"
    )
    harness = build_harness(database, make_settings(database.url), FakeLLMProvider())
    chat = harness.processor._chat
    executed: list[str] = []

    async def read_fixture(invocation):
        executed.append(invocation.call.function.name)
        return json.dumps({"ok": True, "value": "fixture"})

    backend = StubAgentBackend(execute_call=read_fixture, parallel_safe=lambda *a: True)
    async with head_upstream as head_url, fallback_upstream as fallback_url:
        head = _profile("head", head_url)
        fallback = _profile("fallback", fallback_url, protocol="responses")
        executor = _executor(database, head, fallback)
        chat.runtime.runner._models = executor
        runtime = AgentRuntime(
            origin=TurnOrigin.USER_MESSAGE,
            actor_user_id="1001",
            actor_is_superuser=False,
            conversation_key="fallback-chain",
            current_group_id=None,
            bot_user_id="9999",
            gateway=None,
            runtime_config=await chat._runtime_config.snapshot(),
            allowed_capabilities=frozenset(),
            fixed_tools=(ChatTool("read_fixture", "read", {"type": "object"}),),
            work_control=control,
        )
        # The production Work activation binds its control for every model call.
        token = current_work_control.set(control)
        try:
            result = await chat.runtime.runner.run(
                (ChatMessage("system", "fixed"), ChatMessage("user", "read the fixture")),
                runtime,
                backend,
            )
        finally:
            current_work_control.reset(token)
        # F8/F10: a new process (fresh pool, same catalog) given the fallback's
        # continuation, as restored from the journal, goes to the fallback only.
        restored = _executor(database, head, fallback)
        first = await restored.execute(ModelTask.CHAT_AGENT, REQUEST)
        assert first.continuation is not None and first.continuation.profile_id == "fallback"
        before = head_upstream.requests
        await restored.close()
        await fallback_upstream.__aexit__()
        followed = ChatRequest(
            messages=(ChatMessage("user", "ping"),),
            model="",
            continuation=first.continuation,
        )
        # Another fresh process while the fallback is down: no reused connection.
        pinned = _executor(database, head, fallback)
        pinned_error, _ = await _outcome(pinned, followed)
        await pinned.close()
        await executor.close()
    persisted = await repository.get(control.current["id"])
    async with database.read_session() as reader:
        phase = await reader.scalar(
            select(journal.c.phase).where(journal.c.work_id == persisted["id"])
        )
    await repository.release(lease)
    assert result.outcome is None or result.outcome.failure is None, result.outcome
    assert executed == ["read_fixture"]
    # F9: the head was tried once at the chain's first request only.
    assert head_upstream.requests == before == 2
    assert fallback_upstream.requests == 3
    second_input = fallback_upstream.bodies[1]["input"]
    assert any(item.get("type") == "function_call_output" for item in second_input)
    # One main request + one auxiliary fallback hop + the follow-up main request.
    assert persisted["model_requests"] == 3
    # F8: the pinned profile is down; nothing is sent to the head.
    assert isinstance(pinned_error, LLMUnavailableError)
    assert "fallback_hops" not in pinned_error.diagnostics
    rows = await _rows(database)
    assert [(row["profile_id"], row["success"]) for row in rows] == [
        ("head", False),
        ("fallback", True),
        ("fallback", True),
        ("head", False),
        ("fallback", True),
        ("fallback", False),
    ]
    RESULTS["F8_F9_F10_work_follows_fallback"] = {
        "rows": rows,
        "head_requests": head_upstream.requests,
        "fallback_requests": fallback_upstream.requests,
        "work_model_requests": persisted["model_requests"],
        "journal_phase": phase,
        "pinned_failure": type(pinned_error).__name__,
    }


# --------------------------------------------------------------------------- F11, F13


async def test_next_chain_starts_at_the_recovered_head(database, phases):
    head_upstream = _Upstream(503, CHAT_REPLY)
    fallback_upstream = _Upstream(CHAT_REPLY)
    async with head_upstream as head_url, fallback_upstream as fallback_url:
        executor = _executor(
            database, _profile("head", head_url), _profile("fallback", fallback_url)
        )
        first = await executor.execute(ModelTask.CHAT_AGENT, REQUEST)
        second = await executor.execute(ModelTask.CHAT_AGENT, REQUEST)
        await executor.close()
    assert first.content == second.content == "ok"
    assert head_upstream.requests == 2 and fallback_upstream.requests == 1
    hops = _hops(phases)
    assert [[hop["profile_id"] for hop in item] for item in hops] == [
        ["head", "fallback"],
        ["head"],
    ]
    RESULTS["F11_new_chain_starts_at_head"] = {"route_hops": hops}


async def test_all_hops_failing_raise_the_last_dispatched_error(database, phases):
    upstream = _Upstream(503)
    async with upstream as fallback_url:
        head_url = await _refused_url()
        images = frozenset({ModelCapability.TOOLS, ModelCapability.IMAGE_INPUT})
        executor = _executor(
            database,
            _profile("head", head_url, capabilities=images),
            _profile("fallback", fallback_url, max_retries=1, capabilities=images),
            # Lacks image input: skipped, never the raised error.
            _profile("textonly", head_url),
        )
        request = ChatRequest(
            messages=(ChatMessage("user", "look", images=(ChatImage(_PIXEL),)),),
            model="",
        )
        error, _ = await _outcome(executor, request)
        await executor.close()
    assert isinstance(error, LLMUnavailableError)
    assert error.diagnostics["http_status"] == 503
    assert error.diagnostics["physical_request_count"] == 3
    hops = error.diagnostics["fallback_hops"]
    assert [(hop["profile_id"], hop["outcome"]) for hop in hops] == [
        ("head", "failed_not_accepted"),
        ("fallback", "failed_not_accepted"),
        ("textonly", "skipped_capability"),
    ]
    assert upstream.requests == 2
    RESULTS["F13_all_hops_fail"] = {
        "error": type(error).__name__,
        "physical_request_count": error.diagnostics["physical_request_count"],
        "fallback_hops": hops,
    }


_PIXEL = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    "+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


# --------------------------------------------------------------------------- F12, F14


async def test_hop_prechecks_skip_incapable_fallbacks(database, phases):
    capable = _Upstream(RESPONSES_TEXT)
    never = _Upstream(RESPONSES_TEXT)
    native = frozenset(
        {ModelCapability.TOOLS, ModelCapability.NATIVE_WEB_SEARCH, ModelCapability.REASONING}
    )
    async with capable as capable_url, never as never_url:
        head_url = await _refused_url()
        head = _profile(
            "head",
            head_url,
            protocol="responses",
            capabilities=native,
            search_mode=ModelSearchMode.NATIVE,
        )
        executor = _executor(
            database,
            head,
            # No native web search: a provider-native request skips it.
            _profile("plain", never_url, protocol="responses"),
            # Too small for this request.
            _profile(
                "small",
                never_url,
                protocol="responses",
                capabilities=native,
                max_input_tokens=1,
            ),
            _profile("capable", capable_url, protocol="responses", capabilities=native),
        )
        request = ChatRequest(
            messages=(ChatMessage("user", "search the news " * 20),),
            model="",
            native_tools=(NativeToolDefinition(NativeToolType.WEB_SEARCH),),
        )
        error, response = await _outcome(executor, request)
        await executor.close()
    assert error is None and response is not None and response.content == "done"
    assert never.requests == 0 and capable.requests == 1
    assert any(tool.get("type") == "web_search" for tool in capable.bodies[0]["tools"])
    (hops,) = _hops(phases)
    assert [(hop["profile_id"], hop["outcome"]) for hop in hops] == [
        ("head", "failed_not_accepted"),
        ("plain", "skipped_capability"),
        ("small", "skipped_capacity"),
        ("capable", "success"),
    ]
    RESULTS["F12_F14_hop_prechecks"] = {"route_hops": hops}


# --------------------------------------------------------------------------- F15


async def test_fallback_hop_cannot_exceed_the_work_budget(database, tmp_path, phases):
    head_upstream = _Upstream(503)
    fallback_upstream = _Upstream(RESPONSES_TEXT)
    env = await social_env(database, tmp_path)
    repository = WorkRepository(database)
    lease = await repository.acquire(env.context.conversation_id, 1)

    async def validate():
        assert await repository.valid(lease)

    control = WorkControl(
        repository, lease, "budget", message_source(), validate, deployment=WorkDeployment()
    )
    control.current = await repository.accept(
        lease, source_key="budget", source=control.source, goal="one request only"
    )
    async with database.immediate_session() as writer:
        await limit(writer, control.current["id"], models=1, tools=None)
    harness = build_harness(database, make_settings(database.url), FakeLLMProvider())
    chat = harness.processor._chat
    async with head_upstream as head_url, fallback_upstream as fallback_url:
        executor = _executor(
            database,
            _profile("head", head_url),
            _profile("fallback", fallback_url, protocol="responses"),
        )
        chat.runtime.runner._models = executor
        runtime = AgentRuntime(
            origin=TurnOrigin.USER_MESSAGE,
            actor_user_id="1001",
            actor_is_superuser=False,
            conversation_key="budget",
            current_group_id=None,
            bot_user_id="9999",
            gateway=None,
            runtime_config=await chat._runtime_config.snapshot(),
            allowed_capabilities=frozenset(),
            fixed_tools=(ChatTool("read_fixture", "read", {"type": "object"}),),
            work_control=control,
        )
        token = current_work_control.set(control)
        try:
            result = await chat.runtime.runner.run(
                (ChatMessage("system", "fixed"), ChatMessage("user", "one request only")),
                runtime,
                StubAgentBackend(),
            )
        finally:
            current_work_control.reset(token)
        await executor.close()
    persisted = await repository.get(control.current["id"])
    async with database.read_session() as reader:
        spent = await reader.scalar(
            select(budgets.c.models).where(budgets.c.root_id == control.current["id"])
        )
    await repository.release(lease)
    assert head_upstream.requests == 1 and fallback_upstream.requests == 0
    assert spent == 1
    failure = result.outcome.failure
    assert failure is not None
    timeline = ops_trace._model(phases[-1])
    RESULTS["F15_fallback_within_work_budget"] = {
        "timeline": timeline,
        "failure_code": failure.code,
        "budget_models": spent,
        "work_model_requests": persisted["model_requests"],
        "fallback_requests": fallback_upstream.requests,
    }
    assert "请求模型 fallback" not in timeline and failure.code in timeline, timeline
    assert "head" in timeline and "503" in timeline, timeline


# --------------------------------------------------------------------------- F16, F24


async def test_cancel_while_the_head_waits_stops_the_chain(database):
    head_upstream = _Upstream(("slow", 30.0), CHAT_REPLY)
    fallback_upstream = _Upstream(CHAT_REPLY)
    async with head_upstream as head_url, fallback_upstream as fallback_url:
        executor = _executor(
            database, _profile("head", head_url), _profile("fallback", fallback_url)
        )
        task = asyncio.create_task(executor.execute(ModelTask.CHAT_AGENT, REQUEST))
        await head_upstream.received.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await executor.close()
    assert fallback_upstream.requests == 0
    RESULTS["F16_cancel_stops_chain"] = {"fallback_requests": fallback_upstream.requests}


async def test_preempted_background_request_does_not_switch(database):
    head_upstream = _Upstream(("slow", 30.0), CHAT_REPLY)
    fallback_upstream = _Upstream(CHAT_REPLY)
    async with head_upstream as head_url, fallback_upstream as fallback_url:
        executor = _executor(
            database, _profile("head", head_url), _profile("fallback", fallback_url)
        )
        task = asyncio.create_task(
            executor.execute(
                ModelTask.MEMORY_SELF_REFLECTION,
                REQUEST,
                priority=ModelExecutionPriority.BEST_EFFORT_BACKGROUND,
            )
        )
        await head_upstream.received.wait()
        async with executor.foreground_activity():
            with pytest.raises(BackgroundModelPreempted):
                await task
        await executor.close()
    assert fallback_upstream.requests == 0
    RESULTS["F24_preempted_background"] = {"fallback_requests": fallback_upstream.requests}


# --------------------------------------------------------------------------- F17, F20


async def test_pinned_activation_keeps_its_chain(database):
    old_fallback = _Upstream(CHAT_REPLY)
    new_fallback = _Upstream(CHAT_REPLY)
    async with old_fallback as old_url, new_fallback as new_url:
        head_url = await _refused_url()
        head = _profile("head", head_url)
        executor = _executor(database, head, _profile("old", old_url))
        with executor.pin():
            executor.apply_catalog(
                _catalog(head, _profile("new", new_url)),
                ModelClientPool(secret_overrides={KEY_ENV: "synthetic"}),
            )
            await executor.execute(ModelTask.CHAT_AGENT, REQUEST)
        await executor.execute(ModelTask.CHAT_AGENT, REQUEST)
        await executor.close()
    assert old_fallback.requests == 1 and new_fallback.requests == 1
    RESULTS["F17_pinned_activation_keeps_chain"] = {
        "old_chain_requests": old_fallback.requests,
        "new_chain_requests": new_fallback.requests,
    }


def test_profile_revision_covers_the_chain():
    head = _profile("head", "https://head.test/v1")
    fallback = _profile("fallback", "https://fallback.test/v1")

    def revision(*profiles: ModelProfile) -> str:
        return TaskModelExecutor(
            router=ModelRouter(_catalog(*profiles)),
            pool=ModelClientPool(injected_profiles={}),
        ).profile_revision(ModelTask.CHAT_AGENT)

    revisions = {
        "no_chain": revision(head),
        "chain": revision(head, fallback),
        "fallback_changed": revision(head, fallback.model_copy(update={"model": "other"})),
        "fallback_connect_tuned": revision(
            head, fallback.model_copy(update={"connect_timeout_seconds": 3.0})
        ),
    }
    assert len({revisions["no_chain"], revisions["chain"], revisions["fallback_changed"]}) == 3
    # Transport timing is not serialized and keeps existing chains.
    assert revisions["fallback_connect_tuned"] == revisions["chain"]
    # An empty chain keeps the revision of origin/main 89f82e4f for this profile:
    # deploying this splits no existing Work chain.
    assert revisions["no_chain"] == (
        "25624487e4fd7062fc0831c37a0962aadd0b35e49a98eb271fc822b61c842120"
    )
    RESULTS["F20_revision_covers_chain"] = {
        "distinct": ["chain", "fallback_changed", "no_chain"],
        "no_chain_matches_main": True,
        "connect_timeout_ignored": True,
    }


# --------------------------------------------------------------------------- F18-F19


async def test_admin_snapshot_round_trips_fallbacks(admin):
    client, api, *_ = admin
    current = (await client.get("/admin/v1/models")).json()["data"]
    document = current["document"]
    assert document["fallbacks"] == {}
    document["profiles"]["backup"] = dict(document["profiles"]["main"])
    document["fallbacks"] = {"chat_agent": ["backup"]}
    applied = await client.post(
        "/admin/v1/models/apply", json=command(current["revision"], document=document)
    )
    assert applied.status_code == 200, applied.text
    files = api.commands.model.files
    assert files._catalog.routes[ModelTask.CHAT_AGENT].fallback_profile_ids == ("backup",)

    # F18: Desktop reads the snapshot and saves it back unchanged.
    shown = (await client.get("/admin/v1/models")).json()["data"]
    assert shown["document"]["fallbacks"] == {"chat_agent": ["backup"]}
    saved = await client.post(
        "/admin/v1/models/apply", json=command(shown["revision"], document=shown["document"])
    )
    assert saved.status_code == 200, saved.text
    assert files._catalog.routes[ModelTask.CHAT_AGENT].fallback_profile_ids == ("backup",)
    assert "[fallbacks]" in files._settings.model_profiles_file.read_text(encoding="utf-8")

    # F19 through the management entry: an invalid chain is refused, the file is kept.
    latest = (await client.get("/admin/v1/models")).json()["data"]
    invalid = dict(latest["document"], fallbacks={"chat_agent": ["missing"]})
    refused = await client.post(
        "/admin/v1/models/apply", json=command(latest["revision"], document=invalid)
    )
    assert refused.status_code == 422, refused.text
    assert files._catalog.routes[ModelTask.CHAT_AGENT].fallback_profile_ids == ("backup",)
    # F28: an older client's document without the field keeps the chain; an explicit
    # empty mapping clears it.
    latest = (await client.get("/admin/v1/models")).json()["data"]
    older = {key: value for key, value in latest["document"].items() if key != "fallbacks"}
    kept = await client.post(
        "/admin/v1/models/apply", json=command(latest["revision"], document=older)
    )
    assert kept.status_code == 200, kept.text
    assert files._catalog.routes[ModelTask.CHAT_AGENT].fallback_profile_ids == ("backup",)
    latest = (await client.get("/admin/v1/models")).json()["data"]
    cleared = await client.post(
        "/admin/v1/models/apply",
        json=command(latest["revision"], document=dict(latest["document"], fallbacks={})),
    )
    assert cleared.status_code == 200, cleared.text
    assert files._catalog.routes[ModelTask.CHAT_AGENT].fallback_profile_ids == ()
    assert "[fallbacks]" not in files._settings.model_profiles_file.read_text(encoding="utf-8")
    RESULTS["F18_admin_snapshot_round_trip"] = {
        "snapshot_fallbacks": shown["document"]["fallbacks"],
        "kept_after_desktop_save": True,
        "invalid_refused_status": refused.status_code,
        "kept_when_field_omitted": True,
        "cleared_by_explicit_empty": True,
    }


_BASE_TOML = """
schema_version = 3

[profiles.head]
provider = "openai"
base_url = "https://head.test/v1"
model = "head"
timeout_seconds = 30
max_retries = 0
default_temperature = 0.5
default_max_output_tokens = 64
{head_extra}

[profiles.backup]
provider = "openai"
base_url = "https://backup.test/v1"
model = "backup"
timeout_seconds = 30
max_retries = 0
default_temperature = 0.5
default_max_output_tokens = 64
capabilities = {backup_capabilities}
{backup_extra}

[routes]
chat_agent = "head"
memory_self_reflection = "head"
memory_dream = "head"
plugin_agent_session = "head"

{fallbacks}
"""


def _toml(
    fallbacks: str,
    *,
    backup_capabilities: str = '["tools"]',
    head_extra: str = 'capabilities = ["tools"]',
    backup_extra: str = "",
) -> str:
    return _BASE_TOML.format(
        fallbacks=fallbacks,
        backup_capabilities=backup_capabilities,
        head_extra=head_extra,
        backup_extra=backup_extra,
    )


INVALID_CHAINS = {
    "unknown_task": _toml('[fallbacks]\nnot_a_task = ["backup"]'),
    "unknown_task_empty_list": _toml("[fallbacks]\nchat_agnet = []"),
    "chat_fallback_for_responses_head": _toml(
        '[fallbacks]\nchat_agent = ["backup"]',
        head_extra='protocol = "responses"\ncapabilities = ["tools"]',
    ),
    "unknown_profile": _toml('[fallbacks]\nchat_agent = ["missing"]'),
    "head_repeated": _toml('[fallbacks]\nchat_agent = ["head"]'),
    "duplicate": _toml('[fallbacks]\nchat_agent = ["backup", "backup"]'),
    "missing_required_capability": _toml(
        '[fallbacks]\nchat_agent = ["backup"]', backup_capabilities="[]"
    ),
    "structured_mode_mismatch": _toml(
        '[fallbacks]\nmemory_dream = ["backup"]',
        backup_capabilities="[]",
        head_extra='structured_output_mode = "json_schema"\n'
        'capabilities = ["tools", "structured_output"]',
    ),
}
NATIVE_HEAD_PLAIN_FALLBACK = _toml(
    '[fallbacks]\nchat_agent = ["backup"]',
    head_extra='protocol = "responses"\nsearch_mode = "native"\n'
    'capabilities = ["tools", "native_web_search"]',
    backup_extra='protocol = "responses"',
)


def test_invalid_chains_are_rejected():
    rejected = {}
    for name, content in INVALID_CHAINS.items():
        with pytest.raises(ModelRuntimeConfigurationError) as caught:
            parse_model_profile_catalog(content)
        rejected[name] = type(caught.value).__name__
    # Owner decision 2026-11-23: allowed; native requests skip it at run time (F12).
    native = parse_model_profile_catalog(NATIVE_HEAD_PLAIN_FALLBACK)
    assert native.routes[ModelTask.CHAT_AGENT].fallback_profile_ids == ("backup",)
    valid = parse_model_profile_catalog(_toml('[fallbacks]\nchat_agent = ["backup"]'))
    assert valid.routes[ModelTask.CHAT_AGENT].fallback_profile_ids == ("backup",)
    assert valid.routes[ModelTask.MEMORY_DREAM].fallback_profile_ids == ()
    assert (
        parse_model_profile_catalog(_toml("")).routes[ModelTask.CHAT_AGENT].fallback_profile_ids
        == ()
    )
    RESULTS["F19_invalid_chains_rejected"] = {
        "rejected": rejected,
        "native_head_plain_fallback_accepted": True,
    }


# --------------------------------------------------------------------------- F21


class _Extracted(BaseModel):
    value: str


async def test_structured_task_sends_the_head_mode_to_the_fallback(database):
    head_upstream = _Upstream(503)
    emitted = {
        **CHAT_REPLY,
        "choices": [
            {
                "index": 0,
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "emit_result", "arguments": '{"value": 1}'},
                        }
                    ],
                },
            }
        ],
    }
    valid = json.loads(json.dumps(emitted))
    valid["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = '{"value": "x"}'
    fallback_upstream = _Upstream(emitted, valid)
    async with head_upstream as head_url, fallback_upstream as fallback_url:
        executor = _executor(
            database,
            _profile("head", head_url, structured_output_mode=StructuredOutputMode.FUNCTION_TOOL),
            _profile(
                "fallback",
                fallback_url,
                structured_output_mode=StructuredOutputMode.JSON_SCHEMA,
                capabilities=frozenset({ModelCapability.TOOLS, ModelCapability.STRUCTURED_OUTPUT}),
            ),
        )
        result = await StructuredTaskRunner(executor).run(
            task=ModelTask.MEMORY_DREAM,
            instruction="extract",
            structured_input={"text": "x"},
            output_model=_Extracted,
            validation_retries=1,
        )
        await executor.close()
    assert result.value == "x"
    # The head was tried first for the request and again for the repair retry.
    assert head_upstream.requests == 2 and fallback_upstream.requests == 2
    assert all(
        body["tools"][0]["function"]["name"] == "emit_result" for body in fallback_upstream.bodies
    )
    assert all("response_format" not in body for body in fallback_upstream.bodies)
    RESULTS["F21_structured_task"] = {
        "head_requests": head_upstream.requests,
        "fallback_requests": fallback_upstream.requests,
        "fallback_mode": "function_tool",
    }


# --------------------------------------------------------------------------- F23


async def test_watchdog_fact_follows_latest_success(database):
    head_upstream = _Upstream(503, CHAT_REPLY)
    fallback_upstream = _Upstream(CHAT_REPLY)
    async with head_upstream as head_url, fallback_upstream as fallback_url:
        executor = _executor(
            database, _profile("head", head_url), _profile("fallback", fallback_url)
        )
        invocations = ModelInvocationRepository(database)
        before = await model_fallback_facts(executor, invocations)
        await executor.execute(ModelTask.CHAT_AGENT, REQUEST)
        during = await model_fallback_facts(executor, invocations)
        await executor.execute(ModelTask.CHAT_AGENT, REQUEST)
        after = await model_fallback_facts(executor, invocations)
        await executor.close()
    chat = "model_fallback:chat_agent"
    # No success yet: undetermined, never cleared or opened.
    assert before[chat]["healthy"] is None
    assert during[chat] == {"healthy": False, "state": "fallback", "durable": True}
    assert after[chat]["healthy"] is True
    # Tasks without a configured chain are not watched.
    no_chain = TaskModelExecutor(
        router=ModelRouter(
            ModelProfileCatalog(
                profiles={"head": _profile("head", head_url)},
                routes={task: ModelRoute(task=task, profile_id="head") for task in ModelTask},
            )
        ),
        pool=ModelClientPool(injected_profiles={}),
    )
    assert await model_fallback_facts(no_chain, invocations) == {}
    # F31: head reloaded to a chain without the fallback that answered last.
    head_success_rows = await _rows(database)
    executor.apply_catalog(
        _catalog(_profile("head", head_url), _profile("other", head_url)),
        ModelClientPool(injected_profiles={}),
    )
    # Legacy rows have no chain head. A known receipt from the old chain still
    # identifies a fallback when only the tail of the chain was edited.
    await _record_success(invocations, "fallback", head=None)
    legacy = await model_fallback_facts(executor, invocations)
    assert legacy[chat]["healthy"] is None
    await _record_success(invocations, "fallback", head="head")
    reloaded = await model_fallback_facts(executor, invocations)
    assert reloaded[chat] == {"healthy": False, "state": "fallback", "durable": True}
    assert len(head_success_rows) == 3
    RESULTS["F23_watchdog_fact"] = {
        "after_reload_removed_fallback": reloaded[chat],
        "before": before[chat],
        "during": during[chat],
        "after": after[chat],
    }


# --------------------------------------------------------------------------- F25-F27


async def test_usage_reported_by_a_rejection_never_switches(database):
    # A 503 whose body reports generated tokens: the provider did work on it.
    billed = {
        "error": {"code": "overloaded"},
        "usage": {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8},
    }
    head_upstream = _Upstream(_Status(503, billed))
    fallback_upstream = _Upstream(CHAT_REPLY)
    async with head_upstream as head_url, fallback_upstream as fallback_url:
        executor = _executor(
            database, _profile("head", head_url, max_retries=2), _profile("fallback", fallback_url)
        )
        error, _ = await _outcome(executor)
        await executor.close()
    assert isinstance(error, LLMUnavailableError)
    assert head_upstream.requests == 1 and fallback_upstream.requests == 0
    RESULTS["F25_usage_reported_no_switch"] = {
        "error": type(error).__name__,
        "head_requests": head_upstream.requests,
        "fallback_requests": fallback_upstream.requests,
    }


async def test_continuation_items_stay_on_their_profile(database):
    head_upstream = _Upstream(503)
    fallback_upstream = _Upstream(RESPONSES_TEXT)
    async with head_upstream as head_url, fallback_upstream as fallback_url:
        head = _profile("head", head_url, protocol="responses")
        executor = _executor(
            database, head, _profile("fallback", fallback_url, protocol="responses")
        )
        owned = ProviderContinuation(
            provider="openai", protocol="responses", payload=(), profile_id="head"
        )
        request = ChatRequest(
            messages=(ChatMessage("user", "ping"),),
            model="",
            continuation_items=(ChatMessage("assistant", "x", response_item=owned),),
        )
        error, _ = await _outcome(executor, request)
        await executor.close()
    assert isinstance(error, LLMUnavailableError)
    assert head_upstream.requests == 1 and fallback_upstream.requests == 0
    RESULTS["F26_continuation_items_pinned"] = {
        "head_requests": head_upstream.requests,
        "fallback_requests": fallback_upstream.requests,
    }


async def test_a_zero_request_last_hop_keeps_the_dispatched_error(database, phases):
    head_upstream = _Upstream(503)
    async with head_upstream as head_url:
        executor = _executor(
            database,
            _profile("head", head_url),
            _profile("nokey", head_url, api_key_env=MISSING_KEY_ENV),
        )
        error, _ = await _outcome(executor)
        await executor.close()
    assert isinstance(error, LLMUnavailableError)
    assert error.diagnostics["http_status"] == 503
    assert [(hop["profile_id"], hop["outcome"]) for hop in error.diagnostics["fallback_hops"]] == [
        ("head", "failed_not_accepted"),
        ("nokey", "failed_not_accepted"),
    ]
    timeline = ops_trace._model(phases[-1])
    RESULTS["F27_last_dispatched_error"] = {
        "timeline": timeline,
        "error": type(error).__name__,
        "fallback_hops": error.diagnostics["fallback_hops"],
    }
    assert "请求模型 nokey" not in timeline and "未派发" in timeline, timeline
    assert "head" in timeline and "503" in timeline and "nokey" in timeline, timeline


async def _record_success(
    invocations: ModelInvocationRepository, profile_id: str, *, head: str | None
) -> None:
    await invocations.record(
        task=ModelTask.CHAT_AGENT,
        profile_id=profile_id,
        route_head_id=head,
        provider="openai",
        model=f"model-{profile_id}",
        success=True,
        prompt_tokens=None,
        completion_tokens=None,
        total_tokens=None,
        cached_prompt_tokens=None,
        latency_seconds=0.0,
        error_category=None,
    )


async def test_partial_native_usage_on_rejection_never_switches(database):
    # Claude Messages reports input tokens without cache counters on this rejection.
    head_upstream = _Upstream(
        _Status(503, {"type": "error", "usage": {"input_tokens": 12, "output_tokens": 0}})
    )
    fallback_upstream = _Upstream(CHAT_REPLY)
    async with head_upstream as head_url, fallback_upstream as fallback_url:
        executor = _executor(
            database,
            _profile(
                "head",
                head_url,
                protocol="anthropic_messages",
                provider="anthropic",
                max_retries=2,
                thinking_enabled=False,
            ),
            _profile(
                "fallback",
                fallback_url,
                protocol="anthropic_messages",
                provider="anthropic",
                thinking_enabled=False,
            ),
        )
        error, _ = await _outcome(executor)
        await executor.close()
    assert isinstance(error, LLMUnavailableError)
    assert head_upstream.requests == 1 and fallback_upstream.requests == 0
    assert error.diagnostics["uncached_input_tokens"] == 12
    assert error.diagnostics["usage"].get("prompt_tokens") is None
    assert error.diagnostics["usage"].get("total_tokens") is None
    assert error.diagnostics["unknown_usage_request_count"] == 1
    RESULTS["F30_partial_usage_no_switch"] = {
        "error": type(error).__name__,
        "uncached_input_tokens": error.diagnostics["uncached_input_tokens"],
        "usage": error.diagnostics["usage"],
        "fallback_requests": fallback_upstream.requests,
    }


@pytest.mark.parametrize(
    ("protocol", "detail", "field", "native"),
    PARTIAL_USAGE_CASES,
    ids=["chat-cache", "responses-reasoning", "native-cache", "claude-write", "gemini-thinking"],
)
async def test_partial_usage_blocks_resend_and_switch(database, protocol, detail, field, native):
    key = "usageMetadata" if protocol == "gemini" else "usage"
    upstream = _Upstream(_Status(503, {key: detail, "error": {"message": "private body"}}))
    fallback = _Upstream(503)
    async with upstream as url, fallback as fallback_url:
        head = _protocol_profile(url, protocol)
        request = REQUEST
        if native:
            head = head.model_copy(
                update={
                    "capabilities": head.capabilities
                    | {ModelCapability.NATIVE_WEB_SEARCH, ModelCapability.REASONING},
                    "search_mode": ModelSearchMode.NATIVE,
                }
            )
            request = ChatRequest(
                messages=REQUEST.messages,
                model="",
                native_tools=(NativeToolDefinition(NativeToolType.WEB_SEARCH),),
            )
        backup = head.model_copy(
            update={"id": "fallback", "base_url": fallback_url, "max_retries": 0}
        )
        executor = _executor(database, head, backup)
        error, _ = await _outcome(executor, request)
        await executor.close()
    assert isinstance(error, LLMUnavailableError)
    info = error.diagnostics
    RESULTS[f"F36_partial_usage[{protocol},{field}]"] = {
        "requests": [upstream.requests, fallback.requests],
        "usage": info.get("usage"),
        "unknown": info["unknown_usage_request_count"],
        "rows": await _rows(database),
    }
    assert (upstream.requests, fallback.requests) == (1, 0)
    assert info["http_status"] == 503 and "private body" not in str(info)
    assert info["physical_request_count"] == info["unknown_usage_request_count"] == 1
    assert info["not_accepted_request_count"] == 0
    assert info["usage"][field] == 7 and info["usage"].get("total_tokens") is None
    async with database.read_session() as reader:
        row = (await reader.scalars(select(ModelInvocationModel))).one()
        assert row.profile_id == "head" and not row.success
        assert row.physical_request_count == row.unknown_usage_request_count == 1
        assert row.total_tokens is None
        if field != "reasoning_tokens":
            assert getattr(row, field) == 7
