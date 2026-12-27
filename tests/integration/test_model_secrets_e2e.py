"""Private operator message → admission → model bundle → real local HTTP requests.

Failures to cover before implementation:
* Group, member, ordinary management command, malformed input or unknown target can write.
* Raw input, quote or rejection escapes to the model, ledger, reply, trace or logs.
* Rotation alters another profile sharing an alias, breaks unrelated routes or leaves
  multiple versions of an exclusively held credential. Duplicate delivery rolls it back.
* A first-time embedding setup can't start, overwrites a connection, accepts a URL with
  credentials or doesn't send the saved key after restart. A test reports success without
  reaching the endpoint. Personal key listing or model status exposes credentials.
* Auxiliary connection keys are confused with profile keys, Tavily or semantic settings.

Reproduce with pytest tests/integration/test_model_secrets_e2e.py.
"""

import json
import tomllib

from tests.integration.test_command_secrets_e2e import FIRST, SECOND, _artifact, _clean
from tests.support.manage_scene import MEMBER, OWNER, YUKI, ManageScene

from yuki.model_runtime.secrets import model_secrets_path, read_model_secrets


async def _private(scene, command, **options):
    await scene.deliver(scene.event(f"/ai secret {command}", **options))
    return scene.sent()[-1]


async def test_key_rotation_keeps_original_connection_and_receipts(database, tmp_path, caplog):
    async with ManageScene(database, tmp_path) as scene:
        before = scene.profiles.read_bytes()
        raw = f"model main {FIRST}"
        assert "私聊" in await _private(scene, raw, group=True)
        assert "超级管理员" in await _private(scene, raw, user=MEMBER)
        for line in (
            "model main",
            f"model missing {FIRST}",
            f"connection missing {FIRST}",
            f"semantic missing {FIRST}",
            f"model main {FIRST}\n{SECOND}",
        ):
            assert "已保存" not in await _private(scene, line)
        assert scene.profiles.read_bytes() == before
        sidecar = model_secrets_path(scene.profiles)
        assert not sidecar.exists()
        original = scene.event("/ai secret " + raw)
        await scene.deliver(original)
        assert "已保存" in scene.sent()[-1] and "撤回" in scene.sent()[-1]
        assert not scene.chats
        assert sidecar.stat().st_mode & 0o777 == 0o600
        await scene.admin("model add sibling main other-model")
        await _private(scene, f"model main {SECOND}")
        await scene.deliver(original)
        await scene.admin("model test sibling")
        assert scene.vendor.requests[-1]["authorization"] == "Bearer " + FIRST
        await scene.admin("model test main")
        assert scene.vendor.requests[-1]["authorization"] == "Bearer " + SECOND
        await _private(scene, f"model main {SECOND}")
        assert len(read_model_secrets(scene.profiles)[1]) == 2
        assert "没有密钥" in await scene.admin("secret list")
        assert "超级管理员" in await scene.admin("model keys", user=MEMBER)
        assert "私聊" in await scene.admin("model keys", group=True)
        (status,) = await scene.say(
            "看看模型密钥配置", ["model keys"], quote=(OWNER, "/ai secret " + raw)
        )
        assert status["model"]["main"] == "已保存"
        assert FIRST not in scene.profiles.read_text() and SECOND not in scene.profiles.read_text()
        _clean(database, scene, caplog.text)
        _artifact(
            "model-rotation", {"private": True, "profiles": status["model"], "isolated": True}
        )


async def test_embedding_bootstrap_and_private_rotation(database, tmp_path, caplog):
    async with ManageScene(database, tmp_path) as scene:
        scene.answers["/embeddings"] = lambda body: (
            200,
            {"data": [{"index": 0, "embedding": [0.25] * body["dimensions"]}]},
        )
        url = scene.vendor.base_url
        for address, dims in (
            (url, "0"),
            (url, "bad"),
            (url + "?key=" + FIRST, "8"),
            ("http://user:pass@localhost/v1", "8"),
        ):
            assert "已保存" not in await _private(scene, f"embedding {address} mem {dims} {FIRST}")
        assert not model_secrets_path(scene.profiles).exists()
        command = f"embedding {url} mem 8 {FIRST}"
        reply = await _private(scene, command)
        assert "已保存" in reply and "重启" in reply
        assert "已有" in await _private(scene, command)
        assert "重启" in await _private(scene, f"connection embedding {SECOND}")
        assert not scene.vendor.requests
        assert list(read_model_secrets(scene.profiles)[1].values()) == [SECOND]
        await scene.close()
        await scene.start()
        assert "8 维" in await scene.admin("memory embedding doctor")
        request = scene.vendor.requests[-1]
        assert request["path"].endswith("/embeddings")
        assert request["body"]["model"] == "mem"
        assert request["authorization"] == "Bearer " + SECOND
        assert json.loads(await scene.admin("model keys"))["connection"]["embedding"] == "已保存"
        _clean(database, scene, caplog.text)
        _artifact("model-embedding", {"model": "mem", "dimensions": 8, "authenticated": True})


async def test_auxiliary_key_targets(database, tmp_path, caplog):
    extra = """
[semantic_observation]
route = "observer"
[semantic_observation.connections.observer]
provider = "custom"
api_key_env = "TEST_OBSERVER_KEY"
endpoint = "http://127.0.0.1:1/observe"
request_model = "observer"
response_model = "observer"
"""
    async with ManageScene(database, tmp_path, extra=extra) as scene:
        assert "已保存" in await _private(scene, f"model main {SECOND}")
        await scene.admin("model connection add vision main picture")
        await scene.admin("model search mode auto")
        for command in ("connection search", "connection vision", "semantic observer"):
            assert "已保存" in await _private(scene, f"{command} {FIRST}"), command
        doc = tomllib.loads(scene.profiles.read_text())
        keys = read_model_secrets(scene.profiles)[1]
        assert len(keys) == 4
        assert keys[doc["profiles"]["main"]["api_key_env"]] == SECOND
        assert keys[doc["search"]["tavily_api_key_env"]] == FIRST
        assert keys[doc["vision"]["api_key_env"]] == FIRST
        assert keys[doc["semantic_observation"]["connections"]["observer"]["api_key_env"]] == FIRST
        _clean(database, scene, caplog.text)
        _artifact("model-auxiliary", {"independent": len(keys)})


async def test_first_provider_key_and_memory_route(database, tmp_path, caplog, monkeypatch):
    """No existing key, no overwriting, no automatic chat switch, no external probe."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    async with ManageScene(database, tmp_path) as scene:
        before = scene.profiles.read_bytes()
        for target in ("main openai new", "new subscription plan", "new unknown x"):
            assert "已保存" not in await _private(scene, f"provider {target} {FIRST}")
        assert scene.profiles.read_bytes() == before
        assert not model_secrets_path(scene.profiles).exists()
        assert "已保存" in await _private(scene, f"provider nightly openai sample {FIRST}")
        assert not scene.vendor.requests
        doc = tomllib.loads(scene.profiles.read_text())
        new = doc["profiles"]["nightly"]
        assert new["provider"] == "openai" and new["model"] == "sample"
        assert read_model_secrets(scene.profiles)[1][new["api_key_env"]] == FIRST
        assert doc["routes"]["chat_agent"] == "main"
        (change,) = await scene.say("只给整理记忆用", ["model route memory_dream nightly"])
        assert change["success"]
        assert tomllib.loads(scene.profiles.read_text())["routes"]["memory_dream"] == "nightly"
        assert json.loads(await scene.admin("model keys"))["model"]["nightly"] == "已保存"
        _clean(database, scene, caplog.text)
        _artifact("model-provider", {"created": "nightly", "routed": "memory_dream"})


async def test_native_mention_in_quoted_private_input(database, tmp_path, caplog):
    """A quoted group command beginning with a native mention must also be hidden."""
    async with ManageScene(database, tmp_path) as scene:
        await scene.say(
            "这是什么", quote=(OWNER, f"[CQ:at,qq={YUKI}] /ai secret model main {FIRST}")
        )
        _clean(database, scene, caplog.text)
        _artifact("model-mention", {"quoted": True, "redacted": True})
