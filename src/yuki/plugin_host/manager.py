"""Persistent, failure-isolated lifecycle manager for trusted local plugins."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

from yuki.persistence.database import _complete, write_failure_phase
from yuki.persistence.unit_of_work import state_revision
from yuki.plugin_host.discovery import PluginDiscovery
from yuki.plugin_host.event_bus import PluginEventBus
from yuki.plugin_host.extension_registry import ExtensionKind, ExtensionRegistry
from yuki.plugin_host.loader import LoadedPlugin, PluginLoader
from yuki.plugin_host.manifest import PluginManifest
from yuki.plugin_host.repository import (
    PluginApprovalError,
    PluginAuditRepository,
    PluginInstallationRecord,
    PluginInstallationRepository,
)
from yuki_plugin_sdk.context import PluginContext
from yuki_plugin_sdk.errors import PluginLifecycleError
from yuki_plugin_sdk.models import JsonValue, RestartPolicy, StrictModel
from yuki_plugin_sdk.observation import (
    JsonObject,
    ObservablePlugin,
    PluginObservationContext,
    PluginObservationRequest,
)
from yuki_plugin_sdk.permissions import PluginPermission
from yuki_plugin_sdk.registrar import (
    BackgroundServiceRegistration,
    EventHookRegistration,
)


class PluginRevisionConflict(PluginApprovalError):
    """No lifecycle effect has started; the submitted revision is stale."""


class PluginManagementRejected(PluginApprovalError):
    """Approval/discovery preconditions failed before lifecycle effects."""


logger = logging.getLogger(__name__)


PluginContextFactory = Callable[
    [PluginManifest, frozenset[PluginPermission]],
    PluginContext | Awaitable[PluginContext],
]
PluginActivated = Callable[[PluginManifest], None]
PluginDeactivated = Callable[[str], None]


class PluginDoctorReport(StrictModel):
    plugin_id: str
    system_enabled: bool
    installed: bool
    manifest_available: bool
    manifest_hash_matches: bool
    approval_valid: bool
    enabled: bool
    running: bool
    status: str | None
    requested_permissions: tuple[str, ...] = ()
    approved_permissions: tuple[str, ...] = ()
    extension_count: int = 0
    background_task_count: int = 0
    problems: tuple[str, ...] = ()


def diagnose_plugin(
    plugin_id: str,
    *,
    system_enabled: bool,
    record: PluginInstallationRecord | None,
    available_hash: str | None = None,
    available_permissions: frozenset[str] | None = None,
    running: bool = False,
    extension_count: int = 0,
    background_task_count: int = 0,
) -> PluginDoctorReport:
    """Project installation, manifest, and runtime facts into a doctor report."""

    available = available_hash is not None
    manifest_matches = bool(
        record is not None and available and record.manifest_hash == available_hash
    )
    approval_valid = bool(
        record is not None
        and available
        and manifest_matches
        and record.approved_at is not None
        and available_permissions is not None
        and set(record.approved_permissions) <= set(available_permissions)
    )
    problems: list[str] = []
    if not system_enabled:
        problems.append("plugin_system_disabled")
    if record is None:
        problems.append("not_installed")
    if not available:
        problems.append("manifest_unavailable")
    elif record is not None and not manifest_matches:
        problems.append("manifest_hash_changed")
    if record is not None and not approval_valid:
        problems.append("approval_missing_or_stale")
    if record is not None and not record.enabled:
        problems.append("disabled")
    if record is not None and record.last_error_category:
        problems.append(f"last_error:{record.last_error_category}")
    return PluginDoctorReport(
        plugin_id=plugin_id,
        system_enabled=system_enabled,
        installed=record is not None,
        manifest_available=available,
        manifest_hash_matches=manifest_matches,
        approval_valid=approval_valid,
        enabled=record.enabled if record is not None else False,
        running=running,
        status=record.status if record is not None else None,
        requested_permissions=record.requested_permissions if record else (),
        approved_permissions=record.approved_permissions if record else (),
        extension_count=extension_count,
        background_task_count=background_task_count,
        problems=tuple(problems),
    )


@dataclass(frozen=True, slots=True)
class _AvailablePlugin:
    manifest: PluginManifest
    root: Path


@dataclass(slots=True)
class _ManagedPlugin:
    loaded: LoadedPlugin
    manifest: PluginManifest
    approved_permissions: frozenset[PluginPermission]
    context: PluginContext
    background_tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _PluginDefinition:
    loaded: LoadedPlugin
    approved_permissions: frozenset[PluginPermission]
    extensions: ExtensionRegistry


class PluginManager:
    """Coordinate discovery, approval, loading, hooks, and managed tasks.

    The manager governs APIs for trusted in-process code; it is not an OS sandbox.
    """

    def __init__(
        self,
        *,
        enabled: bool,
        discovery: PluginDiscovery,
        installations: PluginInstallationRepository,
        loader: PluginLoader,
        extensions: ExtensionRegistry,
        event_bus: PluginEventBus,
        context_factory: PluginContextFactory,
        on_activated: PluginActivated | None = None,
        on_deactivated: PluginDeactivated | None = None,
        audit: PluginAuditRepository | None = None,
        start_timeout_seconds: float = 10.0,
        stop_timeout_seconds: float = 10.0,
        background_task_limit: int = 4,
        failure_disable_threshold: int = 3,
    ) -> None:
        self.configure_limits(
            start_timeout_seconds=start_timeout_seconds,
            stop_timeout_seconds=stop_timeout_seconds,
            background_task_limit=background_task_limit,
            failure_disable_threshold=failure_disable_threshold,
        )
        self._enabled = enabled
        self._discovery = discovery
        self._installations = installations
        self._loader = loader
        self._extensions = extensions
        self._event_bus = event_bus
        self._context_factory = context_factory
        self._on_activated = on_activated
        self._on_deactivated = on_deactivated
        self._audit = audit
        self._available: dict[str, _AvailablePlugin] = {}
        self._definitions: dict[str, _PluginDefinition] = {}
        self._running: dict[str, _ManagedPlugin] = {}
        self._active = False
        self._lock = asyncio.Lock()

    def configure_limits(
        self,
        *,
        start_timeout_seconds: float,
        stop_timeout_seconds: float,
        background_task_limit: int,
        failure_disable_threshold: int,
    ) -> None:
        if start_timeout_seconds <= 0 or stop_timeout_seconds <= 0:
            raise ValueError("plugin lifecycle timeouts must be positive")
        if background_task_limit <= 0 or failure_disable_threshold <= 0:
            raise ValueError("plugin lifecycle limits must be positive")
        self._start_timeout = start_timeout_seconds
        self._stop_timeout = stop_timeout_seconds
        self._background_task_limit = background_task_limit
        self._failure_disable_threshold = failure_disable_threshold

    @property
    def system_enabled(self) -> bool:
        return self._enabled

    @property
    def running_count(self) -> int:
        return len(self._running)

    @property
    def running_plugin_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._running))

    async def discover(self) -> tuple[PluginInstallationRecord, ...]:
        async with self._lock:
            return await self._discover_unlocked()

    async def start(self) -> tuple[str, ...]:
        async with self._lock:
            if not self._enabled:
                self._active = False
                return ()
            self._active = True
            try:
                await self._discover_unlocked()
                for record in await self._installations.list_all():
                    if record.enabled:
                        await self._start_one_unlocked(record.plugin_id)
                    elif record.approved_at is not None:
                        await self._prepare_definition_unlocked(record.plugin_id)
                return self.running_plugin_ids
            except asyncio.CancelledError as original:
                self._active = False
                try:
                    await self._stop_running_unlocked()
                except BaseException as cleanup:  # noqa: BLE001
                    original.add_note(f"plugin_start_cleanup_failed:{type(cleanup).__name__}")
                raise

    async def stop(self) -> None:
        async with self._lock:
            self._active = False
            await self._stop_running_unlocked()

    async def _stop_running_unlocked(self) -> None:
        failure: BaseException | None = None
        for plugin_id in tuple(sorted(self._running, reverse=True)):
            final_status = None
            try:
                record = await self._installations.get(plugin_id)
                final_status = "approved" if record is not None and record.enabled else "disabled"
            except BaseException as exc:  # noqa: BLE001
                if failure is None:
                    failure = exc
                else:
                    failure.add_note(f"plugin_shutdown_failed:{plugin_id}:{type(exc).__name__}")
            try:
                await self._stop_one_unlocked(plugin_id, final_status=final_status)
            except BaseException as exc:  # noqa: BLE001
                if failure is None:
                    failure = exc
                else:
                    failure.add_note(f"plugin_shutdown_failed:{plugin_id}:{type(exc).__name__}")
        for plugin_id in tuple(self._definitions):
            self._discard_definition(plugin_id)
        if failure is not None:
            raise failure

    async def _check_version(
        self, available: _AvailablePlugin, record: PluginInstallationRecord
    ) -> None:
        current = await asyncio.to_thread(self._discovery.inspect, available.root)
        if (
            current.manifest is None
            or current.manifest.manifest_hash != record.manifest_hash
            or available.manifest.manifest_hash != record.manifest_hash
        ):
            raise PluginManagementRejected("plugin source or manifest changed; discover it again")

    async def approve(
        self,
        plugin_id: str,
        *,
        actor_user_id: str,
        permissions: Iterable[PluginPermission | str] | None = None,
        expected_revision: int | None = None,
    ) -> PluginInstallationRecord:
        async with self._lock:
            available = self._available.get(plugin_id)
            record = await self._installations.get(plugin_id)
            if expected_revision is not None and (
                record is None or state_revision(record.updated_at) != expected_revision
            ):
                raise PluginRevisionConflict("plugin revision changed")
            if available is None or record is None:
                await self._record_audit(
                    plugin_id,
                    actor_user_id=actor_user_id,
                    operation="approve",
                    success=False,
                    error_category="plugin_not_discovered",
                )
                raise PluginManagementRejected("plugin is not currently discovered")
            await self._check_version(available, record)
            selected = self._normalize_permissions(permissions)
            if selected is None:
                selected = tuple(permission.value for permission in available.manifest.permissions)
            requested = {permission.value for permission in available.manifest.permissions}
            if not set(selected) <= requested:
                await self._record_audit(
                    plugin_id,
                    actor_user_id=actor_user_id,
                    operation="approve",
                    success=False,
                    error_category="permission_not_requested",
                )
                raise PluginManagementRejected(
                    "approved permissions must be requested by the plugin"
                )
            if plugin_id in self._running and set(selected) != set(record.approved_permissions):
                await self._stop_one_unlocked(plugin_id, final_status=None)
                await self._installations.set_enabled(plugin_id, enabled=False)
            approved = await self._installations.approve(plugin_id, permissions=selected)
            if approved is None:
                raise PluginApprovalError("plugin is not installed")
            await self._prepare_definition_unlocked(plugin_id)
            await self._record_audit(
                plugin_id,
                actor_user_id=actor_user_id,
                operation="approve",
                success=True,
                detail={"permission_count": len(approved.approved_permissions)},
            )
            current = await self._installations.get(plugin_id)
            assert current is not None
            return current

    async def enable(
        self, plugin_id: str, *, actor_user_id: str, expected_revision: int | None = None
    ) -> PluginInstallationRecord:
        async with self._lock:
            available = self._available.get(plugin_id)
            record = await self._installations.get(plugin_id)
            if expected_revision is not None and (
                record is None or state_revision(record.updated_at) != expected_revision
            ):
                raise PluginRevisionConflict("plugin revision changed")
            if available is None or record is None:
                raise PluginManagementRejected("plugin is not currently discovered")
            await self._check_version(available, record)
            enabled = await self._installations.set_enabled(plugin_id, enabled=True)
            if enabled is None:
                raise PluginApprovalError("plugin is not installed")
            started = True
            if self._active and self._enabled:
                started = await self._start_one_unlocked(plugin_id)
            current = await self._installations.get(plugin_id)
            assert current is not None
            await self._record_audit(
                plugin_id,
                actor_user_id=actor_user_id,
                operation="enable",
                success=started,
                error_category=None if started else current.last_error_category,
            )
            return current

    async def disable(
        self, plugin_id: str, *, actor_user_id: str, expected_revision: int | None = None
    ) -> PluginInstallationRecord:
        async with self._lock:
            record = await self._installations.get(plugin_id)
            if expected_revision is not None and (
                record is None or state_revision(record.updated_at) != expected_revision
            ):
                raise PluginRevisionConflict("plugin revision changed")
            if record is None:
                raise PluginApprovalError("plugin is not installed")
            await self._stop_one_unlocked(plugin_id, final_status=None)
            self._event_bus.unsubscribe_plugin(plugin_id)
            self._extensions.remove_plugin(plugin_id)
            disabled = await self._installations.set_enabled(plugin_id, enabled=False)
            assert disabled is not None
            await self._record_audit(
                plugin_id,
                actor_user_id=actor_user_id,
                operation="disable",
                success=True,
            )
            return disabled

    async def list(self) -> tuple[PluginInstallationRecord, ...]:
        return await self._installations.list_all()

    async def public_capabilities(self) -> tuple[dict[str, str], ...]:
        """Read approved presentation metadata without exposing configuration or grants."""
        if not self._enabled:
            return ()
        async with self._lock:
            result = []
            for record in await self._installations.list_all():
                available = self._available.get(record.plugin_id)
                if (
                    record.enabled
                    and record.approved_at is not None
                    and available is not None
                    and record.manifest_hash == available.manifest.manifest_hash
                ):
                    manifest = available.manifest
                    result.append(
                        {
                            "id": manifest.id,
                            "name": manifest.name,
                            "description": manifest.description,
                        }
                    )
            return tuple(result)

    async def show(self, plugin_id: str) -> PluginInstallationRecord | None:
        return await self._installations.get(plugin_id)

    def configuration_schema(self, plugin_id: str) -> type[BaseModel] | None:
        """Read the approved definition; runtime stop/failure does not remove its schema."""
        definition = self._definitions.get(plugin_id)
        if definition is None:
            return None
        items = definition.extensions.list(kind=ExtensionKind.CONFIG_SCHEMA)
        if len(items) != 1:
            return None
        schema = items[0].registration
        return schema if isinstance(schema, type) and issubclass(schema, BaseModel) else None

    async def observe(self, plugin_id: str, request: PluginObservationRequest) -> JsonObject:
        async with self._lock:
            managed = self._running.get(plugin_id)
            if managed is None or not isinstance(managed.loaded.instance, ObservablePlugin):
                raise PluginManagementRejected("observation_unavailable")
            instance = managed.loaded.instance
            if not inspect.iscoroutinefunction(instance.observe):
                raise PluginManagementRejected("observation_unavailable")
            permissions = managed.approved_permissions & frozenset(
                {
                    PluginPermission.PLUGIN_CONFIG_READ,
                    PluginPermission.STORAGE_PRIVATE,
                }
            )
            manifest = managed.manifest
        # No manager lock or SQLite writer is held while plugin code observes.
        async with asyncio.timeout(5):
            context = self._context_factory(manifest, permissions)
            if inspect.isawaitable(context):
                context = await context

            async def config(key: str) -> JsonValue:
                return await context.config.get(key)

            async def state(namespace: str, key: str) -> JsonValue:
                return await context.storage.get(namespace, key)

            result = await instance.observe(PluginObservationContext(config, state), request)
        # Observations are public plugin projections, never the private context.
        encoded = json.dumps(result, ensure_ascii=False, allow_nan=False)
        if type(result) is not dict or len(encoded.encode()) > 64 * 1024:
            raise PluginManagementRejected("observation_invalid")
        async with self._lock:
            if self._running.get(plugin_id) is not managed:
                raise PluginManagementRejected("observation_changed")
        return result

    async def doctor(self, plugin_id: str) -> PluginDoctorReport:
        async with self._lock:
            record = await self._installations.get(plugin_id)
            available = self._available.get(plugin_id)
            current = (
                (await asyncio.to_thread(self._discovery.inspect, available.root)).manifest
                if available is not None
                else None
            )
            managed = self._running.get(plugin_id)
            return diagnose_plugin(
                plugin_id,
                system_enabled=self._enabled,
                record=record,
                available_hash=current.manifest_hash if current else None,
                available_permissions=(
                    frozenset(p.value for p in current.permissions) if current else None
                ),
                running=managed is not None,
                extension_count=len(self._extensions.list(plugin_id=plugin_id)),
                background_task_count=(len(managed.background_tasks) if managed is not None else 0),
            )

    async def _discover_unlocked(self) -> tuple[PluginInstallationRecord, ...]:
        if not self._enabled:
            return ()
        discovered = await asyncio.to_thread(self._discovery.discover)
        old_records = {record.plugin_id: record for record in await self._installations.list_all()}
        available: dict[str, _AvailablePlugin] = {}
        persisted: list[PluginInstallationRecord] = []
        scanned_directories = {item.record.directory.name for item in discovered}
        for item in discovered:
            manifest = item.manifest
            if manifest is None:
                continue
            old = old_records.get(manifest.id)
            if old is not None and old.manifest_hash != manifest.manifest_hash:
                await self._stop_one_unlocked(manifest.id, final_status=None)
                self._discard_definition(manifest.id)
            record = await self._installations.upsert_discovered(
                plugin_id=manifest.id,
                name=manifest.name,
                version=manifest.version,
                plugin_api=manifest.plugin_api,
                yuki_requires=manifest.yuki_requires,
                manifest_hash=manifest.manifest_hash,
                entrypoint=manifest.entrypoint,
                requested_permissions=(permission.value for permission in manifest.permissions),
            )
            available[manifest.id] = _AvailablePlugin(manifest, item.record.directory)
            persisted.append(record)
        for plugin_id in old_records.keys() - available.keys():
            if plugin_id in self._running:
                await self._stop_one_unlocked(plugin_id, final_status=None)
            self._discard_definition(plugin_id)
            await self._installations.set_enabled(plugin_id, enabled=False)
            error_category = (
                "manifest_invalid" if plugin_id in scanned_directories else "manifest_missing"
            )
            await self._installations.set_status(
                plugin_id,
                status="invalid",
                error_category=error_category,
            )
        self._available = available
        return tuple(persisted)

    def _discard_definition(self, plugin_id: str) -> None:
        definition = self._definitions.pop(plugin_id, None)
        if definition is not None:
            self._loader.unload(definition.loaded)

    async def _prepare_definition_unlocked(self, plugin_id: str) -> _PluginDefinition | None:
        available = self._available.get(plugin_id)
        record = await self._installations.get(plugin_id)
        if (
            available is None
            or record is None
            or record.approved_at is None
            or record.manifest_hash != available.manifest.manifest_hash
        ):
            return None
        try:
            approved = frozenset(
                PluginPermission(permission)
                for permission in record.approved_permissions
                if permission not in {"runtime.config.read", "runtime.config.write"}
            )
        except ValueError:
            await self._record_start_failure(plugin_id, "invalid_approved_permission")
            return None
        if not approved <= set(available.manifest.permissions):
            await self._record_start_failure(plugin_id, "approval_scope_invalid")
            return None
        previous = self._definitions.get(plugin_id)
        if previous is not None and (
            previous.loaded.manifest.manifest_hash == available.manifest.manifest_hash
            and previous.loaded.root == available.root.resolve()
            and previous.approved_permissions == approved
        ):
            return previous
        self._discard_definition(plugin_id)
        loaded = None
        try:
            loaded = self._loader.load(available.root, available.manifest)
            extensions = ExtensionRegistry()
            registrar = extensions.registrar(
                plugin_id, approved, approval_revision=available.manifest.manifest_hash
            )
            async with asyncio.timeout(self._start_timeout):
                await loaded.instance.register(registrar)
            definition = _PluginDefinition(loaded, approved, extensions)
            self._definitions[plugin_id] = definition
            return definition
        except asyncio.CancelledError:
            if loaded is not None:
                self._loader.unload(loaded)
            raise
        except Exception as exc:  # noqa: BLE001
            if loaded is not None:
                self._loader.unload(loaded)
            await self._record_start_failure(plugin_id, type(exc).__name__)
            return None

    async def _start_one_unlocked(self, plugin_id: str) -> bool:  # noqa: C901, PLR0912
        if plugin_id in self._running:
            return True
        available = self._available.get(plugin_id)
        record = await self._installations.get(plugin_id)
        if available is None or record is None:
            return False
        if not record.enabled or record.approved_at is None:
            return False
        if record.manifest_hash != available.manifest.manifest_hash:
            await self._installations.set_enabled(plugin_id, enabled=False)
            await self._installations.set_status(
                plugin_id,
                status="pending_approval",
                error_category="manifest_hash_changed",
            )
            return False
        definition = await self._prepare_definition_unlocked(plugin_id)
        if definition is None:
            return False
        approved = definition.approved_permissions

        loaded: LoadedPlugin | None = None
        context: PluginContext | None = None
        start_called = False
        try:
            loaded = self._loader.instantiate(definition.loaded)
            registrar = self._extensions.registrar(
                plugin_id, approved, approval_revision=available.manifest.manifest_hash
            )
            async with asyncio.timeout(self._start_timeout):
                await loaded.instance.register(registrar)
            event_hooks = self._event_registrations(plugin_id)
            background_services = self._background_registrations(plugin_id)
            self._validate_background_limits(available.manifest, background_services)
            for hook in event_hooks:
                self._event_bus.subscribe(
                    plugin_id=plugin_id,
                    hook_id=hook.metadata.id,
                    event=hook.metadata.event,
                    handler=hook.handler,
                    priority=hook.metadata.priority,
                    timeout_seconds=hook.metadata.timeout_seconds,
                )
            await self._installations.set_status(plugin_id, status="registered")
            context = await self._make_context(available.manifest, approved)
            await self._installations.set_status(plugin_id, status="starting")
            start_called = True
            async with asyncio.timeout(self._start_timeout):
                await loaded.instance.start(context)
            managed = _ManagedPlugin(loaded, available.manifest, approved, context)
            self._running[plugin_id] = managed
            if self._on_activated is not None:
                self._on_activated(available.manifest)
            await self._installations.set_status(plugin_id, status="running")
            for registration in background_services:
                self._start_background_task(plugin_id, registration)
            return True
        except asyncio.CancelledError as original:
            try:
                await self._rollback_start_unlocked(
                    plugin_id,
                    loaded,
                    context=context,
                    start_called=start_called,
                )
                await self._installations.set_status(plugin_id, status="approved")
            except BaseException as cleanup:  # noqa: BLE001
                original.add_note(f"plugin_start_cleanup_failed:{type(cleanup).__name__}")
            raise
        except Exception as exc:
            if isinstance(exc, SQLAlchemyError) or write_failure_phase(exc) is not None:
                try:
                    await self._rollback_start_unlocked(
                        plugin_id, loaded, context=context, start_called=start_called
                    )
                except BaseException as cleanup:  # noqa: BLE001
                    exc.add_note(f"plugin_start_cleanup_failed:{type(cleanup).__name__}")
                raise
            error_category = (
                "start_timeout" if isinstance(exc, TimeoutError) else type(exc).__name__
            )
            logger.warning(
                "plugin_start_failed plugin_id=%s error_category=%s",
                plugin_id,
                error_category,
            )
            await self._rollback_start_unlocked(
                plugin_id,
                loaded,
                context=context,
                start_called=start_called,
            )
            await self._record_start_failure(plugin_id, error_category)
            return False

    async def _rollback_start_unlocked(
        self,
        plugin_id: str,
        loaded: LoadedPlugin | None,
        *,
        context: PluginContext | None,
        start_called: bool,
    ) -> None:
        async def cleanup() -> None:
            managed = self._running.pop(plugin_id, None)
            try:
                if loaded is not None and start_called:
                    try:
                        async with asyncio.timeout(self._stop_timeout):
                            await loaded.instance.stop()
                    except (Exception, asyncio.CancelledError) as exc:  # noqa: BLE001
                        logger.warning(
                            "plugin_start_rollback_stop_failed plugin_id=%s error_category=%s",
                            plugin_id,
                            "stop_timeout" if isinstance(exc, TimeoutError) else type(exc).__name__,
                        )
            finally:
                try:
                    managed_context = managed.context if managed is not None else context
                    await self._close_context(managed_context)
                finally:
                    tasks = tuple(managed.background_tasks.values()) if managed is not None else ()
                    for task in tasks:
                        task.cancel()
                    try:
                        if tasks:
                            await asyncio.gather(*tasks, return_exceptions=True)
                    finally:
                        self._deactivate_extensions(plugin_id)
                        self._event_bus.unsubscribe_plugin(plugin_id)
                        self._extensions.remove_plugin(plugin_id)

        _, cancellation = await _complete(cleanup())
        if cancellation is not None:
            raise cancellation

    async def _stop_one_unlocked(
        self,
        plugin_id: str,
        *,
        final_status: str | None,
        record_stop_failure: bool = True,
    ) -> None:
        managed = self._running.pop(plugin_id, None)
        self._event_bus.unsubscribe_plugin(plugin_id)
        if managed is None:
            self._deactivate_extensions(plugin_id)
            self._extensions.remove_plugin(plugin_id)
            if final_status is not None:
                await self._installations.set_status(plugin_id, status=final_status)
            return
        failure: BaseException | None = None
        try:
            await self._installations.set_status(plugin_id, status="stopping")
        except BaseException as exc:  # noqa: BLE001
            failure = exc
        try:
            error_category, cancellation = await _complete(self._stop_managed(plugin_id, managed))
            failure = failure or cancellation
        except BaseException as exc:  # noqa: BLE001
            if failure is None:
                failure = exc
            else:
                failure.add_note(f"plugin_cleanup_failed:{type(exc).__name__}")
        if failure is not None:
            raise failure
        if error_category is not None and record_stop_failure:
            await self._installations.record_failure(
                plugin_id,
                error_category=error_category,
                disable_threshold=self._failure_disable_threshold,
            )
        elif final_status is not None:
            await self._installations.set_status(plugin_id, status=final_status)

    async def _stop_managed(self, plugin_id: str, managed: _ManagedPlugin) -> str | None:
        """Finish the original plugin and its actual tasks even when metadata failed."""
        error_category: str | None = None
        try:
            try:
                async with asyncio.timeout(self._stop_timeout):
                    await managed.loaded.instance.stop()
            except TimeoutError:
                error_category = "stop_timeout"
            except Exception as exc:
                if isinstance(exc, SQLAlchemyError) or write_failure_phase(exc) is not None:
                    raise
                error_category = type(exc).__name__
        finally:
            try:
                await self._close_context(managed.context)
            finally:
                tasks = tuple(managed.background_tasks.values())
                for task in tasks:
                    task.cancel()
                try:
                    if tasks:
                        async with asyncio.timeout(self._stop_timeout):
                            await asyncio.gather(*tasks, return_exceptions=True)
                except TimeoutError:
                    error_category = error_category or "background_stop_timeout"
                finally:
                    self._deactivate_extensions(plugin_id)
                    self._extensions.remove_plugin(plugin_id)
        return error_category

    def _deactivate_extensions(self, plugin_id: str) -> None:
        callback = self._on_deactivated
        if callback is None:
            return
        try:
            callback(plugin_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "plugin_extension_deactivate_failed plugin_id=%s error_category=%s",
                plugin_id,
                type(exc).__name__,
            )

    async def _close_context(self, context: PluginContext | None) -> None:
        if context is None:
            return
        close = getattr(context, "close_host_resources", None)
        if not callable(close):
            return
        try:
            async with asyncio.timeout(self._stop_timeout):
                await close()
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "plugin_context_stop_failed plugin_id=%s error_category=%s",
                context.plugin_id,
                type(exc).__name__,
            )

    def _start_background_task(
        self,
        plugin_id: str,
        registration: BackgroundServiceRegistration,
    ) -> None:
        managed = self._running.get(plugin_id)
        if managed is None:
            return
        name = registration.metadata.name
        task: asyncio.Task[None] = asyncio.create_task(
            self._invoke_background(registration),
            name=f"yuki-plugin:{plugin_id}:{name}",
        )
        managed.background_tasks[name] = task
        task.add_done_callback(partial(self._background_done, plugin_id, registration))

    @staticmethod
    async def _invoke_background(registration: BackgroundServiceRegistration) -> None:
        await registration.runner()

    def _background_done(
        self,
        plugin_id: str,
        registration: BackgroundServiceRegistration,
        task: asyncio.Task[None],
    ) -> None:
        managed = self._running.get(plugin_id)
        if managed is None or managed.background_tasks.get(registration.metadata.name) is not task:
            return
        managed.background_tasks.pop(registration.metadata.name)
        if task.cancelled():
            return
        error = task.exception()
        if error is None:
            return
        logger.warning(
            "plugin_background_failed plugin_id=%s service=%s error_category=%s",
            plugin_id,
            registration.metadata.name,
            type(error).__name__,
        )
        if registration.metadata.restart_policy is RestartPolicy.ON_FAILURE and self._active:
            self._start_background_task(plugin_id, registration)

    def _event_registrations(self, plugin_id: str) -> tuple[EventHookRegistration, ...]:
        result: list[EventHookRegistration] = []
        for extension in self._extensions.list(plugin_id=plugin_id, kind=ExtensionKind.EVENT_HOOK):
            if not isinstance(extension.registration, EventHookRegistration):
                raise PluginLifecycleError("invalid event hook registration")
            result.append(extension.registration)
        return tuple(result)

    def _background_registrations(
        self, plugin_id: str
    ) -> tuple[BackgroundServiceRegistration, ...]:
        result: list[BackgroundServiceRegistration] = []
        for extension in self._extensions.list(
            plugin_id=plugin_id, kind=ExtensionKind.BACKGROUND_SERVICE
        ):
            if not isinstance(extension.registration, BackgroundServiceRegistration):
                raise PluginLifecycleError("invalid background service registration")
            result.append(extension.registration)
        return tuple(result)

    def _validate_background_limits(
        self,
        manifest: PluginManifest,
        registrations: tuple[BackgroundServiceRegistration, ...],
    ) -> None:
        allowed = min(self._background_task_limit, manifest.limits.background_tasks)
        required = sum(item.metadata.max_concurrency for item in registrations)
        if required > allowed:
            raise PluginLifecycleError(
                f"plugin declares {required} background slots but only {allowed} are allowed"
            )

    async def _make_context(
        self,
        manifest: PluginManifest,
        permissions: frozenset[PluginPermission],
    ) -> PluginContext:
        context = self._context_factory(manifest, permissions)
        if inspect.isawaitable(context):
            return await context
        return context

    async def _record_start_failure(self, plugin_id: str, error_category: str) -> None:
        await self._installations.record_failure(
            plugin_id,
            error_category=error_category,
            disable_threshold=self._failure_disable_threshold,
        )

    async def _record_audit(
        self,
        plugin_id: str,
        *,
        actor_user_id: str | None,
        operation: str,
        success: bool,
        error_category: str | None = None,
        detail: dict[str, object] | None = None,
    ) -> None:
        if self._audit is None:
            return
        try:
            await self._audit.record(
                plugin_id=plugin_id,
                actor_user_id=actor_user_id,
                operation=operation,
                permission=None,
                success=success,
                error_category=error_category,
                detail=detail,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "plugin_audit_failed plugin_id=%s operation=%s error_category=%s",
                plugin_id,
                operation,
                type(exc).__name__,
            )

    @staticmethod
    def _normalize_permissions(
        permissions: Iterable[PluginPermission | str] | None,
    ) -> tuple[str, ...] | None:
        if permissions is None:
            return None
        return tuple(
            sorted(
                {
                    item.value
                    if isinstance(item, PluginPermission)
                    else PluginPermission(item).value
                    for item in permissions
                }
            )
        )
