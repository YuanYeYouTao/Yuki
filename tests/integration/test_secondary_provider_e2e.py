"""Private management requests through two HTTP vendors and the real model bundle.

Failure cases before implementation:
* A secondary-only request rewrites the main chat profile, fallback order or search,
  or a migrated job silently falls back to the previous key.
* A working old auxiliary connection blocks migration, a key is copied into a
  public document, or the new connection disappears at the first restart.
* A rejected picture, speech or embedding request replaces a working service.
  Explicitly disabled connections must not be re-enabled or probed.
* A drawing preset overwrites another profile, a custom relay borrows the
  preset, or the operator is charged for a test drawing.
* The same credential written without a migration request changes existing routes.

Run pytest tests/integration/test_secondary_provider_e2e.py.
Evidence: test-results/command-secrets/secondary-*.json.
"""

import tomllib
from dataclasses import replace

import pytest
from tests.integration.test_auto_provider_e2e import _catalog, _vendor
from tests.integration.test_command_secrets_e2e import FIRST, _artifact, _clean
from tests.support.manage_scene import ManageScene
from tests.support.one_api_vendor import OneApiVendor, chat_answer, has_image, refusal

from yuki.deployment_setup import connection_check
from yuki.model_runtime.secrets import read_model_secrets
from yuki.services.commands import provider_input

_KEY = "sk-" + FIRST
_TASKS = ("memory_self_reflection", "memory_dream", "plugin_agent_session")
_EXTRA = """
[fallbacks]
chat_agent = ["second", "third"]
memory_dream = ["third"]
image_generation = ["second"]
[search]
mode = "disabled"
tavily_api_key_env = "SAVED_SEARCH_SECRET"
"""


def _scene(database, tmp_path):
    return ManageScene(database, tmp_path, names=("main", "second", "third"), extra=_EXTRA)


async def _old_connections(scene, *, enabled=True):
    for name in ("vision", "embedding", "asr"):
        await scene.admin(f"model connection add {name} main old-{name}")
        if not enabled:
            await scene.admin(f"model connection disable {name}")
    await scene.admin("model connection edit embedding query_instruct remember this")
    before = tomllib.loads(scene.profiles.read_text())
    for name in ("vision", "embedding", "asr"):
        assert before[name]["enabled"] is enabled
    assert before["embedding"]["query_instruct"] == "remember this"
    return before


async def _switch(scene, vendor, logs, *, target=None, secondary=True):
    address = target or vendor.base_url
    request = "把除了主会话以外的模型都换成这把密钥" if secondary else "只添加这把密钥"
    (result,) = await scene.say(
        f"{address} 的 API Key: {_KEY}，{request}。",
        [f"model onboard {address}" + (" --secondary" if secondary else "")],
    )
    _clean(scene.database, scene, logs.text)
    assert FIRST not in str(scene.vendor.requests) + scene.profiles.read_text()
    assert vendor.requests, result
    assert all(r["authorization"] == "Bearer " + _KEY for r in vendor.requests)
    assert not any("/images/" in request["path"] for request in vendor.requests)
    return tomllib.loads(scene.profiles.read_text()), str(result)


def _only_nonchat(before, after):
    def profile(document, name):
        item = document["profiles"][name]
        return {**item, "capabilities": set(item["capabilities"])}

    for name in ("main", "second", "third"):
        assert profile(before, name) == profile(after, name)
    assert before["search"] == after["search"]
    assert after["routes"]["chat_agent"] == "main"
    assert after["fallbacks"]["chat_agent"] == ["second", "third"]
    chosen = after["routes"]["memory_dream"]
    assert after["profiles"][chosen]["model"] == "sample"
    assert all(after["routes"][task] == chosen for task in _TASKS)
    assert not any(after["fallbacks"].get(task) for task in _TASKS)
    return chosen


async def test_secondary_routes_and_services_use_one_new_key_after_restart(
    database, tmp_path, caplog
):
    with _vendor("sample", "new-embedding", "new-transcribe") as vendor:
        async with _scene(database, tmp_path) as scene:
            before = await _old_connections(scene)
            after, report = await _switch(scene, vendor, caplog)
            chosen = _only_nonchat(before, after)
            assert after["routes"]["image_generation"] == "main"
            assert after["fallbacks"]["image_generation"] == ["second"]
            keys = read_model_secrets(scene.profiles)[1]
            alias = after["profiles"][chosen]["api_key_env"]
            assert keys[alias] == _KEY
            expected = {"vision": "sample", "embedding": "new-embedding", "asr": "new-transcribe"}
            for name, model in expected.items():
                assert after[name]["base_url"] == vendor.base_url
                assert after[name]["model"] == model
                assert after[name]["api_key_env"] == alias
            assert after["embedding"]["query_instruct"] == "remember this"
            assert "重启" in report and "画图" in report
            assert "old-embedding" in report and "new-embedding" in report
            await scene.close()
            await scene.start()
            catalog = scene.app.models.router.catalog
            assert catalog.routes["chat_agent"].chain == ("main", "second", "third")
            assert all(catalog.routes[task].profile_id == chosen for task in _TASKS)
            assert "维" in await scene.admin("memory embedding doctor")
            assert vendor.requests[-1]["body"]["model"] == "new-embedding"
            assert vendor.requests[-1]["authorization"] == "Bearer " + _KEY
            _artifact("secondary-active", {"routes": after["routes"], "connections": expected})


@pytest.mark.parametrize("disabled", [False, True])
async def test_secondary_never_breaks_unusable_or_disabled_services(
    database, tmp_path, caplog, disabled
):
    with OneApiVendor(
        {
            "/models": _catalog("sample"),
            "/chat/completions": lambda body: refusal() if has_image(body) else chat_answer("OK"),
        }
    ) as vendor:
        async with _scene(database, tmp_path) as scene:
            before = await _old_connections(scene, enabled=not disabled)
            after, report = await _switch(scene, vendor, caplog)
            _only_nonchat(before, after)
            assert all(after[n] == before[n] for n in ("asr", "embedding", "vision"))
            assert all(label in report for label in ("向量", "语音", "视觉", "画图"))
            calls = {r["path"] for r in vendor.requests}
            assert ("/v1/embeddings" in calls) is not disabled
            assert ("/v1/audio/transcriptions" in calls) is not disabled
            _artifact(
                f"secondary-preserved-{disabled}", {"disabled": disabled, "calls": sorted(calls)}
            )


async def test_secondary_vendor_draw_preset_no_paid_image_or_profile_overwrite(
    database, tmp_path, caplog, monkeypatch
):
    preset = next(p for p in provider_input.PROVIDER_PRESETS if p.provider == "siliconflow")
    image = preset.image_defaults.model
    with _vendor("sample", image) as vendor:
        loopback = replace(
            preset,
            default_base_url=vendor.base_url,
            embedding_defaults=replace(preset.embedding_defaults, base_url=vendor.base_url),
        )
        for module in (provider_input, connection_check):
            monkeypatch.setattr(module, "PROVIDER_PRESETS", (loopback,))
        names = ("main", "second", "third", "siliconflow_image")
        async with ManageScene(database, tmp_path, names=names, extra=_EXTRA) as scene:
            before = tomllib.loads(scene.profiles.read_text())
            after, report = await _switch(scene, vendor, caplog, target="siliconflow")
            chosen = _only_nonchat(before, after)
            assert after["profiles"]["siliconflow_image"]["model"] == "siliconflow_image-model"
            drawing = after["profiles"][after["routes"]["image_generation"]]
            assert drawing["model"] == image
            assert drawing["api_key_env"] == after["profiles"][chosen]["api_key_env"]
            assert not after["fallbacks"].get("image_generation")
            assert "未试画" in report and image in report
            _artifact("secondary-paint", {"drawing": image, "charged_drawings": 0})


async def test_onboard_without_migration_keeps_routes_and_connections(database, tmp_path, caplog):
    with _vendor("sample") as vendor:
        async with _scene(database, tmp_path) as scene:
            before = await _old_connections(scene)
            after, _ = await _switch(scene, vendor, caplog, secondary=False)
            assert any(p["model"] == "sample" for p in after["profiles"].values())
            for key in ("routes", "fallbacks", "embedding", "asr", "vision", "search"):
                assert before[key] == after[key]
            _artifact("secondary-not-requested", {"unchanged": before["routes"]})


async def test_existing_api_without_declared_tools_keeps_plugin_route(
    database, tmp_path, caplog, monkeypatch
):
    # A compatible memory migration must not be discarded because this saved
    # profile cannot serve plugin sessions without changing its declaration.
    monkeypatch.setenv("SAVED_SECONDARY_TEST", _KEY)
    with _vendor("sample") as vendor:
        extra = (
            _EXTRA
            + f"""
[profiles.private_api]
provider = "openai_compatible"
base_url = "{vendor.base_url}"
model = "sample"
api_key_env = "SAVED_SECONDARY_TEST"
timeout_seconds = 5
max_retries = 0
default_temperature = 0.7
default_max_output_tokens = 2048
capabilities = []
"""
        )
        async with ManageScene(
            database, tmp_path, names=("main", "second", "third"), extra=extra
        ) as scene:
            (result,) = await scene.say(
                "主聊天不动，其他能换的都切到 private_api", ["model secondary private_api"]
            )
            after = tomllib.loads(scene.profiles.read_text())
            assert after["routes"]["memory_dream"] == "private_api", result
            assert after["routes"]["memory_self_reflection"] == "private_api"
            assert after["routes"]["plugin_agent_session"] == "main"
            assert after["routes"]["chat_agent"] == "main"
            assert after["profiles"]["private_api"]["capabilities"] == []
            assert "插件" in str(result) and "tools" in str(result)
            _clean(database, scene, caplog.text)
            _artifact("secondary-declared-capabilities", {"routes": after["routes"]})
