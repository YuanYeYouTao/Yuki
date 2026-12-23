"""E2E: one configured model API gives a new installation everything Yuki can do.

Both setups used to write a reduced Yuki: pictures were dropped, search and page reading
were off at most vendors, long replies were cut, and with several vendors the very first
message could not be sent at all.

The real ``yuki setup desktop-configure`` over a loopback vendor that knows one key, the
real provider presets, catalog, adapters and search bridge.

Failure cases, written before the change:
  F1  a vendor's preset with the defaults setup writes refuses its own first request
      (Moonshot, Zhipu and MiniMax have no reasoning effort, setup asked for one);
  F2  the OpenAI preset picks an interface on which its current models refuse tools;
  I1  pictures are dropped although the configured model reads them;
  I2  a model that refuses pictures is declared to read them, and every message with a
      picture fails;
  I3  an address that does not answer during setup decides the ability, or stops setup;
  I4  a rejected key is mistaken for a model without pictures;
  I5  setup sends more than a few tiny requests, or a real picture or name of the user;
  L1  a new installation keeps the smaller output limit and the shorter timeout;
  L2  a model with a lower output limit refuses every request because of the larger one;
  W1  search or page reading is off because the address is a relay;
  W2  a relay that cannot search breaks the chat request itself;
  W3  page reading disappears because the model searches on its own;
  Q1  a vendor's own search is asked in a form its documentation does not accept, or its
      documented reply gives no source;
  Q2  a vendor without any search gets a connection that can only fail;
  E1  recall by meaning stays off although the same key offers embeddings;
  E2  an embedding or speech model the account does not have is written down anyway;
  S1  voice messages stay unread although the same key transcribes;
  K1  the key is sent to a host other than the one the user entered;
  U1  a saved explicit search choice changes on upgrade.

Facts go to ``test-results/one-api-full-ability/<case>.json`` without ports or timings.
"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from tests.support.one_api_vendor import OneApiVendor, chat_answer, has_image, refusal

from yuki.config import Settings
from yuki.deployment_setup.desktop import DesktopConfiguration, configure
from yuki.deployment_setup.service import EnvironmentDocument, SetupPaths, build_model_profiles
from yuki.domain.messages import ChatMessage, ChatRequest, ChatTool
from yuki.model_runtime.executor import _profile_request
from yuki.model_runtime.models import ModelCapability, ModelProfile, ModelTask
from yuki.model_runtime.pool import ModelClientPool, create_model_provider
from yuki.model_runtime.profiles import ModelProfileCatalog, parse_model_profile_catalog
from yuki.model_runtime.provider_presets import PROVIDER_PRESETS, ProviderPreset
from yuki.model_runtime.search_defaults import normalize_model_search_document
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **connection: str
) -> tuple[dict[str, str], ModelProfileCatalog]:
    """Run the one-click setup in a fresh deployment directory and load what it wrote."""
    (tmp_path / ".env.example").write_bytes((ROOT / ".env.example").read_bytes())
    (tmp_path / "config").mkdir()
    (tmp_path / "config/SOUL.md").write_bytes((ROOT / "config/SOUL.md").read_bytes())
    monkeypatch.chdir(tmp_path)
    paths = SetupPaths(tmp_path)
    body = {"protocol": "chat_completions", "api_key": KEY, "model": "vendor-model", **connection}
    assert configure(paths, DesktopConfiguration.model_validate(body))["configured"] is True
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
    request = _profile_request(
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


def _only_text(body: dict[str, Any]) -> Any:
    return refusal() if has_image(body) else chat_answer("OK")


def _small_output(body: dict[str, Any]) -> Any:
    if body["max_tokens"] > 8192:
        return refusal(message="max_tokens must be at most 8192")
    return chat_answer("OK")


@pytest.mark.parametrize(
    "case,answer,pictures,output",
    [
        ("reads_pictures", lambda _body: chat_answer("OK"), True, 32768),
        ("text_only", _only_text, False, 32768),
        (
            "text_only_as_server_error",
            lambda b: _only_text(b) if not has_image(b) else refusal(500),
            False,
            32768,
        ),
        ("small_output_limit", _small_output, True, 8192),
        ("rejected_key", lambda _body: refusal(401, "invalid api key"), True, 32768),
        ("rate_limited", lambda _body: refusal(429, "slow down"), True, 32768),
        ("refuses_everything", lambda _body: refusal(400, "no such model"), True, 32768),
    ],
)
def test_setup_learns_from_one_tiny_request(
    case: str, answer: Any, pictures: bool, output: int, tmp_path: Path, monkeypatch: Any
) -> None:
    with OneApiVendor({"/chat/completions": answer}) as vendor:
        environment, catalog = _install(tmp_path, monkeypatch, base_url=vendor.base_url)
        asked = [item for item in vendor.requests if item["path"].endswith("completions")]
    # The one that shows a video has its cases in test_native_video_e2e.py.
    sent = [item for item in asked if "data:video/" not in json.dumps(item["body"])]
    main = _main(catalog)
    facts = {
        "videos": len(asked) - len(sent),
        "requests": [
            {
                "picture": has_image(item["body"]),
                "max_tokens": item["body"].get("max_tokens"),
                "tools": len(item["body"].get("tools", [])),
                "characters": sum(
                    len(part.get("text", ""))
                    for message in item["body"]["messages"]
                    for part in (
                        message["content"]
                        if isinstance(message["content"], list)
                        else [{"text": message["content"]}]
                    )
                ),
            }
            for item in sent
        ],
        "image_input": ModelCapability.IMAGE_INPUT in main.capabilities,
        "max_output_tokens": main.default_max_output_tokens,
        "timeout_seconds": main.timeout_seconds,
        "web_mode": environment["WEB_MODE"],
    }
    _save(f"setup-{case}", facts)
    assert facts["image_input"] is pictures, facts  # I1, I2, I4
    assert facts["max_output_tokens"] == output, facts  # L1, L2
    assert facts["timeout_seconds"] == 600, facts  # L1
    assert 1 <= len(sent) <= 4 and facts["videos"] <= 1, facts  # I5
    assert all(item["characters"] < 40 for item in facts["requests"]), facts  # I5
    assert {item["authorization"] for item in sent} == {f"Bearer {KEY}"}  # K1
    # The check is the request a chat would send, or it proves nothing about the chat.
    assert all(item["tools"] == 1 for item in facts["requests"]), facts
    assert _first_request(main)["max_tokens"] == output


def test_setup_without_an_answer_keeps_every_ability(tmp_path: Path, monkeypatch: Any) -> None:
    """I3: nobody listens at the address while the desktop installs."""
    with OneApiVendor({}) as vendor:
        address = vendor.base_url
    _environment, catalog = _install(tmp_path, monkeypatch, base_url=address)
    main = _main(catalog)
    assert ModelCapability.IMAGE_INPUT in main.capabilities
    assert main.default_max_output_tokens == 32768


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


def test_setup_connects_embeddings_and_speech_the_key_offers(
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
        address = vendor.base_url
    assert sorted(set(paths)) == [
        "/v1/audio/transcriptions",
        "/v1/chat/completions",
        "/v1/embeddings",
    ]
    assert keys == {f"Bearer {KEY}"}
    assert catalog.embedding is not None and catalog.asr is not None
    for connection in (catalog.embedding, catalog.asr):
        assert (connection.base_url, connection.api_key_env) == (address, "LLM_API_KEY")
    _save(
        "same-key-connections",
        {
            "embedding": catalog.embedding.model_dump(mode="json", exclude={"base_url"}),
            "asr": catalog.asr.model_dump(mode="json", exclude={"base_url"}),
        },
    )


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
