"""Real operator entry and a local vendor for key-only provider onboarding.

Failure cases defined before implementation:
- Unmistakable key or a quoted key gets sent to a model, ledger or logger; a group
  or ordinary member contacts the vendor. A short unrelated conversation gets swallowed.
- A generic key is sent to multiple vendors or routed by guesswork. Pending state
  crosses actors, gets replayed, survives cancellation or restart or uses a superseded key.
- A pre-existing profile is overwritten. A vendor with no list cannot be completed
  with only the model ID. Failed discovery exposes errors or writes half a bundle.
- Discovery echoes the key as an ID, or a duplicate follow-up issues a second paid probe.

Reproduce with pytest tests/integration/test_private_provider_entry_e2e.py -q
"""

import tomllib
from dataclasses import replace

from tests.integration.test_command_secrets_e2e import FIRST, SECOND, _artifact, _clean
from tests.support.manage_scene import MEMBER, OWNER, YUKI, ManageScene
from tests.support.one_api_vendor import OneApiVendor, chat_answer

from yuki.model_runtime.secrets import model_secrets_path, read_model_secrets
from yuki.services.commands import provider_input

_GENERIC = "sk-" + FIRST
_SPECIFIC = "gsk_" + SECOND


def _models(*ids):
    return 200, {"object": "list", "data": [{"id": model} for model in ids]}


async def _send(scene, text, **options):
    await scene.deliver(scene.event(text, **options))
    return scene.sent()[-1]


def _vendor(ids):
    return OneApiVendor(
        {"/models": lambda _: _models(*ids), "/chat/completions": lambda _: chat_answer("OK")}
    )


async def test_private_key_only_onboarding(database, tmp_path, monkeypatch, caplog):
    with _vendor(["sample"]) as vendor:
        preset = next(p for p in provider_input.PROVIDER_PRESETS if p.provider == "groq")
        monkeypatch.setattr(
            provider_input, "PROVIDER_PRESETS", (replace(preset, default_base_url=vendor.base_url),)
        )
        async with ManageScene(database, tmp_path, names=("main", "groq")) as scene:
            before = tomllib.loads(scene.profiles.read_text())
            await _send(scene, _SPECIFIC, group=True)
            await _send(scene, _SPECIFIC, user=MEMBER)
            assert not vendor.requests and not scene.chats
            original = scene.event(_SPECIFIC)
            await scene.deliver(original)
            assert "撤回" in scene.sent()[-1]
            assert "sample" in scene.sent()[-1]
            after = tomllib.loads(scene.profiles.read_text())
            assert before["routes"] == after["routes"]
            assert before["profiles"]["groq"]["model"] == after["profiles"]["groq"]["model"]
            (name,) = (
                n for n, profile in after["profiles"].items() if profile["model"] == "sample"
            )
            assert after["profiles"][name]["provider"] == "groq"
            assert vendor.requests[0]["path"] == "/v1/models"
            assert any(r["method"] == "POST" for r in vendor.requests)
            assert all(r["authorization"] == "Bearer " + _SPECIFIC for r in vendor.requests)
            count = len(vendor.requests)
            await scene.deliver(original)
            assert len(vendor.requests) == count and not scene.chats
            await scene.say(
                "看看状态", ["model keys"], quote=(OWNER, f"[CQ:at,qq={YUKI}] {_SPECIFIC}")
            )
            _clean(database, scene, caplog.text)
            _artifact("auto-key-only", {"provider": "groq", "name": name, "requests": count})


async def test_generic_key_waits_for_same_operator_only(database, tmp_path, caplog):
    with _vendor(["sample"]) as vendor:
        async with ManageScene(database, tmp_path) as scene:
            follow = f"/ai secret use {vendor.base_url}"
            assert "/ai secret use" in await _send(scene, _GENERIC)
            await _send(scene, follow, user=MEMBER)
            await _send(scene, follow, group=True)
            assert not scene.chats and not vendor.requests
            assert not model_secrets_path(scene.profiles).exists()
            await _send(scene, f"/ai secret auto {SECOND}")
            await _send(scene, "/ai secret cancel")
            await _send(scene, follow)
            assert not vendor.requests
            await _send(scene, _GENERIC)
            await scene.close()
            await scene.start()
            await _send(scene, follow)
            assert not vendor.requests
            await _send(scene, _GENERIC)
            await _send(scene, f"/ai secret auto {SECOND}")
            await _send(scene, "/ai secret use wrong-provider")
            assert not vendor.requests
            event = scene.event(follow)
            await scene.deliver(event)
            assert "sample" in scene.sent()[-1]
            assert vendor.requests and all(
                r["authorization"] == "Bearer " + SECOND for r in vendor.requests
            )
            count = len(vendor.requests)
            await scene.deliver(event)
            await _send(scene, follow)
            assert len(vendor.requests) == count
            assert list(read_model_secrets(scene.profiles)[1].values()) == [SECOND]
            assert not scene.chats
            _clean(database, scene, caplog.text)
            _artifact("auto-key-pending", {"isolated": True, "consumed": True, "requests": count})


async def test_missing_model_only_asks_for_model_and_never_redirects(database, tmp_path, caplog):
    with _vendor([]) as vendor, _vendor(["other"]) as other:
        async with ManageScene(database, tmp_path) as scene:
            ask = await _send(scene, f"/ai secret auto {vendor.base_url} {_GENERIC}")
            assert "/ai secret use" in ask and "型号" in ask
            assert not model_secrets_path(scene.profiles).exists()
            await _send(scene, f"/ai secret use {other.base_url} sample")
            assert not other.requests
            reply = await _send(scene, "/ai secret use sample")
            assert "sample" in reply
            assert sum(r["method"] == "GET" for r in vendor.requests) == 1
            assert any(r["body"].get("model") == "sample" for r in vendor.requests)
            _clean(database, scene, caplog.text)
            _artifact("auto-key-model", {"prompt": True, "single_vendor": True})


async def test_discovery_cannot_store_a_reflected_key(database, tmp_path, caplog):
    with _vendor([f"model-{FIRST}"]) as vendor:
        async with ManageScene(database, tmp_path) as scene:
            before = scene.profiles.read_bytes()
            await _send(scene, f"/ai secret auto {vendor.base_url} {FIRST}")
            assert scene.profiles.read_bytes() == before
            assert not model_secrets_path(scene.profiles).exists()
            assert not any(r["method"] == "POST" for r in vendor.requests)
            _clean(database, scene, caplog.text)
            _artifact("auto-key-echo", {"saved": False})


async def test_catalog_first_model_unavailable_or_usage_reported(database, tmp_path, caplog):
    """Only an explicit, unbilled model rejection permits moving to the next listing."""
    async with ManageScene(database, tmp_path) as scene:
        for charged in (True, False):

            def answer(body, charged=charged):
                if body["model"] != "unavailable":
                    return chat_answer("OK")
                failure = {"error": {"code": "model_not_found", "message": "no such model"}}
                if charged:
                    failure["usage"] = {"prompt_tokens": 2, "total_tokens": 2}
                return 404, failure

            with OneApiVendor(
                {
                    "/models": lambda _: _models("unavailable", "offered"),
                    "/chat/completions": answer,
                }
            ) as vendor:
                reply = await _send(scene, f"/ai secret auto {vendor.base_url} {FIRST}")
                attempts = [
                    r["body"]["model"]
                    for r in vendor.requests
                    if r["path"].endswith("chat/completions")
                ]
                if charged:
                    assert attempts == ["unavailable"]
                    assert not model_secrets_path(scene.profiles).exists()
                else:
                    assert attempts[:2] == ["unavailable", "offered"]
                    assert "offered" in reply
        _clean(database, scene, caplog.text)
        _artifact("auto-key-unavailable", {"uncharged": attempts, "stopped_on_usage": True})
