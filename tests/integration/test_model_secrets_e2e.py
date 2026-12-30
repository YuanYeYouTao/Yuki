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

* An explicit protocol endpoint is rejected, duplicated, sent to a preset, probed
  without permission or interpreted as chat by default. An ambiguous address cannot
  be completed with a named private command. An automatic name overwrites a profile.
* Replaying an admitted private event after restart checks today's name, regenerates
  a key slot, reports today's status or repeats a write despite the original receipt.

Reproduce with pytest tests/integration/test_model_secrets_e2e.py.
"""

import json
import tomllib

import httpx
import pytest
from tests.integration.test_command_secrets_e2e import FIRST, SECOND, _artifact, _clean
from tests.integration.test_native_video_e2e import _answers
from tests.support.manage_scene import MEMBER, OWNER, YUKI, ManageScene

from yuki.admin.authority.command_types import CommandOperation, bind_command_hash
from yuki.admin.model_connections import SavedModelConnection
from yuki.admin.model_connections import test_connection as check_connection
from yuki.model_runtime.secrets import model_secrets_path, read_model_secrets
from yuki.web.models import WebSearchRequest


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
        assert "已保存" in reply and "重启" not in reply
        assert "已有" in await _private(scene, command)
        reply = await _private(scene, f"connection embedding {SECOND}")
        assert "已保存" in reply and "重启" not in reply
        assert not scene.vendor.requests
        assert list(read_model_secrets(scene.profiles)[1].values()) == [SECOND]
        assert "8 维" in await scene.admin("memory embedding doctor")
        request = scene.vendor.requests[-1]
        assert request["path"].endswith("/embeddings")
        assert request["body"]["model"] == "mem"
        assert request["authorization"] == "Bearer " + SECOND
        assert json.loads(await scene.admin("model keys"))["connection"]["embedding"] == "已保存"
        await scene.admin("config set memory.embedding_enabled false")
        (paused,) = await scene.say("现在向量暂停了吗", ["model inventory"])
        assert not paused["running"]["embedding"]["enabled"]
        assert not paused["pending_restart"]
        await scene.admin("config unset memory.embedding_enabled")
        (restored,) = await scene.say("恢复后呢", ["model inventory"])
        assert restored["running"]["embedding"]["enabled"]
        _clean(database, scene, caplog.text)
        _artifact("model-embedding", {"model": "mem", "dimensions": 8, "authenticated": True})


async def test_pinned_search_keeps_credential_during_rotation(database, tmp_path, monkeypatch):
    """A lazy search in a paid turn must use its original key, the next turn the new one."""
    sent = []
    original = httpx.AsyncClient.send

    async def send(client, request, **kwargs):
        if request.url.host != "api.tavily.com":
            return await original(client, request, **kwargs)
        sent.append(request.headers.get("authorization"))
        return httpx.Response(
            200,
            json={
                "results": [
                    {"title": "Result", "content": "fixture", "url": "https://page.example/result"}
                ]
            },
            request=request,
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    overrides = {"web_mode": "tavily", "web_search_backend": "tavily"}
    extra = '[search]\ntavily_api_key_env = "TEST_SEARCH_KEY"\n'
    async with ManageScene(database, tmp_path, extra=extra, overrides=overrides) as scene:
        search = scene.app.web_provider
        assert "已保存" in await _private(scene, f"connection search {FIRST}")
        with search.pin():
            assert "已保存" in await _private(scene, f"connection search {SECOND}")
            await search.search(WebSearchRequest("old"))
        await search.search(WebSearchRequest("new"))
        assert sent == [f"Bearer {FIRST}", f"Bearer {SECOND}"]
        _artifact("search-live-keys", {"prior_turn_pinned": True, "next_turn_rotated": True})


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


@pytest.mark.parametrize(
    ("protocol", "endpoint"),
    [
        ("chat_completions", "/chat/completions"),
        ("responses", "/responses"),
        ("anthropic_messages", "/messages"),
    ],
)
async def test_private_auto_endpoint_and_explicit_custom_profile(
    database, tmp_path, caplog, protocol, endpoint
):
    async with ManageScene(database, tmp_path) as scene:
        root = scene.vendor.base_url + "/tenant-a/api/v3"
        before = tomllib.loads(scene.profiles.read_text())
        address = root + endpoint
        reply = await _private(scene, f"auto {address}/ demo {FIRST}")
        assert "已保存" in reply
        created = tomllib.loads(scene.profiles.read_text())
        (name,) = created["profiles"].keys() - before["profiles"].keys()
        assert created["routes"] == before["routes"]
        profile = created["profiles"][name]
        assert profile["base_url"] == root and profile["protocol"] == protocol
        assert read_model_secrets(scene.profiles)[1][profile["api_key_env"]] == FIRST
        assert "已保存" not in await _private(scene, f"auto {address} other {SECOND}")
        for target, url in (("second", root), ("third", address)):
            command = f"provider {target} custom other {protocol} {url} {SECOND}"
            assert "已保存" in await _private(scene, command)
        assert not scene.vendor.requests
        scene.answers.update(_answers("OK"))
        for target, key in ((name, FIRST), ("second", SECOND), ("third", SECOND)):
            result = await check_connection(
                scene.app.command_service.secrets.models.files,
                SavedModelConnection(profile_id=target),
            )
            assert result.ok, result
            request = scene.vendor.requests[-1]
            assert request["path"] == "/v1/tenant-a/api/v3" + endpoint
            assert request["authorization"] == (
                key if protocol == "anthropic_messages" else "Bearer " + key
            )
        assert len(scene.vendor.requests) == 3
        _clean(database, scene, caplog.text)
        _artifact(
            "model-private-" + protocol,
            {
                "protocol": protocol,
                "save_calls": 0,
                "checks": [r["path"] for r in scene.vendor.requests],
            },
        )


async def test_private_auto_asks_for_protocol_and_keeps_explicit_preset(database, tmp_path, caplog):
    async with ManageScene(database, tmp_path) as scene:
        root = scene.vendor.base_url + "/unknown"
        before = scene.profiles.read_bytes()
        for line in (
            f"auto {root} m {FIRST}",
            f"auto {root}/responses-other m {FIRST}",
            f"auto {FIRST}",
            f"use {root} m",
        ):
            reply = await _private(scene, line)
            assert "/ai secret provider <新配置名> custom" in reply and "<协议>" in reply
        for line in (
            f"provider p custom m responses {root}?value={FIRST} {SECOND}",
            f"provider p custom m responses {root}/chat/completions {SECOND}",
            f"provider p custom m invalid {root} {SECOND}",
        ):
            assert "已保存" not in await _private(scene, line)
        assert (
            before == scene.profiles.read_bytes()
            and not model_secrets_path(scene.profiles).exists()
        )
        assert "已保存" in await _private(scene, f"auto openai demo {FIRST}")
        doc = tomllib.loads(scene.profiles.read_text())
        assert doc["profiles"]["openai"]["model"] == "demo"
        assert not scene.vendor.requests
        _clean(database, scene, caplog.text)
        _artifact("model-private-auto", {"preset": "openai", "ambiguous_writes": 0, "probes": 0})


@pytest.mark.parametrize(
    ("action", "kind", "name"),
    [
        ("provider", "model", "new"),
        ("embedding", "connection", "embedding"),
        ("model", "model", "old"),
    ],
)
async def test_private_original_receipt_after_restart(
    database, tmp_path, caplog, monkeypatch, action, kind, name
):
    async with ManageScene(database, tmp_path, names=("main", "old")) as scene:
        commands = scene.app.command_service.secrets
        receive = commands.receive
        calls = []

        async def recorded(*args):
            calls.append(args)
            return await receive(*args)

        monkeypatch.setattr(commands, "receive", recorded)
        line = {
            "embedding": f"embedding {scene.vendor.base_url} mem 8",
            "provider": "provider new openai m",
            "model": "model old",
        }[action]
        original = await _private(scene, f"{line} {FIRST}")
        assert "已保存" in original
        (args,) = calls
        (row,) = await scene.receipts()
        assert row.source_event_id == args[0].source_event_id
        assert row.payload_hash == bind_command_hash(
            operation=CommandOperation.CONFIG_FILE_SAVE.value,
            target_id="model_profiles",
            expected_revision=row.expected_revision,
            payload={
                "action": "set_key",
                "kind": kind,
                "name": name,
                "key_event_id": row.source_event_id,
            },
        )
        if action == "model":
            current = await commands.models.files.read()
            current["document"]["profiles"].pop(name)
            await commands.models.files.save(current["revision"], {"document": current["document"]})
        else:
            assert "已保存" in await _private(scene, f"{kind} {name} {SECOND}")
        await scene.close()
        await scene.start()
        before = scene.profiles.read_bytes(), read_model_secrets(scene.profiles)[0]
        receipts = [r.audit_id for r in await scene.receipts()]
        replay = await scene.app.command_service.secrets.receive(*args)
        assert replay == original
        assert before == (scene.profiles.read_bytes(), read_model_secrets(scene.profiles)[0])
        assert receipts == [r.audit_id for r in await scene.receipts()]
        assert not scene.vendor.requests
        _clean(database, scene, caplog.text)
        _artifact(
            "model-private-replay-" + action,
            {"target": name, "reply": replay, "replayed_writes": 0, "probes": 0},
        )
