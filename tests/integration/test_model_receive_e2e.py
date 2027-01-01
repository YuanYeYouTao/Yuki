"""Check per-attempt receive boundaries on real, pooled loopback HTTP.

Failures to exercise before changing transport instrumentation:
* A refreshed, retried Plan loses the first response, mixes attempts or counts sign-in
  as a model dispatch. API requests inherit Plan's authorization wait.
* Headers are mistaken for content on an empty response. Multiple events or body
  fragments create multiple observations, or the first event ends the stream early.
* A cancelled or truncated stream gets a success, remains open, or is bought again.
* Concurrent requests inherit each other's timings. Credentials or body data leak.
* A shared client's video upload or cleanup is counted as another model dispatch.
  Failure before headers fabricates timings or shifts the following attempt.
* Proxy CONNECT is taken for the POST. HTTPX starts reading before a complete
  upload and that is mislabeled as acceptance. A caller's trace gets overwritten.
* A fully received, invalid SSE and a broken HTTP transport are indistinguishable.
* A reused socket, failed dial and rejected tunnel look identical. A new dial
  overwrites the preceding sample, or the refresh is timed as model traffic.
"""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from tests.integration.test_chatgpt_plan_e2e import (
    CHAT_ONLY_RESPONSES,
    SECRET,
    _answer,
    _backup,
    _executor,
    _expire,
    _message,
    _openai,
    _outcome,
    _plan,
    _signed_in,
)
from tests.integration.test_model_fallback_chain_e2e import _refused_url, _Upstream
from tests.integration.test_model_transport_failure_e2e import _RefusingProxy, _serve
from tests.support.one_api_vendor import OneApiVendor

from yuki.domain.messages import ChatMessage, ChatRequest, ChatVideo
from yuki.execution_trace.db_models import ExecutionTraceEntryModel as Entry
from yuki.execution_trace.recorder import TraceRecorder, trace_span
from yuki.model_runtime.models import ModelCapability
from yuki.services.commands.ops_trace import data

_POST_STAGES = ("write_start", "read_start", "headers", "first_body", "body_complete")
_CONNECT_STAGES = ("tcp_start", "tcp_connected")


@pytest.fixture(autouse=True)
def _loopback(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")


async def _phases(database, case):
    async with database.read_session() as session:
        rows = await session.scalars(
            select(Entry).where(Entry.kind == "model_phases").order_by(Entry.id)
        )
        records = [data(row) for row in rows]
    assert records and SECRET not in json.dumps(records)
    path = Path("test-results/turn-latency/model") / f"{case}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    evidence = [
        {
            key: row[key]
            for key in ("outcome", "physical_attempt_count", "nested_seconds", "http_seconds")
            if key in row
        }
        for row in records
    ]
    path.write_text(json.dumps(evidence, indent=2))
    for row in records:
        attempts = row["http_seconds"]
        assert len(attempts) == row["physical_attempt_count"]
        for attempt in attempts:
            observed = [attempt[k] for k in (*_CONNECT_STAGES, *_POST_STAGES) if k in attempt]
            boundaries = [0, *observed, row["nested_seconds"]["transport"]]
            assert boundaries == sorted(boundaries)
    return records


async def test_file_operations_are_not_model_attempts(database):
    with OneApiVendor(
        {
            "/files": lambda _: (200, {"id": "file-one", "object": "file"}),
            "/responses": lambda _: (200, CHAT_ONLY_RESPONSES),
        }
    ) as vendor:
        model = _backup(vendor.base_url)
        profile = model.model_copy(
            update={"capabilities": model.capabilities | {ModelCapability.VIDEO_INPUT}}
        )
        executor = _executor(database, None, profile)
        video = ChatVideo.from_bytes(b"synthetic recording")
        request = ChatRequest(
            messages=(ChatMessage("user", "watch", images=(video,)),),
            model="",
            max_output_tokens=16,
        )
        async with trace_span("turn", {}, recorder=TraceRecorder(database)):
            error, response = await _outcome(executor, request)
        await executor.close()
        assert error is None and response.content == "backup"
        assert [r["method"] for r in vendor.requests] == ["POST", "POST", "DELETE"]
    (row,) = await _phases(database, "video")
    assert row["physical_attempt_count"] == 1 and "first_body" in row["http_seconds"][0]


async def test_failed_connect_before_headers(database):
    async with _Upstream(CHAT_ONLY_RESPONSES) as url:
        refused = _backup(await _refused_url()).model_copy(update={"id": "unavailable"})
        executor = _executor(database, None, refused, _backup(url))
        async with trace_span("turn", {}, recorder=TraceRecorder(database)):
            error, response = await _outcome(executor)
        await executor.close()
        assert error is None and response.content == "backup"
    (row,) = await _phases(database, "connect")
    failed, success = row["http_seconds"]
    assert set(failed) == {"tcp_start"}
    assert set(success) == {*_CONNECT_STAGES, *_POST_STAGES}


async def test_refused_tunnel_does_not_start_model_write(database, monkeypatch):
    proxy = _RefusingProxy([403], 0)
    server, port = await _serve(proxy.handle)
    async with server:
        for key in ("HTTPS_PROXY", "https_proxy"):
            monkeypatch.setenv(key, f"http://127.0.0.1:{port}")
        executor = _executor(database, None, _backup(f"https://localhost:{port}/v1"))
        async with trace_span("turn", {}, recorder=TraceRecorder(database)):
            error, response = await _outcome(executor)
        await executor.close()
    assert error is not None and response is None and proxy.connects == ["403"]
    (row,) = await _phases(database, "proxy")
    (tunnel,) = row["http_seconds"]
    assert set(tunnel) == set(_CONNECT_STAGES)


async def test_existing_transport_trace_is_preserved(database, monkeypatch):
    events = []
    build = httpx.AsyncClient.build_request

    async def observe(name, info):
        events.append(name)

    def with_trace(client, *args, **kwargs):
        request = build(client, *args, **kwargs)
        request.extensions["trace"] = observe
        return request

    monkeypatch.setattr(httpx.AsyncClient, "build_request", with_trace)
    async with _Upstream(CHAT_ONLY_RESPONSES) as url:
        executor = _executor(database, None, _backup(url))
        async with trace_span("turn", {}, recorder=TraceRecorder(database)):
            error, response = await _outcome(executor)
        await executor.close()
    assert error is None and response.content == "backup"
    assert "http11.send_request_headers.started" in events
    (row,) = await _phases(database, "caller-trace")
    (attempt,) = row["http_seconds"]
    assert set(attempt) == {"headers", "first_body", "body_complete"}


async def test_cut_response_leaves_body_unfinished(database):
    upstream = _Upstream("cut")
    async with upstream as url:
        executor = _executor(database, None, _backup(url))
        async with trace_span("turn", {}, recorder=TraceRecorder(database)):
            error, response = await _outcome(executor)
        await executor.close()
    assert error is not None and response is None and upstream.requests == 1
    (row,) = await _phases(database, "cut")
    (attempt,) = row["http_seconds"]
    assert set(attempt) == {*_CONNECT_STAGES, *_POST_STAGES} - {"body_complete"}


async def test_plan_refresh_and_same_request_retry(database, monkeypatch, tmp_path):
    async with _openai(monkeypatch, (401, "unauthorized"), _answer(_message("ok"))) as server:
        accounts = await _signed_in(server, tmp_path)
        _expire(accounts)
        server.chunk = 1
        server.token_delay = 0.02
        executor = _executor(database, accounts, _plan(server))
        async with trace_span("turn", {}, recorder=TraceRecorder(database)):
            error, response = await _outcome(executor)
        await executor.close()
        assert error is None and response.content == "ok"
        assert len(server.bodies) == 2 and server.bodies[0] == server.bodies[1]
        assert server.issued == 3
    (row,) = await _phases(database, "refresh")
    timing = row["nested_seconds"]
    assert timing["authorization"] >= timing["authorization_refresh"] >= 2 * server.token_delay
    assert len(row["http_seconds"]) == 2
    original, resend = row["http_seconds"]
    assert set(original) - {"max_body_gap"} == {*_CONNECT_STAGES, *_POST_STAGES}
    assert set(resend) == {*_POST_STAGES, "first_output", "max_body_gap"}
    assert resend["first_body"] <= resend["first_output"] <= resend["body_complete"]


async def test_concurrent_api_calls(database, monkeypatch, tmp_path):
    async with _openai(monkeypatch) as server, _Upstream(CHAT_ONLY_RESPONSES) as url:
        executor = _executor(database, await _signed_in(server, tmp_path), _backup(url))
        async with trace_span("turn", {}, recorder=TraceRecorder(database)):
            replies = await asyncio.gather(_outcome(executor), _outcome(executor))
        await executor.close()
        assert [result.content for error, result in replies if error is None] == [
            "backup",
            "backup",
        ]
    records = await _phases(database, "api")
    assert len(records) == 2
    assert any("tcp_connected" in row["http_seconds"][0] for row in records)
    for row in records:
        assert "authorization" not in row["nested_seconds"]
        (sample,) = row["http_seconds"]
        assert set(sample) in (set(_POST_STAGES), {*_CONNECT_STAGES, *_POST_STAGES})


@pytest.mark.parametrize("case", ["empty", "truncated", "cancel"])
async def test_missing_or_interrupted_body(database, monkeypatch, tmp_path, case):
    answer = {"empty": b"", "truncated": _answer(_message("partial"))[:-1], "cancel": "hang"}
    arrived = asyncio.Event()
    raw = httpx.Response.aiter_raw

    async def chunks(response, *args, **kwargs):
        async for chunk in raw(response, *args, **kwargs):
            if response.request.url.path.endswith("/responses"):
                arrived.set()
            yield chunk

    monkeypatch.setattr(httpx.Response, "aiter_raw", chunks)
    async with _openai(monkeypatch, answer[case]) as server:
        executor = _executor(database, await _signed_in(server, tmp_path), _plan(server))
        async with trace_span("turn", {}, recorder=TraceRecorder(database)):
            if case == "cancel":
                task = asyncio.create_task(_outcome(executor))
                await asyncio.wait_for(arrived.wait(), 5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                await asyncio.wait_for(server.closed.wait(), 5)
            else:
                error, response = await _outcome(executor)
                assert error is not None and response is None
        await executor.close()
        assert len(server.bodies) == 1
    (row,) = await _phases(database, case)
    (sample,) = row["http_seconds"]
    assert ("first_body" in sample) == (case != "empty")
    assert ("body_complete" in sample) == (case != "cancel")
    assert row["outcome"] != "success"
