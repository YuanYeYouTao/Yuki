"""Reproduce the six independent public queries. May incur provider charges.

Run explicitly with public benchmark credentials (not production user messages).
Do not commit the raw replies. An exact path match is stricter than useful
evidence. A bridge's visible source order is not an upstream rank.
"""

import argparse
import asyncio
import json
import os
import statistics
import time
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from yuki.web.bridge_state import BridgeState
from yuki.web.deepseek import DeepSeekWebSearchProvider
from yuki.web.models import WebSearchRequest
from yuki.web.page_extractor import DirectPageExtractor
from yuki.web.tavily import TavilyWebSearchProvider

samples = [
    (
        "release",
        "site:github.com/python/cpython release v3.14.0",
        "https://github.com/python/cpython/releases/tag/v3.14.0",
        "3.14.0",
    ),
    (
        "docs",
        "Python asyncio TaskGroup added in which version",
        "https://docs.python.org/3/library/asyncio-task.html",
        "TaskGroup",
    ),
    (
        "paper",
        "site:arxiv.org Attention Is All You Need Vaswani 1706.03762",
        "https://arxiv.org/abs/1706.03762",
        "Vaswani",
    ),
    (
        "community",
        "site:stackoverflow.com git undo most recent local commits 927358",
        "https://stackoverflow.com/questions/927358/how-do-i-undo-the-most-recent-local-commits-in-git",
        "git reset",
    ),
    (
        "zh",
        "Python 文档 asyncio 任务组 TaskGroup 在哪个版本加入",
        "https://docs.python.org/zh-cn/3/library/asyncio-task.html",
        "TaskGroup",
    ),
    (
        "recent",
        "site:sqlite.org SQLite latest release history 2026",
        "https://www.sqlite.org/changes.html",
        "2026",
    ),
]


def original(source, expected):
    item, target = urlsplit(source), urlsplit(expected)
    return item.hostname == target.hostname and item.path.rstrip("/") == target.path.rstrip("/")


def summarize(path):
    groups = {}
    for line in path.read_text().splitlines():
        item = json.loads(line)
        key = item["provider"] + "/" + item["kind"]
        group = groups.setdefault(key, [])
        urls = item.get("urls", [])
        group.append(
            {
                "case": item["case"],
                "seconds": item["elapsed"],
                "error": item.get("error"),
                "returned": len(urls) if item["kind"] == "search" else item.get("chars"),
                "first_exact_in_five": next(
                    (i for i, u in enumerate(urls[:5], 1) if original(u, item["url"])), None
                ),
                "anchor": item.get("anchor"),
            }
        )
    report = {}
    for name, rows in groups.items():
        times = sorted(r["seconds"] for r in rows)
        report[name] = dict(
            n=len(rows),
            median=round(statistics.median(times), 4),
            p95=times[(95 * len(times) - 1) // 100],
            rows=rows,
        )
    return report


async def compare(path, directory, options):
    state = BridgeState(directory / "pages.sqlite")
    providers = {}
    if "direct" in options:
        providers["direct"] = DirectPageExtractor(state=state, timeout_seconds=25)
    if "deepseek" in options:
        providers["deepseek"] = DeepSeekWebSearchProvider(
            api_key=os.environ["DEEPSEEK_SEARCH_API_KEY"], timeout_seconds=30, max_retries=0
        )
    if "tavily" in options:
        providers["tavily"] = TavilyWebSearchProvider(
            api_key=os.environ["TAVILY_API_KEY"], timeout_seconds=30, max_retries=0
        )
    if "bridge" in options:
        from yuki.config import Settings
        from yuki.model_runtime.models import ModelTask
        from yuki.model_runtime.pool import create_model_provider
        from yuki.model_runtime.profiles import (
            load_model_profile_catalog,
            model_profile_environment,
        )
        from yuki.web.native_bridge import NativeSearchBridge
        from yuki.web.search_config import effective_search_profile

        settings = Settings()
        catalog = load_model_profile_catalog(
            settings.model_profiles_file,
            environment=model_profile_environment(settings),
            web_mode=settings.web.mode,
            search_backend=settings.web.web_search_backend,
        )
        head = catalog.profiles[catalog.routes[ModelTask.CHAT_AGENT].profile_id]
        route = effective_search_profile(
            catalog, catalog.search_backend or settings.web.web_search_backend, head
        )
        credential = os.environ[route.api_key_env]
        providers["bridge"] = NativeSearchBridge(
            profile=route,
            credential=credential,
            provider=lambda: create_model_provider(
                route.model_copy(update={"max_retries": 0}), credential
            ),
            state=state,
            extractor=DirectPageExtractor(state=state, timeout_seconds=25),
        )
    log = path.open("x", encoding="utf-8")

    async def sample(provider, kind):
        api = providers[provider]
        for case, q, url, anchor in samples:
            start = time.perf_counter()
            info = {"provider": provider, "kind": kind, "case": case, "url": url, "query": q}
            try:
                if kind == "search":
                    result = await api.search(WebSearchRequest(query=q, max_results=5))
                    info["urls"] = [u.url for u in result.sources]
                    info["result"] = asdict(result)

                else:
                    src = await api.extract(url, q)
                    info.update(
                        anchor=anchor.casefold() in src.relevant_content.casefold(),
                        chars=len(src.relevant_content),
                        content=src.relevant_content,
                    )
            except Exception as e:
                info["error"] = getattr(e, "code", type(e).__name__)
            info["elapsed"] = round(time.perf_counter() - start, 3)
            log.write(json.dumps(info, default=str, ensure_ascii=False) + "\n")
            log.flush()
            if info.get("error") in (
                "authentication_failed",
                "LLMAuthenticationError",
                "rate_limited",
            ):
                break

    try:
        await asyncio.gather(
            *(sample(name, "search" if name != "direct" else "read") for name in providers)
        )
        await asyncio.gather(
            *(sample(name, "read") for name in providers if name in ("deepseek", "tavily"))
        )
    finally:
        log.close()
        for p in providers.values():
            await p.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("path", type=Path)
    parser.add_argument("--live", choices=["direct", "tavily", "deepseek", "bridge"], nargs="+")
    args = parser.parse_args()
    if args.live:
        with TemporaryDirectory() as tmp:
            asyncio.run(compare(args.path, Path(tmp), args.live))
    print(json.dumps(summarize(args.path), indent=2))
