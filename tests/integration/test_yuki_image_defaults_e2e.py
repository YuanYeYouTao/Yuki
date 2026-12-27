"""Per-profile drawing defaults. Failure cases before implementation:

- HTTP save/read, restart or another model edit loses defaults; clearing them fails.
- A public query exposes an environment model, triggers drawing, or reports a wrong
  edit model. A drawing-only change breaks the chat continuation.
- A reference still uses the generation model, the usage row names the wrong one,
  or an explicit one-time request is ignored or changes the next drawing.
- A later edit affects the backup of an ongoing drawing. A backup inherits the
  wrong defaults or sends unsupported vendor options. Automatic generation uses
  the chat model, or an edit loses a vendor preset after an override is removed.

Run pytest -q tests/integration/test_yuki_image_defaults_e2e.py.
Evidence is in test-results/draw-e2e/defaults-*.json.
"""

import asyncio
import base64
import json
import threading
import tomllib

from tests.integration.test_model_connection_http import model_http as model_http
from tests.integration.test_yuki_image_model_e2e import studio as studio
from tests.support.drawing_scene import (
    BLUE,
    GREEN,
    drawing_scene,
    drawn,
    failed,
    image_requests,
    picture,
    profile,
    save,
    usage,
)
from tests.support.manage_scene import MEMBER
from tests.support.one_api_vendor import OneApiVendor
from tests.unit.test_admin_api import admin as admin
from tests.unit.test_admin_api import command

from yuki.model_runtime.models import ModelTask

DEFAULTS = {"image_edit_model": "retouch", "image_aspect": "portrait", "image_format": "jpeg"}
EDIT = {"prompt": "换成蓝色", "references": [{"path": "/workspace/sea.png", "what": "海"}]}


async def test_http_round_trip_and_clear_image_options(model_http):
    client = model_http.client
    current = (await client.get("/admin/v1/models")).json()["data"]
    for change in (DEFAULTS, dict.fromkeys(DEFAULTS)):
        document = current["document"]
        document["profiles"]["main"].update(change)
        result = await client.post(
            "/admin/v1/models/apply", json=command(current["revision"], document=document)
        )
        assert result.status_code == 200, result.text
        current = (await client.get("/admin/v1/models")).json()["data"]
        saved = tomllib.loads(model_http.profiles.read_text())["profiles"]["main"]
        read = current["document"]["profiles"]["main"]
        assert {name: read.get(name) for name in DEFAULTS} == change
        assert {name: saved.get(name) for name in DEFAULTS} == change
    assert not model_http.state["calls"]
    save("defaults-http", {"saved": DEFAULTS, "cleared": change, "requests": 0})


async def test_chat_controls_for_drawing_are_durable_and_reversible(studio):
    scene, vendor, manager, answers = studio
    answers["/images/edits"] = lambda _: drawn(picture(BLUE))
    (manager.files.root / "sea.png").write_bytes(picture(GREEN))
    await scene.admin("model route image_generation secret")
    revision = scene.app.models.profile_revision(ModelTask.CHAT_AGENT)
    before = scene.profiles.read_bytes()
    for field, value in (("image_aspect", "wide"), ("image_format", "gif")):
        assert "操作未完成" in await scene.admin(f"model edit secret {field} {value}")
    assert before == scene.profiles.read_bytes()
    for field, value in DEFAULTS.items():
        (saved,) = await scene.say("设画图默认值", [f"model edit secret {field} {value}"])
        assert saved["success"], saved
    (updated,) = await scene.say("设默认横图", ["model edit main image_aspect landscape"])
    assert updated["success"], updated
    assert scene.app.models.profile_revision(ModelTask.CHAT_AGENT) == revision
    assert not scene.probes and not image_requests(vendor)
    await scene.close()
    await scene.start()
    (shown,) = await scene.say("用什么画图", ["model image"], user=MEMBER)
    assert shown["model"] == "env" and "private-draw-model" not in str(shown)
    (row,) = shown["chain"]
    assert (row["edit_model"], row["aspect"], row["format"]) == ("retouch", "portrait", "jpeg")
    await scene.admin("model unset secret image_edit_model")
    assert "edit_model" not in await scene.admin("model image")
    await scene.admin("undo")
    assert json.loads(await scene.admin("model image")) == shown
    for arguments in (
        {"prompt": "海"},
        {**EDIT, "format": "webp", "aspect": "landscape"},
        EDIT,
    ):
        (result,) = await scene.say("画图", [("draw", arguments)])
        assert result["status"] == "succeeded", result
        assert result["images"][0]["format"] == "png"
    requests = [
        (item["body"]["model"], item["body"]["size"], item["body"]["output_format"])
        for item in image_requests(vendor)
    ]
    assert requests == [
        ("private-draw-model", "1024x1536", "jpeg"),
        ("retouch", "1536x1024", "webp"),
        ("retouch", "1024x1536", "jpeg"),
    ]
    await scene.app.model_invocations.writer.drain()
    assert [item["model"] for item in usage(scene.database)] == [item[0] for item in requests]
    save("defaults-chat", {"public": shown, "requests": requests, "actual_format": "png"})


async def test_automatic_edit_override_and_vendor_default(database, tmp_path, monkeypatch):
    with OneApiVendor({"/images/generations": lambda _: drawn(picture(BLUE))}) as vendor:
        profiles = {"main": profile(vendor.base_url, "siliconflow", **DEFAULTS)}
        async with drawing_scene(database, tmp_path, monkeypatch, profiles) as scene:
            scene.file("/workspace/sea.png").write_bytes(picture(GREEN))
            await scene.draw({"prompt": "海"}, "generate")
            await scene.draw(EDIT, "custom")
            files = scene.app.config_files
            snapshot = await files.read()
            document = snapshot["document"]
            document["profiles"]["main"].pop("image_edit_model")
            await files.save(snapshot["revision"], {"document": document})
            await scene.draw(EDIT, "vendor")
    bodies = [item["body"] for item in image_requests(vendor)]
    assert [body["model"] for body in bodies] == [
        "Qwen/Qwen-Image",
        "retouch",
        "Qwen/Qwen-Image-Edit-2509",
    ]
    assert [body.get("image_size") for body in bodies] == ["1056x1584", None, None]
    assert all("output_format" not in body for body in bodies)
    save("defaults-auto", [{k: v for k, v in body.items() if k != "images"} for body in bodies])


async def test_in_flight_edit_uses_each_hops_original_defaults(database, tmp_path, monkeypatch):
    sent, resume = threading.Event(), threading.Event()

    def decline(_):
        sent.set()
        assert resume.wait(10)
        return failed(429, "rate_limit_exceeded")

    inline = {"inlineData": {"data": base64.b64encode(picture(BLUE)).decode()}}
    answer = {"candidates": [{"content": {"parts": [inline]}}]}
    with OneApiVendor(
        {"/images/edits": decline, ":generateContent": lambda _: (200, answer)}
    ) as vendor:
        profiles = {
            "main": profile(vendor.base_url, **DEFAULTS),
            "backup": profile(
                vendor.origin + "/v1beta",
                "gemini",
                protocol="gemini",
                image_edit_model="retouch-alt",
                image_aspect="square",
                image_format="png",
            ),
        }
        async with drawing_scene(
            database, tmp_path, monkeypatch, profiles, route=["main", "backup"]
        ) as scene:
            scene.file("/workspace/sea.png").write_bytes(picture(GREEN))
            running = asyncio.create_task(scene.draw(EDIT))
            try:
                assert await asyncio.to_thread(sent.wait, 5)
                files = scene.app.config_files
                snapshot = await files.read()
                document = snapshot["document"]
                document["profiles"]["backup"].update(DEFAULTS)
                await files.save(snapshot["revision"], {"document": document})
            finally:
                resume.set()
                result = await running
    assert result["status"] == "succeeded", result
    head, backup = image_requests(vendor)
    first = head["body"]
    assert (first["model"], first["size"], first["output_format"]) == (
        "retouch",
        "1024x1536",
        "jpeg",
    )
    assert backup["path"] == "/v1beta/models/retouch-alt:generateContent"
    config = backup["body"]["generationConfig"]
    assert config["imageConfig"] == {"aspectRatio": "1:1"}
    assert config["responseFormat"]["image"]["mimeType"] == "IMAGE_PNG"
    records = usage(database)
    assert [item["model"] for item in records] == ["retouch", "retouch-alt"]
    save("defaults-in-flight", {"usage": records, "backup": config})
