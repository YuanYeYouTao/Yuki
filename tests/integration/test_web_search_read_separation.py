"""Real Main/Work receipts keep search and explicit historical page reads separate."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from tests.integration.test_current_material_main_contract import _deployment
from tests.integration.test_work_wake_rule_e2e import _calls
from tests.support.automation_unified_delivery_helpers import sent, setup_run
from tests.support.person_forget import NO_NATIVE_TASKS
from tests.support.plugin_services import plugin_context
from tests.unit.test_app_messages import admin as admin
from tests.unit.test_app_messages import app_env as app_env
from tests.unit.test_app_messages import drain
from tests.unit.test_client_api import bearer, pair, person_and_code

from yuki.automation.models import RunStatus
from yuki.domain.messages import ChatResponse, ToolCall, ToolFunction
from yuki.llm.fake import FakeLLMProvider
from yuki.persistence.models import (
    ChatEventModel,
    ToolArtifactModel,
    WebSearchRunModel,
    WebSearchSourceModel,
)
from yuki.persistence.people_repository import PeopleRepository
from yuki.persistence.web_repository import WebSearchSourceRepository
from yuki.plugin_host.facades import PluginInvocation
from yuki.runtime.work_schema_v1 import work
from yuki.tool_results.artifacts import ToolArtifactRepository
from yuki.web.base import WebSearchError
from yuki.web.models import WebMode, WebSearchResponse, WebSearchSource
from yuki_plugin_sdk.errors import PluginPermissionError
from yuki_plugin_sdk.permissions import PluginPermission


@pytest.mark.parametrize("scenario", ["independent", "partial", "dependent"])
async def test_selected_page_reads_and_explicit_work_finish(database, tmp_path, scenario):
    """Check for unsolicited reads, lost results, empty follow-ups and double sends."""
    paths = ["first", "second", "unselected"]
    sources = [
        WebSearchSource(k, k, f"https://source.example/{k}", "source.example", "", "")
        for k in paths
    ]
    web = _web_fixture(False)
    web.search.return_value = WebSearchResponse("research", tuple(sources), "search", 0)
    finished = []
    second_done = asyncio.Event()
    paired = scenario != "dependent"

    async def read(url, _question):
        page = next(s for s in sources if s.url == url)
        if page == sources[0] and paired:
            await asyncio.wait_for(second_done.wait(), timeout=5)
        finished.append(page.source_id)
        if page == sources[1]:
            second_done.set()
            if scenario == "partial":
                raise WebSearchError("extract_failed", "test failure")
        return replace(page, relevant_content=f"body of {page.source_id}")

    web.extract.side_effect = read
    reads = [("read_webpage", {"url": s.url}, s.source_id) for s in sources[:2]]
    batches = [
        [("web_search", {"query": "research"}, "search")],
        *([reads] if paired else [[r] for r in reads]),
        [
            ("send", {"text": "reported"}, "reply"),
            ("manage_task", {"action": "finish", "result": "checked"}, "done"),
        ],
    ]
    calls = iter(batches)

    def respond(_request):
        batch = next(calls, None)
        return _calls(*batch) if batch else "unexpected follow-up"

    provider = FakeLLMProvider(responder=respond)
    app, env, message, sender = await _deployment(database, tmp_path, provider)
    try:
        app.settings.web_mode = WebMode.TAVILY
        app.agent_tools._web_provider = web
        await app.processor.handle(message, sender)
        await app.model_invocations.writer.drain()
    finally:
        assert not await app.lifecycle._close_entries(app.lifecycle._entries)
    requests = provider.requests
    receipts = [
        (m.tool_call_id, json.loads(m.content).get("ok", True))
        for m in requests[-1].messages
        if m.role == "tool" and m.tool_call_id in paths
    ]
    report = {
        "model_requests": len(requests),
        "read_order": finished,
        "receipts": receipts,
        "searches": web.search.await_count,
        "sends": len(sent(env)),
    }
    out = Path("test-results/selected-pages")
    await asyncio.to_thread(out.mkdir, parents=True, exist_ok=True)
    await asyncio.to_thread((out / f"{scenario}.json").write_text, json.dumps(report))
    async with database.read_session() as session:
        assert list(await session.scalars(select(work.c.state))) == ["completed"], report
    assert finished == (["second", "first"] if paired else ["first", "second"]), report
    assert receipts == [("first", True), ("second", scenario != "partial")], report
    assert len(requests) == len(batches) and web.search.await_count == 1, report
    assert len(sent(env)) == 1, report


def _web_fixture(page_fails):
    source = WebSearchSource(
        "original-source",
        "Original source",
        "https://source.example/search",
        "source.example",
        "original snippet",
        "original upstream evidence",
    )
    web = SimpleNamespace(
        name="fixture",
        search=AsyncMock(
            return_value=WebSearchResponse(
                "research",
                (source,),
                "original-search",
                0,
                provider="fixture",
                provider_summary="upstream synthesis",
            )
        ),
        extract=AsyncMock(side_effect=WebSearchError("extract_failed", "original reader failure"))
        if page_fails
        else AsyncMock(return_value=replace(source, relevant_content="historical page")),
    )
    return web


@pytest.mark.parametrize("page_fails", [False, True])
async def test_app_http_search_historical_read_and_replay_never_repeat_send(
    app_env, database, tmp_path, page_fails
):
    env = app_env
    chat = env.harness.processor._chat
    env.harness.settings.web_mode = WebMode.TAVILY
    web = _web_fixture(page_fails)
    chat._tools._web_provider = web
    chat._tool_artifacts = ToolArtifactRepository(
        database, tmp_path / "app-results", retention_seconds=60
    )
    old_url = "https://archive.example/app-selected-history"

    def respond(_request):
        index = len(env.provider.requests)
        if index == 1:
            call = ToolCall("original-search", ToolFunction("web_search", '{"query":"research"}'))
        elif index == 2:
            call = ToolCall(
                "original-read", ToolFunction("read_webpage", json.dumps({"url": old_url}))
            )
        elif index == 3:
            call = ToolCall(
                "original-send", ToolFunction("send", '{"text":"App research delivered"}')
            )
        else:
            return "完成。"
        return ChatResponse("", 0, tool_calls=(call,))

    env.provider._responder = respond
    _, code = await person_and_code(env.client)
    device = await pair(env.client, code)
    body = {"request_id": str(uuid4()), "text": "请完成研究", "attachments": []}
    headers = bearer(device["token"])
    response = await env.client.post("/client/v1/messages", json=body, headers=headers)
    assert response.status_code == 200, response.text
    await drain(env)
    assert len(env.provider.requests) == 4
    web.search.assert_awaited_once()
    web.extract.assert_awaited_once_with(old_url, "读取用户指定的网页")
    replay = await env.client.post("/client/v1/messages", json=body, headers=headers)
    assert replay.status_code == 200 and replay.json()["data"]["replay"]
    await drain(env)
    assert len(env.provider.requests) == 4
    web.search.assert_awaited_once()
    web.extract.assert_awaited_once()
    async with database.read_session() as session:
        assert list(
            await session.scalars(
                select(ChatEventModel.content).where(
                    ChatEventModel.canonical_conversation_id
                    == response.json()["data"]["conversation_id"],
                    ChatEventModel.direction == "outbound",
                )
            )
        ) == ["App research delivered"]
        assert await session.scalar(select(func.count()).select_from(WebSearchRunModel)) == 0


@pytest.mark.parametrize("work_enabled", [False, True])
@pytest.mark.parametrize("page_fails", [False, True])
async def test_main_search_then_historical_read_then_social_send(
    database, tmp_path, work_enabled, page_fails
):
    case = await setup_run(database, tmp_path, mode="silent", work_enabled=work_enabled)
    case.settings.web_mode = WebMode.TAVILY
    old_url = "https://archive.example/older-conversation-link"
    source = WebSearchSource(
        "original-source",
        "Original source",
        "https://source.example/search",
        "source.example",
        "already returned snippet",
        "already returned evidence",
    )
    web = SimpleNamespace(
        name="fixture",
        search=AsyncMock(
            return_value=WebSearchResponse(
                "research",
                (source,),
                "original-search",
                0,
                provider="fixture",
                provider_summary="upstream synthesis",
            )
        ),
        extract=AsyncMock(side_effect=WebSearchError("extract_failed", "original reader failure"))
        if page_fails
        else AsyncMock(
            return_value=replace(source, url=old_url, relevant_content="historical page")
        ),
    )
    case.chat._tools._web_provider = web
    case.chat._tool_artifacts = ToolArtifactRepository(
        database, tmp_path / "results", retention_seconds=60
    )

    def respond(_request):
        index = len(case.provider.requests)
        if index == 1:
            call = ToolCall("original-search", ToolFunction("web_search", '{"query":"research"}'))
        elif index == 2:
            call = ToolCall(
                "explicit-read", ToolFunction("read_webpage", json.dumps({"url": old_url}))
            )
        elif index == 3:
            call = ToolCall("original-send", ToolFunction("send", '{"text":"已保留搜索结果。"}'))
        else:
            return "完成。"
        return ChatResponse("", 0, tool_calls=(call,))

    case.provider._responder = respond
    case.clock.advance(2)
    result = await case.dispatch()
    assert result.status is RunStatus.SUCCEEDED, result
    assert len(case.provider.requests) == 4
    web.search.assert_awaited_once()
    web.extract.assert_awaited_once_with(old_url, "读取用户指定的网页")
    assert len(sent(case.env)) == 1
    results = [
        json.loads(message.content)
        for request in case.provider.requests
        for message in request.messages
        if message.role == "tool" and message.tool_call_id == "explicit-read"
    ]
    assert results and results[-1].get("ok", True) is not page_fails
    async with database.read_session() as session:
        assert await session.scalar(select(func.count()).select_from(WebSearchRunModel)) == 0
        assert await session.scalar(select(func.count()).select_from(WebSearchSourceModel)) == 0
        rows = list(await session.scalars(select(ToolArtifactModel)))
        assert any(row.tool_name == "web_search" for row in rows)
        assert any(row.tool_name == "read_webpage" for row in rows) is not page_fails


async def test_plugin_search_grant_does_not_grant_page_read_and_revocation_still_applies(
    database, tmp_path
):
    case = await setup_run(database, tmp_path, mode="silent")
    source = WebSearchSource(
        "source", "Source", "https://source.example/page", "source.example", "", ""
    )
    web = SimpleNamespace(
        search=AsyncMock(return_value=WebSearchResponse("query", (source,), None, 0)),
        extract=AsyncMock(return_value=source),
    )
    host = plugin_context(
        database,
        plugin_id="test.web-separation",
        approved_permissions=(PluginPermission.WEB_SEARCH,),
        web_provider=web,
    )
    invocation = PluginInvocation(
        plugin_id=host.plugin_id,
        origin=case.actor.origin,
        actor_user_id=case.actor.user_id,
        actor_person_id=case.actor.person_id,
        bot_user_id=case.actor.bot_user_id,
        actor=case.actor,
        source_event_id=case.actor.event_id,
        conversation_id=case.actor.conversation_id,
        runtime_config=await case.chat._runtime_config.snapshot(),
        platform=case.actor.platform,
    )
    with host.bind(invocation):
        assert (await host.web.search("query")).ok
        with pytest.raises(PluginPermissionError, match=r"web\.read"):
            await host.web.read(source.url)
    web.search.assert_awaited_once()
    web.extract.assert_not_awaited()
    reader = plugin_context(
        database,
        plugin_id=host.plugin_id,
        approved_permissions=(PluginPermission.WEB_READ,),
        web_provider=web,
    )
    with reader.bind(invocation):
        assert (await reader.web.read(source.url)).ok
        await reader.close_host_resources()
        with pytest.raises(PluginPermissionError, match="closed"):
            await reader.web.read(source.url)
    web.extract.assert_awaited_once()


async def test_retired_source_rows_still_expire_with_cascading_sources(database, tmp_path):
    case = await setup_run(database, tmp_path, mode="silent")
    now = datetime.now(UTC)
    async with database.immediate_session() as session:
        for age in (20, 1):
            row = WebSearchRunModel(
                conversation_key=case.actor.conversation_id,
                trigger_message_id="original",
                query="original query",
                trigger_event_id=case.actor.event_id,
                provider="historical",
                partial_failure=False,
                created_at=now - timedelta(days=age),
                canonical_conversation_id=case.actor.conversation_id,
            )
            session.add(row)
            await session.flush()
            session.add(
                WebSearchSourceModel(
                    run_id=row.id,
                    ordinal=1,
                    title="Original source",
                    url=f"https://example.com/{age}",
                    domain="example.com",
                    snippet="original",
                    created_at=row.created_at,
                )
            )
    assert await WebSearchSourceRepository(database).cleanup_expired(retention_days=7, now=now) == 1
    async with database.read_session() as session:
        assert await session.scalar(select(func.count()).select_from(WebSearchRunModel)) == 1
        assert await session.scalar(select(func.count()).select_from(WebSearchSourceModel)) == 1
    assert await PeopleRepository(database).delete_person_id(case.actor.person_id, NO_NATIVE_TASKS)
    async with database.read_session() as session:
        assert await session.scalar(select(func.count()).select_from(WebSearchRunModel)) == 0
        assert await session.scalar(select(func.count()).select_from(WebSearchSourceModel)) == 0
