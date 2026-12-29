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
import time
import tomllib
from datetime import date
from pathlib import Path

import httpx
import pytest
from tests.integration.test_management_provider_e2e import apply
from tests.integration.test_search_connection_mode import admin, command, search_admin  # noqa: F401
from tests.support.manage_scene import MEMBER, ManageScene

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
        if host == "bridge.example":
            assert (
                request.headers.get("x-api-key") == "bridge-only"
                or request.headers.get("authorization") == "Bearer bridge-only"
            )
            sent.append((host, request.url.path, json.loads(request.content)))
            return httpx.Response(
                200,
                request=request,
                json={
                    "id": "response-from-original-bridge",
                    "stop_reason": "end_turn",
                    "content": [
                        {
                            "type": "server_tool_use",
                            "id": "lookup",
                            "name": "web_search",
                            "input": {"query": "waiting"},
                        },
                        {
                            "type": "web_search_tool_result",
                            "tool_use_id": "lookup",
                            "content": [
                                {
                                    "type": "web_search_result",
                                    "url": URL,
                                    "title": "original evidence",
                                }
                            ],
                        },
                        {"type": "text", "text": "found"},
                    ],
                    "usage": {"input_tokens": 30, "output_tokens": 20},
                },
            )
        expected = {"api.deepseek.com": KEY, "api.tavily.com": TAVILY}[host]
        assert request.headers["authorization"] == f"Bearer {expected}"
        sent.append((host, request.url.path, json.loads(request.content)))
        # Independent reads can arrive before search even when listed second.
        response = replies.pop(
            -1
            if request.url.path == FETCH
            and replies
            and isinstance(replies[-1], dict)
            and "title" in replies[-1]
            else 0
        )
        if isinstance(response, BaseException):
            raise response
        if callable(response):
            response = await response(sent[-1])
        if isinstance(response, int):
            return httpx.Response(response, json={"error": KEY}, headers={"Retry-After": "0"})
        return httpx.Response(200, json=response)

    monkeypatch.setattr(httpx.AsyncClient, "send", record)
    monkeypatch.setenv("TEST_BRIDGE", "bridge-only")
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
                ("read_webpage", {"url": URL + "/other", "question": "private question"}),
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


def test_install_and_reload_external_without_model_key_reuse(
    tmp_path, monkeypatch, no_vendor_is_asked
):
    """S10. Reject a wrong wizard choice, missing alias, or a changed chat protocol."""
    from io import StringIO

    from yuki.config import Settings
    from yuki.deployment_setup.command import _configure
    from yuki.deployment_setup.service import SetupPaths
    from yuki.deployment_setup.terminal import TerminalUI
    from yuki.model_runtime.profiles import load_model_profile_catalog
    from yuki.model_runtime.secrets import model_secret_environment

    here = Path.cwd()
    paths = SetupPaths(tmp_path)
    paths.env_example.write_bytes((here / ".env.example").read_bytes())
    (tmp_path / "config").mkdir()
    (tmp_path / "config/SOUL.md").write_text("Test persona")
    monkeypatch.chdir(tmp_path)
    answers = iter(
        (
            "12345",
            "deepseek/responses",
            "https://api.deepseek.com/v1",
            "main",
            "n",
            "n",
            "deepseek",
            "n",
            "n",
            "n",
            "n",
            "n",
            "skip",
            "n",
            "y",
        )
    )
    credentials = iter(("model-only", KEY))
    ui = TerminalUI(
        no_color=True,
        input_fn=lambda _: next(answers),
        secret_fn=lambda _: next(credentials),
        output=StringIO(),
    )
    assert _configure(paths, ui) == 0
    settings = Settings()
    document = tomllib.loads(paths.model_profiles.read_text())
    assert document["search_backend"] == settings.web_search_backend == "deepseek"
    assert KEY not in paths.model_profiles.read_text()
    alias = document["search"]["deepseek_api_key_env"]
    assert model_secret_environment(settings)[alias] == KEY
    catalog = load_model_profile_catalog(
        paths.model_profiles,
        environment={"LLM_BASE_URL": settings.llm_base_url, "LLM_MODEL": settings.llm_model},
    )
    primary = catalog.profiles["primary_agent"]
    assert primary.protocol == "responses" and primary.api_key_env != alias
    assert primary.search_mode == "external" and not primary.search_connection
    monkeypatch.chdir(here)
    artifact(
        "setup",
        {
            "backend": catalog.search_backend,
            "protocol": primary.protocol,
            "mode": primary.search_mode,
        },
    )


@pytest.mark.parametrize("case", ["hot", "restart", "edited", "removed"])
async def test_waiting_work_search_follows_resolved_chain(database, tmp_path, upstream, case):
    """A new root searches via B. A restored root uses A while its contract survives."""
    sent, replies = upstream
    extra = (
        SETTINGS
        + """deepseek_api_key_env="TEST_SEARCH"
[profiles.lookup]
provider="anthropic"
protocol="anthropic_messages"
base_url="https://bridge.example/v1"
model="bridge"
api_key_env="TEST_BRIDGE"
timeout_seconds=5
default_max_output_tokens=2048
default_temperature=0.7
max_retries=0
thinking_enabled=false
"""
    )
    async with ManageScene(
        database,
        tmp_path,
        names=("main", "second"),
        extra=extra,
        overrides={
            "runtime_work_enabled": True,
            "web_search_bridge_state_path": tmp_path / "bridge.db",
        },
    ) as scene:
        await scene.admin("model search profile main lookup bridge")
        await scene.admin("model search profile second auto external deepseek")
        await scene.say(
            "等一小时再查",
            [("manage_task", {"action": "start", "goal": "稍后查询"})],
            [("wait", {"for": [{"seconds": 3600}]})],
            user=MEMBER,
        )
        await scene.admin("model use second")
        await scene.admin("model fallback none")
        if case != "hot":
            await scene.close()
            content = scene.profiles.read_text()
            if case == "edited":
                scene.profiles.write_text(content.replace("main-model", "edited-main-model"))
            elif case == "removed":
                scene.profiles.write_text(
                    content.replace('"main"', '"second"').replace(
                        "[profiles.main]", "[profiles.renamed]"
                    )
                )
            await scene.start()
        replies.extend([{"results": RESULTS}, {"results": RESULTS}])
        await scene.say("新工作", [("web_search", {"query": "new root"})])
        assert sent[0][0] == "api.deepseek.com" and sent[0][2]["query"] == "new root"
        before = len(scene.chats)
        scene.batches = [
            [("web_search", {"query": "waiting"})],
            [("manage_task", {"action": "finish"})],
        ]
        assert await scene.app.work_scheduler._waits.deliver_due(time.time() + 7200) == 1
        await scene.app.work_scheduler.drain_once()
        original = case in {"hot", "restart"}
        assert len(sent) == 2
        assert sent[1][0] == ("bridge.example" if original else "api.deepseek.com")
        assert "waiting" in str(sent[1][2])
        assert scene.chats[before]["model"] == ("main-model" if original else "second-model")
        if original:
            assert "original evidence" in str(scene.results(before))
        artifact(
            "wake-" + case,
            {
                "model": scene.chats[before]["model"],
                "calls": [(host, path) for host, path, _ in sent],
            },
        )


async def test_sdk_does_not_inherit_the_calling_agent_or_conflate_permissions(
    database, tmp_path, upstream
):
    """A plugin executed from a chat tool must still call the plugin's default SDK service."""
    from tests.integration.test_plugin_agent_domain_grants import source_host

    from yuki.llm.fake import FakeLLMProvider
    from yuki_plugin_sdk.errors import PluginPermissionError
    from yuki_plugin_sdk.permissions import PluginPermission

    _, _, _, source, host = await source_host(
        database, tmp_path, FakeLLMProvider(), (PluginPermission.WEB_SEARCH,)
    )
    sent, replies = upstream
    extra = SETTINGS + 'deepseek_api_key_env="TEST_SEARCH"\n'
    async with ManageScene(
        database,
        tmp_path,
        names=("main", "plugin"),
        extra=extra,
        overrides={"web_search_backend": "tavily"},
    ) as scene:
        await scene.admin("model route plugin_agent_session plugin")
        await scene.admin("model search profile main auto external deepseek")
        host._services.web_provider = scene.app.web_provider
        replies.extend(
            [
                {"results": [{"url": URL, "title": "SDK"}]},
                {"results": [{"url": URL, "raw_content": "SDK body"}]},
            ]
        )
        try:
            with (
                host.invocation_scope(host.plugin_id, source),
                web_model_task(ModelTask.CHAT_AGENT, "main"),
            ):
                assert (await host.web.search("independent SDK")).ok
                with pytest.raises(PluginPermissionError):
                    await host.web.read(URL)
                host._approved_permissions = frozenset({PluginPermission.WEB_READ})
                with pytest.raises(PluginPermissionError):
                    await host.web.search("independent SDK")
                assert (await host.web.read(URL)).ok
            assert [(host, path) for host, path, _ in sent] == [
                ("api.tavily.com", "/search"),
                ("api.tavily.com", "/extract"),
            ]
            artifact("sdk", sent)
        finally:
            await host.close_host_resources()


@pytest.mark.parametrize("consumer", ["default", "inline"])
async def test_env_only_without_search_section_and_task_without_profile(
    database, tmp_path, upstream, consumer
):
    """An absent deployment section inherits its dedicated credential, not another task."""
    from tests.integration.test_yuki_model_switch_e2e import RESPONSES_PROFILE

    sent, replies = upstream
    extra = RESPONSES_PROFILE.format(base="http://127.0.0.1:1").replace(
        '["tools",', '["native_web_search","tools",'
    )
    extra += 'search_mode="native"\n'
    async with ManageScene(
        database,
        tmp_path,
        extra=extra,
        overrides={
            "web_mode": "native",
            "web_search_backend": "deepseek",
            "deepseek_search_api_key": KEY,
        },
    ) as scene:
        await scene.admin("model route plugin_agent_session wide")
        catalog = scene.app.models.router.catalog
        assert catalog.routes[ModelTask.PLUGIN_AGENT_SESSION].profile_id == "wide"
        assert catalog.search is None
        provider = scene.app.web_provider
        replies.append({"results": RESULTS})
        if consumer == "default":
            response = await provider.search(REQUEST)
            assert response.provider == "deepseek" and len(sent) == 1
            # Creating a section must preserve the two inherited aliases.
            await scene.admin("model search mode native")
            await scene.close()
            await scene.start()
            replies.append({"results": RESULTS})
            response = await scene.app.web_provider.search(REQUEST)
            assert response.provider == "deepseek" and len(sent) == 2
        else:
            with web_model_task(ModelTask.PLUGIN_AGENT_SESSION), pytest.raises(WebSearchError):
                await provider.search(REQUEST)
            assert not sent
        artifact("env-" + consumer, sent)
