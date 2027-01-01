"""Approval follows the version actually reviewed, loaded, and handed to setup.

Case matrix before implementation:
- Entry module changes without changing the Manifest, timestamp or size. Doctor,
  approve, enable, discovery and restart must agree. Old approvals name no code.
- A package imports a child only on demand. New or rewritten files on disk cannot
  join the running definition. A replacement must load its own children even if
  Python cached bytecode. A sibling document or cache is not a code change.
- Setup keeps a choice across a save and apply, online or offline. A change both
  before the save and after the save must not silently authorize the new file.
  A legacy unversioned pending selection needs a new decision, as does "keep".
"""

import argparse
import asyncio
import hashlib
import json
import os
import py_compile
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

import httpx
import pytest
from tests.conftest import make_settings
from tests.unit.test_admin_api import admin as admin

from yuki import __version__, cli
from yuki.admin_api.client import plugin_mutation, read
from yuki.deployment_setup import service
from yuki.deployment_setup.command import _select_plugins
from yuki.deployment_setup.service import (
    EnvironmentDocument,
    SetupConfiguration,
    SetupPaths,
    SetupValidationError,
    apply_pending_plugins,
    commit_configuration,
)
from yuki.persistence.instance_lock import SQLiteApplicationLock
from yuki.plugin_host.manifest import load_manifest
from yuki.plugin_host.repository import PluginInstallationRepository
from yuki_plugin_sdk.api import PLUGIN_API_VERSION

PLUGIN = "test.contract"
ROUTE = f"plugins/{PLUGIN}"
SOURCE = """
class Fixture:
    async def register(self, registrar):
        pass

    async def start(self, context):
        pass

    async def stop(self):
        pass

    async def observe(self, context, request):
        return {"value": "one"}
"""


def save(case, **data):
    root = Path("test-results/phase2-plugin")
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{case}.json").write_text(json.dumps(data, sort_keys=True, indent=2) + "\n")


def write(root, *, package=False):
    plugin = root / "plugins" / PLUGIN
    plugin.mkdir(exist_ok=True, parents=True)
    (plugin / "plugin.toml").write_text(f"""id = "{PLUGIN}"
name = "Review"
description = "Versioned local fixture"
entrypoint = "demo:Fixture"
version = "1.0.0"
plugin_api = "{PLUGIN_API_VERSION}"
yuki_requires = ">=4"
""")
    if not package:
        entry = plugin / "demo.py"
        entry.write_text(SOURCE)
        return entry
    nested = plugin / "demo" / "nested"
    nested.mkdir(parents=True)
    (nested.parent / "__init__.py").write_text(
        SOURCE.replace(
            'return {"value": "one"}',
            'from .nested import values\n        return {"value": values.label}',
        )
    )
    (nested / "__init__.py").touch()
    module = nested / "values.py"
    module.write_text('label = "one"\n')
    return module


def replace_same_metadata(source):
    metadata = source.stat()
    source.write_bytes(source.read_bytes().replace(b"one", b"two"))
    os.utime(source, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))


async def approve_start(client):
    await plugin_mutation(client, PLUGIN, "approve")
    await plugin_mutation(client, PLUGIN, "enable")
    return await read(client, ROUTE)


@pytest.mark.parametrize("action", ["approve", "enable"])
async def test_management_never_grants_a_changed_entry(admin, tmp_path, action):
    client, _, manager, *_ = admin
    source = write(tmp_path)
    await manager.discover()
    if action == "enable":
        await plugin_mutation(client, PLUGIN, "approve")
    original = await read(client, ROUTE)
    replace_same_metadata(source)
    result = await client.post(
        f"/admin/v1/{ROUTE}/actions/{action}",
        json={
            "request_id": "6506ceea-6627-4d57-873f-0bcb190c6588",
            "expected_revision": original["revision"],
        },
    )
    assert result.status_code == 409, result.text
    assert not manager.running_plugin_ids
    await manager.discover()
    changed = await read(client, ROUTE)
    assert changed["manifest_hash"] != original["manifest_hash"]
    assert not changed["approval_valid"] and not changed["enabled"]
    assert changed["status"] == "pending_approval"
    assert (await approve_start(client))["running"]
    assert (await read(client, ROUTE + "/observe"))["value"] == "two"
    save(action, rejected=result.status_code, previous=original["manifest_hash"], changed=changed)


@pytest.mark.parametrize("cached", [True, False])
async def test_package_uses_approved_source_until_rediscovery(admin, tmp_path, cached):
    client, _, manager, *_ = admin
    child = write(tmp_path, package=True)
    await manager.discover()
    first = await approve_start(client)
    if cached:
        py_compile.compile(str(child), doraise=True)
    (child.parent / "README.md").write_text("Docs")
    virtual = child.parents[2] / "local-interpreter"
    virtual.mkdir()
    (virtual / "pyvenv.cfg").write_text("home = /python")
    (virtual / "helper.py").touch()
    (child.parent / "example.pyc").touch()
    await manager.discover()
    unchanged = await read(client, ROUTE)
    assert unchanged["running"] and unchanged["approved_permissions"] == []
    assert unchanged["manifest_hash"] == first["manifest_hash"]
    replace_same_metadata(child)
    lazy = await read(client, ROUTE + "/observe")
    assert lazy["value"] == "one"
    stale = await read(client, ROUTE)
    assert stale["running"] and not stale["approval_valid"] and not stale["manifest_hash_matches"]
    await manager.discover()
    pending = await read(client, ROUTE)
    assert not pending["enabled"] and not pending["running"] and not pending["approval_valid"]
    second = await approve_start(client)
    assert second["manifest_hash"] != first["manifest_hash"]
    assert (await read(client, ROUTE + "/observe"))["value"] == "two"
    extra = child.with_name("more.py")
    extra.touch()
    await manager.discover()
    assert (await read(client, ROUTE))["status"] == "pending_approval"
    await approve_start(client)
    extra.unlink()
    await manager.discover()
    assert not (await read(client, ROUTE))["approval_valid"]
    save(f"package-{cached}", first=first, lazy=lazy, changed=stale, pending=pending, second=second)


@pytest.mark.parametrize("legacy", [False, True])
async def test_start_rejects_changed_or_unversioned_approval(admin, tmp_path, database, legacy):
    client, _, manager, *_ = admin
    source = write(tmp_path)
    await manager.stop()
    manifest = load_manifest(source.parent, yuki_version=__version__)
    normalized = json.dumps(
        manifest.model_dump(mode="json"), sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    repository = PluginInstallationRepository(database)
    fingerprint = (
        hashlib.sha256(normalized.encode()).hexdigest() if legacy else manifest.manifest_hash
    )
    await repository.upsert_discovered(
        plugin_id=PLUGIN,
        name=manifest.name,
        version=manifest.version,
        plugin_api=manifest.plugin_api,
        yuki_requires=manifest.yuki_requires,
        manifest_hash=fingerprint,
        entrypoint=manifest.entrypoint,
        requested_permissions=(),
    )
    await repository.approve(PLUGIN)
    await repository.set_enabled(PLUGIN, enabled=True)
    if not legacy:
        replace_same_metadata(source)
    assert await manager.start() == ()
    pending = await read(client, ROUTE)
    assert pending["status"] == "pending_approval" and not pending["approval_valid"]
    approved = await approve_start(client)
    await manager.stop()
    assert await manager.start() == (PLUGIN,)
    assert (await read(client, ROUTE))["manifest_hash"] == approved["manifest_hash"]
    save(
        "legacy" if legacy else "restart", original=fingerprint, pending=pending, approved=approved
    )


@contextmanager
def setup_connection(monkeypatch, client, settings, active):
    @asynccontextmanager
    async def local_client(_):
        yield client

    monkeypatch.setattr(service, "admin_client", local_client)
    lock = SQLiteApplicationLock(settings.sqlite_path)
    if active:
        lock.acquire()
    try:
        yield
    finally:
        lock.release()


class Choice:
    def __init__(self, action):
        self.action = action

    def choose(self, *args, **kwargs):
        return self.action

    def line(self, text):
        pass

    warning = line


@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("stage", ["confirm", "apply", "previous"])
async def test_setup_applies_only_reviewed_version(
    admin, tmp_path, database, monkeypatch, active, stage
):
    client, _, manager, *_ = admin
    paths = SetupPaths(tmp_path)
    source = write(tmp_path)
    await manager.discover()
    settings = make_settings(database.url, plugin_directory=source.parent.parent)
    environment = {"DATABASE_URL": database.url}
    selected = _select_plugins(Choice("enable"), paths, environment, initial=True)
    if stage == "confirm":
        replace_same_metadata(source)
    commit_configuration(
        paths,
        EnvironmentDocument(""),
        SetupConfiguration(environment, "", selected, False),
        settings,
    )
    if stage == "apply":
        replace_same_metadata(source)
    elif stage == "previous":
        paths.pending.write_text(json.dumps({"schema_version": 1, "selected_plugins": [PLUGIN]}))

    with setup_connection(monkeypatch, client, settings, active):
        with pytest.raises(SetupValidationError):
            await apply_pending_plugins(paths, settings)
        record = await manager.show(PLUGIN)
        assert not record.enabled and record.approved_at is None
        assert not await asyncio.to_thread(
            _select_plugins, Choice("keep"), paths, environment, initial=False
        )
        selected = _select_plugins(Choice("enable"), paths, environment, initial=True)
        commit_configuration(
            paths,
            EnvironmentDocument(""),
            SetupConfiguration(environment, "", selected, False),
            settings,
        )
        assert await apply_pending_plugins(paths, settings) == 1
        approved = await manager.show(PLUGIN)
        assert approved.enabled and not paths.pending.exists()
        assert (
            approved.manifest_hash
            == load_manifest(source.parent, yuki_version=__version__).manifest_hash
        )
        if not active:
            await manager.stop()
            assert await manager.start() == (PLUGIN,)
        expected = "one" if stage == "previous" else "two"
        assert (await read(client, ROUTE + "/observe"))["value"] == expected
        save(f"setup-{stage}-{active}", version=approved.manifest_hash, observed=expected)


async def test_sibling_module_in_single_file_plugin_needs_new_approval(admin, tmp_path):
    """Trusted plugins may load a helper by filename outside the entry package."""
    client, _, manager, *_ = admin
    entry = write(tmp_path)
    helper = entry.with_name("helper.py")
    helper.write_text('label = "first"\n')
    entry.write_text(
        """import importlib.util
from pathlib import Path
spec = importlib.util.spec_from_file_location('helper', Path(__file__).with_name('helper.py'))
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)
"""
        + SOURCE.replace('"one"', "helper.label")
    )
    await manager.discover()
    reviewed = await approve_start(client)
    assert (await read(client, ROUTE + "/observe"))["value"] == "first"
    helper.write_text('label = "second"\n')
    await manager.stop()
    assert await manager.start() == ()
    fresh = await read(client, ROUTE)
    assert fresh["manifest_hash"] != reviewed["manifest_hash"]
    assert fresh["status"] == "pending_approval"
    await approve_start(client)
    assert (await read(client, ROUTE + "/observe"))["value"] == "second"
    save("sibling", first=reviewed["manifest_hash"], second=fresh["manifest_hash"])


@pytest.mark.parametrize("previous", ["pending", "enabled", "disabled"])
async def test_setup_recovers_same_revision_after_source_returns(
    admin, tmp_path, database, monkeypatch, previous
):
    client, _, manager, *_ = admin
    source = write(tmp_path)
    settings = make_settings(database.url, plugin_directory=source.parent.parent)
    paths = SetupPaths(tmp_path)
    await manager.discover()
    if previous == "enabled":
        await approve_start(client)
    selected = _select_plugins(Choice("enable"), paths, {}, initial=True)
    commit_configuration(
        paths, EnvironmentDocument(""), SetupConfiguration({}, "", selected, False), settings
    )
    if previous == "disabled":
        await plugin_mutation(client, PLUGIN, "disable")
    else:
        source.unlink()
        await manager.discover()
        assert (await read(client, ROUTE))["status"] == "invalid"
        write(tmp_path)

    with setup_connection(monkeypatch, client, settings, active=True):
        assert await apply_pending_plugins(paths, settings) == 1
        restored = await read(client, ROUTE)
        assert restored["approval_valid"] and restored["running"] and not restored["problems"]
        save(f"restored-{previous}", restored=restored)


async def test_cli_can_pin_the_reviewed_revision(admin, tmp_path, database, monkeypatch, capsys):
    """The CLI operator reviewed one snapshot, but another discovery can precede approval."""
    client, _, manager, *_ = admin
    source = write(tmp_path)
    await manager.discover()
    settings = make_settings(database.url)
    parser = argparse.ArgumentParser()
    cli._add_plugin_parser(parser.add_subparsers())

    @asynccontextmanager
    async def local_client(_):
        yield client

    monkeypatch.setattr(cli, "admin_client", local_client)

    async def invoke(*arguments):
        await cli._plugin_command(settings, parser.parse_args(["plugin", *arguments]))
        return json.loads(capsys.readouterr().out)

    offline = await invoke("validate", str(source.parent))
    inspected = await invoke("inspect", PLUGIN)
    assert offline["manifest_hash"] == inspected["manifest_hash"]
    replace_same_metadata(source)
    await manager.discover()
    with pytest.raises(httpx.HTTPStatusError) as error:
        await invoke("approve", PLUGIN, "--revision", str(inspected["revision"]))
    assert error.value.response.status_code == 409
    reviewed = await invoke("inspect", PLUGIN)
    approved = await invoke("approve", PLUGIN, "--revision", str(reviewed["revision"]))
    enabled = await invoke("enable", PLUGIN, "--revision", str(approved["revision"]))
    assert enabled["effective_state"]["status"] == "running"
    save("cli", original=offline["manifest_hash"], approved=reviewed["manifest_hash"])


@pytest.mark.parametrize("active", [True, False])
async def test_keep_then_reenable_does_not_reissue_the_same_grant(
    admin, tmp_path, database, monkeypatch, active
):
    """Preserve an existing approval when enabling a previously disabled version."""
    client, _, manager, *_ = admin
    source = write(tmp_path)
    settings = make_settings(database.url, plugin_directory=source.parent.parent)
    environment = {"DATABASE_URL": database.url}
    paths = SetupPaths(tmp_path)
    await manager.discover()
    await approve_start(client)
    disabled = await manager.disable(PLUGIN, actor_user_id="operator")
    assert disabled.approved_at is not None and not disabled.enabled
    with setup_connection(monkeypatch, client, settings, active):
        for action, expected in (("keep", False), ("enable", True)):
            selected = await asyncio.to_thread(
                _select_plugins, Choice(action), paths, environment, initial=False
            )
            commit_configuration(
                paths,
                EnvironmentDocument(""),
                SetupConfiguration(environment, "", selected, False),
                settings,
            )
            assert await apply_pending_plugins(paths, settings) == int(expected)
            result = await manager.show(PLUGIN)
            assert result.enabled == expected and result.approved_at == disabled.approved_at
        save(f"keep-{active}", grant_preserved=True, revision=disabled.manifest_hash)
