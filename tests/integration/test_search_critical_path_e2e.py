"""Fix decisions and measure actual Main, evidence, page cursors and Social receipts.

See the failure matrix in docs/history/2026-12/search-critical-path.md. Model HTTP
is loopback. REST, page bytes and platform replies are synthetic. No paid calls.
"""

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from tests.integration.test_external_search_e2e import QUERY, URL
from tests.integration.test_external_search_e2e import upstream as upstream
from tests.integration.test_read_backend_e2e import EXTERNAL, LOOKUP, options
from tests.support.manage_scene import ManageScene, tool_calls

from yuki.execution_trace.db_models import ExecutionTraceEntryModel as Entry
from yuki.media.resolver import MediaResolver
from yuki.persistence.models import ChatEventModel
from yuki.services.commands.ops_trace import data
from yuki.social.db_models import SocialOperationModel
from yuki.vision.models import DownloadedMedia


def union(intervals):
    end = total = 0
    for start, stop in sorted(intervals):
        total += max(0, stop - max(start, end))
        end = max(end, stop)
    return total


async def timeline(scene, scenario, sent, downloads):
    await scene.app.model_invocations.writer.drain()
    rows = await scene.rows(Entry)
    events = {event.id: event for event in await scene.rows(ChatEventModel)}
    (source,) = [e for e in events.values() if e.direction == "inbound" and e.content == QUERY]
    trace = [r for r in rows if r.source_event_id == source.id]
    assert len({r.turn_id for r in trace}) == 1
    receipts = {
        r.event_id: r
        for r in await scene.rows(SocialOperationModel)
        if r.action == "send_message" and r.status == "succeeded"
    }

    def delta(at):
        return (at - source.observed_at).total_seconds() * 1000

    deliveries = sorted((r for r in trace if r.kind == "social_delivery"), key=lambda r: r.id)
    assert [events[r.delivered_event_id].content for r in deliveries] == sent
    confirmed = []
    for r in deliveries:
        receipt = receipts[r.delivered_event_id]
        assert receipt.source_conversation_id == source.canonical_conversation_id
        confirmed.append(delta(receipt.updated_at))
    spans = {"page": [(delta(start), delta(end)) for _, start, end in downloads]}
    tools = {}
    phases = {r.operation_id: data(r) for r in trace if r.kind == "model_phases"}
    for kind in ("tool", "web_http", "provider"):
        starts = {r.operation_id: r for r in trace if r.kind == kind + "_start"}
        for r in trace:
            if r.kind not in {kind + "_end", kind + "_response"}:
                continue
            start = starts.pop(r.operation_id)
            label = kind
            if kind == "tool":
                tools[start.operation_id] = data(start)["call"]["function"]["name"]
            if kind == "provider":
                phase = phases[r.parent_operation_id]
                label = "bridge" if phase["task"] == "web_search" else "main"
            spans.setdefault(label, []).append((delta(start.created_at), delta(r.created_at)))
        assert not starts
    assert len(spans["main"]) == len(scene.chats)
    assert len(spans.get("bridge", [])) == (scenario == "bridge")
    assert len(spans.get("web_http", [])) == (scenario not in {"direct", "bridge"})
    report = {
        "tool_calls": list(tools.values()),
        "intervals_ms": spans,
        "union_ms": {key: union(intervals) for key, intervals in spans.items()},
        "first_confirmation_ms": confirmed[0],
        "answer_ms": confirmed[0 if scenario == "direct" else 1],
        "complete_ms": confirmed[-1],
    }
    path = Path("test-results/search-critical-path") / f"{scenario}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2) + "\n")


@pytest.mark.parametrize(
    "scenario", ["direct", "search", "bridge", "parallel", "dependent", "large"]
)
async def test_answer_after_search_and_explicit_read(
    database, tmp_path, upstream, monkeypatch, loopback_provider, scenario
):
    calls, replies = upstream
    urls = [URL, URL + "/second"]
    contents = {URL: "primary", urls[1]: "secondary"}
    if scenario == "dependent":
        contents[URL] += " " + urls[1]
    if scenario == "large":
        contents[URL] = '正文"\\😀' * 15000 + "tail"
    paired = scenario == "parallel"
    second = asyncio.Event()
    downloads, pieces = [], []

    async def download(_self, url):
        start = datetime.now(UTC).replace(tzinfo=None)
        if paired and url == URL:
            await asyncio.wait_for(second.wait(), 5)
        if url == urls[1]:
            second.set()
        downloads.append((url, start, datetime.now(UTC).replace(tzinfo=None)))
        content = contents[url].encode()
        return DownloadedMedia(
            content=content,
            content_hash="fixture",
            content_type="text/plain",
            byte_size=len(content),
        )

    monkeypatch.setattr(MediaResolver, "_download_with_redirects", download)
    async with ManageScene(
        database,
        tmp_path,
        extra=EXTERNAL + LOOKUP,
        overrides={**options(tmp_path), "runtime_work_enabled": True},
    ) as scene:
        if scenario == "bridge":
            await scene.admin("model search profile main lookup bridge")
        else:
            await scene.admin("model search profile main auto external deepseek")
            if scenario != "direct":
                replies.append({"results": [{"url": url, "snippet": "excerpt"} for url in urls]})
        await scene.admin("model edit main read_backend direct")
        before = len(scene.bot.calls)
        results = {}

        def respond(body):
            if scenario == "direct":
                return tool_calls(("send", {"text": "direct", "end_turn": True}), prefix="send")
            for item in body["messages"]:
                if item["role"] == "tool":
                    results[item["tool_call_id"]] = json.loads(item["content"])
            assert "answer-0" not in results
            if not results:
                search = ("web_search", {"query": QUERY})
                if scenario == "bridge":
                    return tool_calls(search, search, prefix="search")
                return tool_calls(search, prefix="search")
            sources = results["search-0"]["sources"]
            if scenario == "bridge":
                assert sources == results["search-1"]["sources"]
            selected = sources[0]["url"]
            read = ("read_webpage", {"url": selected})
            if scenario in {"search", "bridge"}:
                answer = sources[0]["snippet" if scenario == "search" else "title"]
            elif "read-0" not in results:
                if paired:
                    another = ("read_webpage", {"url": sources[1]["url"]})
                    return tool_calls(read, another, prefix="read")
                return tool_calls(read, prefix="read")
            elif scenario == "large":
                if not pieces:
                    result = results["read-0"]
                    pieces.append(result["preview"]["value"]["relevant_content"])
                    more = next(
                        i for i in result["read_more"] if i["path"][-1] == "relevant_content"
                    )
                else:
                    page = results[f"page{len(pieces)}-0"]
                    pieces.append(page["value"])
                    more = dict(
                        handle=page["handle"], path=page["path"], cursor=page.get("next_cursor")
                    )
                if more["cursor"]:
                    assert int(more["cursor"]) == sum(map(len, pieces))
                    return tool_calls(("read_result", more), prefix=f"page{len(pieces)}")
                assert "".join(pieces) == contents[URL]
                answer = pieces[-1][-4:]
            else:
                first = results["read-0"]["sources"][0]
                if scenario == "dependent" and "next-0" not in results:
                    _, second_url = first["relevant_content"].split()
                    return tool_calls(("read_webpage", {"url": second_url}), prefix="next")
                other = results["read-1" if paired else "next-0"]["sources"][0]
                answer = first["relevant_content"].split()[0] + " " + other["relevant_content"]
                selected += " " + other["url"]
            return tool_calls(
                ("send", {"text": f"report\n{answer}\n{selected}"}),
                ("manage_task", {"action": "finish", "result": answer}),
                prefix="answer",
            )

        scene.models["main-model"] = respond
        await scene.say(QUERY)
        expected = {
            "direct": ["direct"],
            "search": ["report", "excerpt", URL],
            "bridge": ["report", "original evidence", URL],
            "large": ["report", "tail", URL],
        }.get(scenario, ["report", "primary secondary", " ".join(urls)])
        assert [
            "".join(seg["data"]["text"] for seg in params["message"] if seg["type"] == "text")
            for action, params in scene.bot.calls[before:]
            if action in {"send_msg", "send_private_msg"}
        ] == expected
        assert [url for url, *_ in downloads] == {
            "large": [URL],
            "parallel": urls[::-1],
            "dependent": urls,
        }.get(scenario, [])
        assert len(calls) == (scenario != "direct") and not replies
        await timeline(scene, scenario, expected, downloads)
