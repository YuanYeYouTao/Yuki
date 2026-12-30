"""Replay synthetic page boundaries and archive costs. No service or network."""

import asyncio
import hashlib
import json
import statistics
import tempfile
import time
import tracemalloc
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

from yuki.capabilities.results import ToolExecutionResult, ToolResultBudgeter
from yuki.tool_results.access import ArtifactAccess
from yuki.tool_results.artifacts import _string_page
from yuki.tool_results.json_length import json_string_prefix
from yuki.web.bridge_state import BridgeState
from yuki.web.models import WebSearchResponse, WebSearchSource


def size(value):
    return len(json.dumps(value, ensure_ascii=False))


def boundaries():
    """Enumerate every original-character position. Do not use production length helpers."""
    mixed = 'a\n\r\t\b\f\x00\x1f\\"!汉e\u0301𠮷🎈' + "".join(chr(i) for i in range(32))
    digest = hashlib.sha256()
    cases = 0
    for text in ("", mixed, mixed[::-1], "00000000"):
        costs = [size(text[:i]) - 2 for i in range(len(text) + 1)]
        for available in range(-2, costs[-1] + 2):
            exact = max((i for i, n in enumerate(costs) if n <= available), default=0)
            assert json_string_prefix(text, available) == exact
            cases += 1
        for offset in (0, 8, 98, 998, 99998, 999998):
            for extra in (-1, 0, 2):
                if extra < 0 and text:
                    continue
                total = offset + len(text) + extra
                for mode in ("text", "json"):
                    base = {"handle": "fixture", "mode": mode}
                    candidates = []
                    for i in range(len(text) + 1):
                        end = offset + i
                        page = dict(
                            base,
                            offset=offset,
                            total_characters=total,
                            next_offset=end if end < total else None,
                        )
                        if mode == "text":
                            page.update(content=text[:i], query_matched=True)
                        else:
                            page.update(
                                value=text[:i], offset_unit="characters", truncated=end < total
                            )
                        candidates.append((size(page), page))
                    for budget in range(candidates[0][0] - 2, candidates[-1][0] + 2):
                        result = _string_page(
                            text,
                            total=total,
                            offset=offset,
                            base=base,
                            max_characters=budget,
                            query_matched=True,
                        )
                        fitting = [
                            page
                            for i, (n, page) in enumerate(candidates)
                            if n <= budget and (i or offset >= total)
                        ]
                        if fitting:
                            assert result == fitting[-1], (result, fitting[-1])
                        else:
                            assert result.get("error_code") == "artifact_budget_too_small"
                        digest.update(json.dumps(result, sort_keys=True).encode())
                        cases += 1
    return {"cases": cases, "page_sha256": digest.hexdigest()}


def measure(action):
    samples = []
    for _ in range(15):
        start = time.perf_counter()
        action()
        samples.append((time.perf_counter() - start) * 1e3)
    tracemalloc.start()
    try:
        action()
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    return {"median_ms": statistics.median(samples), "peak_bytes": peak}


def cache_and_pages(path):
    state = BridgeState(path)
    source = WebSearchSource("item", "", "https://source.example/", "source.example", "", "")
    value = WebSearchResponse("search", (source,), None, 0, provider="direct_http")
    big = replace(value, sources=(replace(source, relevant_content="文" * 600000),))
    limit = 32768 - len(json.dumps(asdict(value), ensure_ascii=False).encode())
    fits = replace(value, sources=(replace(source, relevant_content="a" * limit),))
    over = replace(value, sources=(replace(source, relevant_content="a" * (limit - 1) + "文"),))
    state.access("item", fits)
    assert state.access("item") == fits
    state.access("item", over)
    state.access("item", big)
    assert state.access("item") == fits
    with patch("json.dumps", wraps=json.dumps) as encode:
        state.access("big", big)
        writes = encode.call_count
    costs = {"oversized_cache": measure(lambda: state.access("big", big)), "cache_encodes": writes}
    for kind, pattern in {"plain": "文", "mixed": '汉😀\n\x00\\"'}.items():
        text = pattern * 1000000
        for budget in (512, 64000):
            costs[f"{kind}_{budget}_preview"] = measure(
                lambda text=text, budget=budget: json_string_prefix(text, budget)
            )
            costs[f"{kind}_{budget}_page"] = measure(
                lambda text=text, budget=budget: _string_page(
                    text[:budget],
                    total=len(text),
                    offset=0,
                    base={"mode": "text", "handle": "fixture"},
                    max_characters=budget,
                )
            )
    return costs


async def projection():
    payload = {"sources": [{"snippet": "汉" * 1500}]}
    item = ToolExecutionResult(ok=True, data=payload, tool_name="web_search")
    writer = AsyncMock()
    counts = []
    for error in (None, OSError(), ValueError("tool_artifact_capacity")):
        writer.write_artifact.side_effect = error
        writer.write_artifact.return_value = "fixture"
        for budget in (size(payload), size(payload) + 100):
            renderer = ToolResultBudgeter(
                artifacts=writer,
                artifact_access=ArtifactAccess("conversation", 1, "person"),
                max_characters=budget,
            )
            with patch("json.dumps", wraps=json.dumps) as encode:
                result = await renderer.render(item)
                counts.append(encode.call_count)
            assert json.loads(writer.write_artifact.call_args.kwargs["content"]) == payload
            rendered = json.loads(result.text)
            if error is None:
                assert rendered == payload and result.artifact_id == "fixture"
            else:
                assert result.artifact_id is None and "read_more" not in rendered
                assert result.truncated == (budget == size(payload))
                assert rendered["artifact_error"] == (
                    "artifact_unavailable"
                    if isinstance(error, OSError)
                    else "tool_artifact_capacity"
                )
    return counts


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        result = {
            **boundaries(),
            **cache_and_pages(Path(tmp) / "bridge.db"),
            "project_encodes": asyncio.run(projection()),
        }
        print(json.dumps(result, indent=2))
