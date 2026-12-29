"""Real management, runtime selection, web tools and HTTP serialization.

Preimplementation failures S01–S10 (also exercise search_connection_mode, search_configuration,
management_provider, web_page_proxy, tool_surface_prep2 and search_citation_shape):
* Explicit external becomes a generated model; old task, plugin, SDK or in-flight turn
  inherits the new destination; missing credentials, disabled mode and bad input dispatch.
* A bare key or unrelated destination selects a provider. One slot clobbers another,
  leaks through a receipt, or a saved replacement silently changes the running client.
* Bad/empty/mixed evidence, duplicates, missing titles/dates or untrusted summaries
  fabricate a citation or a body. Search fans out into reads, Fetch leaks a question.
* Lost date offset, ineffective news/date restrictions, wrong count, invented redirect,
  rejected local addresses, partial-success Extract and empty Fetch misreport success.
* 401, 403, 404, 429, server failure, cancellation or ambiguous timeout changes route
  or buys another request. Simultaneous requests lose pairing or block one another.
* Admin saves discard an alias, expose secrets or change the loaded route before restart.
  Electron separately exercises switching and independent key inputs on real save.
S11/S12 live evaluation is separate. No real network credentials or external calls here.
"""

import asyncio
import json
import tomllib
from datetime import date
from pathlib import Path

import httpx
import pytest
from tests.integration.test_management_provider_e2e import apply
from tests.integration.test_search_connection_mode import admin, command, search_admin  # noqa: F401
from tests.support.manage_scene import ManageScene

from yuki.model_runtime.models import ModelTask
from yuki.model_runtime.secrets import read_model_secrets
from yuki.web.base import WebSearchError
from yuki.web.models import WebSearchRequest
from yuki.web.route_context import web_model_task

URL = "https://example.org/paper"
SEARCH = "/v1/tools/search"
FETCH = "/v1/tools/fetch"
QUERY = "公开 release site:example.org"
REQUEST = WebSearchRequest(QUERY, max_results=7)
SETTINGS = '[search]\nmode="native"\ntavily_api_key_env="TEST_TAVILY"\n'
KEY = "synthetic-only-search"
TAVILY = "synthetic-old-key"
RESULTS = [
    {
        "url": URL + "#section",
        "snippet": "excerpt",
        "summary": "summary",
        "rerank_score": 2,
        "date": "2026-12-10T23:02:12+08:00",
    },
    {"url": URL, "snippet": "duplicate"},
    {"url": "file:///tmp/invalid"},
    {"url": URL + "/next", "title": "next", "summary": "second"},
]


def artifact(name, value):
    folder = Path("test-results/phase3/search")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.json").write_text(json.dumps(value, ensure_ascii=False, indent=2))


@pytest.fixture
def upstream(monkeypatch):
    sent = []
    replies = []
    original = httpx.AsyncClient.send

    async def record(client, request, **options):
        if request.url.host == "127.0.0.1":
            return await original(client, request, **options)
        host = request.url.host
        expected = {"api.deepseek.com": KEY, "api.tavily.com": TAVILY}[host]
        assert request.headers["authorization"] == f"Bearer {expected}"
        sent.append((host, request.url.path, json.loads(request.content)))
        response = replies.pop(0)
        if isinstance(response, BaseException):
            raise response
        if callable(response):
            response = await response(sent[-1])
        if isinstance(response, int):
            return httpx.Response(response, json={"error": KEY}, headers={"Retry-After": "0"})
        return httpx.Response(200, json=response)

    monkeypatch.setattr(httpx.AsyncClient, "send", record)
    monkeypatch.setenv("TEST_TAVILY", TAVILY)
    monkeypatch.setenv("TEST_SEARCH", KEY)
    return sent, replies


async def test_authorize_separate_slot_reload_select_and_restore(database, tmp_path, upstream):
    sent, replies = upstream
    async with ManageScene(database, tmp_path, names=("main", "plugin"), extra=SETTINGS) as scene:
        await scene.admin("model route plugin_agent_session plugin")
        original = tomllib.loads(scene.profiles.read_text())
        change = apply(connections={"search.deepseek": {"key": {"line": 2}}})
        (denied,) = await scene.say(f"给 Tavily\n{KEY}", [change])
        assert not denied.get("success") and original == tomllib.loads(scene.profiles.read_text())
        (saved,) = await scene.say(f"给 DeepSeek 独立搜索\n{KEY}", [change])
        assert saved.get("success"), saved
        assert KEY not in str(saved)
        doc = tomllib.loads(scene.profiles.read_text())
        assert doc["search"]["tavily_api_key_env"] == "TEST_TAVILY"
        alias = doc["search"]["deepseek_api_key_env"]
        assert read_model_secrets(scene.profiles)[1][alias] == KEY
        await scene.close()
        await scene.start()
        (selected,) = await scene.say(
            "只切主聊的联网搜索", ["model search profile main auto external deepseek"]
        )
        assert selected.get("success"), selected
        doc = tomllib.loads(scene.profiles.read_text())
        assert doc["routes"] == original["routes"]
        assert doc["profiles"]["main"]["search_backend"] == "deepseek"
        assert doc["profiles"]["plugin"] == original["profiles"]["plugin"]
        provider = scene.app.web_provider
        for task in (None, ModelTask.PLUGIN_AGENT_SESSION):
            with web_model_task(task), pytest.raises(WebSearchError):
                await provider.search(REQUEST)
        assert not sent
        replies.extend(
            [{"results": RESULTS}, {"title": "historical", "content": "# independently read"}]
        )
        found, read = await scene.say(
            "查一条并读一个独立页面",
            [
                (
                    "web_search",
                    {
                        "query": QUERY,
                        "since": "2026-12-09T16:00:00Z",
                        "until": "2026-12-10T16:00:00Z",
                    },
                ),
                ("read_webpage", {"url": URL + "/other", "query": "private question"}),
            ],
        )
        assert (
            "excerpt" in str(found)
            and "second" in str(found)
            and "date_filter_unverified" in str(found)
        )
        assert "independently read" in str(read)
        assert len(sent) == 2
        search, fetch = sorted(sent, key=lambda item: item[1], reverse=True)
        assert search[1] == SEARCH and QUERY in search[2]["query"]
        assert fetch[1:] == (FETCH, {"url": URL + "/other"})
        assert KEY not in str((found, read))
        await scene.admin("model search profile main auto")
        restored = tomllib.loads(scene.profiles.read_text())
        assert restored["profiles"] == original["profiles"]
        artifact("management", {"requests": sent, "search": found, "read": read, "restored": True})


@pytest.fixture
async def service(database, tmp_path, upstream):
    extra = SETTINGS + 'deepseek_api_key_env="TEST_SEARCH"\n'
    async with ManageScene(
        database,
        tmp_path,
        extra=extra,
        overrides={"web_search_backend": "deepseek", "web_max_retries": 1},
    ) as scene:
        yield scene.app.web_provider


async def test_actual_payload_evidence_and_explicit_read(service, upstream):
    sent, replies = upstream
    replies.append({"results": RESULTS})
    response = await service.search(REQUEST)
    assert sent == [
        ("api.deepseek.com", SEARCH, {"query": QUERY, "count": 7, "need_content": False})
    ]
    assert response.provider == "deepseek" and response.partial_failure
    first, second = response.sources
    assert first.url == URL and first.provider == second.provider == "deepseek"
    assert first.published_at.isoformat() == RESULTS[0]["date"] and first.provider_score == 2
    assert (
        "excerpt" in first.snippet and "summary" in first.snippet and first.relevant_content == ""
    )
    assert not second.published_at and second.snippet == "second"
    with pytest.raises(WebSearchError):
        await service.extract("http://127.0.0.1/", "unshared")
    with pytest.raises(WebSearchError, match="新闻"):
        await service.search(WebSearchRequest(QUERY, topic="news"))
    assert len(sent) == 1
    replies.extend(
        [{"results": RESULTS}, {"results": RESULTS}, {"title": "body", "content": "# markdown"}]
    )
    day = date(2026, 12, 10)
    for request in (
        WebSearchRequest(QUERY, start_date=day, end_date=day),
        WebSearchRequest(QUERY, time_range="week"),
    ):
        assert (await service.search(request)).date_filter_unverified
        assert "after:" in sent[-1][2]["query"]
    assert "before:" in sent[1][2]["query"]
    page = await service.extract(URL + "/new", "unshared")
    assert sent[-1][1:] == (FETCH, {"url": URL + "/new"})
    assert (
        page.provider == "deepseek"
        and page.title == "body"
        and page.relevant_content == "# markdown"
    )
    artifact("actual-payloads", sent)


async def test_no_retry_or_fallback_on_uncertain_results(service, upstream):
    sent, replies = upstream
    for reply, code in [
        ({"results": []}, "empty_results"),
        ({"results": "bad"}, "invalid_response"),
        ({"results": [{"url": "file:///bad"}]}, "no_sources"),
        (401, "authentication_failed"),
        (403, "authentication_failed"),
        (503, "provider_unavailable"),
        (httpx.ReadTimeout("unknown"), "timeout"),
    ]:
        replies.append(reply)
        with pytest.raises(WebSearchError) as error:
            await service.search(REQUEST)
        assert error.value.code == code and KEY not in str(error.value)
    replies.extend([404, {"content": "  "}, asyncio.CancelledError()])
    for _ in range(2):
        with pytest.raises(WebSearchError):
            await service.extract(URL, "local")
    with pytest.raises(asyncio.CancelledError):
        await service.search(REQUEST)
    assert len(sent) == 10
    replies.extend([429, {"results": RESULTS}])
    assert (await service.search(REQUEST)).sources
    assert len(sent) == 12
    artifact("errors", sent)


async def test_independent_calls_overlap_and_pair(service, upstream):
    sent, replies = upstream
    ready = asyncio.Event()

    async def first(_):
        await ready.wait()
        return {"results": [{"url": URL + "/1"}]}

    async def second(_):
        ready.set()
        return {"results": [{"url": URL + "/2"}]}

    replies.extend([first, second])
    async with asyncio.timeout(5):
        responses = await asyncio.gather(
            service.search(REQUEST), service.search(WebSearchRequest("second"))
        )
    assert [value.sources[0].url for value in responses] == [URL + "/1", URL + "/2"]
    artifact("parallel", sent)


async def test_tavily_excerpt_and_ambiguous_timeout(database, tmp_path, upstream):
    sent, replies = upstream
    async with ManageScene(
        database, tmp_path, extra=SETTINGS, overrides={"web_search_backend": "tavily"}
    ) as scene:
        provider = scene.app.web_provider
        replies.extend(
            [
                {"results": [{"title": "t", "url": URL, "content": "only excerpt"}]},
                {"failed_results": [{"url": URL}]},
                httpx.ReadTimeout("unknown"),
            ]
        )
        found = await provider.search(REQUEST)
        assert found.provider == found.sources[0].provider == "tavily"
        assert found.sources[0].snippet == "only excerpt" and not found.sources[0].relevant_content
        with pytest.raises(WebSearchError):
            await provider.extract(URL, "read")
        with pytest.raises(WebSearchError):
            await provider.search(REQUEST)
        assert len(sent) == 3
        artifact("tavily", sent)


@pytest.mark.parametrize("legacy_mode", ["native"])
async def test_admin_keeps_independent_aliases(search_admin):  # noqa: F811
    client, _ = search_admin
    before = (await client.get("/admin/v1/models")).json()["data"]
    document = before["document"]
    document.update(
        search_backend="deepseek",
        search={"mode": "native", "tavily_api_key_env": "OLD", "deepseek_api_key_env": "NEW"},
    )
    saved = await client.post(
        "/admin/v1/models/apply",
        json=command(before["revision"], document=document, api_keys={"OLD": TAVILY, "NEW": KEY}),
    )
    assert saved.status_code == 200, saved.text
    current = (await client.get("/admin/v1/models")).json()["data"]
    assert {"search", "search.deepseek"} <= set(current["saved_connection_keys"])
    assert KEY not in str(current) and TAVILY not in str(current)
    assert current["apply_mode"] == "restart"
    artifact("admin", current["document"]["search"])
