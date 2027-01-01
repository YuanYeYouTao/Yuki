"""Paid checks, actual fallback and response tails. Failure matrix in phase2-models.md."""

import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import httpx
import pytest
from tests.integration.test_chatgpt_plan_e2e import (
    _answer,
    _executor,
    _message,
    _openai,
    _outcome,
    _plan,
    _signed_in,
    _sse,
)
from tests.integration.test_external_search_e2e import QUERY, URL
from tests.integration.test_external_search_e2e import upstream as upstream
from tests.integration.test_model_receive_e2e import _phases
from tests.integration.test_read_backend_e2e import EXTERNAL, LOOKUP, options
from tests.integration.test_search_critical_path_e2e import union
from tests.support.manage_scene import MEMBER, ManageScene, chat_answer, tool_calls

from yuki.admin.model_connections import SavedModelConnection
from yuki.admin.model_connections import test_connection as check_connection
from yuki.capabilities.invocation import current_invocation
from yuki.execution_trace.db_models import ExecutionTraceEntryModel as Entry
from yuki.execution_trace.recorder import TraceRecorder, trace_span
from yuki.media.resolver import MediaResolutionError, MediaResolver
from yuki.model_runtime.db_models import ModelInvocationModel
from yuki.persistence.models import ChatEventModel
from yuki.services.commands.ops_trace import data
from yuki.social.db_models import SocialOperationModel
from yuki.vision.models import DownloadedMedia

pytestmark = pytest.mark.usefixtures("loopback_provider")
PRIVATE = "synthetic-private-value"
TARGETS = ("healthy", "limited", "empty", "down")
LIMIT = 17


def report(name, value):
    path = Path("test-results/phase2-models") / f"{name}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


async def timing(scene, query):
    await scene.app.model_invocations.writer.drain()
    events = await scene.rows(ChatEventModel)
    (original,) = [r for r in events if r.direction == "inbound" and r.content == query]
    rows = [r for r in await scene.rows(Entry) if r.source_event_id == original.id]
    confirmed = {r.delivered_event_id for r in rows if r.kind == "social_delivery"}

    def ms(at):
        return (at - original.observed_at).total_seconds() * 1000

    receipts = [
        ms(row.updated_at)
        for row in await scene.rows(SocialOperationModel)
        if row.event_id in confirmed and row.status == "succeeded"
    ]
    phases = {r.operation_id: data(r) for r in rows if r.kind == "model_phases"}
    starts = {r.operation_id: r for r in rows if r.kind in {"provider_start", "tool_start"}}
    spans = {"main": [], "bridge": [], "tool": [], "check": []}
    for row in rows:
        if row.kind in {"provider_response", "tool_end", "tool_error"}:
            begin = starts.pop(row.operation_id)
            label = "tool"
            if begin.kind == "provider_start":
                if row.parent_operation_id in phases:
                    task = phases[row.parent_operation_id]["task"]
                    label = "bridge" if task == "web_search" else "main"
                else:
                    label = "check"
            spans[label].append((ms(begin.created_at), ms(row.created_at)))
    assert not starts and receipts
    calls = await scene.rows(ModelInvocationModel)
    prompts = [
        {"prompt": r.prompt_tokens, "cached": r.cached_prompt_tokens}
        for r in calls
        if r.runtime_turn_id == rows[0].turn_id
    ]
    return {
        "first_confirmation_ms": min(receipts),
        "intervals_ms": spans,
        "union_ms": {k: union(v) for k, v in spans.items()},
        "all_intervals_union_ms": union([iv for group in spans.values() for iv in group]),
        "after_tools_ms": [
            start - max(completed)
            for start, _ in spans["main"]
            if (completed := [stop for _, stop in spans["tool"] if stop <= start])
        ],
        "cached_input": prompts,
        "http_seconds": [sample for p in phases.values() for sample in p.get("http_seconds", [])],
    }


@pytest.fixture
def retry_header(monkeypatch, request):
    header = getattr(request, "param", str(LIMIT))
    if header == "date":
        header = format_datetime(datetime.now(UTC) + timedelta(hours=1), usegmt=True)
    send = BaseHTTPRequestHandler.send_response

    def send_with_retry(handler, status, *args):
        send(handler, status, *args)
        if status == 429:
            handler.send_header("Retry-After", header)

    monkeypatch.setattr(BaseHTTPRequestHandler, "send_response", send_with_retry)
    return header


@pytest.mark.parametrize("batch", [False, True], ids=["separate", "batch"])
async def test_checks(database, tmp_path, retry_header, monkeypatch, batch):
    windows = {}

    def answer(body):
        name = body["model"].removesuffix("-model")
        begin = time.perf_counter()
        time.sleep(0.08)
        windows[name] = (begin, time.perf_counter())
        if name == "healthy":
            return chat_answer("OK")
        if name == "down":
            return 503, {"error": {"message": PRIVATE}}
        code = "insufficient_quota" if name == "empty" else "rate_limit_exceeded"
        return 429, {"error": {"code": code, "message": PRIVATE}}

    async with ManageScene(
        database, tmp_path, names=("main", *TARGETS), overrides={"runtime_work_enabled": True}
    ) as scene:
        scene.models.update({f"{name}-model": answer for name in TARGETS})
        original = scene.profiles.read_bytes()
        management = scene.app.command_service.management
        execute = management.execute
        calls = []

        async def observed(name, args, runtime):
            calls.append((name, args, runtime, current_invocation.get()))
            return await execute(name, args, runtime)

        monkeypatch.setattr(management, "execute", observed)
        query = "查这些连接"
        probes = (
            ["model test " + " ".join(TARGETS)]
            if batch
            else [f"model test {name}" for name in TARGETS]
        )
        shown = await scene.say(
            query,
            ["model show"],
            *([probe] for probe in probes),
            [("send", {"text": "checked", "end_turn": True})],
        )
        assert scene.profiles.read_bytes() == original
        assert PRIVATE not in json.dumps(shown)
        result = json.dumps(shown[1 : 1 + len(probes)], ensure_ascii=False)
        assert len(scene.probes) == len(TARGETS), result
        assert all(p["tools"] == scene.chats[0]["tools"] for p in scene.probes)
        assert "限流" in result and "额度" in result and "不可用" in result and "可用" in result
        start = min(begin for begin, _ in windows.values())
        intervals = {k: [(t - start) * 1000 for t in v] for k, v in windows.items()}
        evidence = await timing(scene, query)
        report(
            "batch" if batch else "separate",
            {
                **evidence,
                "management_tools": len(calls),
                "requests": len(scene.vendor.requests),
                "checks": len(scene.probes),
                "checks_ms": intervals,
                "check_union_ms": union(intervals.values()),
                "results": shown[1 : 1 + len(probes)],
            },
        )
        if batch:
            assert max(begin for begin, _ in windows.values()) < min(
                end for _, end in windows.values()
            )
            assert f"{LIMIT} 秒" in result
            name, args, runtime, invocation = calls[-1]
            token = current_invocation.set(invocation)
            try:
                replay = await execute(name, args, runtime)
            finally:
                current_invocation.reset(token)
            assert replay.ok and replay.data["output"] == shown[1]["output"]
            assert len(scene.probes) == len(TARGETS)


@pytest.mark.parametrize("case", ["finish", "part", "empty"])
async def test_independent_probe_results(database, tmp_path, case):
    def response(_):
        status, body = chat_answer("")
        choice = body["choices"][0]
        if case == "finish":
            choice["finish_reason"] = [PRIVATE]
        elif case == "part":
            choice["message"]["content"] = [{"type": [PRIVATE], "text": PRIVATE}]
        else:
            choice["message"]["reasoning_content"] = PRIVATE
        return status, body

    async with ManageScene(database, tmp_path, names=("main", "other", "calls")) as scene:
        scene.models["other-model"] = response
        scene.models["calls-model"] = lambda _: tool_calls(
            ("send", {"text": PRIVATE}), prefix="unused"
        )
        reply = await scene.admin("model test main other other calls")
        assert PRIVATE not in reply
        models = sorted(p["model"] for p in scene.probes)
        report("probe-" + case, {"models": models, "reply": reply})
        assert models == ["calls-model", "main-model", "other-model"]
        first, second, third, *_ = reply.splitlines()
        assert "main 可用" in first and "calls 可用" in third
        assert "other 试连失败" in second
        if case == "empty":
            assert "空回答" in second


async def test_empty_connection_and_switch(database, tmp_path):
    async with ManageScene(database, tmp_path, names=("main", "other")) as scene:
        scene.models["other-model"] = lambda _: chat_answer("  ")
        original = scene.profiles.read_bytes()
        files = scene.app.command_service.secrets.models.files
        short = await check_connection(files, SavedModelConnection(profile_id="other"))
        reply = await scene.admin("model use other")
        unchanged = original == scene.profiles.read_bytes()
        report("probe-switch", {"short": short.ok, "unchanged": unchanged, "reply": reply})
        assert not short.ok and short.error_category == "protocol"
        assert unchanged and "空回答" in reply
        assert len(scene.probes) == 2


async def test_cancel_after_first_probe(database, tmp_path, monkeypatch):
    async with ManageScene(database, tmp_path, names=("main", "other")) as scene:
        await scene.admin("config set tooling.max_parallel_calls 1")
        sent = asyncio.Event()
        send = httpx.AsyncClient.send

        async def in_flight(client, request, **kwargs):
            response = await send(client, request, **kwargs)
            if request.url.path.endswith("/chat/completions"):
                sent.set()
                await asyncio.Future()
            return response

        monkeypatch.setattr(httpx.AsyncClient, "send", in_flight)
        probe = asyncio.create_task(scene.admin("model test main other"))
        await asyncio.wait_for(sent.wait(), 5)
        probe.cancel()
        with pytest.raises(asyncio.CancelledError):
            await probe
        models = [p["model"] for p in scene.probes]
        statuses = [
            r.status for r in await scene.receipts() if r.problem_code == "execution_interrupted"
        ]
        report("probe-cancel", {"models": models, "statuses": statuses})
        assert models == ["main-model"] and statuses == ["unknown"]


async def test_directory_and_authority(database, tmp_path):
    async with ManageScene(database, tmp_path, names=("main", "altitude")) as scene:
        found = await scene.admin("search altitude")
        assert "model test altitude" in found and "altitude-model" in found
        assert "127.0.0.1" not in found
        await scene.admin("model test main altitude", user=MEMBER)
        await scene.admin("model test main absent")
        assert not scene.probes
        await scene.admin("model test main main altitude")
        assert sorted(p["model"] for p in scene.probes) == ["altitude-model", "main-model"]
        await scene.admin("config set tooling.max_parallel_calls 1")
        scene.probes.clear()
        files = scene.app.command_service.management.commands.models._operations.files
        first = scene.profiles.read_text()

        def changed(_body):
            scene.profiles.write_text(first + "\n# revision changed\n")
            return chat_answer("OK")

        scene.models["main-model"] = changed
        refused = await scene.admin("model test main altitude")
        assert "version_conflict" in refused
        assert [p["model"] for p in scene.probes] == ["main-model"]
        assert (await files.read())["valid"]


async def test_recovery(database, tmp_path, retry_header):
    async with ManageScene(database, tmp_path, names=("main", "other")) as scene:
        await scene.admin("model fallback other")
        scene.models["main-model"] = lambda _: (429, {"error": {"code": "insufficient_quota"}})
        await scene.say("先用备用")
        await scene.app.model_invocations.writer.drain()
        first = json.loads(await scene.admin("model show"))
        del scene.models["main-model"]
        await scene.say("再看看")
        await scene.app.model_invocations.writer.drain()
        second = json.loads(await scene.admin("model show"))
        assert [r["model"] for r in scene.chats] == ["main-model", "other-model", "main-model"]
        assert first["answering_now"] == "other" and second["answering_now"] is None
        phases = [data(r) for r in await scene.rows(Entry) if r.kind == "model_phases"]
        hops = [p["route_hops"] for p in phases if p.get("route_hops")]
        report("recovery", {"hops": hops, "requests": len(scene.chats)})
        assert first["latest_success"]["chat_agent"] == "other"
        assert second["latest_success"]["chat_agent"] == "main"
        assert hops[0][0]["error_category"] == "LLMQuotaExhaustedError"
        assert hops[0][0]["retry_after_seconds"] == LIMIT


async def test_slow_headers_stream_pause(database, monkeypatch, tmp_path):
    events = _answer(_message("ok"))
    events.insert(1, {"type": "response.output_text.delta", "delta": "ok"})
    prelude = b": ping\r\n\r\n" + _sse(events[:1])
    async with _openai(monkeypatch, prelude + _sse(events[1:])) as server:
        executor = _executor(database, await _signed_in(server, tmp_path), _plan(server))
        reply = server._reply

        async def slow(*args):
            await asyncio.sleep(0.04)
            return await reply(*args)

        monkeypatch.setattr(server, "_reply", slow)
        server.chunk = len(prelude)
        drain = asyncio.StreamWriter.drain

        async def pause(writer):
            await drain(writer)
            if writer.get_extra_info("sockname")[:2] == server.server.sockets[0].getsockname()[:2]:
                await asyncio.sleep(0.02)

        monkeypatch.setattr(asyncio.StreamWriter, "drain", pause)
        async with trace_span("turn", {}, recorder=TraceRecorder(database)):
            error, response = await _outcome(executor)
        await executor.close()
        assert error is None and response.content == "ok" and len(server.bodies) == 1
    (phase,) = await _phases(database, "slow-response")
    (attempt,) = phase["http_seconds"]
    assert attempt["headers"] - attempt["read_start"] >= 0.04
    assert attempt["first_body"] < attempt["first_output"] < attempt["body_complete"]
    assert attempt["max_body_gap"] > 0


@pytest.mark.parametrize("bridge", [False, True], ids=["direct", "bridge"])
async def test_partial_sources_and_concurrent_input(
    database, tmp_path, upstream, monkeypatch, bridge
):
    sent, replies = upstream
    active, independent = asyncio.Event(), asyncio.Event()
    slow = URL + "/slow"

    async def download(_self, url):
        if url == slow:
            active.set()
            await asyncio.wait_for(independent.wait(), 5)
            await asyncio.sleep(0.05)
            raise MediaResolutionError("download_failed", "HTTP 502")
        assert url == URL
        independent.set()
        return DownloadedMedia(
            content=b"evidence", content_hash="fixture", content_type="text/plain", byte_size=8
        )

    monkeypatch.setattr(MediaResolver, "_download_with_redirects", download)
    async with ManageScene(
        database,
        tmp_path,
        extra=EXTERNAL + LOOKUP,
        overrides={**options(tmp_path), "runtime_work_enabled": True},
    ) as scene:
        if bridge:
            await scene.admin("model search profile main lookup bridge")
        else:
            await scene.admin("model search profile main auto external deepseek")
            replies.append({"results": [{"url": URL, "snippet": "excerpt"}]})
        await scene.admin("model edit main read_backend direct")
        captured = {}

        def respond(body):
            if "next-input" in json.dumps(body):
                return tool_calls(
                    ("send", {"text": "independent", "end_turn": True}), prefix="later"
                )
            for item in body["messages"]:
                if item["role"] == "tool":
                    captured[item["tool_call_id"]] = json.loads(item["content"])
            assert "done-0" not in captured, list(captured)
            if not captured:
                return tool_calls(("web_search", {"query": QUERY}), prefix="lookup")
            if "sites-0" not in captured:
                source = captured["lookup-0"]["sources"][0]["url"]
                return tool_calls(
                    ("read_webpage", {"url": slow}),
                    ("read_webpage", {"url": source}),
                    prefix="sites",
                )
            return tool_calls(
                ("send", {"text": "recorded"}),
                ("manage_task", {"action": "finish", "result": "recorded"}),
                prefix="done",
            )

        scene.models["main-model"] = respond
        first = asyncio.create_task(scene.deliver(scene.event(QUERY)))
        await asyncio.wait_for(active.wait(), 5)
        async with asyncio.timeout(8):
            await asyncio.gather(first, scene.deliver(scene.event("next-input", user=MEMBER)))
        assert "evidence" in json.dumps(captured["sites-1"]) and "evidence" not in json.dumps(
            captured["sites-0"]
        )
        assert len(sent) == 1 and not replies
        metrics = await timing(scene, QUERY)
        assert len(metrics["intervals_ms"]["bridge"]) == int(bridge)
        report(
            "bridge" if bridge else "direct",
            {"first": metrics, "next": await timing(scene, "next-input")},
        )


@pytest.mark.parametrize("retry_header", ["90000", "0", PRIVATE, "date"], indirect=True)
async def test_provider_retry_evidence(database, tmp_path, retry_header):
    async with ManageScene(database, tmp_path) as scene:
        scene.models["main-model"] = lambda _: (429, {"error": {"code": "rate_limit_exceeded"}})
        status = await scene.admin("model test main")
        assert len(scene.probes) == 1 and PRIVATE not in status and "限流" in status
        header = retry_header
        if header == PRIVATE:
            assert "再试" not in status
        elif header.isdigit():
            assert f"{header} 秒" in status
        else:
            assert "再试" in status
