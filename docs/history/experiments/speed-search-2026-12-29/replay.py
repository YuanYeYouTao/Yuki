"""Repeat public fixture inputs through Main. No live search, LLM or platform account."""

import asyncio
import json
import os
import runpy
import statistics
import time
from pathlib import Path

import pytest
from tests.integration.test_external_search_e2e import (
    SEARCH,
)
from tests.integration.test_external_search_e2e import (
    upstream as upstream,
)
from tests.integration.test_read_backend_e2e import EXTERNAL, evidence, options
from tests.support.manage_scene import ManageScene, tool_calls
from tests.support.one_api_vendor import chat_answer

previous = Path(__file__).resolve().parent.parent / "phase3-replay-2026-12-29"
sampling = runpy.run_path(str(previous / "web.py"))
samples = sampling["samples"]


def test_originals():
    """Recompute the old anonymized table, and separately check queries, URL lists and bodies."""
    summary = json.loads((previous / "public-summary.json").read_text())
    rows = {}
    for key, series in summary.items():
        cases = series["rows"]
        assert [c["case"] for c in cases] == [s[0] for s in samples]
        seconds = [c["seconds"] for c in cases]
        assert statistics.median(seconds) == pytest.approx(series["median"])
        rows[key] = {
            "median": series["median"],
            "p95": series["p95"],
            "matched": sum(bool(c["anchor"] or c["first_exact_in_five"]) for c in cases),
            "errors": sum(bool(c["error"]) for c in cases),
        }
    original = os.environ.get("YUKI_PUBLIC_SEARCH_DATA")
    if original:
        path = Path(original)
        assert sampling["summarize"](path) == summary
        expected = {case: (query, url, anchor) for case, query, url, anchor in samples}
        for line in path.read_text().splitlines():
            item = json.loads(line)
            query, url, anchor = expected[item["case"]]
            assert (item["query"], item["url"]) == (query, url)
            if item.get("error"):
                continue
            if item["kind"] == "search":
                assert item["urls"] == [s["url"] for s in item["result"]["sources"]]
            else:
                assert len(item["content"]) == item["chars"]
                assert (anchor.casefold() in item["content"].casefold()) == item["anchor"]
    evidence("historical", {"verified_original": bool(original), "summary": rows})


def union(times):
    end = total = 0
    for start, stop in sorted(times):
        total += max(0, stop - max(start, end))
        end = max(end, stop)
    return total


@pytest.mark.parametrize(
    ("kind", "width"), [("single", 2), ("dependent", 2), ("pair", 1), ("pair", 2)]
)
async def test_main_through_delivery(database, tmp_path, upstream, monkeypatch, kind, width):
    sent, replies = upstream
    rows = []
    scenario = f"{kind}-{width}"
    overrides = {**options(tmp_path), "tooling_max_parallel_calls": width}
    async with ManageScene(database, tmp_path, extra=EXTERNAL, overrides=overrides) as scene:
        await scene.admin("model search profile main auto external deepseek")
        await scene.admin("model edit main read_backend tavily")
        original = scene.bot.call_api
        confirmed = []

        async def receive(action, **params):
            receipt = await original(action, **params)
            if action in {"send_private_msg", "send_msg"}:
                confirmed.append((time.perf_counter(), receipt["message_id"], params["message"]))
            return receipt

        monkeypatch.setattr(scene.bot, "call_api", receive)

        async def run(index):
            case, query, url, anchor = samples[index]
            neighbor, other, other_url, _ = samples[(index + 1) % len(samples)]
            queries = {query: (case, url), other: (neighbor, other_url)}
            first = len(sent)
            timeline, model, results = [], [], {}
            confirmed.clear()
            start = time.perf_counter()

            async def synthetic(call):
                _, path, payload = call
                at = time.perf_counter() - start
                await asyncio.sleep(0.060)
                timeline.append((path, at, time.perf_counter() - start))
                if path == SEARCH:
                    label, source = queries[payload["query"]]
                    return {"results": [{"url": source, "snippet": f"fixture-{label}"}]}
                assert path == "/extract" and payload["urls"] == [url]
                return {"results": [{"url": url, "raw_content": f"fixture-body-{anchor}"}]}

            def determine(body):
                model.append(time.perf_counter() - start)
                for message in body["messages"]:
                    if message["role"] == "tool" and message["tool_call_id"].startswith(case + "-"):
                        results[message["tool_call_id"]] = json.loads(message["content"])
                if not results:
                    batch = [("web_search", {"query": query})]
                    if kind == "pair":
                        batch.append(("web_search", {"query": other}))
                    return tool_calls(*batch, prefix=case + "-search")
                if case + "-send-0" in results:
                    return chat_answer("完成")
                hit = results[case + "-search-0"]["sources"][0]
                selected = hit["snippet"]
                if kind == "dependent":
                    if case + "-read-0" not in results:
                        return tool_calls(
                            ("read_webpage", {"url": hit["url"]}), prefix=case + "-read"
                        )
                    selected = results[case + "-read-0"]["sources"][0]["relevant_content"]
                elif kind == "pair":
                    selected += " " + results[case + "-search-1"]["sources"][0]["snippet"]
                return tool_calls(("send", {"text": selected}), prefix=case + "-send")

            scene.models["main-model"] = determine
            replies.extend([synthetic] * (1 if kind == "single" else 2))
            await scene.say(query)
            assert len(confirmed) == 1
            at, platform_id, parts = confirmed[0]
            delivered = "".join(part["data"]["text"] for part in parts if part["type"] == "text")
            expected = f"fixture-body-{anchor}" if kind == "dependent" else f"fixture-{case}"
            if kind == "pair":
                expected += f" fixture-{neighbor}"
            assert delivered == expected and not replies
            receipt = results[case + "-send-0"]
            assert receipt["status"] == "succeeded" and receipt["event_id"]
            if kind == "dependent":
                assert [p for p, _, _ in timeline] == [SEARCH, "/extract"]
                assert timeline[0][2] < model[1] < timeline[1][1]
            assert len(sent) - first == len(timeline)
            assert len(model) == (4 if kind == "dependent" else 3)
            spans = [(a, b) for _, a, b in timeline]
            work = sum(b - a for a, b in spans)
            active = union(spans)
            if kind == "pair":
                assert (max(a for a, _ in spans) < min(b for _, b in spans)) == (width == 2)
            rows.append(
                {
                    "case": case,
                    "calls": timeline,
                    "model_requests": model,
                    "sum": work,
                    "union": active,
                    "first_confirmation": at - start,
                    "event": receipt["event_id"],
                    "operation": receipt["operation_id"],
                    "platform": platform_id,
                    "delivered": delivered,
                }
            )

        for i in range(len(samples)):
            await run(i)
        medians = {
            name: statistics.median(row[name] for row in rows)
            for name in ["sum", "union", "first_confirmation"]
        }
        evidence(f"replay-{scenario}", {"medians": medians, "rows": rows})
