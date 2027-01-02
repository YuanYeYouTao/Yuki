"""E2E (#789): a Work re-buys a model request only when the provider never accepted it.

Real loopback upstreams reach the production protocol adapters through
``ModelClientPool`` and ``TaskModelExecutor``; the Work scenarios run the real Main
runner, Work admission, journal and ``record_exit`` (the WorkScheduler decision).
Facts go to ``test-results/work-paid-retry-e2e.json`` without timings or ports, so two
runs of one commit give the same bytes.

Failure cases written before the implementation (#789):

R1  a plain request whose reply is cut after dispatch (outcome unknown, maybe billed)
    settles ``queued`` and WorkScheduler buys it again every 2/10/30 seconds, without end;
R2  the same for a read timeout (``LLMTimeoutError`` after the request was sent);
R3  the in-process unknown outcome saves the journal ``paired`` (as if never sent), while a
    crash at the same point keeps ``dispatched`` and fails ``work_response_not_persisted``:
    the two paths must agree, and a cold load must refuse to re-buy the lost response;
R4  a provider that certainly never accepted the request (5xx other than 504 after the
    transport retries, or 429) stops being retried by the Work: an outage costs nothing
    to wait out, so the Work must stay ``queued`` with its journal ``paired``;
R5  a fallback chain mixes the facts: the first hop refused (not accepted), the next hop's
    reply was cut (unknown). Counting only the last hop or only the first would decide
    wrong; every hop not accepted is still a free retry;
R6  Gemini ``MALFORMED_FUNCTION_CALL`` is a paid, confirmed response without usable
    output; WorkScheduler buys the same context again without end;
R7  a local tool call truncated by the output limit is answered by an automatically
    bought correction request (no backoff, growing context, no end) instead of the
    paid incomplete response ending as a real failure like text-only truncation;
R8  any of the stopping cases loses the original receipts: the truncated call must keep
    its non-execution receipt in the ``paired`` journal and never execute, and the
    request budget must count exactly the requests actually sent;
R9  (review) the unknown request carried a staged mailbox input: leaving it ``staged``
    makes the failed Work reopen ``queued`` at once (``work_input_arrived``,
    ``not_before`` 0) and the lost-response chain sends the same input again, so a
    stably timing-out provider is re-bought without end and without backoff. The input
    rode the lost request; it must stay in the ledger as material, not reopen the Work.
R10 the first 503 with positive usage, including one following a clean refusal, buys
    another request on the same hop, a fallback or a Work restart. The refusal before
    it still counts as a separate dispatch with unknown usage. A provider reporting
    explicit zeros must keep the existing transport retry.
R11 a non-retryable 4xx rejection reports positive usage, but the
    staged business message silently reopens the Work on a paired checkpoint.
    Preserve the original category, one physical request, and the input as material.
R12 a plain 400 without positive usage is incorrectly promoted to a billed dispatch
    solely because a physical request was made. Its existing paired path must stay.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from tests.conftest import build_harness, make_settings
from tests.support.agent_backend import StubAgentBackend
from tests.support.social_identity_cases import social_env
from tests.support.work_sources import message_source

from yuki.domain.messages import ChatMessage, ChatTool
from yuki.llm.fake import FakeLLMProvider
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
from yuki.model_runtime.routes import ModelRouter
from yuki.runtime.origin import TurnOrigin
from yuki.runtime.work_activation import current_work_control
from yuki.runtime.work_budget_schema import budgets
from yuki.runtime.work_control import WorkControl, WorkDeployment
from yuki.runtime.work_journal import JournalUnavailable
from yuki.runtime.work_recovery_schema import recovery
from yuki.runtime.work_repository import WorkRepository
from yuki.runtime.work_schema_v1 import inputs, journal
from yuki.services.agent_runner import AgentRuntime

ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "work-paid-retry-e2e.json"
RESULTS: dict[str, Any] = {}
KEY_ENV = "WORK_PAID_RETRY_E2E_KEY"
_PROXY_ENV = (
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
)

CHAT_OK = {
    "id": "chat-1",
    "choices": [
        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}
    ],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}
CHAT_TRUNCATED_CALL = {
    "id": "chat-2",
    "choices": [
        {
            "index": 0,
            "finish_reason": "length",
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call-cut",
                        "type": "function",
                        "function": {"name": "write_fixture", "arguments": '{"text": "abc'},
                    }
                ],
            },
        }
    ],
    "usage": {"prompt_tokens": 1, "completion_tokens": 16, "total_tokens": 17},
}
GEMINI_MALFORMED = {
    "candidates": [
        {"content": {"role": "model", "parts": []}, "finishReason": "MALFORMED_FUNCTION_CALL"}
    ],
    "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 3, "totalTokenCount": 4},
}

# (http status, body, mode); mode "cut" drops the connection halfway through the body,
# "hang" never answers, "ok" answers in full.
Reply = tuple[int, dict[str, Any], str]
REFUSED_503: Reply = (503, {"error": {"type": "server_error"}}, "ok")
REFUSED_429: Reply = (429, {"error": {"type": "rate_limit_exceeded"}}, "ok")
CUT: Reply = (200, CHAT_OK, "cut")
HANG: Reply = (200, CHAT_OK, "hang")


@pytest.fixture(scope="module", autouse=True)
def _write_artifact():
    yield
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    scenarios = json.dumps(RESULTS, ensure_ascii=False, indent=2, sort_keys=True)
    ARTIFACT.write_text(
        json.dumps(
            {
                "suite": "tests/integration/test_work_paid_retry_e2e.py",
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


@pytest.fixture(autouse=True)
def _direct_network(monkeypatch):
    """Loopback upstreams are reached directly, never through an environment or OS proxy."""
    for name in _PROXY_ENV:
        monkeypatch.delenv(name, raising=False)
    # A non-empty proxy environment also stops urllib from reading the macOS proxy.
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")


class _Upstream:
    """HTTP/1.1 model endpoint answering each request with the next scripted reply."""

    def __init__(self, replies: list[Reply]) -> None:
        self.replies = list(replies)
        self.requests = 0
        self.bodies: list[bytes] = []

    async def handle(self, reader, writer):
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                length = next(
                    int(line.split(b":", 1)[1])
                    for line in head.split(b"\r\n")
                    if line.lower().startswith(b"content-length:")
                )
                self.bodies.append(await reader.readexactly(length))
                status, reply, mode = self.replies[min(self.requests, len(self.replies) - 1)]
                self.requests += 1
                body = json.dumps(reply).encode()
                if mode == "hang":
                    await reader.read()  # Stay silent until the timed-out client closes.
                    return
                writer.write(
                    f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\n\r\n".encode()
                    + (body[: len(body) // 2] if mode == "cut" else body)
                )
                await writer.drain()
                if mode == "cut":
                    return
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


def _profile(identity: str, protocol: str, port: int, **fields: Any) -> ModelProfile:
    values: dict[str, Any] = {
        "id": identity,
        "provider": "gemini" if protocol == "gemini" else "openai",
        "protocol": ModelProtocol(protocol),
        "base_url": f"http://127.0.0.1:{port}/v1",
        "api_key_env": KEY_ENV,
        "model": "synthetic-model",
        "timeout_seconds": 30.0,
        "max_retries": 1,
        "default_temperature": 0.5,
        "default_max_output_tokens": 64,
        "capabilities": frozenset({ModelCapability.TOOLS}),
        **fields,
    }
    return ModelProfile(**values)


async def _run_work(
    database,
    tmp_path,
    profiles: list[ModelProfile],
    name: str,
    *,
    mailbox: str | None = None,
):
    """One real Main activation of an accepted Work; returns its recorded exit facts.

    ``mailbox`` puts one ready business message in the Work before it runs.
    """
    env = await social_env(database, tmp_path)
    repository = WorkRepository(database)
    harness = build_harness(database, make_settings(database.url), FakeLLMProvider())
    chat = harness.processor._chat
    pool = ModelClientPool(secret_overrides={KEY_ENV: "synthetic"})
    chat.runtime.runner._models = TaskModelExecutor(
        router=ModelRouter(
            ModelProfileCatalog(
                profiles={profile.id: profile for profile in profiles},
                routes={
                    task: ModelRoute(
                        task=task,
                        profile_id=profiles[0].id,
                        fallback_profile_ids=tuple(profile.id for profile in profiles[1:]),
                    )
                    for task in ModelTask
                },
            )
        ),
        pool=pool,
    )
    backend = StubAgentBackend()
    backend.execute_call = AsyncMock(side_effect=AssertionError("no tool execution"))
    runtime_config = await chat._runtime_config.snapshot()

    async def activation():
        lease = await repository.acquire(env.context.conversation_id, 1)

        async def validate():
            assert await repository.valid(lease)

        control = WorkControl(
            repository, lease, name, message_source(), validate, deployment=WorkDeployment()
        )
        control.current = await repository.accept(
            lease, source_key=name, source=control.source, goal="write the fixture"
        )
        if mailbox is not None:
            await repository.enqueue(
                lease.conversation_id,
                lease.generation,
                f"{name}:mailbox",
                kind="message",
                work_id=control.current["id"],
                payload={"text": mailbox},
            )
        runtime = AgentRuntime(
            origin=TurnOrigin.USER_MESSAGE,
            actor_user_id="1001",
            actor_is_superuser=False,
            conversation_key=name,
            current_group_id=None,
            bot_user_id="9999",
            gateway=None,
            runtime_config=runtime_config,
            allowed_capabilities=frozenset(),
            fixed_tools=(ChatTool("write_fixture", "write", {"type": "object"}),),
            work_control=control,
        )
        # The transport reserves each auxiliary attempt on the bound Work root.
        token = current_work_control.set(control)
        try:
            result = await chat.runtime.runner.run(
                (ChatMessage("system", "fixed"), ChatMessage("user", "write the fixture")),
                runtime,
                backend,
            )
        finally:
            current_work_control.reset(token)
        return lease, control, result

    try:
        lease, control, result = await activation()
        identity = control.current["id"]
        persisted = await repository.get(identity)
        async with database.read_session() as reader:
            row = (
                (await reader.execute(select(journal).where(journal.c.work_id == identity)))
                .mappings()
                .first()
            )
            mailbox_states = list(
                await reader.scalars(
                    select(inputs.c.state).where(inputs.c.work_id == identity).order_by(inputs.c.id)
                )
            )
            budget = await reader.scalar(
                select(budgets.c.models).where(budgets.c.root_id == identity)
            )
            not_before = await reader.scalar(
                select(recovery.c.not_before).where(recovery.c.work_id == identity)
            )
        cold, hydrated = "loadable", ""
        try:
            snapshot = await control.session.journal.load(lease, identity, control.session.contract)
            hydrated = snapshot.record["payload_json"] if snapshot.record else ""
        except JournalUnavailable as exc:
            cold = str(exc)
        await repository.release(lease)
    finally:
        await pool.close()
    backend.execute_call.assert_not_awaited()
    # Before #789 a truncated call bought a correction request and completed.
    failure = result.outcome.failure if result.outcome is not None else None
    return {
        "failure_code": failure.code if failure else None,
        "retryable": failure.retryable if failure else None,
        "work_state": persisted["state"],
        "work_reason": persisted["reason"],
        "result_state": result.work_state,
        "journal_phase": row["phase"],
        "journal_receipt_kept": "provider_response_incomplete" in hydrated,
        "model_requests": persisted["model_requests"],
        "budget": budget,
        "physical_request_count": (
            failure.diagnostics.get("physical_request_count") if failure else None
        ),
        "diagnostics": {
            key: failure.diagnostics.get(key)
            for key in ("not_accepted_request_count", "unknown_usage_request_count", "usage")
        }
        if failure
        else {},
        "cold_load": cold,
        "mailbox_states": mailbox_states,
        "immediate_retry": persisted["state"] == "queued" and not not_before,
    }


async def _serve(replies: list[Reply]) -> tuple[_Upstream, asyncio.Server, int]:
    upstream = _Upstream(replies)
    server = await asyncio.start_server(upstream.handle, "127.0.0.1", 0)
    return upstream, server, server.sockets[0].getsockname()[1]


UNKNOWN = {
    "cut_reply": ([CUT], {}),
    "read_timeout": ([HANG], {"timeout_seconds": 0.5}),
    "gateway_504": ([(504, {"error": {"type": "timeout"}}, "ok")], {}),
}


@pytest.mark.parametrize("case", sorted(UNKNOWN))
async def test_unknown_outcome_is_never_bought_again(database, tmp_path, case):
    """R1-R3: the in-process unknown outcome follows the crash path."""
    replies, fields = UNKNOWN[case]
    upstream, server, port = await _serve(replies)
    try:
        facts = await _run_work(
            database, tmp_path, [_profile("e2e-chat", "chat_completions", port, **fields)], case
        )
    finally:
        server.close()
    facts["upstream_requests"] = upstream.requests
    RESULTS[f"R1_unknown_outcome[{case}]"] = facts
    assert upstream.requests == 1 and facts["model_requests"] == 1
    assert facts["retryable"] is False
    assert facts["work_state"] == facts["result_state"] == "failed"
    assert facts["journal_phase"] == "dispatched"
    assert facts["cold_load"] == "work_response_not_persisted"


@pytest.mark.parametrize("refusal", [REFUSED_503, REFUSED_429], ids=["http503", "http429"])
async def test_never_accepted_request_still_waits_out_the_outage(database, tmp_path, refusal):
    """R4: certainly not accepted, so the Work keeps its free WorkScheduler retry."""
    upstream, server, port = await _serve([refusal])
    try:
        facts = await _run_work(
            database, tmp_path, [_profile("e2e-chat", "chat_completions", port)], "refused"
        )
    finally:
        server.close()
    facts["upstream_requests"] = upstream.requests
    RESULTS[f"R4_not_accepted[{refusal[0]}]"] = facts
    # 5xx is re-sent once by the transport rule (max_retries=1); 429 is sent once.
    assert upstream.requests == (2 if refusal[0] == 503 else 1)
    assert facts["retryable"] is True
    assert facts["work_state"] == facts["result_state"] == "queued"
    assert facts["journal_phase"] == "paired"
    assert facts["cold_load"] == "loadable"


@pytest.mark.parametrize("second", ["refused", "cut"])
async def test_fallback_chain_counts_every_hop(database, tmp_path, second):
    """R5: one possibly accepted hop anywhere in the chain makes the outcome unknown."""
    first_upstream, first_server, first_port = await _serve([REFUSED_503])
    second_upstream, second_server, second_port = await _serve(
        [REFUSED_503 if second == "refused" else CUT]
    )
    try:
        facts = await _run_work(
            database,
            tmp_path,
            [
                _profile("e2e-head", "chat_completions", first_port),
                _profile("e2e-backup", "chat_completions", second_port, max_retries=0),
            ],
            f"chain-{second}",
        )
    finally:
        first_server.close()
        second_server.close()
    facts["upstream_requests"] = [first_upstream.requests, second_upstream.requests]
    RESULTS[f"R5_fallback_chain[refused,{second}]"] = facts
    assert facts["upstream_requests"] == [2, 1] and facts["physical_request_count"] == 3
    if second == "refused":
        assert (facts["retryable"], facts["work_state"]) == (True, "queued")
        assert facts["journal_phase"] == "paired"
    else:
        assert (facts["retryable"], facts["work_state"]) == (False, "failed")
        assert facts["journal_phase"] == "dispatched"


async def test_malformed_function_call_is_not_bought_again(database, tmp_path):
    """R6: a paid, confirmed response without usable output ends as a real failure."""
    upstream, server, port = await _serve([(200, GEMINI_MALFORMED, "ok")])
    try:
        facts = await _run_work(
            database, tmp_path, [_profile("e2e-gemini", "gemini", port)], "malformed"
        )
    finally:
        server.close()
    facts["upstream_requests"] = upstream.requests
    RESULTS["R6_malformed_function_call"] = facts
    assert upstream.requests == 1 and facts["model_requests"] == 1
    assert facts["failure_code"] == "LLMMalformedFunctionCallError"
    assert facts["retryable"] is False
    assert facts["work_state"] == facts["result_state"] == "failed"
    assert facts["journal_phase"] == "paired"


async def test_truncated_tool_call_buys_no_correction_request(database, tmp_path):
    """R7-R8: the paid incomplete response stops; its non-execution receipt is kept."""
    upstream, server, port = await _serve([(200, CHAT_TRUNCATED_CALL, "ok"), (200, CHAT_OK, "ok")])
    try:
        facts = await _run_work(
            database, tmp_path, [_profile("e2e-chat", "chat_completions", port)], "truncated"
        )
    finally:
        server.close()
    facts["upstream_requests"] = upstream.requests
    RESULTS["R7_truncated_tool_call"] = facts
    assert upstream.requests == 1 and facts["model_requests"] == 1
    assert facts["failure_code"] == "LLMIncompleteResponseError"
    assert facts["retryable"] is False
    assert facts["work_state"] == facts["result_state"] == "failed"
    assert facts["journal_phase"] == "paired" and facts["journal_receipt_kept"] is True
    assert facts["cold_load"] == "loadable"


async def test_unknown_outcome_with_mailbox_input_does_not_reopen(database, tmp_path):
    """R9: the input that rode the lost request stays material, not a new arrival."""
    upstream, server, port = await _serve([CUT])
    try:
        facts = await _run_work(
            database,
            tmp_path,
            [_profile("e2e-chat", "chat_completions", port)],
            "mailbox",
            mailbox="also add a heading",
        )
    finally:
        server.close()
    facts["upstream_requests"] = upstream.requests
    facts["mailbox_sent"] = b"also add a heading" in upstream.bodies[0]
    RESULTS["R9_unknown_outcome_with_mailbox_input"] = facts
    assert upstream.requests == 1 and facts["mailbox_sent"] is True
    assert facts["retryable"] is False and facts["immediate_retry"] is False
    assert facts["work_state"] == facts["result_state"] == "failed"
    assert facts["journal_phase"] == "dispatched"
    assert facts["mailbox_states"] == ["consumed"]
    assert facts["cold_load"] == "work_response_not_persisted"


@pytest.mark.parametrize("case", ["positive", "refused_first", "zeros_first"])
async def test_billed_rejection_stops_work_at_first_positive_attempt(database, tmp_path, case):
    billed = (503, {"usage": {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8}}, "ok")
    zeros = (503, {"usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}, "ok")
    prior = {"positive": [], "refused_first": [REFUSED_503], "zeros_first": [zeros]}[case]
    head, server, port = await _serve([*prior, billed, (200, CHAT_OK, "ok")])
    backup, other, backup_port = await _serve([(200, CHAT_OK, "ok")])
    try:
        facts = await _run_work(
            database,
            tmp_path,
            [
                _profile("e2e-head", "chat_completions", port, max_retries=2),
                _profile("e2e-backup", "chat_completions", backup_port),
            ],
            case,
            mailbox="keep this request once",
        )
    finally:
        server.close()
        other.close()
    facts["upstream_requests"] = [head.requests, backup.requests]
    RESULTS[f"R10_billed_rejection[{case}]"] = facts
    assert facts["upstream_requests"] == [len(prior) + 1, 0]
    assert (
        facts["budget"]
        == facts["model_requests"]
        == facts["physical_request_count"]
        == head.requests
    )
    assert facts["work_state"] == facts["result_state"] == "failed"
    assert facts["journal_phase"] == "dispatched" and not facts["retryable"]
    assert facts["cold_load"] == "work_response_not_persisted"
    assert facts["mailbox_states"] == ["consumed"] and not facts["immediate_retry"]
    diagnostics = facts["diagnostics"]
    assert diagnostics["not_accepted_request_count"] == len(prior)
    assert diagnostics["unknown_usage_request_count"] == int(case == "refused_first")
    assert diagnostics["usage"]["total_tokens"] == 8
    assert diagnostics["usage"]["completion_tokens"] == 5


@pytest.mark.parametrize(
    ("status", "code", "failure"),
    [
        (400, "bad_request", "LLMInvalidRequestError"),
        (401, "invalid_key", "LLMAuthenticationError"),
        (402, "payment_required", "LLMError"),
        (404, "not_found", "LLMError"),
        (403, "forbidden", "LLMAuthenticationError"),
        (429, "insufficient_quota", "LLMQuotaExhaustedError"),
    ],
)
async def test_reported_usage_with_mailbox_keeps_rejection_terminal(
    database, tmp_path, status, code, failure
):
    reply = {"error": {"code": code}, "usage": {"prompt_tokens": 3, "completion_tokens": 5}}
    head, server, port = await _serve([(status, reply, "ok")])
    backup, other, backup_port = await _serve([(200, CHAT_OK, "ok")])
    try:
        facts = await _run_work(
            database,
            tmp_path,
            [
                _profile("e2e-head", "chat_completions", port, max_retries=2),
                _profile("e2e-backup", "chat_completions", backup_port),
            ],
            code,
            mailbox="keep this request once",
        )
    finally:
        server.close()
        other.close()
    facts["upstream_requests"] = [head.requests, backup.requests]
    RESULTS[f"R11_billed_rejection_mailbox[{status}]"] = facts
    assert facts["upstream_requests"] == [1, 0]
    assert b"keep this request once" in head.bodies[0]
    assert facts["failure_code"] == failure and not facts["retryable"]
    assert facts["budget"] == facts["model_requests"] == facts["physical_request_count"] == 1
    assert facts["diagnostics"]["usage"]["total_tokens"] == 8
    assert facts["diagnostics"]["not_accepted_request_count"] == 0
    assert facts["work_state"] == facts["result_state"] == "failed"
    assert facts["mailbox_states"] == ["consumed"] and not facts["immediate_retry"]
    assert facts["journal_phase"] == "dispatched"
    assert facts["cold_load"] == "work_response_not_persisted"


@pytest.mark.parametrize("case", ["missing", "zero"])
async def test_bad_request_without_usage_keeps_its_paired_path(database, tmp_path, case):
    reply = {"error": {"code": "bad_request"}}
    if case == "zero":
        reply["usage"] = {"total_tokens": 0}
    head, server, port = await _serve([(400, reply, "ok")])
    try:
        facts = await _run_work(
            database,
            tmp_path,
            [_profile("e2e-head", "chat_completions", port)],
            case,
            mailbox="no reported work",
        )
    finally:
        server.close()
    RESULTS[f"R12_bad_request_without_positive_usage[{case}]"] = facts
    assert head.requests == 1 and facts["failure_code"] == "LLMInvalidRequestError"
    assert facts["journal_phase"] == "paired" and facts["cold_load"] == "loadable"
    assert facts["mailbox_states"] == ["consumed"] and not facts["immediate_retry"]
