"""One Bot-owned cache is a read-only environment view and an existing safe FD source."""

import base64
import hashlib
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from tests.support.service_dependencies import workspace_service
from tests.unit.test_sticker_library import picture

from yuki.sandbox import persistent
from yuki.sandbox.persistent import PersistentManager
from yuki.services.image_preprocessor import ImagePreprocessor
from yuki.workspace.inspect import WorkspaceInspector
from yuki.workspace.store import WorkspaceStore

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Environment cache FDs require Linux")


def manager_at(tmp_path):
    cache = tmp_path / "bot-cache"
    cache.mkdir()
    owner = PersistentManager(
        tmp_path / "manager",
        WorkspaceStore(tmp_path / "artifacts"),
        "base-image",
        "egress",
        "",
        tmp_path / "home",
        testing=True,
        media_cache=cache,
    )
    owner.files.root.mkdir(parents=True, exist_ok=True)
    return owner, cache


async def test_cache_reads_copy_and_publication_reuse_safe_fd_without_writing_cache(tmp_path):
    owner, cache = manager_at(tmp_path)
    original = cache / "v1/conversation/101/0-original.png"
    original.parent.mkdir(parents=True)
    data = picture()
    original.write_bytes(data)
    version = hashlib.sha256(data).hexdigest()
    path = "/inputs/media-cache/v1/conversation/101/0-original.png"
    try:
        selected = owner.file_operation(
            "workspace_media_read", {"path": path, "expected_version": version}
        )
        assert selected["path"] == path and base64.b64decode(selected["base64"]) == data
        validated = owner.file_operation(
            "workspace_media_validate", {"path": path, "expected_version": version}
        )
        assert validated["version"] == version and "base64" not in validated
        workspace = workspace_service(owner.store)
        workspace.sandbox = SimpleNamespace(execute=owner.file_request)
        workspace.visual_inspector = WorkspaceInspector(owner.store, ImagePreprocessor())
        viewed = await workspace.execute(
            "view_file", {"path": path, "expected_version": version, "question": "查看缓存"}
        )
        assert viewed.images[0].workspace_path == path
        await workspace.validate_images(viewed.images)
        published = owner.file_operation(
            "workspace_publish", {"path": path, "expected_version": version}
        )
        assert owner.store.read_bytes(published["artifact_id"])[1] == data
        copied = await owner.file_request(
            "workspace_copy",
            {
                "path": path,
                "expected_version": version,
                "source_key": "attachment:101:0",
                "destination": "saved/original.png",
            },
            "direct-cache-copy",
        )
        assert (owner.files.root / "saved/original.png").read_bytes() == data
        assert copied["version"] == version
        denied = await owner.file_request(
            "workspace_copy",
            {"path": path, "source_key": "attachment:101:0", "destination": path},
            "cache-is-a-read-source",
        )
        assert denied["error"] == "path_outside_workspace"
        outside = tmp_path / "host-only"
        outside.mkdir()
        (outside / "private.bin").write_bytes(b"synthetic host-only bytes")
        (cache / "escape").symlink_to(outside, target_is_directory=True)
        with pytest.raises(OSError):
            owner.file_operation(
                "workspace_media_read", {"path": "/inputs/media-cache/escape/private.bin"}
            )
        original.unlink()
        original.symlink_to(outside / "private.bin")
        with pytest.raises(OSError):
            owner.file_operation("workspace_publish", {"path": path})
        assert owner.store.read_bytes(published["artifact_id"])[1] == data
    finally:
        await owner.close()


async def test_new_environment_mounts_same_cache_read_only_without_recreating_old_environment(
    tmp_path, monkeypatch
):
    owner, _cache = manager_at(tmp_path)
    current = {
        "Id": "preserved-rootfs",
        "State": {"Running": True, "StartedAt": "original-start"},
        "HostConfig": {"RestartPolicy": {"Name": "no"}},
        "NetworkSettings": {"Networks": {"egress": {"IPAddress": "172.30.0.2"}}},
        "Mounts": [
            {
                "Type": "volume",
                "Name": "yuki-media-cache",
                "Source": "/var/lib/docker/volumes/yuki-media-cache/_data",
                "Destination": "/home/yuki/inputs/media-cache",
                "RW": False,
            },
            # Created by this release: every environment file is mounted.
            *({"Destination": path} for path in persistent.ENVIRONMENT_MOUNTS),
        ],
    }
    owner.set_setting("checkpoint_image", "private-complete-rootfs")
    owner.inspect_container = AsyncMock(side_effect=[None, current])
    owner.command = AsyncMock(return_value=(0, b""))
    monkeypatch.setattr(
        persistent, "Execd", lambda *_: SimpleNamespace(request=AsyncMock(return_value={}))
    )
    try:
        await owner.recover()
        (command,) = (
            call.args for call in owner.command.await_args_list if call.args[1] == "create"
        )
        assert command[-1] == "private-complete-rootfs"
        # The Bot's cache volume by name; Docker resolves it, not a Manager path.
        assert (
            "type=volume,src=yuki-media-cache,dst=/home/yuki/inputs/media-cache,readonly" in command
        )
        assert owner.media_cache_shared and owner.ready
        assert owner.environment_status()["media_cache"] == {
            "path": "/inputs/media-cache",
            "configured": True,
            "shared": True,
        }
        # A changed configuration does not interrupt unrelated tools or replace an old container.
        current["Mounts"] = [{"Destination": path} for path in persistent.ENVIRONMENT_MOUNTS]
        owner.inspect_container = AsyncMock(return_value=current)
        owner.command.reset_mock()
        await owner.recover()
        # Only the look at the workspace mount point.
        assert [call.args[1] for call in owner.command.await_args_list] == ["exec"]
        assert owner.ready and not owner.media_cache_shared
        assert owner.container_id == "preserved-rootfs:original-start"
    finally:
        await owner.close()
