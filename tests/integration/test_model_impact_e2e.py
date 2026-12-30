"""M01–04. Private QQ -> real model tool call -> persisted and active destinations.

Fail if an implicit drawing route disappears from discovery, an unused independent
connection appears active, a shared credential or a backup changes inadvertently,
a saved route is shown as active before restart, or an old revision overwrites it.
Include a return to an explicit chain and the original drawing default, an
independent semantic key loaded before restart, and a real loopback dispatch.
Fail if the restarted semantic client reports the route but sends a different
model or credential, misses the configured endpoint or rejects its response model.
"""

import json
import tomllib
from pathlib import Path

import pytest
from tests.integration.test_command_secrets_e2e import FIRST, SECOND
from tests.integration.test_management_provider_e2e import apply
from tests.integration.test_participation_latency_trace_fields import make_snapshot
from tests.support.manage_scene import ManageScene
from tests.support.one_api_vendor import OneApiVendor

from yuki.model_runtime.connections import CONNECTION_KEYS
from yuki.model_runtime.models import ModelTask
from yuki.model_runtime.secrets import read_model_secrets


def _save(case, receipts):
    text = json.dumps(receipts, ensure_ascii=False, indent=2)
    assert all(s not in text for s in (FIRST, SECOND, "YUKI_PRIVATE_"))
    folder = Path("test-results/phase3/management")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{case}.json").write_text(text, "utf-8")


async def test_discover_reuse_rotate_and_restore(database, tmp_path, loopback_provider):
    async with ManageScene(database, tmp_path, names=("main", "backup", "other")) as scene:
        await scene.admin("model fallback backup")
        await scene.admin("model route image_generation auto")
        await scene.say(f"/ai secret model main {FIRST}")
        await scene.admin("model add aux main aux-model")
        (before,) = await scene.say("哪些用途还共用？", ["model inventory"])
        assert set(before["purposes"]) == set(ModelTask)
        assert set(before["connection_options"]) == set(CONNECTION_KEYS)
        assert before["running"]["image_generation"]["mode"] == "auto"
        assert before["purposes"]["image_generation"]["optional"]
        assert before["purposes"]["chat_agent"]["saved"] == ["main", "backup"]
        assert before["purposes"]["plugin_agent_session"]["requires"] == ["tools"]
        assert {"sdk", "chat_agent", "plugin_agent_session"} <= before["running"][
            "search_consumers"
        ].keys()
        assert ["model.main", "model.aux"] in before["shared_keys"]
        routes = {t.value: "aux" for t in ModelTask if t != ModelTask.CHAT_AGENT}
        command = apply(
            profiles={"aux": {"key": {"line": 2}}}, routes=routes, revision=before["revision"]
        )
        (result,) = await scene.say(
            f"aux，除了主聊天和它的备用都切过去，画图也换\n{SECOND}", [command]
        )
        assert result["success"], result
        changed = result["change"]
        assert changed["key_targets"] == ["model.aux"] and not changed["tested"]
        for task, row in changed["purposes"].items():
            assert (
                row["running"]
                == row["saved"]
                == (["main", "backup"] if task == "chat_agent" else ["aux"])
            )
        profiles = tomllib.loads(scene.profiles.read_text())["profiles"]
        keys = read_model_secrets(scene.profiles)[1]
        assert keys[profiles["main"]["api_key_env"]] == FIRST
        assert keys[profiles["aux"]["api_key_env"]] == SECOND
        (stale,) = await scene.say(f"aux\n{FIRST}", [command])
        assert not stale.get("success")
        assert read_model_secrets(scene.profiles)[1] == keys
        back = {t: "main" for t in routes if t != "image_generation"}
        (restore,) = await scene.say("改回", [apply(routes=back)])
        assert restore["change"]["keys_updated"] == 0
        assert restore["change"]["purposes"]["memory_dream"] == {
            "before": ["aux"],
            "saved": ["main"],
            "running": ["main"],
        }
        await scene.admin("model route image_generation auto")
        (restored,) = await scene.say("查一下", ["model inventory"])
        assert restored["routes"] == before["routes"]
        assert restored["fallbacks"] == before["fallbacks"]
        _save("routing", [before["purposes"], changed, restore["change"], restored["purposes"]])


@pytest.fixture
def observer_vendor(loopback_provider):
    def reply(body):
        answers = {
            name: {
                "type": "choice",
                "choice": "unknown",
                "probabilities": {k: float(k == "unknown") for k in question["criteria"]},
            }
            for name, question in body["questions"].items()
        }
        return 200, {"model": "observe-1-remote", "answers": answers}

    with OneApiVendor({"/observe": reply}) as vendor:
        yield vendor


async def test_independent_restart_and_semantic_receipt(database, tmp_path, observer_vendor):
    extra = f"""
[semantic_observation]
route = "obs"
[semantic_observation.connections.obs]
provider = "custom"
api_key_env = "SYNTHETIC_OBSERVER"
endpoint = "{observer_vendor.origin}/observe"
request_model = "observe-1"
response_model = "observe-1-remote"
"""
    async with ManageScene(database, tmp_path, names=("main", "aux"), extra=extra) as scene:
        root = scene.vendor.base_url
        values = {
            "base_url": root,
            "key": {"line": 2},
            "model": "v1",
            "provider": "openai_compatible",
            "dimensions": 2,
        }
        command = apply(
            connections={"embedding": values},
            semantic={"obs": {"key": {"line": 2}}},
            routes={"memory_dream": "aux"},
        )
        (result,) = await scene.say(f"请配置 obs 和向量 {root}\n{FIRST}", [command])
        assert result["success"], result
        receipt = result["change"]
        assert receipt["consumers"]["semantic"]
        assert "语义" in receipt["effective"] and "重启" in receipt["effective"]
        assert receipt["purposes"]["memory_dream"] == {
            "before": ["main"],
            "saved": ["aux"],
            "running": ["main"],
        }
        assert set(receipt["key_targets"]) == {"connection.embedding", "semantic.obs"}
        await scene.close()
        await scene.start()
        await scene.app.semantic_participation.reload_semantic_configuration()
        (active,) = await scene.say("现在生效了吗", ["model inventory"])
        assert active["running"]["semantic"] == "obs"
        assert active["purposes"]["memory_dream"]["running"] == ["aux"]
        assert not active["pending_restart"]
        observer = scene.app.semantic_participation._observer
        observation = await observer.evaluate(await make_snapshot(database))
        assert observation.provider == "obs" and observation.model_revision == "observe-1-remote"
        (request,) = observer_vendor.requests
        assert request["path"] == "/observe" and request["body"]["model"] == "observe-1"
        assert request["authorization"] == f"Bearer {FIRST}"
        scene.answers["/embeddings"] = lambda _: (
            200,
            {"data": [{"index": 0, "embedding": [1.0, 0.0]}], "usage": {"total_tokens": 1}},
        )
        await scene.app.memory_embeddings.provider.embed_query("one")
        assert any(
            row["path"].endswith("/embeddings") and row["authorization"] == f"Bearer {FIRST}"
            for row in scene.vendor.requests
        )
        semantic = {
            "provider": observation.provider,
            "request_model": request["body"]["model"],
            "response_model": observation.model_revision,
            "key_matches": True,
        }
        _save("pending", [receipt, active["purposes"], semantic])
