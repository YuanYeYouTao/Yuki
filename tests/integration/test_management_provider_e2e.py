"""Private input -> QQ ingress -> actual model tool -> persisted and live catalog.

Synthetic credentials only. Cover misclassification, untrusted destination, quoted
text, authority, overwriting unrelated chains, missing capabilities and cold start.
"""

import json
import tomllib

import pytest
from tests.integration.test_command_secrets_e2e import FIRST, SECOND, _artifact
from tests.support.manage_scene import MEMBER, ManageScene

from yuki.model_runtime.secrets import read_model_secrets


def apply(**changes):
    return "model apply " + json.dumps(changes)


def profile(address, **fields):
    return {
        "base_url": address,
        "model": "custom-example",
        "protocol": "responses",
        "structured_output_mode": "text_json",
        "key": {"line": 2},
        **fields,
    }


async def test_selective_change_and_restart(database, tmp_path):
    async with ManageScene(database, tmp_path, names=("main", "backup", "other")) as scene:
        await scene.admin("model fallback backup")
        before = tomllib.loads(scene.profiles.read_text())
        root = scene.vendor.base_url + "/api/v3"
        url = root + "/responses"
        routes = {"memory_dream": "new", "memory_self_reflection": "new"}
        command = apply(profiles={"new": profile(url)}, routes=routes)
        request = f"{url}\n{FIRST}\ncustom-example\n只换两项记忆，别动主会话和插件"
        original = scene.event(request)
        scene.batches = [["model inventory"], [command]]
        await scene.deliver(original)
        inventory, result = scene.results()
        assert "saved" in inventory and "running" in inventory
        assert result["success"], result
        assert FIRST not in str((result, inventory, scene.sent()))
        after = tomllib.loads(scene.profiles.read_text())
        assert after["routes"] == {**before["routes"], **routes}
        assert after["fallbacks"] == before["fallbacks"]
        new = after["profiles"].pop("new")
        assert new["base_url"] == root and new["protocol"] == "responses"
        assert new["capabilities"] == []
        assert read_model_secrets(scene.profiles)[1][new["api_key_env"]] == FIRST
        assert after["profiles"] == before["profiles"]
        saved = scene.profiles.read_bytes()
        await scene.deliver(original)
        await scene.close()
        await scene.start()
        status = json.loads(await scene.admin("model show"))
        assert status["routes"]["memory_dream"] == ["new"]
        assert status["routes"]["chat_agent"] == ["main", "backup"]
        assert scene.profiles.read_bytes() == saved
        assert len(scene.probes) == 1
        _artifact(
            "private-bundle",
            {"before": before["routes"], "after": status["routes"], "receipt": result},
        )


async def test_no_implicit_interception_or_submission(database, tmp_path):
    async with ManageScene(database, tmp_path) as scene:
        start = scene.profiles.read_bytes()
        for text in (
            "sorted(items,key=lambda x:x.id)",
            "key=order_id",
            f"示例 API Key: {FIRST}",
            SECOND,
        ):
            await scene.say(text)
            assert text in str(scene.chats[-1]["messages"])
            assert "model onboard" not in str(scene.chats[-1]["messages"])
            assert scene.profiles.read_bytes() == start
        _artifact("plain-input", {"interpreted_by": "chat", "probes": len(scene.probes)})


async def test_private_source_is_not_a_global_slot(database, tmp_path):
    async with ManageScene(database, tmp_path) as scene:
        start = scene.profiles.read_bytes()
        url = scene.vendor.base_url
        command = apply(profiles={"new": profile(url)})
        for text, params in (
            (f"{url}\n{FIRST}", {"group": True}),
            (f"{url}\n{FIRST}", {"user": MEMBER}),
            (f"换密钥\n{FIRST}", {"quote": (MEMBER, url)}),
            (url, {"quote": (MEMBER, FIRST)}),
            (f"{url}.wrong\n{SECOND}", {}),
        ):
            (result,) = await scene.say(text, [command], **params)
            assert not result.get("success") and scene.profiles.read_bytes() == start
        _artifact("private-origin", {"denied": 5, "probes": len(scene.probes)})


@pytest.mark.parametrize(
    ("mode", "ok"), [("function_tool", False), ("json_schema", False), ("text_json", True)]
)
async def test_actual_memory_requirements(database, tmp_path, mode, ok):
    async with ManageScene(database, tmp_path) as scene:
        url = scene.vendor.base_url
        command = apply(
            profiles={"new": profile(url, structured_output_mode=mode)},
            routes={"memory_dream": "new"},
        )
        (result,) = await scene.say(f"{url}\n{FIRST}", [command])
        after = tomllib.loads(scene.profiles.read_text())
        assert ("new" in after["profiles"]) == ok, result
        assert (after["routes"]["memory_dream"] == "new") == ok
        _artifact("memory-mode-" + mode, {"accepted": ok, "routes": after["routes"]})


async def test_idle_missing_connection_and_cold_start(database, tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    async with ManageScene(database, tmp_path) as scene:
        result = await scene.admin("model provider idle openai example")
        assert "idle" in tomllib.loads(scene.profiles.read_text())["profiles"], result
        await scene.close()
        await scene.start()
        await scene.say("还在吗")
        assert scene.chats[-1]["model"] == "main-model"
        _artifact("idle-key", {"answer": scene.chats[-1]["model"]})


async def test_wait_for_an_endpoint_in_the_same_work(database, tmp_path):
    """Resume a paid chat with its original owner and a new destination after restart."""
    async with ManageScene(database, tmp_path, overrides={"runtime_work_enabled": True}) as scene:
        await scene.say(
            f"给记忆服务加密钥，先等我补地址和型号\n{FIRST}",
            [("manage_task", {"action": "start", "goal": "配置记忆"})],
            [("wait", {"for": [{"message": True}]})],
        )
        await scene.close()
        await scene.start()
        root = scene.vendor.base_url + "/api/v3"
        url = root + "/responses"
        await scene.say(f"{url}\ncustom-example")
        from sqlalchemy import select

        from yuki.persistence.models import ChatEventModel

        async with database.read_session() as reader:
            destination = await reader.scalar(
                select(ChatEventModel.id).where(ChatEventModel.content.contains(url))
            )
        assert destination
        command = apply(
            profiles={"separate": profile(url, destination_event=destination)},
            routes={"memory_dream": "separate"},
        )
        scene.batches = [["model inventory"], [command]]
        await scene.app.work_scheduler.drain_once()
        records = scene.results()
        inventory = next((v for v in records if "inputs" in v), {})
        assert len(inventory.get("inputs", [])) == 2, records
        after = tomllib.loads(scene.profiles.read_text())
        assert after["routes"]["memory_dream"] == "separate", records
        saved = after["profiles"]["separate"]
        assert read_model_secrets(scene.profiles)[1][saved["api_key_env"]] == FIRST
        _artifact(
            "model-work-source", {"inputs": inventory["inputs"], "trigger": inventory["trigger"]}
        )


@pytest.mark.parametrize(
    "command", ["model use main", "model test main", "model route memory_dream spare"]
)
async def test_replay_after_switch_never_changes_today(database, tmp_path, monkeypatch, command):
    """A no-op, a paid check and a route edit must replay the original result."""
    from yuki.capabilities.invocation import current_invocation

    async with ManageScene(database, tmp_path, names=("main", "spare")) as scene:
        management = scene.app.command_service.management
        execute = management.execute
        calls = []

        async def record(name, arguments, runtime):
            calls.append((name, arguments, runtime, current_invocation.get()))
            return await execute(name, arguments, runtime)

        monkeypatch.setattr(management, "execute", record)
        original = await scene.say("这次操作", [command])
        await scene.admin("model use spare")
        await scene.admin("model route memory_dream main")
        contents = scene.profiles.read_bytes()
        probes = len(scene.probes)
        name, arguments, runtime, context = calls[0]
        token = current_invocation.set(context)
        try:
            replay = await execute(name, arguments, runtime)
        finally:
            current_invocation.reset(token)
        assert replay.ok and scene.profiles.read_bytes() == contents
        assert len(scene.probes) == probes
        if "change" in original[0]:
            assert original[0]["change"] == replay.data["change"]
        _artifact("model-replay-" + command.split()[1], {"probes": probes, "original": original[0]})


async def test_actual_credentials_for_auxiliary_connections(database, tmp_path, monkeypatch):
    monkeypatch.delenv("UNSET_SYNTHETIC", raising=False)
    extra = "".join(
        f'[{name}]\nbase_url="https://example.invalid/v1"\nmodel="demo"\napi_key_env="UNSET_SYNTHETIC"\n'
        for name in ("asr", "vision")
    )
    async with ManageScene(database, tmp_path, extra=extra) as scene:
        (report,) = await scene.say("看看正在使用的服务", ["model inventory"])
        assert not report["running"]["asr"]["enabled"]
        assert not report["running"]["vision"]["enabled"]
        assert report["running"]["background_vision"] == "unconfigured"
        assert report["saved"]["connection.vision"]["enabled"]
        assert scene.app.asr._provider is None
        assert scene.app.media.provider._separate is None
        _artifact("model-loaded", report["running"])


async def test_explicit_connection_endpoints_are_sent_once(database, tmp_path):
    async with ManageScene(database, tmp_path) as scene:
        root = scene.vendor.base_url + "/team-a/private/v2"
        paths = {
            "asr": "/audio/transcriptions",
            "vision": "/chat/completions",
            "embedding": "/embeddings",
        }
        fields = {
            "asr": {"protocol": "audio_transcriptions"},
            "vision": {},
            "embedding": {"provider": "openai_compatible", "dimensions": 2},
        }
        values = {
            name: {"base_url": root + path, "key": {"line": 1}, "model": "custom", **fields[name]}
            for name, path in paths.items()
        }
        request = "\n".join((FIRST, *(root + path for path in paths.values())))
        (result,) = await scene.say(request, [apply(connections=values)])
        assert (
            result["success"] and result["effective_state"]["status"] == "saved_pending_restart"
        ), result
        await scene.close()
        await scene.start()
        scene.answers["/chat/completions"] = lambda _: (200, {"choices": []})
        scene.answers["/audio/transcriptions"] = lambda _: (200, {"text": "received"})
        scene.answers["/embeddings"] = lambda _: (
            200,
            {"data": [{"index": 0, "embedding": [1.0, 0.0]}], "usage": {"total_tokens": 1}},
        )
        assert await scene.app.asr._provider.transcribe(b"fixture") == "received"
        await scene.app.media.provider._separate._post({"model": "custom", "messages": []})
        await scene.app.memory_embeddings.provider.embed_query("one")
        sent = [
            row["path"]
            for row in scene.vendor.requests
            if row["authorization"] == f"Bearer {FIRST}"
        ]
        assert sent == ["/v1/team-a/private/v2" + path for path in paths.values()]
        _artifact("explicit-endpoints", {"paths": sent})


@pytest.mark.parametrize("name", ["asr", "search"])
async def test_connection_key_requires_a_named_destination(database, tmp_path, name):
    """A whole-message key cannot choose an existing ASR connection by itself, and
    a line selector cannot create a search credential without a chosen recipient.
    Both a declared endpoint and a named connection must still accept a rotation.
    """
    async with ManageScene(database, tmp_path) as scene:
        endpoint = scene.vendor.base_url + "/speech"
        if name == "asr":
            create = {"base_url": endpoint, "model": "voice", "key": {"line": 2}}
            (saved,) = await scene.say(
                f"语音用 {endpoint}\n{FIRST}", [apply(connections={name: create})]
            )
            assert saved["success"]
            text, selection, destination = SECOND, {}, endpoint
        else:
            text, selection, destination = f"待分配\n{SECOND}", {"line": 2}, "Tavily"
        profiles = scene.profiles.read_bytes()
        secrets = read_model_secrets(scene.profiles)[0]
        (refused,) = await scene.say(text, [apply(connections={name: {"key": selection}})])
        assert not refused.get("success")
        assert scene.profiles.read_bytes() == profiles
        assert read_model_secrets(scene.profiles)[0] == secrets

        command = apply(connections={name: {"key": {"line": 2}}})
        field = "tavily_api_key_env" if name == "search" else "api_key_env"
        for target, value in ((destination, SECOND), (name, FIRST)):
            (rotated,) = await scene.say(f"更新 {target} 的密钥\n{value}", [command])
            assert rotated["success"] and value not in str(rotated)
            alias = tomllib.loads(scene.profiles.read_text())[name][field]
            assert read_model_secrets(scene.profiles)[1][alias] == value
        assert not scene.probes
        _artifact(
            "connection-target-" + name,
            {"unnamed": refused["error"], "explicit_updates": 2, "probes": 0},
        )


async def test_present_key_cannot_target_an_unrelated_existing_profile(database, tmp_path):
    async with ManageScene(database, tmp_path, names=("main", "unrelated")) as scene:
        old = scene.profiles.read_bytes()
        (result,) = await scene.say(
            f"给 main 换密钥\n{FIRST}", [apply(profiles={"unrelated": {"key": {"line": 2}}})]
        )
        assert not result.get("success") and old == scene.profiles.read_bytes()
        (saved,) = await scene.say(
            f"给 main 换密钥\n{SECOND}", [apply(profiles={"main": {"key": {"line": 2}}})]
        )
        assert saved["success"]
        (rotated,) = await scene.say(
            f"给 main 换密钥\n{FIRST}", [apply(profiles={"main": {"key": {"line": 2}}})]
        )
        assert rotated["success"]
        assert list(read_model_secrets(scene.profiles)[1].values()) == [FIRST]
        _artifact("owner-rotation", {"selected": "main", "other_unchanged": True})


async def test_secret_only_change_is_not_a_live_reload(database, tmp_path):
    """The alias is unchanged while a writer outside this process updates its value."""
    from yuki.model_runtime.secrets import encode_model_secrets, model_secrets_path

    extra = """
[semantic_observation]
route = "first"
[semantic_observation.connections.first]
provider = "custom"
api_key_env = "SYNTHETIC_OBSERVER"
endpoint = "http://127.0.0.1:1/observe"
request_model = "observe-1"
response_model = "observe-1-remote"
"""
    async with ManageScene(database, tmp_path, extra=extra) as scene:
        await scene.say(f"/ai secret model main {FIRST}")
        await scene.say(f"/ai secret semantic first {FIRST}")
        (loaded,) = await scene.say("已加载吗", ["model inventory"])
        assert loaded["semantic_matches_loaded"] and loaded["matches_loaded"]
        keys = read_model_secrets(scene.profiles)[1]
        model_secrets_path(scene.profiles).write_bytes(
            encode_model_secrets(dict.fromkeys(keys, SECOND))
        )
        (changed,) = await scene.say("现在呢", ["model inventory"])
        assert not changed["semantic_matches_loaded"] and not changed["matches_loaded"]
        _artifact("same-key-alias", {"loaded": loaded["revision"], "saved": changed["revision"]})


async def test_inventory_keeps_custom_paths_but_never_relays_legacy_url_credentials(
    database, tmp_path
):
    """Existing model files may contain userinfo, a query or a fragment. Both
    private entry points must hide those URLs without losing the model, hiding
    unrelated custom endpoints, rewriting the file or contacting idle services.
    """
    public = "https://example.invalid/team-a/private/v2"
    extra = f"""
[profiles.legacy]
provider = "openai_compatible"
model = "legacy"
base_url = "https://legacy-account:{FIRST}@example.invalid/v1"
timeout_seconds = 5
max_retries = 0
default_temperature = 0.7
default_max_output_tokens = 2048
[vision]
model = "image"
base_url = "{public}?key={SECOND}"
[asr]
model = "speech"
base_url = "{public}#legacy-fragment"
[embedding]
enabled = false
model = "vector"
base_url = "{public}"
"""
    async with ManageScene(database, tmp_path, extra=extra) as scene:
        original = scene.profiles.read_bytes()
        (report,) = await scene.say("查看服务清单", ["model inventory"])
        typed = await scene.admin("model inventory")
        for response in (report, typed):
            assert public in str(response)
            for hidden in ("legacy-account", FIRST, SECOND, "legacy-fragment"):
                assert hidden not in str(response)
        saved = report["saved"]
        for item in ("model.legacy", "connection.vision", "connection.asr"):
            assert saved[item]["model"] and "base_url" not in saved[item]
        assert saved["model.main"]["base_url"] == scene.vendor.base_url
        assert saved["connection.embedding"]["base_url"] == public
        assert scene.profiles.read_bytes() == original and not scene.probes
        _artifact("private-inventory-urls", {"saved": saved, "unchanged": True, "probes": 0})


async def test_explicit_protocol_and_authorized_endpoint_agree(database, tmp_path):
    """Do not reinterpret the nested URL, append a conflicting path, or repeat a model path."""
    async with ManageScene(database, tmp_path) as scene:
        root = scene.vendor.base_url + "/relay"
        chat = root + "/chat/completions"
        url = root + "/models/custom-example:generateContent"
        old = scene.profiles.read_bytes()
        for text, choice in (
            (chat, profile(chat)),
            ("https://other.invalid/?target=" + root, profile(root)),
        ):
            (refused,) = await scene.say(f"{text}\n{FIRST}", [apply(profiles={"new": choice})])
            assert not refused.get("success") and old == scene.profiles.read_bytes()
        (saved,) = await scene.say(
            f"{url}\n{SECOND}", [apply(profiles={"new": profile(url, protocol="gemini")})]
        )
        assert saved["success"]
        assert tomllib.loads(scene.profiles.read_text())["profiles"]["new"]["base_url"] == root
        _artifact(
            "model-protocol-path", {"protocol": "gemini", "root": root, "probes": len(scene.probes)}
        )
