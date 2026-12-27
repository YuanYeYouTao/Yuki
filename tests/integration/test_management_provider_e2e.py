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
