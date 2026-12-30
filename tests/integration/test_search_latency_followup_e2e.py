"""Exercise page responsiveness and independent model-search timing before implementation.

Failures to reproduce: HTML starves sibling tasks, text and title boundaries change, a
non-cacheable body takes a writer, cancellation publishes a partial page, or the wrong
model inherits search timing. Check cache, permission-independent HTTP status, missing
evidence, cancellation and attribution against original receipts. No public requests.
"""

import asyncio
import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from tests.integration.test_search_citation_shape_e2e import grounded, profile, tools_for
from tests.support.one_api_vendor import OneApiVendor

from yuki.execution_trace.db_models import ExecutionTraceEntryModel as Entry
from yuki.execution_trace.phases import ModelPhases, current_model_phases
from yuki.execution_trace.recorder import TraceRecorder, trace_span
from yuki.media.resolver import MediaResolver
from yuki.model_runtime.db_models import ModelInvocationModel
from yuki.model_runtime.models import ModelTask
from yuki.model_runtime.pool import create_model_provider
from yuki.model_runtime.repository import ModelInvocationRepository
from yuki.services.commands.ops_trace import data
from yuki.web.bridge_state import BridgeState
from yuki.web.native_bridge import NativeSearchBridge
from yuki.web.page_extractor import DirectPageExtractor, PageText
from yuki.web.route_context import web_model_task


def evidence(case, **results):
    path = Path("test-results/search-followup") / f"{case}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(results, indent=2) + "\n")


async def test_read_webpage_large_body_yields_and_skips_unneeded_writer(
    database, tmp_path, monkeypatch
):
    url = "https://source.example/"
    chunk = "<p>中文 &amp;  A\r\n  <em>，&lt;B&gt;</em>\u2028 C\tD \r</p>"
    body = "<title> 标  题 </title><script>hidden</script><noscript>not visible</noscript>"
    body += chunk * 12000
    expected = "标 题" + "\n中文 & A\n，<B>\nC D" * 12000
    pages = {
        "/large": ("text/html; charset=utf-8", body.encode()),
        "/small": ("text/plain", b"one\t two\r\n\nthree\xff"),
        "/empty": ("application/xhtml+xml", b"<style>hidden</style>\t\r\n"),
        "/other": ("image/png", b"no"),
    }
    requests = []
    loop = asyncio.get_running_loop()
    pulse = loop.create_future()
    sibling = threading.Event()

    def wire(request):
        assert request.headers["host"] == "source.example"
        requests.append(request.url.path)
        mime, content = pages[request.url.path]
        return httpx.Response(200, content=content, headers={"Content-Type": mime})

    feed = PageText.feed

    def observe(parser, text):
        if text == body:
            start = time.perf_counter()

            def tick():
                pulse.set_result(time.perf_counter() - start)
                sibling.set()

            loop.call_soon_threadsafe(tick)
            feed(parser, text)
            elapsed.append(time.perf_counter() - start)
            # A blocked loop cannot service this callback until the parser returns.
            progressed.append(sibling.wait(3))
        else:
            feed(parser, text)

    elapsed = []
    progressed = []
    monkeypatch.setattr(PageText, "feed", observe)
    cache = tmp_path / "pages.db"
    connect = sqlite3.connect
    writes = []

    def observed_connect(path, *args, **kwargs):
        db = connect(path, *args, **kwargs)
        if path == cache:
            db.set_trace_callback(
                lambda sql: writes.append(True) if sql.startswith("BEGIN") else None
            )
        return db

    monkeypatch.setattr(sqlite3, "connect", observed_connect)
    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
        media = MediaResolver(client=client, host_resolver=lambda *_: ["1.1.1.1"])
        reader = DirectPageExtractor(state=BridgeState(cache), timeout_seconds=5, media=media)
        call = tools_for(database, reader)

        async def read(path):
            return (await call("read_webpage", {"url": url + path}))["visible"]

        try:
            page = (await read("large"))["sources"][0]
            lag = await pulse
            writers = len(writes)
            small = await read("small")
            assert small == await read("small#fragment")
            assert small["sources"][0]["relevant_content"] == "one two\nthree\ufffd"
            assert (await read("empty"))["error"] == "empty_page"
            assert (await read("other"))["error"] == "unsupported_page"
        finally:
            await reader.close()
    assert page["title"] == "标 题" and page["relevant_content"] == expected
    assert requests == ["/large", "/small", "/empty", "/other"]
    evidence(
        "pages",
        bytes=len(body.encode()),
        body_sha256=hashlib.sha256(expected.encode()).hexdigest(),
        parse_ms=elapsed[0] * 1000,
        pulse_ms=lag * 1000,
        sibling_progressed=progressed[0],
        large_writers=writers,
        requests=requests,
    )
    assert progressed[0]
    assert writers == 0


async def test_cancel_page_before_publication(database, tmp_path, monkeypatch):
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    leave = threading.Event()
    exited = asyncio.Event()
    feed = PageText.feed
    reads = []

    def pause(parser, text):
        loop.call_soon_threadsafe(entered.set)
        leave.wait(3)
        feed(parser, text)
        loop.call_soon_threadsafe(exited.set)

    def wire(request):
        reads.append(request.url.path)
        return httpx.Response(200, text="<h1>confirmed</h1>", headers={"Content-Type": "text/html"})

    monkeypatch.setattr(PageText, "feed", pause)
    async with httpx.AsyncClient(transport=httpx.MockTransport(wire)) as client:
        media = MediaResolver(client=client, host_resolver=lambda *_: ["1.1.1.1"])
        reader = DirectPageExtractor(
            state=BridgeState(tmp_path / "pages.db"), timeout_seconds=5, media=media
        )
        call = tools_for(database, reader)
        args = {"url": "https://source.example/selected"}
        try:
            task = asyncio.create_task(call("read_webpage", args))
            await asyncio.wait_for(entered.wait(), 5)
            task.cancel()
            try:
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                leave.set()
            await asyncio.wait_for(exited.wait(), 5)
            result = await call("read_webpage", args)
            assert result["visible"]["sources"][0]["relevant_content"] == "confirmed"
        finally:
            await reader.close()
    evidence("page-cancellation", reads=reads)
    assert reads == ["/selected", "/selected"]


@pytest.mark.parametrize("case", ["cache", "missing", "unavailable", "cancel"])
async def test_real_bridge_http_belongs_to_search_only(database, tmp_path, monkeypatch, case):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    if case == "cancel":
        raw = httpx.Response.aiter_raw
        first = asyncio.Event()

        async def hold(response, *args, **kwargs):
            async for chunk in raw(response, *args, **kwargs):
                yield chunk
                first.set()
                await asyncio.Event().wait()

        monkeypatch.setattr(httpx.Response, "aiter_raw", hold)

    def answer(_body):
        if case == "unavailable":
            return 503, {"error": {"message": "unavailable"}}
        if case == "missing":
            return 200, grounded()
        return 200, grounded({"uri": "https://source.example/"})

    secret = "synthetic-credential"
    keyword = "synthetic-search-term"
    with OneApiVendor({":generateContent": answer}) as vendor:
        selected = profile().model_copy(update={"base_url": vendor.base_url})
        state = BridgeState(tmp_path / "bridge.sqlite3")
        bridge = NativeSearchBridge(
            profile=selected,
            credential=secret,
            provider=lambda: create_model_provider(selected, secret),
            state=state,
            extractor=DirectPageExtractor(state=state, timeout_seconds=2),
            invocations=ModelInvocationRepository(database),
        )
        call = tools_for(database, bridge)

        async def search():
            async with trace_span("tool", {}):
                return (await call("web_search", {"query": keyword}))["visible"]

        outer = ModelPhases()
        token = current_model_phases.set(outer)
        try:
            async with trace_span("turn", {}, recorder=TraceRecorder(database)):
                with web_model_task(ModelTask.CHAT_AGENT):
                    if case == "cache":
                        a, b = await asyncio.gather(search(), search())
                        assert a == b and a["sources"][0]["url"] == "https://source.example/"
                    elif case == "cancel":
                        task = asyncio.create_task(search())
                        await asyncio.wait_for(first.wait(), 5)
                        task.cancel()
                        with pytest.raises(asyncio.CancelledError):
                            await task
                    else:
                        expected = (
                            "no_search_evidence"
                            if case == "missing"
                            else "search_upstream_unavailable"
                        )
                        assert (await search())["error"] == expected
                    assert current_model_phases.get() is outer
        finally:
            current_model_phases.reset(token)
            await bridge.close()
        assert len(vendor.requests) == 1
    async with database.read_session() as session:
        (usage,) = (await session.scalars(select(ModelInvocationModel))).all()
        rows = (await session.scalars(select(Entry))).all()
    assert usage.task == "web_search" and usage.physical_request_count == 1
    assert usage.success is (case == "cache")
    (provider,) = [row for row in rows if row.kind == "provider_start"]
    phases = [row for row in rows if row.kind == "model_phases"]
    payload = [data(row) for row in phases]
    assert all(
        value not in json.dumps(payload) for value in (secret, keyword, "Upstream synthesis")
    )
    evidence(case, attempts=usage.physical_request_count, ambient=outer.attempts, phases=payload)
    assert not outer.http_seconds and not outer.attempts
    (phase,) = phases
    assert phase.turn_id == provider.turn_id == usage.runtime_turn_id
    assert provider.parent_operation_id == phase.operation_id
    assert any(
        row.operation_id == phase.parent_operation_id for row in rows if row.kind == "tool_start"
    )
    (info,) = payload
    assert info["task"] == "web_search" and info.get("request_kind") is None
    assert info["physical_attempt_count"] == 1
    assert info["outcome"] == {"cache": "success", "cancel": "cancelled"}.get(case, "error")
    (attempt,) = info["http_seconds"]
    assert 0 <= attempt["headers"] <= attempt["first_body"] <= info["nested_seconds"]["transport"]
