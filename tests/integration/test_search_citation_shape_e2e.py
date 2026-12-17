"""What the model sees from web_search citations and read_webpage (#878).

Failure cases, written before the change:

* S1 a citation without a title shows its URL twice (title and url);
* S2 a provider excerpt is shown as both snippet and relevant_content, so the
  model cannot tell an upstream excerpt from page text it never received;
* S3 a citation with neither excerpt nor body does not read as a bare link that
  may be an upstream redirect, and read_webpage is not the way to its body;
* S4 a date constraint the upstream cannot prove marks the whole search as a
  partial failure, mixing "a search step failed" with "dates are unverified";
* S5 no usable citation does not say whether the upstream searched at all;
  an upstream timeout or 5xx reads as a generic failure;
* S6 read_webpage duplicates the body as snippet and relevant_content;
* S7 a real partial failure (an unfinished native search step) is no longer
  reported, or a confirmed source is dropped (kept in
  ``tests/unit/test_native_search_bridge.py``).

The tool runs through AgentToolService.execute with the real NativeSearchBridge,
the real Gemini adapter on its wire format (httpx.MockTransport) and, for
read_webpage, the real DirectPageExtractor over loopback TLS. Artifact:
``test-results/search-citation-shape-e2e.json`` with the model-visible JSON and
its size per case.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
from tests.integration.test_web_page_fake_ip_e2e import network as network
from tests.support.service_dependencies import tool_dependencies

from yuki.domain.conversations import ScopeType
from yuki.domain.messages import InboundMessage, SenderIdentity
from yuki.llm.gemini import GeminiProvider
from yuki.memory.repository import MemoryFactRepository
from yuki.memory.service import MemoryFactService
from yuki.model_runtime.models import ModelProfile, ModelProtocol
from yuki.persistence.repositories import EventLedgerRepository
from yuki.services.agent_tools import AgentToolService, ToolRuntime
from yuki.web.bridge_state import BridgeState
from yuki.web.native_bridge import NativeSearchBridge
from yuki.web.page_extractor import DirectPageExtractor

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "search-citation-shape-e2e.json"
REDIRECT = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/AbC123"


def grounded(*chunks: dict[str, Any], queries: tuple[str, ...] = ("q",)) -> dict[str, Any]:
    metadata: dict[str, Any] = {"groundingChunks": [{"web": chunk} for chunk in chunks]}
    if queries:
        metadata["webSearchQueries"] = list(queries)
    return {
        "responseId": "search-response",
        "candidates": [
            {
                "content": {"role": "model", "parts": [{"text": "Upstream synthesis."}]},
                "finishReason": "STOP",
                "groundingMetadata": metadata,
            }
        ],
        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
    }


# (case, tool arguments, Gemini wire answer: JSON body or HTTP status / exception)
SEARCHES: list[tuple[str, dict[str, Any], Any]] = [
    (
        "titled_and_untitled",
        {"query": "release notes"},
        grounded(
            {"uri": "https://origin.example/article", "title": "origin.example"},
            {"uri": "https://docs.example/changes"},
        ),
    ),
    ("redirect_citation", {"query": "news"}, grounded({"uri": REDIRECT, "title": "news.example"})),
    (
        "duplicate_citation",
        {"query": "dup"},
        grounded(
            {"uri": "https://origin.example/article"},
            {"uri": "https://origin.example/article", "title": "origin.example"},
        ),
    ),
    (
        "date_constraint",
        {"query": "recent", "recency": "week"},
        grounded({"uri": "https://origin.example/article", "title": "origin.example"}),
    ),
    ("searched_without_citations", {"query": "nothing"}, grounded()),
    ("did_not_search", {"query": "plain"}, grounded(queries=())),
    ("upstream_5xx", {"query": "busy"}, 503),
    ("upstream_timeout", {"query": "slow"}, httpx.ReadTimeout("synthetic")),
]


def profile() -> ModelProfile:
    return ModelProfile(
        id="native-search",
        provider="gemini",
        protocol=ModelProtocol.GEMINI,
        model="search-model",
        base_url="https://wire.invalid/",
        timeout_seconds=5,
        max_retries=0,
        default_temperature=0.2,
        default_max_output_tokens=1024,
        thinking_enabled=False,
        reasoning_effort=None,
    )


def tools_for(database, bridge: NativeSearchBridge):
    from tests.conftest import make_settings

    settings = make_settings(database.url, web_mode="native")
    service = AgentToolService(
        settings=settings,
        ledger=EventLedgerRepository(database),
        memories=MemoryFactService(MemoryFactRepository(database)),
        web_provider=bridge,
        **tool_dependencies(database, settings),
    )
    runtime = ToolRuntime(
        inbound=InboundMessage(
            "search-shape-trigger",
            "search-shape-trigger",
            "message:private:normal",
            ScopeType.PRIVATE,
            SenderIdentity("10001"),
            "find it",
            bot_user_id="80001",
        ),
        execution_id="search-shape-execution",
        conversation_id="search-shape-conversation",
    )

    async def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = await service.execute(name, json.dumps(arguments, ensure_ascii=False), runtime)
        visible = (
            result.data
            if result.error_code is None
            else {"error": result.error_code, "detail": result.public_message}
        )
        return {"visible": visible, "chars": len(json.dumps(visible, ensure_ascii=False))}

    return call


def write_artifact(cases: list[dict[str, Any]]) -> None:
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    ARTIFACT.write_text(
        json.dumps(
            {"issue": 878, "source_revision": revision, "cases": cases},
            ensure_ascii=False,
            indent=1,
        )
        + "\n",
        encoding="utf-8",
    )


async def test_citations_say_what_they_are_and_reads_carry_one_body(database, network, tmp_path):
    answers: list[Any] = []

    def wire(request: httpx.Request) -> httpx.Response:
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, int):
            return httpx.Response(answer, json={"error": {"message": "busy"}})
        return httpx.Response(200, json=answer)

    cases: list[dict[str, Any]] = []
    async with httpx.AsyncClient(
        base_url="https://wire.invalid/", transport=httpx.MockTransport(wire)
    ) as client:
        bridge = NativeSearchBridge(
            profile=profile(),
            credential="synthetic",
            provider=GeminiProvider(
                base_url="https://wire.invalid/",
                api_key="synthetic",
                timeout_seconds=5,
                max_retries=0,
                client=client,
            ),
            state=BridgeState(tmp_path / "search.sqlite3"),
            extractor=DirectPageExtractor(
                state=BridgeState(tmp_path / "pages.sqlite3"), timeout_seconds=5
            ),
        )
        call = tools_for(database, bridge)
        try:
            for case, arguments, answer in SEARCHES:
                answers.append(answer)
                cases.append({"case": case, **await call("web_search", arguments)})
            page = await call("read_webpage", {"url": "https://origin.example/article"})
            cases.append({"case": "read_webpage", **page})
        finally:
            await bridge.close()
            write_artifact(cases)

    by = {item["case"]: item["visible"] for item in cases}
    titled, untitled = by["titled_and_untitled"]["sources"]
    # S1: no URL repeated as title; S2/S3: a citation without excerpt is a bare link.
    assert titled["title"] == "origin.example" and "title" not in untitled
    assert set(untitled) == {"source_id", "url"}
    assert "relevant_content" not in titled and "snippet" not in titled
    (redirect,) = by["redirect_citation"]["sources"]
    assert redirect == {
        "source_id": redirect["source_id"],
        "title": "news.example",
        "url": REDIRECT,
    }
    (merged,) = by["duplicate_citation"]["sources"]
    assert merged["title"] == "origin.example"
    # S4: date constraints are unverified, not a partial failure.
    assert by["date_constraint"]["date_filter_unverified"] is True
    assert "partial_failure" not in by["date_constraint"]
    assert "date_filter_unverified" not in by["titled_and_untitled"]
    # S5: whether the upstream searched, and an unavailable upstream.
    assert by["searched_without_citations"]["error"] == "no_search_evidence"
    assert "执行了搜索" in by["searched_without_citations"]["detail"]
    assert by["did_not_search"]["error"] == "no_search_evidence"
    assert "没有执行搜索" in by["did_not_search"]["detail"]
    assert by["upstream_5xx"]["error"] == "search_upstream_unavailable"
    assert by["upstream_timeout"]["error"] == "search_upstream_unavailable"
    # S6: the page body once, the page title separately.
    (read,) = by["read_webpage"]["sources"]
    assert read["title"] == "Real Title" and "snippet" not in read
    assert read["relevant_content"] == "Real Title\nOriginal article"
