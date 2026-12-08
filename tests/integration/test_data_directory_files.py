"""Tool artifacts, plugin media and avatars live in the SQLite database's directory.

Failure cases this file covers:
  F1 default ``./data/yuki.db``: the files stay in ``data/`` under the working directory,
     exactly where earlier releases wrote them, so existing files do not disappear.
  F2 production ``////app/data/yuki.db`` started from ``/app``: the same directory again.
  F3 a database outside ``<cwd>/data``: all three follow the database instead of the
     working directory.
Not reachable through the application: a non-``sqlite+aiosqlite:///`` URL keeps ``data/``.
"""

import hashlib
import io
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PIL import Image
from tests.conftest import make_settings
from tests.support.model_profiles import write_fake_profiles

from yuki.application.lifecycle import LifecycleRegistry
from yuki.container import ApplicationContainer
from yuki.plugin_host.db_models import PluginInstallationModel
from yuki_plugin_sdk.api import PLUGIN_API_VERSION


def png(size: int) -> bytes:
    stream = io.BytesIO()
    Image.new("RGB", (size, size), "blue").save(stream, format="PNG")
    return stream.getvalue()


@pytest.mark.parametrize("layout", ["default", "production", "elsewhere"])
async def test_runtime_files_follow_the_database_directory(
    tmp_path, _database_template, monkeypatch, layout
):
    working = tmp_path / "app"
    working.mkdir()
    monkeypatch.chdir(working)
    if layout == "default":
        directory = Path("data")
        url = "sqlite+aiosqlite:///./data/yuki.db"
    elif layout == "production":
        directory = working / "data"
        url = f"sqlite+aiosqlite:///{(directory / 'yuki.db').as_posix()}"
    else:
        directory = tmp_path / "state"
        url = f"sqlite+aiosqlite:///{(directory / 'yuki.db').as_posix()}"
    directory.mkdir()
    shutil.copyfile(_database_template, directory / "yuki.db")
    expected = (working / "data" if layout != "elsewhere" else directory).resolve()
    app = ApplicationContainer(
        make_settings(
            url,
            model_profiles_file=write_fake_profiles(tmp_path / "models.toml"),
            plugin_system_enabled=False,
            plugin_directory=tmp_path / "plugins",
            workspace_directory=tmp_path / "workspace",
            conversation_media_cache_directory=tmp_path / "media",
            social_transfer_directory=tmp_path / "transfer",
            semantic_participation_state_path=tmp_path / "participation.sqlite3",
            memory_embedding_enabled=False,
        )
    )
    try:
        handle = await app.tool_artifacts.write_artifact(
            provider_id="core",
            tool_name="probe",
            content="complete original",
            media_type="text/plain",
        )
        assert (expected / "tool_artifacts" / f"{handle}.json").is_file()

        async with app.database.immediate_session() as session:
            session.add(
                PluginInstallationModel(
                    plugin_id="example.plugin",
                    name="example.plugin",
                    version="1.0",
                    plugin_api=PLUGIN_API_VERSION,
                    yuki_requires="*",
                    manifest_hash="manifest",
                    entrypoint="test:plugin",
                    status="running",
                    enabled=True,
                    discovered_at=datetime.now(UTC),
                    updated_at=datetime.now(UTC),
                )
            )
        media = await app.plugin_media_artifacts.create(
            plugin_id="example.plugin",
            data=png(4),
            content_type="image/png",
            filename="selected.png",
            ttl_seconds=3600,
            storage_mb=5,
        )
        resolved = await app.plugin_media_artifacts.resolve(
            plugin_id="example.plugin", handle_id=media.handle_id
        )
        assert resolved.local_path.is_relative_to(expected / "plugin_artifacts")
        assert resolved.local_path.is_file()

        avatar = png(1024)
        digest = hashlib.sha256(avatar).hexdigest()

        async def chunks():
            yield avatar

        assert app.client_api.avatars is not None
        await app.client_api.avatars.store.store(chunks(), digest, len(avatar))
        assert (expected / "character-assets" / "avatars" / digest / "512.png").is_file()
    finally:
        assert not await LifecycleRegistry._close_entries(app.lifecycle._entries)
