"""Non-chat connections through the actual chat tool, management writer and runtime.

Failure cases before implementation:
* Global search changes replace the main chat or the wrong profile; changing a model
  silently removes Tavily credentials, or a saved mode is confused with the live one.
* Disabled or newly added services ignore the saved connection after restart. Address
  indirections are persisted as plaintext; editing vector options loses spaces or types.
* Changing the observer loses its endpoint, credentials, selected connection, response
  revision or timeout. Deleting a connection deletes a credential or another section.
* Members can modify settings; unrecognized fields, protocol, account type, references,
  numbers or shapes reach disk. Read-only requests issue probes or expose secrets.

Run: uv run --extra dev pytest -q tests/integration/test_yuki_model_auxiliary_e2e.py
Artifact: test-results/yuki-model-auxiliary-e2e.json
"""

import json
import tomllib
from pathlib import Path

import pytest
import tomlkit
from tests.integration.test_yuki_model_switch_e2e import RESPONSES_PROFILE
from tests.support.manage_scene import MEMBER, ManageScene

from yuki.model_runtime.provider_presets import chatgpt_plan_profiles
from yuki.model_runtime.secrets import encode_model_secrets, model_secrets_path

RESULTS = {}
ARTIFACT = Path(__file__).resolve().parents[2] / "test-results" / "yuki-model-auxiliary-e2e.json"
ALIAS = "TEST_AUXILIARY_CREDENTIAL"
SECRET = "only-the-local-server-knows"


@pytest.fixture(scope="module", autouse=True)
def _artifact():
    yield
    ARTIFACT.parent.mkdir(exist_ok=True, parents=True)
    ARTIFACT.write_text(json.dumps(RESULTS, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def _saved(scene):
    return tomllib.loads(scene.profiles.read_text())


def _private(scene, values):
    for marker in (ALIAS, SECRET, "127.0.0.1", "AUX_PRIVATE_ENDPOINT", "private_plan"):
        assert marker not in str(values)
    assert not scene.probes


async def test_search_defaults_and_named_profile_survive_restart(database, tmp_path):
    extra = RESPONSES_PROFILE.format(base="http://127.0.0.1:1")
    extra += f'[search]\nmode = "native"\ntavily_api_key_env = "{ALIAS}"\n'
    async with ManageScene(database, tmp_path, names=("main", "spare"), extra=extra) as scene:
        main_search = scene.app.models.router.catalog.profiles["main"].search_connection
        default, own, shown = await scene.say(
            "只改备用的联网连接",
            ["model search default wide", "model search profile spare wide bridge", "model search"],
        )
        assert default.get("success") and own.get("success"), (default, own)
        assert shown["default"] == "wide"
        assert shown["profiles"]["spare"] == {"connection": "wide", "mode": "bridge"}
        doc = _saved(scene)
        assert doc["profiles"]["spare"]["search_connection"] == "wide"
        assert main_search and main_search not in doc["profiles"]
        assert "search_connection" not in doc["profiles"]["main"]
        assert scene.app.models.router.catalog.search_connection == "wide"
        for _ in range(2):
            await scene.admin("model search profile main auto")
            assert set(_saved(scene)["profiles"]) == {"main", "wide", "spare"}
        await scene.admin("model search default auto")
        assert scene.app.models.router.catalog.profiles["main"].search_connection == main_search
        await scene.admin("model search default wide")
        await scene.admin("model edit spare timeout_seconds 11")
        assert _saved(scene)["profiles"]["spare"]["timeout_seconds"] == 11
        await scene.close()
        await scene.start()
        catalog = scene.app.models.router.catalog
        assert catalog.search_connection == "wide"
        assert catalog.profiles["main"].search_connection is None
        assert catalog.profiles["spare"].search_connection == "wide"
        assert set(catalog.profiles) == {"main", "spare", "wide"}
        assert doc["routes"]["chat_agent"] == "main"
        (enabled,) = await scene.say("切换已启用的联网模式", ["model search mode both"])
        assert "重启" not in enabled["change"]["effective"]
        assert scene.app.settings.web.mode.value == "both"
        edited = await scene.say(
            "关闭联网，切换默认后端",
            ["model search mode disabled", "model search backend tavily", "model search show"],
        )
        assert "重启" in edited[0]["change"]["effective"]
        assert scene.app.settings.web.mode.value == "both"
        assert edited[-1]["mode"] == "disabled" and edited[-1]["backend"] == "tavily"
        assert _saved(scene)["search"]["tavily_api_key_env"] == ALIAS
        assert scene.app.models.router.catalog.search.mode == "both"
        await scene.close()
        await scene.start()
        assert scene.app.models.router.catalog.search.mode == "disabled"
        await scene.admin("model search profile spare auto")
        await scene.admin("model search default auto")
        restored = _saved(scene)
        assert "search_connection" not in restored["profiles"]["spare"]
        assert "search_connection" not in restored
        _private(scene, [default, own, shown, edited])
        RESULTS["search"] = edited[-1]


async def test_independent_connections_restart_edit_disable_and_remove(
    database, tmp_path, monkeypatch
):
    monkeypatch.setenv("AUX_PRIVATE_ENDPOINT", "http://127.0.0.1:2/v1")
    monkeypatch.setenv(ALIAS, SECRET)
    async with ManageScene(database, tmp_path, names=("main", "api")) as scene:
        source = _saved(scene)
        api = source["profiles"]["api"]
        api.update(base_url_env="AUX_PRIVATE_ENDPOINT", api_key_env=ALIAS)
        del api["base_url"]
        scene.profiles.write_text(tomlkit.dumps(source))
        edits = await scene.say(
            "建立独立视觉、语音和向量连接",
            [
                "model connection add vision api look",
                "model connection add asr api voice",
                "model connection add embedding api memories",
                "model connection edit asr protocol audio_transcriptions",
                "model connection edit embedding provider openai_compatible",
                "model connection edit embedding dimensions 512",
                "model connection edit embedding query_instruct find useful facts",
                "model connection edit vision model look2",
                "model connection disable vision",
                "model connection show",
            ],
        )
        for reply in edits[:-1]:
            assert reply.get("success") and "重启" not in reply["change"]["effective"], reply
        _private(scene, edits)
        saved = _saved(scene)
        assert "127.0.0.1:2" not in scene.profiles.read_text()
        assert SECRET not in scene.profiles.read_text()
        for kind in ("asr", "vision", "embedding"):
            assert saved[kind]["api_key_env"] == ALIAS
            assert saved[kind]["base_url_env"] == "AUX_PRIVATE_ENDPOINT"
        assert edits[-1]["vision"]["enabled"] is False
        assert edits[-1]["embedding"]["query_instruct"] == "find useful facts"
        assert saved["embedding"]["document_template_version"] == 2
        assert "索引" in str(edits[5]["change"])
        for invalid in ("document_template_version 3", "provider qwen_dashscope", "dimensions 0"):
            await scene.admin(f"model connection edit embedding {invalid}")
            assert _saved(scene) == saved
        catalog = scene.app.models.router.catalog
        assert catalog.vision.model == "look2" and not catalog.vision.enabled
        assert catalog.asr.protocol == "audio_transcriptions"
        assert scene.app.memory_embeddings.dimensions == 512
        await scene.close()
        await scene.start()
        catalog = scene.app.models.router.catalog
        assert catalog.vision.model == "look2" and not catalog.vision.enabled
        assert catalog.asr.protocol == "audio_transcriptions"
        assert catalog.asr.base_url == "http://127.0.0.1:2/v1"
        assert scene.app.memory_embeddings.dimensions == 512
        await scene.admin("model connection enable vision")
        assert _saved(scene)["vision"]["enabled"]
        await scene.admin("model connection delete asr")
        final = _saved(scene)
        assert "asr" not in final and scene.app.models.router.catalog.asr is None
        assert set(final["profiles"]["api"].pop("capabilities")) == set(api.pop("capabilities"))
        assert final["profiles"]["api"] == api
        RESULTS["connections"] = edits[-1]


async def test_semantic_changes_hot_reload_only_the_selected_connection(database, tmp_path):
    extra = f"""
[semantic_observation]
route = "first"
[semantic_observation.connections.first]
provider = "custom"
api_key_env = "{ALIAS}"
endpoint = "http://127.0.0.1:1/observe"
request_model = "observe-1"
response_model = "observe-1-remote"
"""
    keys = model_secrets_path(tmp_path / "models.toml")
    original = encode_model_secrets({ALIAS: SECRET})
    keys.write_bytes(original)
    keys.chmod(0o600)
    async with ManageScene(database, tmp_path, extra=extra) as scene:
        replies = await scene.say(
            "复制一条接话连接，设置模型和超时，然后切换",
            [
                "model semantic add second first observer",
                "model semantic edit second request_model observe-2",
                "model semantic edit second response_model observe-2-remote",
                "model semantic edit second timeout_seconds 9.5",
                "model semantic use second",
                "model semantic show",
            ],
        )
        _private(scene, replies)
        for reply in replies[:-1]:
            assert reply.get("success") and "立即" in reply["change"]["effective"], reply
        assert replies[-1]["route"] == "second"
        loaded = scene.app.semantic_participation.semantic_loaded_for_compare()
        assert loaded["route"] == "second"
        first, second = (loaded["connections"][key] for key in ("first", "second"))
        assert second == {
            **first,
            "request_model": "observe-2",
            "response_model": "observe-2-remote",
            "timeout_seconds": 9.5,
        }
        await scene.admin("model semantic delete second")
        assert "second" in _saved(scene)["semantic_observation"]["connections"]
        await scene.admin("model connection add asr main voice")
        cleared, pending = await scene.say(
            "更改语音后关闭接话连接", ["model semantic use none", "model semantic"]
        )
        assert "立即" in cleared["change"]["effective"]
        assert pending["matches_loaded"] is True and pending["route"] == "none"
        await scene.admin("model semantic delete second")
        section = _saved(scene)["semantic_observation"]
        assert not section["route"] and list(section["connections"]) == ["first"]
        assert keys.read_bytes() == original
        RESULTS["semantic"] = replies[-1]


async def test_members_invalid_arguments_and_credentials_do_not_write(database, tmp_path):
    extra = tomlkit.dumps(
        {
            "oauth_accounts": {"private_plan": {}},
            "profiles": {"plan": {**chatgpt_plan_profiles()[0], "oauth_account": "private_plan"}},
            "asr": {"model": "voice", "base_url": "http://127.0.0.1:1"},
            "semantic_observation": {
                "route": "one",
                "connections": {"one": {"provider": "jev", "request_model": "first"}},
            },
        }
    )
    async with ManageScene(database, tmp_path, extra=extra) as scene:
        original = scene.profiles.read_bytes()
        denied = await scene.say(
            "改一下",
            [
                "model search mode disabled",
                "model connection disable asr",
                "model semantic use none",
            ],
            user=MEMBER,
        )
        assert all(row["error"] == "superuser_required" for row in denied), denied
        invalid = [
            "model search mode maybe",
            "model search backend other",
            "model search default no",
            "model search profile no main",
            "model search profile main no",
            "model search profile main main nope",
            "model connection add vision plan test",
            "model connection add asr main overwrite",
            "model connection enable embedding",
            "model connection edit asr protocol invalid",
            "model connection edit asr api_key_env bad",
            "model connection edit asr base_url bad",
            "model connection edit asr model too many",
            "model connection delete search",
            "model semantic add one one dup",
            "model semantic edit one timeout_seconds nan",
            "model semantic edit one endpoint bad",
            "model semantic use missing",
            "model semantic delete one",
            "model semantic add two missing name",
        ]
        bad = [await scene.admin(item) for item in invalid]
        assert all(reply and '"success": true' not in reply for reply in bad)
        assert scene.profiles.read_bytes() == original
        _private(scene, [denied, bad])
        RESULTS["refusals"] = {"member": len(denied), "invalid": len(bad)}


async def test_missing_credentials_cannot_prevent_restart(database, tmp_path):
    async with ManageScene(database, tmp_path, overrides={"web_mode": "disabled"}) as scene:
        changed = await scene.admin("model connection add embedding main index")
        assert "重启" not in changed
        assert scene.app.models.router.catalog.embedding.model == "index"
        await scene.admin("model search backend tavily")
        before = _saved(scene)
        assert before["embedding"]["provider"] == "openai_compatible"
        assert before["search_backend"] == "tavily"
        await scene.admin("model connection edit embedding provider qwen_dashscope")
        await scene.admin("model search mode tavily")
        after = _saved(scene)
        assert after["embedding"]["provider"] == "qwen_dashscope"
        assert after["search"]["mode"] == "tavily"
        await scene.close()
        await scene.start()
        assert scene.app.models.router.catalog.embedding.model == "index"
        assert scene.app.memory_embeddings.provider is None
        assert scene.app.models.router.catalog.search.mode == "tavily"
        RESULTS["restart"] = {"saved_without_keys": True, "embedding_dispatched": False}


async def test_live_connection_does_not_mask_bad_search_route(database, tmp_path):
    async with ManageScene(database, tmp_path) as scene:
        await scene.admin("model connection add asr main voice")
        original = _saved(scene)
        assert "asr" in original
        # The current Chat Completions connection cannot serve native search requests.
        await scene.admin("model search profile main main bridge")
        assert _saved(scene) == original
        RESULTS["interleaved"] = {"invalid_search_refused": True}
