"""Provider and receipt tests for speed-search-study, with only loopback chat and synthetic HTTP.

Before implementation: a read follows the wrong search backend, SDK or task, loses its own
credential or sends a reading question. A reset, old editor, in-flight turn, failed fetch or
missing key changes destination. Parallel cache misses buy duplicate model requests, leak the
wrong evidence, retry partial answers, or cancel an unrelated call. A tool trace can claim
concurrency although the server saw serial requests. A fast result can miss real delivery.
"""

import asyncio
import json
import time
import tomllib
from pathlib import Path

import httpx
import pytest
from tests.integration.test_external_search_e2e import (
    FETCH,
    QUERY,
    REQUEST,
    RESULTS,
    SEARCH,
    SETTINGS,
    URL,
)
from tests.integration.test_external_search_e2e import (
    upstream as upstream,
)
from tests.integration.test_search_connection_mode import (
    admin as admin,
)
from tests.integration.test_search_connection_mode import (
    command,
)
from tests.integration.test_search_connection_mode import (
    search_admin as search_admin,
)
from tests.support.manage_scene import ManageScene

from yuki.media.resolver import MediaResolver
from yuki.model_runtime.db_models import ModelInvocationModel
from yuki.model_runtime.models import ModelTask
from yuki.model_runtime.search_routes import search_consumers
from yuki.vision.models import DownloadedMedia
from yuki.web.base import WebSearchError
from yuki.web.models import WebSearchRequest
from yuki.web.route_context import web_model_task

EXTERNAL = SETTINGS + 'deepseek_api_key_env="TEST_SEARCH"\n'
LOOKUP = """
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
TASK = ModelTask.CHAT_AGENT


def evidence(name, data):
    output = Path("test-results/speed")
    output.mkdir(parents=True, exist_ok=True)
    (output / f"search-{name}.json").write_text(json.dumps(data, indent=2, ensure_ascii=False))


@pytest.mark.parametrize("legacy_mode", ["native"])
async def test_saved_selection_omission_and_explicit_clear(search_admin):
    client, _ = search_admin

    async def bundle():
        return (await client.get("/admin/v1/models")).json()["data"]

    before = await bundle()
    field = before["profile_schema"]["properties"]["read_backend"]
    assert set(field["anyOf"][0]["enum"]) == {"direct", "tavily", "deepseek"}
    seen = []
    for action in ("tavily", "omitted", None):
        document = before["document"]
        main = document["profiles"]["main"]
        if action == "omitted":
            del main["read_backend"]
            main["timeout_seconds"] += 1
        else:
            main["read_backend"] = action
        response = await client.post(
            "/admin/v1/models/apply", json=command(before["revision"], document=document)
        )
        assert response.status_code == 200, response.text
        before = await bundle()
        seen.append(before["document"]["profiles"]["main"].get("read_backend"))
    assert seen == ["tavily", "tavily", None]
    evidence("editor", seen)


@pytest.fixture
def pages(monkeypatch):
    urls = []

    async def download(_self, url):
        urls.append(url)
        content = b"<html><body>direct anchor</body></html>"
        return DownloadedMedia(
            content=content,
            content_hash="fixture",
            content_type="text/html",
            byte_size=len(content),
        )

    monkeypatch.setattr(MediaResolver, "_download_with_redirects", download)
    return urls


def options(tmp_path):
    return {"web_search_bridge_state_path": tmp_path / "bridge.db", "web_search_backend": "model"}


@pytest.mark.parametrize("search", ["model", "deepseek", None])
async def test_profile_reader_independent_of_search(database, tmp_path, upstream, pages, search):
    sent, replies = upstream
    async with ManageScene(
        database,
        tmp_path,
        names=("main", "plugin"),
        extra=EXTERNAL + LOOKUP,
        overrides=options(tmp_path),
    ) as scene:
        await scene.admin("model route plugin_agent_session plugin")
        if search == "model":
            await scene.admin("model search profile main lookup bridge")
        elif search:
            await scene.admin("model search profile main auto external deepseek")
        else:
            # A chat-only vendor. The generic OpenAI-compatible fixture has a Responses bridge.
            await scene.close()
            scene.profiles.write_text(
                scene.profiles.read_text().replace('"openai_compatible"', '"groq"')
            )
            await scene.start()
        (options_result,) = await scene.say("读页可以选什么？", ["model options main"])
        assert "read_backend" in str(options_result)
        provider = scene.app.web_provider
        history = []
        for index, choice in enumerate(("direct", "deepseek", "tavily", None)):
            action = (
                f"model edit main read_backend {choice}"
                if choice
                else "model unset main read_backend"
            )
            with provider.pin(), web_model_task(TASK, "main"):
                if index == 1:
                    # Pinned old direct reader stays alive until the original runner exits.
                    previous = asyncio.create_task(scene.admin(action))
                    await previous
                    assert (await provider.extract(URL + "/pinned", "")).provider == "direct_http"
                else:
                    await scene.admin(action)
            stored = tomllib.loads(scene.profiles.read_text())["profiles"]["main"]
            assert stored.get("read_backend") == choice
            effective = choice or ("deepseek" if search == "deepseek" else "direct")
            row = search_consumers(scene.app.models.router.catalog, scene.app.settings.web)
            assert row[TASK.value]["read"] == effective and row[TASK.value]["search"] == search
            assert row["sdk"]["read"] == row["plugin_agent_session"]["read"] == "direct"
            url = f"{URL}/{index}"
            if effective == "deepseek":
                replies.append({"title": "fetch", "content": "deepseek anchor"})
            if effective == "tavily":
                replies.append({"results": [{"url": url, "raw_content": "tavily anchor"}]})
            with web_model_task(TASK, "main"):
                source = await provider.extract(url, "private question")
                assert source.relevant_content == f"{effective} anchor"
                if effective == "direct":
                    assert pages[-1] == url
                else:
                    assert sent[-1][1] == (FETCH if effective == "deepseek" else "/extract")
                    assert "private question" not in str(sent[-1])
            history.append(row)
        with web_model_task(TASK):
            if search is None:
                with pytest.raises(WebSearchError, match="未配置"):
                    await provider.search(REQUEST)
            else:
                if search == "deepseek":
                    replies.append({"results": RESULTS})
                assert (await provider.search(REQUEST)).sources[0].url == URL
        evidence(f"matrix-{search}", {"consumers": history, "origins": [r[:2] for r in sent]})


async def test_read_failure_never_changes_service(database, tmp_path, upstream, pages):
    sent, replies = upstream
    async with ManageScene(
        database, tmp_path, extra=SETTINGS, overrides=options(tmp_path)
    ) as scene:
        (change,) = await scene.say("读页改用独立连接", ["model edit main read_backend deepseek"])
        assert change.get("success"), change
        with web_model_task(TASK):
            with pytest.raises(WebSearchError, match="密钥"):
                await scene.app.web_provider.extract(URL, "")
            assert not sent and not pages
        await scene.admin(change["change"]["undo"].removeprefix("/ai admin "))
        assert "read_backend" not in tomllib.loads(scene.profiles.read_text())["profiles"]["main"]
        await scene.admin("model edit main read_backend tavily")
        await scene.close()
        await scene.start()
        replies.append(httpx.ReadTimeout("unknown"))
        with web_model_task(TASK):
            with pytest.raises(WebSearchError, match="超时"):
                await scene.app.web_provider.extract(URL, "")
        assert [call[1] for call in sent] == ["/extract"] and not pages
        evidence("no-switch", [item[:2] for item in sent])


async def test_bridge_overlap_buys_only_original_cache_misses(
    database, tmp_path, upstream, monkeypatch
):
    sent, _ = upstream
    original = httpx.AsyncClient.send
    first, second, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    count = 0

    async def delayed(client, request, **kwargs):
        nonlocal count
        if request.url.host == "bridge.example":
            count += 1
            first.set()
            if count >= 2:
                second.set()
            await release.wait()
        return await original(client, request, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", delayed)
    async with ManageScene(
        database, tmp_path, extra=EXTERNAL + LOOKUP, overrides=options(tmp_path)
    ) as scene:
        await scene.admin("model search profile main lookup bridge")
        provider = scene.app.web_provider
        with web_model_task(TASK):
            async with asyncio.timeout(5):
                owner = asyncio.create_task(provider.search(REQUEST))
                await first.wait()
                follower = asyncio.create_task(provider.search(REQUEST))
                cancelled = asyncio.create_task(provider.search(REQUEST))
                other = asyncio.create_task(provider.search(WebSearchRequest(QUERY, max_results=3)))
                await second.wait()
                cancelled.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await cancelled
                release.set()
                results = await asyncio.gather(owner, follower, other)
                assert all(r.sources[0].url == URL for r in results)
                assert (await provider.search(REQUEST)).sources[0].url == URL
        facts = {"attempts": count, "completed": len(sent)}
        evidence("duplicate", facts)
        assert count == len(sent) == 2, facts


async def test_two_tool_receipts_one_model_charge(database, tmp_path, upstream, monkeypatch):
    sent, _ = upstream
    original = httpx.AsyncClient.send

    async def delayed(client, request, **kwargs):
        if request.url.host == "bridge.example":
            await asyncio.sleep(0.08)
        return await original(client, request, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "send", delayed)
    async with ManageScene(
        database, tmp_path, extra=EXTERNAL + LOOKUP, overrides=options(tmp_path)
    ) as scene:
        await scene.admin("model search profile main lookup bridge")
        shown = await scene.say(
            "核同一问题",
            [
                ("web_search", {"query": "same query"}),
                ("web_search", {"query": "same  query"}),
            ],
        )
        await scene.app.model_invocations.writer.drain()
        records = [r for r in await scene.rows(ModelInvocationModel) if r.task == "web_search"]
        evidence(
            "metering",
            {
                "physical_attempts": len(sent),
                "records": [(r.profile_id, r.success, r.completion_tokens) for r in records],
                "tool_results": shown,
            },
        )
        assert len(shown) == 2 and all("original evidence" in str(result) for result in shown)
        assert len(sent) == len(records) == 1 and records[0].completion_tokens == 20


async def test_main_search_and_known_page_overlap_and_deliver(database, tmp_path, upstream):
    sent, replies = upstream
    arrived = asyncio.Event()
    times = {}
    async with ManageScene(
        database, tmp_path, extra=EXTERNAL, overrides=options(tmp_path)
    ) as scene:
        await scene.admin("model search profile main auto external deepseek")
        (change,) = await scene.say("读页用 Tavily", ["model edit main read_backend tavily"])
        assert change.get("success"), change
        start = time.perf_counter()

        async def answer(call):
            path = call[1]
            times[path] = [time.perf_counter() - start]
            if len(times) == 2:
                arrived.set()
            async with asyncio.timeout(4):
                await arrived.wait()
            if path == SEARCH:
                await asyncio.sleep(0.03)
            times[path].append(time.perf_counter() - start)
            if path == SEARCH:
                return {"results": RESULTS}
            return {"results": [{"url": URL + "/known", "raw_content": "page-anchor"}]}

        replies.extend([answer, answer])
        before = len(scene.bot.calls)
        shown = await scene.say(
            "查找并阅读另一个已知页面",
            [
                ("web_search", {"query": QUERY}),
                ("read_webpage", {"url": URL + "/known", "question": "not transmitted"}),
            ],
            [("send", {"text": "核对到 page-anchor 和 excerpt"})],
        )
        elapsed = time.perf_counter() - start
        delivered = [
            segment["data"]["text"]
            for action, params in scene.bot.calls[before:]
            if action in {"send_msg", "send_private_msg"}
            for segment in params["message"]
            if segment["type"] == "text"
        ]
        evidence(
            "timeline",
            {
                "intervals": times,
                "elapsed_seconds": elapsed,
                "requests": [item[:2] for item in sent],
                "delivered": delivered,
                "shown": shown,
            },
        )
        assert set(times) == {SEARCH, "/extract"}
        assert times[SEARCH][0] < times["/extract"][1] < times[SEARCH][1]
        assert "excerpt" in str(shown[0]) and "page-anchor" in str(shown[1])
        assert "not transmitted" not in str(sent)
        assert shown[2]["status"] == "succeeded" and shown[2]["event_id"]
        assert sum("page-anchor" in text for text in delivered) == 1


async def test_unauthorized_sdk_reader_and_read_only_plugin(database, tmp_path, upstream, pages):
    from tests.integration.test_plugin_agent_domain_grants import source_host

    from yuki.llm.fake import FakeLLMProvider
    from yuki_plugin_sdk.errors import PluginPermissionError
    from yuki_plugin_sdk.permissions import PluginPermission

    _, _, _, source, host = await source_host(database, tmp_path, FakeLLMProvider(), ())
    sent, replies = upstream
    async with ManageScene(
        database,
        tmp_path,
        extra=EXTERNAL,
        overrides={**options(tmp_path), "web_search_backend": "deepseek"},
    ) as scene:
        await scene.admin("model edit main read_backend direct")
        host._services.web_provider = scene.app.web_provider
        replies.append({"title": "sdk", "content": "sdk anchor"})
        try:
            with host.invocation_scope(host.plugin_id, source), web_model_task(TASK, "main"):
                with pytest.raises(PluginPermissionError):
                    await host.web.read(URL)
                host._approved_permissions = frozenset(
                    {PluginPermission.WEB_SEARCH, PluginPermission.WEB_READ}
                )
                assert (await host.web.read(URL)).ok
                assert (await scene.app.web_provider.extract(URL, "")).provider == "direct_http"
            assert [r[1] for r in sent] == [FETCH] and pages == [URL]
        finally:
            await host.close_host_resources()


async def test_bridge_cancel_after_payment_waits_for_cache_publication(
    database, tmp_path, upstream, monkeypatch
):
    """Cancellation during SQLite publication must not let a waiting sibling buy again."""
    import threading

    from yuki.web.bridge_state import BridgeState

    sent, _ = upstream
    entered = asyncio.Event()
    release = threading.Event()
    access = BridgeState.access
    loop = asyncio.get_running_loop()

    def hold_publication(state, key, value=None):
        if value is not None and not entered.is_set():
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(timeout=5)
        return access(state, key, value)

    monkeypatch.setattr(BridgeState, "access", hold_publication)
    async with ManageScene(
        database, tmp_path, extra=EXTERNAL + LOOKUP, overrides=options(tmp_path)
    ) as scene:
        await scene.admin("model search profile main lookup bridge")
        provider = scene.app.web_provider
        with web_model_task(TASK):
            async with asyncio.timeout(5):
                owner = asyncio.create_task(provider.search(REQUEST))
                try:
                    await entered.wait()
                    follower = asyncio.create_task(provider.search(REQUEST))
                    await asyncio.sleep(0)
                    owner.cancel()
                    await asyncio.sleep(0)
                    owner.cancel()
                    await asyncio.sleep(0)
                    if owner.done():
                        await follower
                finally:
                    release.set()
                with pytest.raises(asyncio.CancelledError):
                    await owner
                assert (await follower).sources[0].url == URL
        evidence("publication", {"purchases": len(sent)})
        assert len(sent) == 1
