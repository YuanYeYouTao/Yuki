"""run_command products handed to view_file / copy_file get actionable feedback (#880).

Failure cases, written before the change:

* P1 a file under ``/tmp`` given to ``view_file`` or a ``copy_file`` destination
  outside ``/workspace`` only says the file operation did not finish, without
  the readable locations of the current environment or how to get there;
* P2 a phone photo named ``.jpg`` whose bytes are MPO is refused as
  ``unsupported_format``; or it is read by extension, or its auxiliary views are
  sampled as animation frames instead of the primary image;
* P3 an unsupported or broken image does not say what the content was
  identified as and which conversion works; a renamed BMP is accepted;
* P4 the same path on the owner's computer and in Yuki's environment are mixed up;
* P5 path errors, an expired attachment, a temporarily unreachable source and an
  unconfirmed copy are indistinguishable for the model;
* P6 (#840 regression) a cached chat attachment is no longer viewable by
  ``event_id`` + ``attachment``.

The model tool runs through its declared schema, the direct tool dispatcher, the
real WorkspaceService and inspector, a real testing Manager on a Unix socket, the
real Connector package over TLS WSS and an isolated SQLite. Artifact:
``test-results/file-tool-feedback-e2e.json``.
"""

from __future__ import annotations

import base64
import io
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from PIL import Image
from tests.integration.test_external_agent_bridge import bridge as bridge
from tests.integration.test_file_copy_e2e import cached_attachment, manager_socket, png_bytes
from tests.integration.test_local_device_transport import actual_connector
from tests.support.service_dependencies import tool_dependencies

from yuki.capabilities.invocation import ToolInvocationContext, current_invocation
from yuki.capabilities.validation import JsonSchemaCapabilityValidator
from yuki.domain.conversations import ScopeType
from yuki.domain.messages import InboundMessage, SenderIdentity
from yuki.memory.repository import MemoryFactRepository
from yuki.memory.service import MemoryFactService
from yuki.persistence.repositories import EventLedgerRepository
from yuki.sandbox.client import SandboxClient
from yuki.services.agent_tools import AgentToolService, ToolRuntime
from yuki.services.image_preprocessor import ImagePreprocessor
from yuki.workspace.inspect import WorkspaceInspector
from yuki.workspace.service import WorkspaceService
from yuki.workspace.tools import workspace_tools

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Manager safe FDs require POSIX")

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT = ROOT / "test-results" / "file-tool-feedback-e2e.json"


def encoded(color: tuple[int, int, int], fmt: str, *, extra: tuple[int, int, int] | None = None):
    output = io.BytesIO()
    image = Image.new("RGB", (80, 60), color)
    if extra is None:
        image.save(output, fmt)
    else:
        image.save(output, fmt, save_all=True, append_images=[Image.new("RGB", (80, 60), extra)])
    return output.getvalue()


def center(data_url: str) -> tuple[int, ...]:
    raw = base64.b64decode(data_url.split(",", 1)[1])
    with Image.open(io.BytesIO(raw)) as image:
        rgb = image.convert("RGB")
        return tuple(rgb.getpixel((rgb.width // 2, rgb.height // 2)))


def near(actual: tuple[int, ...], expected: tuple[int, int, int]) -> bool:
    return all(abs(a - b) <= 12 for a, b in zip(actual, expected, strict=True))


def model_tools(bridge, workspace):
    """The declared schema plus the direct dispatcher, as the Main Agent calls them."""
    from tests.conftest import make_settings

    settings = make_settings(bridge.database.url)
    tools = AgentToolService(
        settings=settings,
        ledger=EventLedgerRepository(bridge.database),
        memories=MemoryFactService(MemoryFactRepository(bridge.database)),
        **tool_dependencies(bridge.database, settings),
    )
    tools.workspace_service = workspace
    runtime = ToolRuntime(
        inbound=InboundMessage(
            "file-feedback-trigger",
            "file-feedback-trigger",
            "message:private:normal",
            ScopeType.PRIVATE,
            SenderIdentity("10001"),
            "look at the file",
            bot_user_id="80001",
            person_id=bridge.env.person,
        ),
        execution_id="file-feedback-execution",
        conversation_id="file-feedback-conversation",
        target_presence_id="presence-test",
    )
    validator = JsonSchemaCapabilityValidator()
    validator.admit_tools(workspace_tools())
    schema = validator.freeze()

    async def call(name: str, arguments: dict[str, Any], request_id: str) -> dict[str, Any]:
        payload = json.dumps(arguments, ensure_ascii=False)
        admitted = schema.validate(name, payload)
        assert admitted.ok, admitted
        token = current_invocation.set(ToolInvocationContext(runtime, request_id))
        try:
            result = await tools.execute(name, payload, runtime)
        finally:
            current_invocation.reset(token)
        return {
            "error": result.error_code,
            "detail": result.public_message,
            "uncertain": result.uncertain,
            "images": [image.data_url for image in result.images],
            "data": result.data if isinstance(result.data, dict) else None,
        }

    return call


def write_artifact(cases: list[dict[str, Any]]) -> None:
    ARTIFACT.parent.mkdir(parents=True, exist_ok=True)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    ARTIFACT.write_text(
        json.dumps(
            {"issue": 880, "source_revision": revision, "cases": cases},
            ensure_ascii=False,
            indent=1,
        )
        + "\n",
        encoding="utf-8",
    )


async def test_file_tools_explain_locations_formats_and_sources(bridge, tmp_path, monkeypatch):
    cases: list[dict[str, Any]] = []

    def record(case: str, result: dict[str, Any], **facts: Any) -> None:
        cases.append(
            {
                "case": case,
                "error": result["error"],
                "detail": result["detail"],
                "uncertain": result["uncertain"],
                "images": len(result["images"]),
                **facts,
            }
        )

    device_root = tmp_path / "device-home"
    device_root.mkdir()
    cache = tmp_path / "media-cache"
    store = bridge.env.store
    device_id = bridge.device["device_id"]
    try:
        async with (
            manager_socket(tmp_path, store, cache) as (manager, socket),
            cached_attachment(bridge, cache, png_bytes()) as (media, event_id),
        ):
            client = SandboxClient(socket)
            client.local_devices = bridge.service.local_devices
            workspace = WorkspaceService(
                store,
                sandbox=client,
                visual_inspector=WorkspaceInspector(store, ImagePreprocessor()),
                conversation_media=media,
            )
            call = model_tools(bridge, workspace)
            root = manager.files.root
            red, green, blue = (220, 20, 20), (20, 200, 20), (20, 20, 220)
            (root / "shot.png").write_bytes(encoded(red, "PNG"))
            (root / "plain.jpg").write_bytes(encoded(red, "JPEG"))
            (root / "photo.jpg").write_bytes(encoded(green, "MPO", extra=blue))
            (root / "scan.jpg").write_bytes(encoded(red, "BMP"))
            (root / "broken.jpg").write_bytes(b"\xff\xd8\xff\xe0" + b"\x00" * 64)

            # P1: a /tmp product and a destination outside /workspace.
            outside = await call("view_file", {"path": "/tmp/shot.png"}, "view-tmp")
            record("view_tmp_without_device", outside)
            assert outside["error"] == "path_outside_workspace"
            assert "/workspace" in outside["detail"] and "run_command" in outside["detail"]
            assert "device" in outside["detail"]
            destination = await call(
                "copy_file", {"path": "shot.png", "destination": "/tmp/out.png"}, "copy-tmp"
            )
            record("copy_destination_outside", destination)
            assert destination["error"] == "path_outside_workspace"
            assert "/workspace" in destination["detail"]

            # P2: ordinary JPEG and an MPO named .jpg; only the primary image is read.
            plain = await call("view_file", {"path": "plain.jpg"}, "view-jpeg")
            record("jpeg", plain)
            assert plain["error"] is None and len(plain["images"]) == 1
            mpo = await call("view_file", {"path": "photo.jpg"}, "view-mpo")
            record("mpo_primary", mpo, center=center(mpo["images"][0]) if mpo["images"] else None)
            assert mpo["error"] is None and len(mpo["images"]) == 1
            assert near(center(mpo["images"][0]), green)

            # P3: a renamed BMP and a broken file, identified by content.
            bmp = await call("view_file", {"path": "scan.jpg"}, "view-bmp")
            record("bmp_named_jpg", bmp)
            assert bmp["error"] == "unsupported_format"
            assert "BMP" in bmp["detail"] and "PNG" in bmp["detail"]
            assert "run_command" in bmp["detail"]
            broken = await call("view_file", {"path": "broken.jpg"}, "view-broken")
            record("broken_image", broken)
            assert broken["error"] == "corrupt_image" and "run_command" in broken["detail"]

            # P5: missing path, unreachable computer, unconfirmed copy.
            missing = await call("view_file", {"path": "gone.png"}, "view-missing")
            record("missing_path", missing)
            assert missing["error"] == "FileNotFoundError" and "ls" in missing["detail"]
            offline = await call(
                "view_file",
                {"path": str(device_root / "shot.png"), "device": device_id},
                "view-device-offline",
            )
            record("device_offline", offline)
            assert offline["error"] == "device_file_read_unavailable"
            assert "离线" in offline["detail"]
            unconfirmed = await call(
                "copy_file",
                {
                    "path": "shot.png",
                    "destination": str(device_root / "copied.png"),
                    "to_device": device_id,
                },
                "copy-device-offline",
            )
            record("copy_unconfirmed", unconfirmed)
            assert unconfirmed["error"] and unconfirmed["uncertain"] is True
            assert unconfirmed["data"]["message"]

            # P6: the cached chat attachment by event and slot.
            attachment = await call(
                "view_file", {"event_id": event_id, "attachment": 0}, "view-attachment"
            )
            record("attachment", attachment)
            assert attachment["error"] is None and len(attachment["images"]) == 1

            # P4: the same name on the owner's computer is a different file.
            (device_root / "shot.png").write_bytes(encoded(green, "PNG"))
            async with actual_connector(bridge, tmp_path, monkeypatch):
                on_device = await call(
                    "view_file",
                    {"path": str(device_root / "shot.png"), "device": device_id},
                    "view-device",
                )
            in_environment = await call("view_file", {"path": "shot.png"}, "view-environment")
            record(
                "same_name_device",
                on_device,
                center=center(on_device["images"][0]) if on_device["images"] else None,
            )
            record(
                "same_name_environment",
                in_environment,
                center=center(in_environment["images"][0]) if in_environment["images"] else None,
            )
            assert on_device["error"] is None and near(center(on_device["images"][0]), green)
            assert in_environment["error"] is None
            assert near(center(in_environment["images"][0]), red)

            # P5: the attachment original after its 24 h lifetime.
            from datetime import UTC, datetime, timedelta

            await media._expire_page(datetime.now(UTC) + timedelta(days=2))
            for original in cache.rglob("*"):
                if original.is_file():
                    original.unlink()  # what the cache GC does to expired originals
            expired = await call(
                "view_file", {"event_id": event_id, "attachment": 0}, "view-expired"
            )
            record("attachment_expired", expired)
            assert expired["error"] == "attachment_expired" and "24" in expired["detail"]
    finally:
        write_artifact(cases)
