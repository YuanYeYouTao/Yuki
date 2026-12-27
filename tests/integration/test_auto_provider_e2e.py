"""Private auto setup from a real incoming message, with two distinct loopback vendors.

Failure cases before implementation:
* A group or a member starts a request, a duplicate delivery repeats a paid probe, or a
  failed chat probe leaves a partial configuration, including a secret in the sidecar.
* A catalog entry alone is trusted, credentials land in URLs, bodies or the wrong vendor,
  or plaintext reaches the model, receipts, history, compressed traces, replies or logs.
* A new connection replaces an existing route, enabled or disabled auxiliary connection,
  or advertises capabilities that did not work. A restart loses the working credentials.
* A mixed catalog advertises the key itself, audio, image or embedding models as chat.
  A rejected credential is retried with a different model.

Reproduce: pytest tests/integration/test_auto_provider_e2e.py -q
Artifacts: test-results/command-secrets/auto-*.json
"""

import json
import tomllib

import pytest
from tests.integration.test_command_secrets_e2e import FIRST, _artifact, _clean
from tests.support.manage_scene import MEMBER, OWNER, ManageScene
from tests.support.one_api_vendor import OneApiVendor, chat_answer, has_image, refusal

from yuki.model_runtime.secrets import model_secrets_path, read_model_secrets


def _catalog(*models):
    return lambda _body: (
        200,
        {
            "object": "list",
            "data": [{"id": model, "object": "model"} for model in models],
        },
    )


def _vendor(*models):
    return OneApiVendor(
        {
            "/models": _catalog(*models),
            "/chat/completions": lambda _body: chat_answer("OK"),
            "/embeddings": lambda body: (
                200,
                {"data": [{"index": 0, "embedding": [0.25] * body["dimensions"]}]},
            ),
            "/audio/transcriptions": lambda _body: (200, {"text": ""}),
        }
    )


@pytest.fixture
def vendor():
    with _vendor("sample") as server:
        yield server


def _command(vendor):
    return f"/ai secret auto {vendor.base_url} {FIRST}"


def _check_private(scene, vendor, logs):
    _clean(scene.database, scene, logs)
    assert FIRST not in scene.profiles.read_text()
    assert FIRST not in str(scene.vendor.requests)
    for request in vendor.requests:
        assert FIRST not in request["path"] + json.dumps(request["body"])
        assert request["authorization"] == "Bearer " + FIRST


async def test_discover_probe_save_and_use_after_restart(database, tmp_path, vendor, caplog):
    async with ManageScene(
        database, tmp_path, overrides={"memory_embedding_enabled": True}
    ) as scene:
        before = tomllib.loads(scene.profiles.read_text())
        event = scene.event(_command(vendor))
        await scene.deliver(event)
        calls = {(r["method"], r["path"]) for r in vendor.requests}
        assert ("GET", "/v1/models") in calls
        assert ("POST", "/v1/embeddings") in calls
        assert ("POST", "/v1/audio/transcriptions") in calls
        assert any(
            r["path"] == "/v1/chat/completions"
            and r["body"]["model"] == "sample"
            and r["body"].get("tools")
            and has_image(r["body"])
            for r in vendor.requests
        )
        assert "重启" in scene.sent()[-1]
        assert not scene.vendor.requests
        _check_private(scene, vendor, caplog.text)
        saved = scene.profiles.read_bytes()
        doc = tomllib.loads(saved.decode())
        assert doc["routes"] == before["routes"]
        # Saving can also materialize a search profile for the existing chat route.
        (new,) = (
            p
            for name, p in doc["profiles"].items()
            if name not in before["profiles"] and p["model"] == "sample"
        )
        assert {"tools", "image_input"} <= set(new["capabilities"])
        assert doc["embedding"]["model"] == "text-embedding-3-small"
        assert doc["asr"]["model"] == "gpt-transcribe"
        assert doc["asr"]["protocol"] == "audio_transcriptions"
        keys = read_model_secrets(scene.profiles)[1]
        for connection in (new, doc["embedding"], doc["asr"]):
            assert connection["base_url"] == vendor.base_url
            assert keys[connection["api_key_env"]] == FIRST
        original_requests = vendor.requests.copy()
        await scene.deliver(event)
        assert vendor.requests == original_requests
        assert scene.profiles.read_bytes() == saved
        assert read_model_secrets(scene.profiles)[1] == keys
        await scene.close()
        await scene.start()
        dimensions = doc["embedding"]["dimensions"]
        assert f"{dimensions} 维" in await scene.admin("memory embedding doctor")
        assert len(vendor.requests) > len(original_requests)
        doctor = vendor.requests[-1]
        assert doctor["path"] == "/v1/embeddings"
        assert doctor["body"]["model"] == doc["embedding"]["model"]
        await scene.say("刚才配置完成了吗", quote=(OWNER, _command(vendor)))
        assert scene.chats
        _check_private(scene, vendor, caplog.text)
        _artifact(
            "auto-setup",
            {
                "probes": sorted(calls),
                "model": new["model"],
                "image_and_tools": True,
                "routes_preserved": True,
                "replay_ignored": True,
                "doctor_after_restart": {
                    "model": doctor["body"]["model"],
                    "dimensions": dimensions,
                },
                "speech": doc["asr"]["model"],
                "authenticated": True,
                "redacted": True,
            },
        )


async def test_catalog_roles_and_reflected_secret(database, tmp_path, caplog):
    embedding = "text-embedding-example"
    speech = "whisper-v4"
    chat = "sample-chat"
    with _vendor(FIRST, embedding, speech, "gpt-image-test", chat) as vendor:
        async with ManageScene(
            database, tmp_path, overrides={"memory_embedding_enabled": True}
        ) as scene:
            await scene.deliver(scene.event(_command(vendor)))
            doc = tomllib.loads(scene.profiles.read_text())
            assert any(p["model"] == chat for p in doc["profiles"].values())
            assert doc["embedding"]["model"] == embedding and doc["asr"]["model"] == speech
            by_path = {r["path"]: r["body"] for r in vendor.requests}
            assert {
                r["body"]["model"] for r in vendor.requests if r["path"] == "/v1/chat/completions"
            } == {chat}
            assert by_path["/v1/embeddings"]["model"] == embedding
            assert speech in by_path["/v1/audio/transcriptions"]["multipart"]
            assert not any("/images/" in path for path in by_path)
            _check_private(scene, vendor, caplog.text)
            _artifact("auto-catalog", {"chat": chat, "embedding": embedding, "asr": speech})


async def test_existing_connections_including_disabled_are_preserved(
    database, tmp_path, vendor, caplog
):
    async with ManageScene(
        database, tmp_path, overrides={"memory_embedding_enabled": True}
    ) as scene:
        await scene.admin("model connection add embedding main old-vector")
        await scene.admin("model connection disable embedding")
        await scene.admin("model connection add asr main old-speech")
        before = tomllib.loads(scene.profiles.read_text())
        assert not before["embedding"]["enabled"] and before["asr"]["enabled"]
        await scene.deliver(scene.event(_command(vendor)))
        after = tomllib.loads(scene.profiles.read_text())
        assert any(p["model"] == "sample" for p in after["profiles"].values())
        for name in ("embedding", "asr", "routes"):
            assert after[name] == before[name]
        assert not {r["path"] for r in vendor.requests} & {
            "/v1/embeddings",
            "/v1/audio/transcriptions",
        }
        _check_private(scene, vendor, caplog.text)
        _artifact("auto-preserve", {"embedding_disabled": True, "existing_asr_preserved": True})


async def test_chat_only_service_does_not_enable_unavailable_features(database, tmp_path, caplog):
    with OneApiVendor(
        {
            "/models": _catalog("sample"),
            "/chat/completions": lambda body: refusal() if has_image(body) else chat_answer("OK"),
        }
    ) as vendor:
        async with ManageScene(
            database, tmp_path, overrides={"memory_embedding_enabled": True}
        ) as scene:
            await scene.deliver(scene.event(_command(vendor)))
            doc = tomllib.loads(scene.profiles.read_text())
            (new,) = (p for p in doc["profiles"].values() if p["model"] == "sample")
            assert "tools" in new["capabilities"]
            assert "image_input" not in new["capabilities"]
            assert "embedding" not in doc and "asr" not in doc
            _check_private(scene, vendor, caplog.text)
            _artifact("auto-chat-only", {"chat": True, "image": False, "auxiliary": []})


async def test_failed_probe_does_not_save(database, tmp_path, caplog):
    with OneApiVendor(
        {
            "/models": _catalog("sample", "other-chat"),
            "/chat/completions": lambda _body: refusal(401, "Rejected " + FIRST),
        }
    ) as vendor:
        async with ManageScene(
            database, tmp_path, overrides={"memory_embedding_enabled": True}
        ) as scene:
            before = scene.profiles.read_bytes()
            event = scene.event(_command(vendor))
            await scene.deliver(event)
            attempted = {
                r["body"]["model"] for r in vendor.requests if r["path"] == "/v1/chat/completions"
            }
            assert len(attempted) == 1
            assert scene.profiles.read_bytes() == before
            assert not model_secrets_path(scene.profiles).exists()
            _check_private(scene, vendor, caplog.text)
            _artifact("auto-rejected", {"status": 401, "unchanged": True, "redacted": True})


async def test_non_owner_and_group_cannot_probe(database, tmp_path, vendor, caplog):
    async with ManageScene(
        database, tmp_path, overrides={"memory_embedding_enabled": True}
    ) as scene:
        before = scene.profiles.read_bytes()
        command = _command(vendor)
        await scene.deliver(scene.event(command, group=True))
        await scene.deliver(scene.event(command, user=MEMBER))
        assert not scene.vendor.requests and not vendor.requests
        assert scene.profiles.read_bytes() == before
        assert not model_secrets_path(scene.profiles).exists()
        _check_private(scene, vendor, caplog.text)
        _artifact("auto-permissions", {"group_requests": 0, "member_requests": 0})


async def test_startup_switches_also_keep_auxiliary_services_off(
    database, tmp_path, vendor, caplog
):
    switches = {"memory_embedding_enabled": False, "asr_enabled": False}
    async with ManageScene(database, tmp_path, overrides=switches) as scene:
        await scene.deliver(scene.event(_command(vendor)))
        doc = tomllib.loads(scene.profiles.read_text())
        assert any(p["model"] == "sample" for p in doc["profiles"].values())
        assert "embedding" not in doc and "asr" not in doc
        assert {r["path"] for r in vendor.requests} == {"/v1/models", "/v1/chat/completions"}
        _check_private(scene, vendor, caplog.text)
        _artifact("auto-disabled", {"disabled": list(switches), "auxiliary_requests": 0})
