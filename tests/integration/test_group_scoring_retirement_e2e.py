"""Retire group scoring without changing ordinary replies or historical effects.

Failure cases specified before implementation:
* An 0185 master-on, semantic-off selector still proposes, turns off the master,
  changes conversation generation or leaves its epoch/revision unchanged.
* A legacy override prevents startup or survives in active configuration. An
  unrelated override, the config audit, a completed run or original work and
  its charges/receipt disappear. Reconciliation after restart admits it twice.
* Semantic off, Jev unavailable or auto reply off queues a scorer, declines via a
  plugin or samples a different owner. Ordinary group merging, name calls, explicit
  mentions and scheduled SELF waking remain separate (participation_off, auto_reply_merge,
  name_call, self_timed_wakeup). A short exact reply must survive a long quoted
  question, including attachments and concurrent roots (work_reply_media,
  group_work_attribution). A withdrawn source or oversized new body must not enter.
* The host imports an API 9 plugin, advertises a removed feature, carries approval
  over to the new manifest, or loses the previous permissions audit or saved values.
  A compatible and explicitly reapproved plugin must still work.

Run pytest -q tests/integration/test_group_scoring_retirement_e2e.py.
Local SQLite, synthetic plugin and receipts. No platform or paid provider.
"""

import asyncio
import json
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import insert, select, update
from sqlalchemy.exc import IntegrityError
from tests.conftest import make_settings
from tests.support.autonomy_repository_helpers import _accept, _scene
from tests.support.semantic_participation_host_helpers import _event_and_route, _host, _message
from tests.unit.test_participation_feedback import set_work, setup
from tests.unit.test_plugin_offline_configuration import manager_for, write_configured_plugin

from yuki import __version__
from yuki.admin.audit import AdminAuditService
from yuki.admin.config_service import RuntimeConfigService
from yuki.conversation.autonomy_binding import AutonomyOwner
from yuki.conversation.autonomy_db_models import AutonomyBindingModel, InitiativeRunModel
from yuki.conversation.autonomy_repository import AutonomyRepository
from yuki.persistence.database import Database
from yuki.persistence.models import RuntimeConfigOverrideModel
from yuki.persistence.schema_guard import require_canonical_schema
from yuki.plugin_host.manifest import ManifestValidationError, load_manifest
from yuki.plugin_host.repository import (
    PluginAuditRepository,
    PluginConfigRepository,
    PluginInstallationRepository,
)
from yuki.social.db_models import SocialOperationModel
from yuki_plugin_sdk.api import DEFAULT_FEATURES, PLUGIN_API_VERSION
from yuki_plugin_sdk.events import EventName
from yuki_plugin_sdk.observation import PluginObservationRequest
from yuki_plugin_sdk.permissions import PluginPermission

ARTIFACTS = Path(__file__).resolve().parents[2] / "test-results" / "group-retirement"
RETIRED = (
    "conversation.autonomous_admission_threshold",
    "conversation.autonomous_batch_limit",
    "conversation.autonomous_presence_window_seconds",
)
DEBOUNCE = "conversation.autonomous_debounce_seconds"


def _write(name, **facts):
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    (ARTIFACTS / f"{name}.json").write_text(
        json.dumps(facts, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8"
    )


async def test_legacy_upgrade_and_cold_reconciliation(tmp_path, monkeypatch):
    url = f"sqlite+aiosqlite:///{tmp_path / 'old.sqlite'}"
    monkeypatch.setenv("DATABASE_URL", url)
    await asyncio.to_thread(command.upgrade, Config("alembic.ini"), "0185")
    old = Database(url)
    try:
        service, _, run, task = await setup(old)
        await set_work(old, task, state="waiting_user", model_requests=3)
        repository = service.repository
        scene = await _scene(old)
        binding = await repository.get_binding(scene.conversation, 1)
        terminal = (await _accept(repository, scene, binding, "done")).run
        await repository.record_feedback(terminal.run_id, sequence=1, outcome="completed")
        now = datetime.now(UTC)
        async with old.immediate_session() as session:
            # The 0185 receipt predates dispatch authority. An ORM flush also
            # writes the nullable columns introduced by later migrations.
            receipt = (
                await session.execute(
                    insert(SocialOperationModel)
                    .values(
                        id=str(uuid4()),
                        source_turn_id=f"{run.conversation_id}:initiative:{run.run_id}",
                        tool_call_id="old-confirmed-send",
                        source_conversation_id=run.conversation_id,
                        action="send_message",
                        payload_hash="0" * 64,
                        target_kind="space",
                        target_id=run.space_id,
                        presence_id=run.presence_id,
                        status="succeeded",
                        created_at=now,
                        updated_at=now,
                    )
                    .returning(SocialOperationModel.id)
                )
            ).one()
            await session.execute(update(InitiativeRunModel).values(owner="legacy"))
            await session.execute(
                update(AutonomyBindingModel).values(
                    external_enabled=False, effective_owner="legacy"
                )
            )
            for key in (*RETIRED, DEBOUNCE):
                scoped = key == RETIRED[1]
                session.add(
                    RuntimeConfigOverrideModel(
                        config_key=key,
                        scope_type="group" if scoped else "global",
                        canonical_space_id=scene.space if scoped else None,
                        value_json="2",
                        value_type="integer" if key != DEBOUNCE else "number",
                        apply_mode="hot",
                        version=2,
                        created_at=now,
                        updated_at=now,
                        updated_by="operator",
                    )
                )
        await AdminAuditService(old).record(
            actor=SimpleNamespace(
                user_id="operator", trigger_message_id="audit", conversation_key=""
            ),
            capability="runtime_config",
            operation="set_override",
            target_type="config.global",
            target_id=RETIRED[0],
            after={"key": RETIRED[0], "value": 2},
            success=True,
        )
        history = await AdminAuditService(old).history()
        before = await repository.get_binding(scene.conversation, 1)
        accepted = await repository.get_run(run.run_id)
        settled = await repository.get_run(terminal.run_id)
    finally:
        await old.close()

    await asyncio.to_thread(command.upgrade, Config("alembic.ini"), "head")
    await require_canonical_schema(url)
    database = Database(url)
    try:
        repo = AutonomyRepository(database)
        after = await repo.get_binding(scene.conversation, 1)
        assert after.master_enabled and not after.external_enabled
        assert after.effective_owner is AutonomyOwner.OFF
        assert after.controller_epoch == before.controller_epoch + 1
        assert after.revision == before.revision + 1
        assert await repo.get_run(run.run_id) == accepted
        assert await repo.get_run(terminal.run_id) == settled
        assert await AdminAuditService(database).history() == history
        assert (await _accept(repo, scene, before)).run == accepted
        assert (await _accept(repo, scene, before, "late")).run is None
        with pytest.raises(IntegrityError):
            async with database.immediate_session() as session:
                await session.execute(update(AutonomyBindingModel).values(effective_owner="legacy"))
        monkeypatch.setenv("CONVERSATION_AUTONOMOUS_BATCH_LIMIT", "unused")
        settings = make_settings(url)
        config = RuntimeConfigService(settings=settings, database=database)
        await config.initialize()
        assert not set(RETIRED).intersection(config.registry.keys)
        policy = (await config.snapshot(group_id=scene.space)).conversation_policy()
        assert policy.autonomous_debounce_seconds == 2
        async with database.read_session() as reader:
            remaining = list(await reader.scalars(select(RuntimeConfigOverrideModel.config_key)))
        assert remaining == [DEBOUNCE]
        host, _ = await _host(database, tmp_path, observer=False)
        host.runtime_config = config
        try:
            await host._reconcile_outbox()
            restored = await host.work.by_source(f"initiative:{run.run_id}")
            assert restored["id"] == task["id"] and restored["model_requests"] == 3
            await set_work(database, restored, state="completed")
            await host._reconcile_outbox()
            await host._reconcile_outbox()
            assert not await repo.list_active()
            assert (await repo.get_run(run.run_id)).state == "completed"
            assert (await host.work.by_source(f"initiative:{run.run_id}"))["id"] == task["id"]
        finally:
            await host.close()
        async with database.read_session() as reader:
            (delivery,) = (await reader.scalars(select(SocialOperationModel))).all()
            assert delivery.id == receipt.id and delivery.status == "succeeded"
        enabled = await repo.transition(after, master_enabled=True, external_enabled=True)
        assert enabled.effective_owner is AutonomyOwner.SEMANTIC
        disabled = await repo.transition(enabled, master_enabled=False, external_enabled=True)
        assert disabled.effective_owner is AutonomyOwner.OFF
        _write(
            "upgrade",
            before=asdict(before),
            after=asdict(after),
            active_config=remaining,
            retired_config=RETIRED,
            audit_id=history[0].id,
            run=asdict(accepted),
            terminal=asdict(settled),
            work_id=restored["id"],
            model_requests=restored["model_requests"],
            receipt=delivery.id,
            status=delivery.status,
            final_state=(await repo.get_run(run.run_id)).state,
        )
    finally:
        await database.close()


async def test_sdk_migration_requires_real_approval(database, tmp_path):
    plugin_id = "test.configured"
    root = tmp_path / "plugins"
    plugin = root / plugin_id
    write_configured_plugin(plugin)
    path = plugin / "plugin.toml"
    current = path.read_text()
    path.write_text(current.replace(f'plugin_api = "{PLUGIN_API_VERSION}"', 'plugin_api = "9.0"'))
    old = load_manifest(plugin, yuki_version=__version__, host_plugin_api="9.0")
    installations = PluginInstallationRepository(database)
    await installations.upsert_discovered(
        plugin_id=old.id,
        name=old.name,
        version=old.version,
        plugin_api=old.plugin_api,
        yuki_requires=old.yuki_requires,
        manifest_hash=old.manifest_hash,
        entrypoint=old.entrypoint,
        requested_permissions=old.permissions,
    )
    approved = await installations.approve(plugin_id)
    await installations.set_enabled(plugin_id, enabled=True)
    await PluginConfigRepository(database).compare_and_set(
        plugin_id=plugin_id,
        scope_type="global",
        scope_id="",
        key="endpoint",
        expected_version=0,
        value="configured",
    )
    audit = PluginAuditRepository(database)
    await audit.record(
        plugin_id=plugin_id,
        actor_user_id="operator",
        operation="approve",
        permission="admission.signal.register",
        success=True,
    )
    original = await audit.history(plugin_id=plugin_id)
    manager, registry, service = manager_for(database, root)
    marker = plugin / "start-attempts.txt"
    with pytest.raises(ManifestValidationError, match="incompatible"):
        load_manifest(plugin, yuki_version=__version__)
    await manager.start()
    try:
        invalid = await installations.get(plugin_id)
        assert invalid.status == "invalid" and not invalid.enabled and not marker.exists()
        assert invalid.approved_permissions == approved.approved_permissions
        path.write_text(current)
        (pending,) = await manager.discover()
        assert pending.status == "pending_approval" and not pending.enabled
        assert not pending.approved_permissions and not registry.list() and not marker.exists()
        assert pending.manifest_hash != old.manifest_hash
        assert PLUGIN_API_VERSION == "10.0" and "admission.signal.v1" not in DEFAULT_FEATURES
        assert "turn.autonomous_declined" not in EventName
        assert "admission.signal.register" not in PluginPermission
        await manager.approve(plugin_id, actor_user_id="operator")
        assert (await service.read(plugin_id))["values"]["endpoint"] == "configured"
        await manager.enable(plugin_id, actor_user_id="operator")
        assert manager.running_plugin_ids == (plugin_id,)
        result = await manager.observe(plugin_id, PluginObservationRequest())
        assert result == {"endpoint": "configured"}
        assert original[0] in await audit.history(plugin_id=plugin_id)
        _write(
            "sdk",
            old_api=old.plugin_api,
            current_api=pending.plugin_api,
            load=invalid.status,
            changed_manifest=pending.status,
            running=manager.running_plugin_ids,
            original_permission=original[0].permission,
            original_audit_id=original[0].id,
            result=result,
        )
    finally:
        await manager.stop()


async def test_fresh_disabled_selector_and_jev_failure(database, tmp_path):
    host, _ = await _host(database, tmp_path)
    observed = []

    async def fail(snapshot, **_kwargs):
        observed.append(snapshot.focus.ref.event_id)
        raise ValueError("unavailable test observer")

    host._observer.evaluate = fail
    try:
        event = await _event_and_route(
            database, host.ledger, content="请帮我看图，你觉得不对吗？我很难过"
        )
        conversation = event.canonical_conversation_id
        initial = await host.repository.ensure_binding(conversation, 1)
        closed = await host.repository.transition(
            initial, master_enabled=True, external_enabled=False
        )
        assert closed.effective_owner is AutonomyOwner.OFF
        host.observe_context(_message(event), direct=False)
        await host.tick()
        assert observed == [f"event:{event.id}"]
        current = await host.repository.get_binding(conversation, 1)
        assert current.effective_owner is AutonomyOwner.SEMANTIC
        assert not await host.repository.list_active()
        _write(
            "observer-failure", before=asdict(closed), after=asdict(current), observations=observed
        )
    finally:
        await host.close()
