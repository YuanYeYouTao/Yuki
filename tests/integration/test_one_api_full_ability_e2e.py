"""E2E: saved declarations and observed requests for a new deployment.

The real ``yuki setup desktop-configure`` over a loopback vendor that knows one key, the
real provider presets, catalog, adapters and search bridge.

Failure cases, written before the change:
  F1  a vendor's preset with the defaults setup writes refuses its own first request
      (Moonshot, Zhipu and MiniMax have no reasoning effort, setup asked for one);
  F2  the OpenAI preset picks an interface on which its current models refuse tools;
  F3  a custom Responses endpoint silently inherits DeepSeek's tool restrictions,
      or an explicit DeepSeek selection loses its adapter;
  I1  a text answer, a keyword or an accepted field invents visual support;
  I2  a model that refuses pictures is declared to read them, and every message with a
      picture fails;
  I3  an address that does not answer during setup decides the ability, or stops setup;
  I4  a rejected key is mistaken for a model without pictures;
  I5  setup sends more than a few tiny requests, or a real picture or name of the user;
  L1  a new installation keeps the smaller output limit and the shorter timeout;
  L2  a rejection or missing usage leads to another paid attempt or guessed capacity;
  W1  search or page reading is off because the address is a relay;
  W2  a relay that cannot search breaks the chat request itself;
  W3  page reading disappears because the model searches on its own;
  Q1  a vendor's own search is asked in a form its documentation does not accept, or its
      documented reply gives no source;
  Q2  a vendor without any search gets a connection that can only fail;
  E1  setup tests or assigns embeddings without a selected connection;
  E2  an embedding or speech model the account does not have is written down anyway;
  S1  setup sends a sample transcription without a selected connection;
  K1  the key is sent to a host other than the one the user entered;
  U1  a saved explicit search choice changes on upgrade;
  U2  an older Flash declaration blocks an unrelated offline upgrade, is silently
      rewritten, or stops being reported by strict setup validation.

Facts go to ``test-results/one-api-full-ability/<case>.json`` without ports or timings.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from pydantic import BaseModel
from tests.support.one_api_vendor import OneApiVendor, chat_answer, has_image, refusal

from yuki.config import Settings
from yuki.deployment_setup.command import run_setup_command
from yuki.deployment_setup.desktop import DesktopConfiguration, configure
from yuki.deployment_setup.service import (
    EnvironmentDocument,
    SetupConfiguration,
    SetupPaths,
    SetupValidationError,
    build_model_profiles,
    main_protocol,
    validate_configuration,
)
from yuki.domain.messages import ChatMessage, ChatRequest, ChatTool
from yuki.model_runtime.executor import TaskModelExecutor, profile_request
from yuki.model_runtime.models import ModelCapability, ModelProfile, ModelTask
from yuki.model_runtime.pool import ModelClientPool, create_model_provider
from yuki.model_runtime.profiles import ModelProfileCatalog, parse_model_profile_catalog
from yuki.model_runtime.provider_presets import PROVIDER_PRESETS, ProviderPreset
from yuki.model_runtime.routes import ModelRouter
from yuki.model_runtime.search_defaults import normalize_model_search_document
from yuki.model_runtime.structured import StructuredTaskRunner
from yuki.web.bridge_state import BridgeState
from yuki.web.models import WebMode, WebSearchRequest
from yuki.web.native_bridge import NativeSearchBridge
from yuki.web.page_extractor import DirectPageExtractor
from yuki.web.search_config import effective_search_profile

ROOT = Path(__file__).resolve().parents[2]
RESULTS = ROOT / "test-results" / "one-api-full-ability"
KEY = "one-key-synthetic"
TOOL = ChatTool(name="send", description="", parameters={"type": "object", "properties": {}})


def _save(case: str, facts: dict[str, Any]) -> None:
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / f"{case}.json").write_text(
        json.dumps(facts, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def _install(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    result: dict[str, Any] | None = None,
    **connection: str,
) -> tuple[dict[str, str], ModelProfileCatalog]:
    """Run the one-click setup in a fresh deployment directory and load what it wrote."""
    (tmp_path / ".env.example").write_bytes((ROOT / ".env.example").read_bytes())
    (tmp_path / "config").mkdir()
    (tmp_path / "config/SOUL.md").write_bytes((ROOT / "config/SOUL.md").read_bytes())
    monkeypatch.chdir(tmp_path)
    paths = SetupPaths(tmp_path)
    body = {"protocol": "chat_completions", "api_key": KEY, "model": "vendor-model", **connection}
    configured = configure(paths, DesktopConfiguration.model_validate(body))
    assert configured["configured"] is True
    if result is not None:
        result.update(configured)
    environment = EnvironmentDocument.load(paths).values()
    catalog = parse_model_profile_catalog(
        paths.model_profiles.read_text("utf-8"),
        environment=environment,
        web_mode=WebMode(environment["WEB_MODE"]),
    )
    return environment, catalog


def _main(catalog: ModelProfileCatalog) -> ModelProfile:
    return catalog.profiles[catalog.routes[ModelTask.CHAT_AGENT].profile_id]


def _first_request(profile: ModelProfile, key: str = KEY) -> dict[str, Any]:
    pool = ModelClientPool(secret_overrides={profile.api_key_env: key})
    request = profile_request(
        ChatRequest(messages=(ChatMessage(role="user", content="hi"),), tools=(TOOL,)), profile
    )
    return pool.get(profile)._build_payload(request)


@pytest.mark.parametrize(
    "preset", PROVIDER_PRESETS, ids=lambda item: f"{item.provider}-{item.protocol}"
)
def test_every_preset_can_send_its_first_message(preset: ProviderPreset) -> None:
    """F1 and K1 for each vendor exactly as setup writes it."""
    address = preset.default_base_url or "https://relay.example/v1"
    environment = {"LLM_BASE_URL": address, "LLM_API_KEY": KEY, "LLM_MODEL": "vendor-model"}
    catalog = parse_model_profile_catalog(
        build_model_profiles(
            main_protocol=preset.protocol,
            main_provider=preset.provider,
            flash_enabled=False,
            environment=environment,
        ),
        environment=environment,
    )
    body = _first_request(_main(catalog))  # F1: raised LLMUnsupportedFeatureError
    assert "send" in json.dumps(body["tools"])
    home = urlsplit(address).hostname
    addresses = [item.base_url for item in catalog.profiles.values()]
    addresses += [item.base_url for item in (catalog.embedding, catalog.asr) if item is not None]
    assert {urlsplit(item).hostname for item in addresses} == {home}  # K1


def test_openai_uses_the_interface_that_accepts_tools() -> None:
    """F2: GPT-6 refuses tools with reasoning on Chat Completions; see the vendor's own page."""
    first = next(item for item in PROVIDER_PRESETS if item.provider == "openai")
    assert (first.protocol, first.display_name) == ("responses", "OpenAI")


@pytest.mark.parametrize(
    ("case", "answer", "answered", "total"),
    [
        ("ignored", chat_answer("OK"), True, 15),
        ("not_orange", chat_answer("NOT orange"), True, 15),
        (
            "missing_usage",
            (200, {k: v for k, v in chat_answer("OK")[1].items() if k != "usage"}),
            True,
            None,
        ),
        ("small_output_limit", refusal(message="max_tokens must be at most 8192"), False, None),
        ("refused", refusal(401), False, None),
        ("unavailable", refusal(500), False, None),
    ],
)
def test_setup_records_only_observed_response(
    case: str, answer: Any, answered: bool, total: int | None, tmp_path: Path, monkeypatch: Any
) -> None:
    result: dict[str, Any] = {}
    with OneApiVendor({"/chat/completions": lambda _: answer}) as vendor:
        _, catalog = _install(tmp_path, monkeypatch, base_url=vendor.base_url, result=result)
    main = _main(catalog)
    bodies = [item["body"] for item in vendor.requests]
    _save(
        f"setup-{case}",
        {"checks": result, "requests": bodies, "declared": sorted(main.capabilities)},
    )
    assert result["connection_check"]["answered"] is answered
    assert result["connection_check"]["total_tokens"] == total
    assert main.capabilities == {ModelCapability.TOOLS}
    assert not any(
        has_image(body) or "data:video" in json.dumps(body) or body.get("tools") for body in bodies
    )
    assert [item["path"] for item in vendor.requests] == ["/v1/chat/completions"]
    assert vendor.requests[0]["authorization"] == f"Bearer {KEY}"
    assert _first_request(main)["max_tokens"] == 32768


def test_setup_without_an_answer_does_not_invent_abilities(
    tmp_path: Path, monkeypatch: Any
) -> None:
    with OneApiVendor({}) as vendor:
        address = vendor.base_url
    _environment, catalog = _install(tmp_path, monkeypatch, base_url=address)
    assert _main(catalog).capabilities == {ModelCapability.TOOLS}


def test_offline_upgrade_keeps_legacy_flash_but_validate_reports_missing_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """U2: a v4.2 Flash profile is carried forward unchanged until explicitly repaired."""
    monkeypatch.chdir(tmp_path)
    paths = SetupPaths(tmp_path)
    paths.soul_template.parent.mkdir()
    paths.soul_template.write_text("Local upgrade", encoding="utf-8")
    paths.model_profiles.parent.mkdir()
    original = """schema_version = 3

[profiles.primary_agent]
provider = "openai_compatible"
protocol = "chat_completions"
base_url_env = "LLM_BASE_URL"
api_key_env = "LLM_API_KEY"
model_env = "LLM_MODEL"
timeout_seconds = 600.0
max_retries = 2
default_temperature = 0.7
default_max_output_tokens = 32768
thinking_mode = "enabled"
reasoning_effort = "medium"
reasoning_effort_env = "LLM_REASONING_EFFORT"
structured_output_mode = "function_tool"
capabilities = ["tools", "structured_output", "long_context", "reasoning", "image_input"]

[profiles.background_tasks]
provider = "openai_compatible"
protocol = "chat_completions"
base_url_env = "LLM_FLASH_BASE_URL"
api_key_env = "LLM_FLASH_API_KEY"
model_env = "LLM_FLASH_MODEL"
timeout_seconds = 600.0
max_retries = 1
default_temperature = 0.1
default_max_output_tokens = 8192
thinking_mode = "enabled"
reasoning_effort = "medium"
structured_output_mode = "function_tool"
capabilities = ["structured_output", "reasoning"]

[routes]
chat_agent = "primary_agent"
memory_self_reflection = "background_tasks"
memory_dream = "background_tasks"
plugin_agent_session = "primary_agent"
"""
    paths.model_profiles.write_text(original, encoding="utf-8")
    with OneApiVendor({}) as vendor:
        paths.env_example.write_text(
            (ROOT / ".env.example").read_text("utf-8")
            + f"\nLLM_FLASH_BASE_URL={vendor.base_url}\nLLM_FLASH_MODEL=legacy-flash\n",
            encoding="utf-8",
        )
        body = DesktopConfiguration(
            protocol="chat_completions", base_url=vendor.base_url, model="local"
        )
        result = configure(paths, body)
        assert result["configured"] and result["connection_check"] is None
        environment = EnvironmentDocument.load(paths).values()
        protocol = main_protocol(paths.model_profiles, environment)
        assert protocol == body.protocol
        check = argparse.Namespace(setup_action="validate", deployment_root=tmp_path, no_color=True)
        assert run_setup_command(check) == 1
        with pytest.raises(SetupValidationError, match="tools"):
            validate_configuration(paths, SetupConfiguration(environment, original, None))
        assert paths.model_profiles.read_bytes() == original.encode()
        primary, section, flash = original.partition("[profiles.background_tasks]")
        repaired = primary + section + flash.replace('"function_tool"', '"text_json"')
        paths.model_profiles.write_text(repaired, encoding="utf-8")
        assert run_setup_command(check) == 0
        assert not vendor.requests
    _save(
        "legacy-flash-upgrade",
        {
            "before": original,
            "after_explicit_repair": repaired,
            "protocol": protocol,
            "requests": vendor.requests,
        },
    )


async def test_flash_profile_reaches_self_reflection_and_dream():
    class Result(BaseModel):
        ok: bool

    def answer(_):
        return 200, {
            "id": "r",
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": '{"ok":true}'}],
                }
            ],
        }

    with OneApiVendor({"/responses": answer}) as vendor:
        environment = {
            "LLM_BASE_URL": vendor.base_url,
            "LLM_MODEL": "main",
            "LLM_FLASH_BASE_URL": vendor.base_url,
            "LLM_FLASH_MODEL": "flash",
        }
        text = build_model_profiles(
            main_protocol="responses",
            main_provider="openai",
            flash_enabled=True,
            environment=environment,
        )
        catalog = parse_model_profile_catalog(text, environment=environment)
        executor = TaskModelExecutor(
            router=ModelRouter(catalog),
            pool=ModelClientPool(secret_overrides={"LLM_FLASH_API_KEY": KEY}),
        )
        try:
            for task in (ModelTask.MEMORY_SELF_REFLECTION, ModelTask.MEMORY_DREAM):
                result = await StructuredTaskRunner(executor).run(
                    task=task,
                    instruction="Return a JSON object",
                    structured_input={"task": task},
                    output_model=Result,
                )
                assert result.ok
        finally:
            await executor.close()
    _save("setup-flash", {"requests": [r["body"] for r in vendor.requests], "profiles": text})
    assert all(
        item["path"] == "/v1/responses"
        and item["body"]["model"] == "flash"
        and not item["body"].get("tools")
        for item in vendor.requests
    )


@pytest.mark.parametrize(
    "protocol", ["chat_completions", "responses", "anthropic_messages", "gemini"]
)
def test_a_relay_keeps_search_and_page_reading(
    protocol: str, tmp_path: Path, monkeypatch: Any
) -> None:
    """W1-W3: the relay knows no search; only the search itself may notice."""
    with OneApiVendor({}) as vendor:
        environment, catalog = _install(
            tmp_path, monkeypatch, base_url=vendor.base_url, protocol=protocol
        )
    main = _main(catalog)
    body = _first_request(main)
    names = json.dumps(body["tools"])
    _save(
        f"relay-{protocol}",
        {
            "web_mode": environment["WEB_MODE"],
            "search_mode": main.search_mode,
            "chat_tools": body["tools"],
        },
    )
    assert environment["WEB_MODE"] == "native"  # W1
    assert "search" not in names.casefold()  # W2
    assert main.search_mode == "bridge"  # W3: native search removes read_webpage
    assert Settings.model_fields["memory_dream_max_output_tokens"].default == 16384  # L1


URL = "https://example.org/news"
_MESSAGE = {
    "type": "message",
    "role": "assistant",
    "content": [{"type": "output_text", "text": "found", "annotations": []}],
}


@pytest.mark.parametrize(
    ("connection", "expected", "tool_choice"),
    [({}, "openai_compatible", "auto"), ({"provider": "deepseek"}, "deepseek", None)],
)
async def test_responses_relay_keeps_the_selected_adapter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, connection, expected, tool_choice
) -> None:
    """F3: install from the answers document, reload and send a tool request."""
    reply = {"id": "r", "status": "completed", "output": [_MESSAGE]}
    with OneApiVendor({"/responses": lambda _: (200, reply)}) as vendor:
        _, catalog = await asyncio.to_thread(
            _install,
            tmp_path,
            monkeypatch,
            protocol="responses",
            base_url=vendor.origin + "/team/private/v2",
            **connection,
        )
        main = _main(catalog)
        provider = create_model_provider(main, KEY)
        try:
            await provider.complete(
                ChatRequest(
                    model=main.model,
                    messages=(ChatMessage(role="user", content="hello"),),
                    tools=(TOOL,),
                    tool_choice="auto",
                )
            )
        finally:
            await provider.close()
    requests = [{"path": r["path"], "body": r["body"]} for r in vendor.requests]
    _save(f"setup-responses-{expected}", {"provider": main.provider, "requests": requests})
    assert [r["path"] for r in requests] == ["/team/private/v2/responses"] * 2
    assert requests[-1]["body"]["tools"][0]["name"] == TOOL.name
    assert requests[-1]["body"].get("tool_choice") == tool_choice
    assert main.provider == expected


def _searched(action: dict[str, Any], **extra: Any) -> dict[str, Any]:
    call = {"type": "web_search_call", "id": "ws_1", "status": "completed", "action": action}
    return {"id": "r", "status": "completed", "output": [call | extra, _MESSAGE]}


_SOURCES = _searched({"type": "search", "query": "q", "sources": [{"type": "url", "url": URL}]})
_CITED = {
    "id": "r",
    "status": "completed",
    "output": [
        {"type": "openrouter:web_search", "id": "st_1", "status": "completed"},
        {
            **_MESSAGE,
            "content": [
                {
                    "type": "output_text",
                    "text": "found",
                    "annotations": [{"type": "url_citation", "url": URL, "title": "News"}],
                }
            ],
        },
    ],
}
# Vendor, its chat address, where its documentation puts search, the tool, a documented reply.
SEARCHES = [
    ("openai", "/v1", "/v1/responses", {"type": "web_search"}, _SOURCES),
    ("azure_openai", "/openai/v1", "/openai/v1/responses", {"type": "web_search"}, _SOURCES),
    ("xai", "/v1", "/v1/responses", {"type": "web_search"}, _SOURCES),
    (
        "qwen",
        "/compatible-mode/v1",
        "/compatible-mode/v1/responses",
        {"type": "web_search"},
        _SOURCES,
    ),
    ("moonshot", "/v1", "/v1/responses", {"type": "web_search"}, _SOURCES),
    ("minimax", "/v1", "/v1/responses", {"type": "web_search"}, _CITED),
    (
        "doubao",
        "/api/v3",
        "/api/v3/responses",
        {"type": "web_search", "sources": ["doubao"]},
        _CITED,
    ),
    (
        "zhipu",
        "/api/paas/v4",
        "/api/v1/responses",
        {"type": "web_search"},
        _searched({"type": "search", "queries": ["q"]}, result=[{"title": "News", "link": URL}]),
    ),
    (
        "openrouter",
        "/api/v1",
        "/api/v1/responses",
        {"type": "openrouter:web_search"},
        _CITED,
    ),
    ("openai_compatible", "/v1", "/v1/responses", {"type": "web_search"}, _SOURCES),
]


@pytest.mark.parametrize(
    "provider,chat,search,tool,reply", SEARCHES, ids=[item[0] for item in SEARCHES]
)
async def test_the_vendor_searches_with_the_same_key(
    provider: str,
    chat: str,
    search: str,
    tool: dict[str, Any],
    reply: dict[str, Any],
    tmp_path: Path,
) -> None:
    """Q1 through the real bridge; paths, tools and replies are the vendors' documented ones."""
    with OneApiVendor({search: lambda _body: (200, reply)}) as vendor:
        environment = {
            "LLM_BASE_URL": vendor.origin + chat,
            "LLM_API_KEY": KEY,
            "LLM_MODEL": "vendor-model",
        }
        catalog = parse_model_profile_catalog(
            build_model_profiles(
                main_protocol="chat_completions",
                main_provider=provider,
                flash_enabled=False,
                environment=environment,
            ),
            environment=environment,
        )
        profile = effective_search_profile(catalog, "model", _main(catalog))
        bridge = NativeSearchBridge(
            profile=profile,
            credential=KEY,
            provider=create_model_provider(profile, KEY),
            state=BridgeState(tmp_path / "bridge.sqlite3"),
            extractor=DirectPageExtractor(
                state=BridgeState(tmp_path / "pages.sqlite3"), timeout_seconds=5
            ),
        )
        found = await bridge.search(WebSearchRequest(query="q"))
        await bridge.close()
        (sent,) = vendor.requests
    _save(
        f"search-{provider}",
        {"path": sent["path"], "body": sent["body"], "sources": [i.url for i in found.sources]},
    )
    assert [item.url for item in found.sources] == [URL]
    assert (sent["path"], sent["body"]["tools"]) == (search, [tool])
    assert sent["authorization"] == f"Bearer {KEY}"
    # Kimi documents only the web search values; a one-off search has nothing to continue.
    if provider != "openai":
        assert sent["body"]["include"] == ["web_search_call.action.sources"]


@pytest.mark.parametrize("provider", ["groq", "mistral", "siliconflow", "together"])
def test_a_vendor_without_search_gets_no_dead_connection(provider: str) -> None:
    """Q2: page reading and Yuki's own browser remain."""
    preset = next(item for item in PROVIDER_PRESETS if item.provider == provider)
    environment = {"LLM_BASE_URL": preset.default_base_url, "LLM_API_KEY": KEY, "LLM_MODEL": "m"}
    document = build_model_profiles(
        main_protocol="chat_completions",
        main_provider=provider,
        flash_enabled=False,
        environment=environment,
    )
    assert list(tomllib.loads(document)["profiles"]) == ["primary_agent"]


def _vector(body: dict[str, Any]) -> Any:
    size = body["dimensions"]
    return 200, {"data": [{"index": 0, "embedding": [1.0] + [0.0] * (size - 1)}]}


def test_setup_does_not_probe_unrequested_embeddings_and_speech(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """E1 and S1 at a relay: nothing about it is known before asking."""
    with OneApiVendor(
        {
            "/chat/completions": lambda _body: chat_answer("OK"),
            "/embeddings": _vector,
            "/audio/transcriptions": lambda _body: (200, {"text": ""}),  # silence, understood
        }
    ) as vendor:
        _environment, catalog = _install(tmp_path, monkeypatch, base_url=vendor.base_url)
        paths = [item["path"] for item in vendor.requests]
        keys = {item["authorization"] for item in vendor.requests}
    assert paths == ["/v1/chat/completions"]
    assert keys == {f"Bearer {KEY}"}
    assert catalog.embedding is None and catalog.asr is None
    _save("only-requested-chat", {"requests": paths})


def test_setup_leaves_out_what_the_key_does_not_offer(tmp_path: Path, monkeypatch: Any) -> None:
    """E2: the relay answers chat only."""
    with OneApiVendor({"/chat/completions": lambda _body: chat_answer("OK")}) as vendor:
        _environment, catalog = _install(tmp_path, monkeypatch, base_url=vendor.base_url)
    assert catalog.embedding is None and catalog.asr is None


@pytest.mark.parametrize("mode", ["native", "external", "both"])
def test_saved_search_choices_stay(mode: str) -> None:
    """U1: normalization runs on every start and save, also for deployed files."""
    profile = {
        "provider": "openai",
        "protocol": "responses",
        "base_url": "https://api.openai.com/v1",
        "api_key_env": "K",
        "model": "m",
        "capabilities": ["tools", "native_web_search"],
        "search_mode": mode,
    }
    document = {"profiles": {"main": profile}, "routes": {"chat_agent": "main"}}
    saved = normalize_model_search_document(document)["profiles"]["main"]
    assert saved["search_mode"] == mode
    assert tomllib.loads(f'mode = "{saved["search_mode"]}"') == {"mode": mode}


@pytest.mark.parametrize("declared", [False, True])
def test_setup_video_is_an_explicit_declaration(declared, tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / ".env.example").write_bytes((ROOT / ".env.example").read_bytes())
    (tmp_path / "config/SOUL.md").write_text("Test persona", encoding="utf-8")
    paths = SetupPaths(tmp_path)
    with OneApiVendor({"/chat/completions": lambda _: chat_answer("NOT orange")}) as vendor:
        configure(
            paths,
            DesktopConfiguration(
                protocol="chat_completions",
                provider="openai_compatible",
                base_url=vendor.base_url,
                api_key=KEY,
                model="vendor-model",
                **({"capabilities": ["image_input", "video_input"]} if declared else {}),
            ),
        )
    document = tomllib.loads(paths.model_profiles.read_text(encoding="utf-8"))
    capabilities = document["profiles"]["primary_agent"]["capabilities"]
    facts = {
        "image_input": "image_input" in capabilities,
        "video_input": "video_input" in capabilities,
        "videos_sent": sum("data:video" in json.dumps(item["body"]) for item in vendor.requests),
    }
    _save(f"setup-declared-{declared}", facts)
    assert facts["video_input"] is declared and facts["image_input"] is declared, facts
    assert facts["videos_sent"] == 0
