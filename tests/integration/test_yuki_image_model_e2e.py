"""Draw through a model configured in the same live chat. Failure cases before code:

- A query pays for a probe, exposes an address, key, account or environment value,
  confuses the chat model with the automatic drawing model or invents a fallback.
- A member changes drawing, a subscription is accepted, or a dedicated image profile
  still has chat tools, chat search settings or the chat timeout.
- Changing the image route or model leaves the old one in use until the next turn,
  changes chat, alters an in-flight drawing or causes duplicate paid attempts.
- An unavailable head hides a working backup, or resetting to auto keeps the old chain.

Run pytest -q tests/integration/test_yuki_image_model_e2e.py.
Evidence goes to test-results/draw-e2e/chat-image-*.json.
"""

import asyncio
import json
import threading
import tomllib

import pytest
import tomlkit
from tests.integration.test_file_copy_e2e import manager_socket
from tests.support.drawing_scene import (
    BLUE,
    KEY,
    drawn,
    failed,
    image_requests,
    picture,
    plan_profile,
    profile,
    save,
)
from tests.support.manage_scene import MEMBER, ManageScene
from tests.support.one_api_vendor import OneApiVendor

from yuki.model_runtime.image_routes import IMAGE_TIMEOUT_SECONDS
from yuki.workspace.store import WorkspaceStore


@pytest.fixture
async def studio(database, tmp_path, monkeypatch):
    monkeypatch.setenv("YUKI_TEST_DRAW_KEY", KEY)
    monkeypatch.setenv("MISSING_DRAW_KEY", KEY)
    monkeypatch.setenv("PRIVATE_DRAW_MODEL", "private-draw-model")
    store = WorkspaceStore(tmp_path / "workspace")
    answers = {"/images/generations": lambda _: drawn(picture(BLUE))}
    with OneApiVendor(answers) as vendor:
        extra = tomlkit.dumps(
            {
                "profiles": {
                    "api": profile(vendor.base_url, search_mode="external"),
                    "backup": profile(vendor.base_url, model="backup-image", capabilities=[]),
                    "missing": profile(vendor.base_url, api_key_env="MISSING_DRAW_KEY"),
                    "secret": profile(vendor.base_url, model_env="PRIVATE_DRAW_MODEL"),
                    "subscription": {**plan_profile(), "oauth_account": "private-plan"},
                },
                "oauth_accounts": {"private-plan": {}},
            }
        )
        async with (
            manager_socket(tmp_path, store, tmp_path / "media") as (manager, socket),
            ManageScene(
                database, tmp_path, extra=extra, overrides={"sandbox_socket": socket}
            ) as scene,
        ):
            await scene.admin("model route image_generation auto")
            yield scene, vendor, manager, answers


async def test_same_turn_switch_reaches_the_real_drawing_request(studio):
    scene, vendor, manager, _ = studio
    switched, result = await scene.say(
        "换成备用的画图模型，现在就画海",
        ["model route image_generation backup"],
        [("draw", {"prompt": "蓝色的海"})],
    )
    assert switched["success"] and result["status"] == "succeeded", (switched, result)
    (request,) = image_requests(vendor)
    assert request["body"]["model"] == "backup-image"
    (item,) = result["images"]
    path = manager.files.root / item["path"].removeprefix("/workspace/")
    assert path.read_bytes() == picture(BLUE)
    assert request["authorization"] == f"Bearer {KEY}" and not scene.probes
    save("chat-image-same-turn", {"request": request["body"], "stored": True})


async def test_owner_creates_routes_edits_and_resets_without_switching_chat(studio):
    scene, vendor, _, _ = studio
    await scene.admin("model route image_generation main")
    assert "without_key" in await scene.admin("model image")
    assert "△ 画图" in await scene.admin("status features")
    await scene.admin("model route image_generation auto")
    before = scene.profiles.read_bytes()
    auto, denied = await scene.say(
        "看看画图模型，添一个",
        ["model image", "model add art api canvas image_generation"],
        user=MEMBER,
    )
    assert auto["mode"] == "auto" and auto["profile"] == "api"
    assert auto["model"] != "vendor-model" and len(auto["chain"]) == 1
    assert denied["error"] == "superuser_required"
    for command in (
        "model image backup",
        "model add art subscription canvas image_generation",
        "model route image_generation subscription",
    ):
        assert "操作未完成" in await scene.admin(command)
    assert scene.profiles.read_bytes() == before

    created, still = await scene.say(
        "用现有连接创建一个独立的画图模型",
        ["model add art api canvas image_generation"],
        ["model image"],
    )
    assert created["success"] and still == auto
    saved = tomllib.loads(scene.profiles.read_text())["profiles"]["art"]
    assert saved["model"] == "canvas" and saved["timeout_seconds"] == IMAGE_TIMEOUT_SECONDS
    assert not saved.get("capabilities") and not saved.get("search_mode")
    assert not saved.get("search_connection")
    assert "操作未完成" in await scene.admin("model use art")
    await scene.admin("model route image_generation art backup")
    explicit, shown = await scene.say(
        "现在画图用哪个？", ["model image", "model show"], user=MEMBER
    )
    assert explicit == shown["image_generation"]
    assert explicit["mode"] == "explicit" and explicit["profile"] == "art"
    assert explicit["model"] == "canvas"
    assert [item["profile"] for item in explicit["chain"]] == ["art", "backup"]
    assert shown["main"]["profile"] == "main"
    assert not scene.probes and not image_requests(vendor)

    edited, current, result = await scene.say(
        "把画图模型改成 canvas-next，画海",
        ["model edit art model canvas-next"],
        ["model image"],
        [("draw", {"prompt": "画海"})],
    )
    assert (
        edited["success"] and current["model"] == "canvas-next" and result["status"] == "succeeded"
    )
    restored, back, result = await scene.say(
        "恢复自动选画图模型，再画一次",
        ["model route image_generation auto"],
        ["model image"],
        [("draw", {"prompt": "海"})],
    )
    assert restored["success"] and back == auto and result["status"] == "succeeded"
    requests = [item["body"] for item in image_requests(vendor)]
    assert [item["model"] for item in requests] == ["canvas-next", auto["model"]]
    assert all(item["model"] == "main-model" for item in scene.chats)
    assert not scene.probes
    save("chat-image-configure", {"auto": auto, "explicit": explicit, "requests": requests})


async def test_missing_key_and_private_model_are_reported_without_disclosure(studio, monkeypatch):
    scene, vendor, _, _ = studio
    await scene.admin("model route image_generation missing")
    monkeypatch.delenv("MISSING_DRAW_KEY")
    absent = json.loads(await scene.admin("model image"))
    assert absent["profile"] is None and absent["reason"]
    assert absent["chain"][0]["status"] == "missing_key"
    monkeypatch.setenv("MISSING_DRAW_KEY", KEY)
    await scene.admin("model route image_generation missing secret")
    monkeypatch.delenv("MISSING_DRAW_KEY")
    current = json.loads(await scene.admin("model image"))
    assert current["profile"] == "secret" and current["model"] == "env"
    assert current["chain"][0]["profile"] == "missing"
    assert [item["status"] for item in current["chain"]] == ["missing_key", "configured"]
    for protected in (
        KEY,
        "private-plan",
        "private-draw-model",
        vendor.base_url,
        "MISSING_DRAW_KEY",
    ):
        assert protected not in str((absent, current))
    monkeypatch.setenv("MISSING_DRAW_KEY", KEY)
    await scene.admin("model route image_generation auto")
    monkeypatch.delenv("MISSING_DRAW_KEY")
    monkeypatch.delenv("YUKI_TEST_DRAW_KEY")
    disabled = json.loads(await scene.admin("model image"))
    assert disabled["mode"] == "auto" and disabled["profile"] is None and disabled["reason"]
    assert not image_requests(vendor)
    save("chat-image-unavailable", {"missing": absent, "backup": current, "auto": disabled})


async def test_in_flight_draw_keeps_the_original_backup_after_reload(studio):
    scene, vendor, _, answers = studio
    began, resume = threading.Event(), threading.Event()

    def draw(body):
        if body["model"] == "vendor-model":
            began.set()
            assert resume.wait(10)
            return failed(429, "rate_limit_exceeded")
        return drawn(picture(BLUE))

    answers["/images/generations"] = draw
    await scene.admin("model route image_generation api backup")
    running = asyncio.create_task(scene.say("画图", [("draw", {"prompt": "蓝色"})]))
    try:
        assert await asyncio.to_thread(began.wait, 5)
        files = scene.app.config_files
        snapshot = await files.read()
        document = snapshot["document"]
        document["profiles"]["backup"]["model"] = "next-time"
        await files.save(snapshot["revision"], {"document": document})
    finally:
        resume.set()
        (result,) = await running
    assert result["status"] == "succeeded"
    models = [item["body"]["model"] for item in image_requests(vendor)]
    assert models == ["vendor-model", "backup-image"]
    assert "next-time" in await scene.admin("model image")
    save("chat-image-in-flight", {"models": models})
