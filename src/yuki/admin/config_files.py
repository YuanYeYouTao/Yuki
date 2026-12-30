"""Finite startup files: safe snapshots, shared validation, optimistic atomic saves."""

from __future__ import annotations

import asyncio
import hashlib
import os
import stat
import tempfile
import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path
from types import GenericAlias
from typing import TYPE_CHECKING, Any, get_args, get_origin

import tomlkit
from pydantic import TypeAdapter, ValidationError

from yuki.config import Settings
from yuki.memory.embedding.runtime import MemoryEmbeddingRuntime
from yuki.model_runtime.connections import (
    CONNECTION_KEYS,
    CONNECTION_MODELS,
    SEARCH_ENV_ALIASES,
    SEARCH_TARGETS,
)
from yuki.model_runtime.executor import TaskModelExecutor
from yuki.model_runtime.image_routes import image_route
from yuki.model_runtime.models import (
    OPTIONAL_TASKS,
    ModelProfile,
    ModelTask,
    OAuthAccount,
)
from yuki.model_runtime.oauth_accounts import OAuthAccounts, oauth_accounts_path
from yuki.model_runtime.pool import ModelClientPool
from yuki.model_runtime.profiles import (
    ModelProfileCatalog,
    ModelRuntimeConfigurationError,
    model_profile_environment,
    normalize_model_profile_document,
    parse_model_profile_catalog,
)
from yuki.model_runtime.provider_presets import (
    chatgpt_plan_profiles,
    provider_presets,
    task_requirements,
)
from yuki.model_runtime.secrets import (
    KEY_ALIAS,
    encode_model_secrets,
    model_secret_environment,
    model_secrets_path,
    read_model_secrets,
)
from yuki.model_runtime.semantic_observation import (
    INVALID,
    UNLOADED,
    SemanticConfigError,
    normalize_semantic_section,
    provider_catalog,
    semantic_key_envs,
    take_semantic_submission,
)
from yuki.web.base import WebSearchProvider
from yuki.web.models import WebMode

if TYPE_CHECKING:
    from yuki.application.modules.web import WebModule
    from yuki.memory.embedding.provider import EmbeddingProvider

MAX_CONFIG_BYTES = 256 * 1024
_PUBLIC_PROFILE_FIELDS: dict[str, TypeAdapter[Any]] = {
    # Preserve the order of editable TOML arrays while validating each member
    # against the same element type the runtime uses for its frozen sets.
    name: TypeAdapter(
        GenericAlias(list, get_args(field.annotation))
        if get_origin(field.annotation) is frozenset
        else field.annotation
    )
    for name, field in ModelProfile.model_fields.items()
    if name not in {"id", "headers"}
}


class ConfigFileError(Exception):
    def __init__(self, category: str) -> None:
        self.category = category
        super().__init__(category)


def _revision(content: bytes | None) -> int:
    # Transport revisions are integers, bounded by JavaScript's safe range.
    return 0 if content is None else int(hashlib.sha256(content).hexdigest()[:13], 16) + 1


def _bundle_revision(content: bytes | None, secrets: bytes | None) -> int:
    if content is None and secrets is None:
        return 0
    return _revision(
        hashlib.sha256(content or b"").digest() + hashlib.sha256(secrets or b"").digest()
    )


def _read(path: Path) -> bytes | None:
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ConfigFileError("precondition_failed")
        if before.st_size > MAX_CONFIG_BYTES:
            raise ConfigFileError("validation_error")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            opened = os.fstat(stream.fileno())
            if (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino):
                raise ConfigFileError("version_conflict")
            data = stream.read(MAX_CONFIG_BYTES + 1)
        if len(data) > MAX_CONFIG_BYTES:
            raise ConfigFileError("validation_error")
        return data
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ConfigFileError("operation_unavailable") from exc


def read_model_bundle(path: Path) -> tuple[bytes | None, int]:
    """The model file and the bundle revision that a later ``save`` of it must name."""
    content = _read(path)
    try:
        secrets, _ = read_model_secrets(path)
    except ValueError as exc:
        raise ConfigFileError("validation_error") from exc
    return content, _bundle_revision(content, secrets)


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    return value


class ConfigFileService:
    """Versioned model connections with atomic activation and separate secret storage."""

    def __init__(
        self,
        settings: Settings,
        catalog: ModelProfileCatalog | None = None,
        *,
        model_executor: TaskModelExecutor | None = None,
        oauth_accounts: OAuthAccounts | None = None,
        web_module: WebModule | None = None,
        default_web_mode: WebMode | None = None,
        embeddings: MemoryEmbeddingRuntime | None = None,
        activate_connections: Callable[[ModelProfileCatalog, ModelClientPool, set[str]], None]
        | None = None,
        semantic: Any = None,
    ) -> None:
        self._settings = settings
        self._catalog = catalog
        self._model_executor = model_executor
        # Every pool of one process shares the account store that owns the token refresh.
        self.oauth_accounts = oauth_accounts or OAuthAccounts(
            oauth_accounts_path(settings.model_profiles_file)
        )
        self._web_module = web_module
        self._embeddings = embeddings
        self._default_web_mode = default_web_mode or settings.web.mode
        self._activate_connections = activate_connections
        self._semantic = semantic
        self._lock = asyncio.Lock()
        loaded_keys = (
            read_model_secrets(settings.model_profiles_file)[1]
            if catalog and any(getattr(catalog, name) is not None for name in CONNECTION_MODELS)
            else {}
        )
        self._loaded_connection_identity = self._connection_identity(catalog, loaded_keys)

    @property
    def catalog(self) -> ModelProfileCatalog | None:
        """The model configuration this process currently runs with."""
        return self._catalog

    def _connection_identity(
        self, catalog: ModelProfileCatalog | None, keys: Mapping[str, str]
    ) -> dict[str, tuple[Any, str | None]]:
        identity: dict[str, tuple[Any, str | None]] = {}
        for name, (section, field) in CONNECTION_KEYS.items():
            connection = getattr(catalog, section) if catalog else None
            if connection is None:
                continue
            alias = getattr(connection, field) or ""
            key = keys.get(
                alias, model_secret_environment(self._settings).get(alias, os.getenv(alias, ""))
            )
            identity[name] = (connection, hashlib.sha256(key.encode()).hexdigest() if key else None)
        return identity

    def loaded_connections(self) -> dict[str, Any]:
        """Report the active connections, including their actual credential availability."""
        result = {}
        for name, (connection, fingerprint) in self._loaded_connection_identity.items():
            item = connection.model_dump(
                mode="json", include={"model", "enabled", "provider", "protocol", "mode"}
            )
            if name in SEARCH_TARGETS:
                item.update(provider=SEARCH_TARGETS[name], enabled=bool(fingerprint))
            if (
                name in SEARCH_TARGETS or bool(getattr(connection, "api_key_env", ""))
            ) and not fingerprint:
                item.update(enabled=False, reason="missing_key")
            if name == "embedding" and self._embeddings is not None:
                item["enabled"] = self._embeddings.enabled and self._embeddings.provider is not None
            result[name] = item
        return result

    @staticmethod
    def _semantic_from_raw(raw: Mapping[str, Any]) -> tuple[dict[str, Any] | None, bool]:
        if "semantic_observation" not in raw:
            return None, True
        try:
            return normalize_semantic_section(raw["semantic_observation"]), True
        except SemanticConfigError:
            return None, False

    @property
    def loaded_semantic_route(self) -> str | None:
        loaded = self._semantic.semantic_loaded_for_compare() if self._semantic else None
        return loaded.get("route") if isinstance(loaded, Mapping) else None

    def _semantic_matches(
        self, section: dict[str, Any] | None, keys: Mapping[str, str], *, valid: bool
    ) -> bool | None:
        runtime = self._semantic
        if runtime is None:
            return None
        loaded = runtime.semantic_loaded_for_compare()
        if loaded is UNLOADED:
            return None
        if not valid:
            return loaded is INVALID
        return bool(loaded == section and runtime.semantic_key_matches(section, keys))

    def _make_pool(self, keys: Mapping[str, str]) -> ModelClientPool:
        return ModelClientPool(
            accounts=self.oauth_accounts,
            secret_overrides={**model_secret_environment(self._settings), **keys},
        )

    def _catalog_from(self, content: str) -> ModelProfileCatalog:
        settings = self._settings
        return parse_model_profile_catalog(
            content,
            environment=model_profile_environment(settings),
            web_mode=self._default_web_mode,
            search_backend=settings.web_search_backend,
            stored=True,
        )

    async def read(self) -> dict[str, Any]:
        async with self._lock:
            return await self._read_snapshot()

    async def saved_route_snapshot(self) -> tuple[ModelProfileCatalog, int]:
        """Use a single file revision for both the decision and the compare-and-swap."""
        async with self._lock:
            content, revision = await asyncio.to_thread(
                read_model_bundle, self._settings.model_profiles_file.absolute()
            )
            try:
                if content is None:
                    raise ConfigFileError("validation_error")
                return self._catalog_from(content.decode("utf-8")), revision
            except ValueError:
                raise ConfigFileError("validation_error") from None

    async def saved_catalog(self) -> ModelProfileCatalog:
        """The validated file as saved, which a running process may not have loaded."""
        return (await self.saved_route_snapshot())[0]

    async def model_connection(
        self, profile_id: str, *, expected_revision: int | None = None
    ) -> tuple[ModelProfile, dict[str, str]]:
        """Resolve the probe from the same profile and key bytes whose revision we check."""
        async with self._lock:
            path = self._settings.model_profiles_file.absolute()
            try:
                secret_bytes, secrets = await asyncio.to_thread(read_model_secrets, path)
                content = await asyncio.to_thread(_read, path)
                if (
                    expected_revision is not None
                    and _bundle_revision(content, secret_bytes) != expected_revision
                ):
                    raise ConfigFileError("version_conflict")
                if content is None:
                    raise ConfigFileError("validation_error")
                profile = self._catalog_from(content.decode("utf-8")).profiles.get(profile_id)
                if profile is None:
                    raise ConfigFileError("validation_error")
            except ValueError:
                raise ConfigFileError("validation_error") from None
            return profile, {**model_secret_environment(self._settings), **secrets}

    async def _read_snapshot(self) -> dict[str, Any]:  # noqa: C901, PLR0912
        path = self._settings.model_profiles_file.absolute()
        content = await asyncio.to_thread(_read, path)
        result: dict[str, Any] = {
            "file_id": "model_profiles",
            "exists": content is not None,
            "revision": _revision(content),
            "apply_mode": "hot_reload" if self._model_executor else "restart",
            "valid": True,
            "matches_loaded": None,
            "missing_capabilities": {},
            "semantic_matches_loaded": None,
            "semantic_valid": True,
            "semantic_providers": provider_catalog(),
            "provider_presets": provider_presets(),
            "plan_profiles": chatgpt_plan_profiles(),
            "task_requirements": task_requirements(),
            "writable_directory": await asyncio.to_thread(os.access, path.parent, os.W_OK),
        }
        try:
            text = "" if content is None else content.decode("utf-8")
            result["search_backend"] = (
                "model"
                if self._settings.web_search_backend == "deepseek_anthropic"
                else self._settings.web_search_backend
            )
            secret_bytes, saved_keys = await asyncio.to_thread(read_model_secrets, path)
            result["revision"] = _bundle_revision(content, secret_bytes)
            # Headers are kept server-side even for content-authorized readers.
            loaded: dict[str, Any] = (
                tomllib.loads(text) if text else {"schema_version": 3, "profiles": {}, "routes": {}}
            )
            raw = normalize_model_profile_document(
                loaded,
                environment=model_profile_environment(self._settings),
                web_mode=self._default_web_mode,
                search_backend=self._settings.web_search_backend,
            )
            if not isinstance(raw.get("profiles"), dict):
                raise ValueError("invalid profiles")
            raw_profiles = raw["profiles"]
            routes = raw.get("routes", {})
            if not isinstance(routes, dict):
                raise ValueError("invalid routes")
            profiles: dict[str, Any] = {}
            permitted = set(ModelProfile.model_fields) - {"id", "headers"}
            permitted.update({"base_url_env", "model_env", "reasoning_effort_env", "thinking_mode"})
            for name, profile in raw_profiles.items():
                if not isinstance(profile, dict):
                    raise ValueError("invalid profile")
                selected = {}
                for key, value in profile.items():
                    if key not in permitted:
                        continue
                    adapter = _PUBLIC_PROFILE_FIELDS.get(key)
                    if adapter is None:
                        if type(value) is str:
                            selected[key] = value
                    else:
                        try:
                            typed = adapter.validate_python(value)
                            selected[key] = adapter.dump_python(
                                typed, mode="json", exclude_unset=True
                            )
                        except ValidationError:
                            # Malformed typed fields cannot smuggle unreviewed objects.
                            continue
                profiles[name] = selected
            result["document"] = {
                "schema_version": raw.get("schema_version", 3)
                if type(raw.get("schema_version", 3)) is int
                else 3,
                "profiles": profiles,
                "search_backend": raw.get("search_backend"),
                "search_connection": raw.get("search_connection"),
                "routes": {
                    task.value: routes.get(task.value)
                    for task in ModelTask
                    if isinstance(routes.get(task.value), str)
                },
                "fallbacks": raw.get("fallbacks", {}),
                "oauth_accounts": {
                    label: OAuthAccount.model_validate(account).model_dump(mode="json")
                    for label, account in raw.get("oauth_accounts", {}).items()
                },
            }
            semantic_section, semantic_valid = self._semantic_from_raw(loaded)
            if semantic_section is not None:
                result["document"]["semantic_observation"] = semantic_section
            result["semantic_valid"] = semantic_valid
            result["semantic_matches_loaded"] = self._semantic_matches(
                semantic_section, saved_keys, valid=semantic_valid
            )
            result["saved_semantic_keys"] = [
                name
                for name, item in (semantic_section or {}).get("connections", {}).items()
                if isinstance(item, dict) and item.get("api_key_env") in saved_keys
            ]
            result["profile_schema"] = ModelProfile.model_json_schema()
            result["tasks"] = [task.value for task in ModelTask if task not in OPTIONAL_TASKS]
            result["optional_tasks"] = sorted(OPTIONAL_TASKS)
            result["saved_api_key_profiles"] = [
                name
                for name, profile in raw_profiles.items()
                if isinstance(profile, dict) and profile.get("api_key_env") in saved_keys
            ]
            result["connection_schemas"] = {
                name: model.model_json_schema() for name, model in CONNECTION_MODELS.items()
            }
            if "search" not in raw:
                fields = result["connection_schemas"]["search"]["properties"]
                for field, alias in SEARCH_ENV_ALIASES.items():
                    fields[field]["default"] = alias
            for name, model in CONNECTION_MODELS.items():
                if name in raw:
                    connection = model.model_validate(raw[name])
                    result["document"][name] = connection.model_dump(mode="json")
            result["saved_connection_keys"] = [
                name
                for name, (section, field) in CONNECTION_KEYS.items()
                if result["document"].get(section, {}).get(field) in saved_keys
            ]
            if content is not None:
                saved = self._catalog_from(text)
                result["missing_capabilities"] = saved.missing_capabilities()
                if self._connection_identity(saved, saved_keys) != self._loaded_connection_identity:
                    result["apply_mode"] = "restart"
                if self._catalog:
                    result["matches_loaded"] = (
                        saved == self._catalog
                        and result["apply_mode"] == "hot_reload"
                        and (
                            self._model_executor is None
                            or self._model_executor.matches_profile_keys(
                                self._make_pool(saved_keys)
                            )
                        )
                    )
        except (UnicodeError, ValueError, ModelRuntimeConfigurationError):
            # Do not reflect parser errors containing input, headers, URLs or host paths.
            result["valid"] = False
            result["error_category"] = "validation_error"
        return result

    async def save(  # noqa: C901, PLR0912
        self,
        expected_revision: int,
        spec: Mapping[str, Any],
        *,
        clone_headers: tuple[str, str] | None = None,
        applied: dict[str, Any] | None = None,
    ) -> int:
        async with self._lock:
            path = self._settings.model_profiles_file.absolute()
            original = await asyncio.to_thread(_read, path)
            try:
                previous_secret_bytes, saved_keys = await asyncio.to_thread(
                    read_model_secrets, path
                )
            except ValueError as exc:
                raise ConfigFileError("validation_error") from exc
            if _bundle_revision(original, previous_secret_bytes) != expected_revision:
                raise ConfigFileError("version_conflict")
            secret_write: tuple[Path, bytes | None, bytes] | None = None
            pending_catalog: ModelProfileCatalog | None = None
            pending_pool: ModelClientPool | None = None
            pending_search: WebSearchProvider | None = None
            pending_embedding: EmbeddingProvider | None = None
            try:
                if set(spec) not in ({"document"}, {"document", "api_keys"}) or not isinstance(
                    spec["document"], Mapping
                ):
                    raise ValueError("invalid document")
                document = _plain(spec["document"])
                for optional in ("search_backend", "search_connection"):
                    if document.get(optional) is None:
                        document.pop(optional, None)
                profiles = document.get("profiles")
                if not isinstance(profiles, dict):
                    raise ValueError("invalid profiles")
                updates = spec.get("api_keys", {})
                if not isinstance(updates, Mapping):
                    raise ValueError("invalid key updates")
                existing = tomllib.loads(original.decode("utf-8")) if original else {}
                if not isinstance(existing, dict):
                    raise ValueError("invalid previous document")
                try:
                    semantic_section, semantic_to_write, semantic_usable = take_semantic_submission(
                        document, existing
                    )
                except SemanticConfigError as exc:
                    raise ValueError(exc.category) from exc
                referenced_keys = semantic_key_envs(semantic_section)
                for section, field in CONNECTION_KEYS.values():
                    connection = document.get(section)
                    if isinstance(connection, dict) and connection.get(field):
                        referenced_keys.add(connection[field])
                for name, value in updates.items():
                    if (
                        type(name) is not str
                        or KEY_ALIAS.fullmatch(name) is None
                        or type(value) is not str
                        or (
                            name not in referenced_keys
                            and not any(
                                isinstance(profile, dict) and profile.get("api_key_env") == name
                                for profile in profiles.values()
                            )
                        )
                    ):
                        raise ValueError("invalid model key update")
                    saved_keys[name] = value
                if updates:
                    secret_write = (
                        model_secrets_path(path),
                        previous_secret_bytes,
                        encode_model_secrets(saved_keys),
                    )
                for optional in ("fallbacks", "oauth_accounts"):
                    if optional not in document and optional in existing:
                        # An older client does not know the field; only an explicit value
                        # (an empty mapping clears it) changes what is saved.
                        document[optional] = existing[optional]
                old_profiles = existing.get("profiles", {})
                if not isinstance(old_profiles, dict):
                    raise ValueError("invalid previous profiles")
                for name, profile in profiles.items():
                    if not isinstance(profile, dict) or "headers" in profile:
                        raise ValueError("headers must stay server-side")
                    # A new model on the same saved connection also needs its private headers.
                    # The chat operation chooses the source, never an incoming config document.
                    source = (
                        clone_headers[0] if clone_headers and name == clone_headers[1] else name
                    )
                    previous = old_profiles.get(source, {})
                    if not isinstance(previous, dict):
                        raise ValueError("invalid previous profile")
                    # Older editors can omit the reader. Null explicitly restores inheritance.
                    if source == name and "read_backend" in previous:
                        profile.setdefault("read_backend", previous["read_backend"])
                    if "headers" in previous:
                        profile["headers"] = previous["headers"]
                document = normalize_model_profile_document(
                    document,
                    environment=model_profile_environment(self._settings),
                    web_mode=self._default_web_mode,
                    search_backend=self._settings.web_search_backend,
                )
                if semantic_to_write is not None:
                    document["semantic_observation"] = _plain(semantic_to_write)
                text = tomlkit.dumps(document)
                pending_catalog = self._catalog_from(text)
                if pending_catalog.missing_capabilities():
                    pending_catalog.validate_changes(
                        self._catalog_from(original.decode("utf-8")) if original else None
                    )
                content = text.encode("utf-8")
                if len(content) > MAX_CONFIG_BYTES:
                    raise ValueError("file too large")
                if self._model_executor is not None:
                    pending_pool = self._make_pool(saved_keys)
                    if applied is not None:
                        # An omitted image route can still pick a different credential.
                        # Resolve the actual candidate while the new pool is available.
                        applied["drawing"] = {
                            "before": self._model_executor.image_route().selection,
                            "saved": image_route(pending_catalog, pending_pool).selection,
                        }
                identity = self._connection_identity(pending_catalog, saved_keys)
                loaded = self._loaded_connection_identity
                changed = {
                    name
                    for name in identity.keys() | loaded.keys()
                    if identity.get(name) != loaded.get(name)
                }
                mode = (
                    pending_catalog.search.mode if pending_catalog.search else None
                ) or self._default_web_mode
                if pending_pool is not None:
                    if "vision" in changed and pending_catalog.vision is None:
                        self._settings.vision.validate_provider()
                    if "embedding" in changed:
                        embedding = pending_catalog.embedding
                        pending_embedding = MemoryEmbeddingRuntime.prepare_connection(
                            self._settings,
                            embedding,
                            pending_pool.api_key_for_alias(embedding.api_key_env)
                            if embedding
                            else "",
                        )
                    # Only crossing disabled changes membership of the fixed web tool catalog.
                    catalog_changed = (mode is WebMode.DISABLED) != (
                        self._settings.web.mode is WebMode.DISABLED
                    )
                    if catalog_changed or (changed and self._activate_connections is None):
                        if self._web_module is not None:
                            await self._web_module.check_restart(
                                self._settings.web.model_copy(update={"web_mode": mode}),
                                pending_catalog,
                                pending_pool,
                            )
                        if pending_embedding is not None:
                            await pending_embedding.close()
                            pending_embedding = None
                        await pending_pool.close()
                        pending_pool = None
                    elif self._web_module is not None:
                        pending_search = self._web_module.prepare(pending_catalog, pending_pool)
            except BaseException as exc:
                await asyncio.gather(
                    *(
                        resource.close()
                        for resource in (pending_search, pending_embedding, pending_pool)
                        if resource is not None
                    ),
                    return_exceptions=True,
                )
                if isinstance(
                    exc, (TypeError, ValueError, UnicodeError, tomlkit.exceptions.TOMLKitError)
                ):
                    raise ConfigFileError("validation_error") from exc
                raise

            def activate(catalog: ModelProfileCatalog, pool: ModelClientPool) -> None:
                assert self._model_executor is not None
                # Search activation can reject a concurrent shutdown. Do
                # that before switching the model router, whose validated
                # catalog swap is synchronous and has no external I/O.
                if self._web_module is not None:
                    self._web_module.activate(pending_search)
                if self._activate_connections is not None:
                    self._activate_connections(catalog, pool, changed)
                if self._embeddings is not None and "embedding" in changed:
                    self._embeddings.activate_connection(catalog.embedding, pending_embedding)
                self._model_executor.apply_catalog(catalog, pool)
                self._settings.apply_web_mode(mode)
                self._loaded_connection_identity = identity
                self._catalog = catalog

            async def persist_and_activate() -> int:
                try:
                    revision = await asyncio.to_thread(
                        self._replace_model_bundle,
                        path,
                        original,
                        content,
                        secret_write,
                        previous_secret_bytes,
                    )
                    if pending_catalog is not None and pending_pool is not None:
                        activate(pending_catalog, pending_pool)
                    if self._semantic is not None:
                        await self._semantic.apply_configuration(
                            semantic_section,
                            saved_keys,
                            usable=semantic_usable,
                        )
                    if applied is not None:
                        applied["models"] = "applied" if pending_pool else "saved_pending_restart"
                        if "drawing" in applied:
                            drawing = applied["drawing"]
                            drawing["running"] = drawing["saved" if pending_pool else "before"]
                        applied["semantic"] = self._semantic_matches(
                            semantic_section, saved_keys, valid=semantic_usable
                        )
                    return revision
                except BaseException:
                    if pending_catalog is not None and self._catalog is not pending_catalog:
                        try:
                            await asyncio.to_thread(
                                self._restore_model_bundle,
                                path,
                                original,
                                content,
                                secret_write,
                            )
                        except ConfigFileError as exc:
                            # A rejected rollback cannot prove that the original
                            # files were restored; keep this operation unknown.
                            raise OSError("model_config_restore_unconfirmed") from exc
                        finally:
                            await asyncio.gather(
                                *(
                                    resource.close()
                                    for resource in (
                                        pending_search,
                                        pending_embedding,
                                        pending_pool,
                                    )
                                    if resource is not None
                                ),
                                return_exceptions=True,
                            )
                    raise

            writing = asyncio.create_task(persist_and_activate())
            try:
                return await asyncio.shield(writing)
            except asyncio.CancelledError:
                # The OS write cannot be interrupted. Keep ownership until it ends;
                # cancellation still becomes an unknown persistent control receipt.
                while not writing.done():
                    try:
                        await asyncio.shield(writing)
                    except asyncio.CancelledError:
                        continue
                    except Exception:  # noqa: BLE001
                        break
                if not writing.cancelled():
                    writing.exception()
                raise

    def _replace_model_bundle(
        self,
        path: Path,
        original: bytes | None,
        content: bytes,
        secret_write: tuple[Path, bytes | None, bytes] | None,
        original_secrets: bytes | None,
    ) -> int:
        if read_model_secrets(path)[0] != original_secrets:
            raise ConfigFileError("version_conflict")
        if secret_write is not None:
            secret_path, previous, replacement = secret_write
            self._replace(secret_path, previous, replacement)
        self._replace(path, original, content)
        return _bundle_revision(content, secret_write[2] if secret_write else original_secrets)

    def _restore_model_bundle(
        self,
        path: Path,
        original: bytes | None,
        replacement: bytes,
        secret_write: tuple[Path, bytes | None, bytes] | None,
    ) -> None:
        """Undo only our exact bytes; never overwrite a concurrent external edit."""
        restore_errors: list[BaseException] = []
        try:
            self._restore_file(path, original, replacement)
        except BaseException as exc:  # noqa: BLE001
            restore_errors.append(exc)
        if secret_write is not None:
            secret_path, previous, secret_replacement = secret_write
            try:
                self._restore_file(secret_path, previous, secret_replacement)
            except BaseException as exc:  # noqa: BLE001
                restore_errors.append(exc)
        if restore_errors:
            raise restore_errors[0]

    def _restore_file(self, path: Path, original: bytes | None, replacement: bytes) -> None:
        current = _read(path)
        if current == original:
            return
        if current != replacement:
            raise ConfigFileError("version_conflict")
        if original is None:
            path.unlink()
        else:
            self._replace(path, replacement, original)

    @staticmethod
    def _replace(path: Path, original: bytes | None, content: bytes) -> int:
        if _read(path) != original:
            raise ConfigFileError("version_conflict")
        # Parent directories are deployment-owned; do not create arbitrary trees.
        try:
            descriptor, temporary = tempfile.mkstemp(prefix=".yuki-config-", dir=path.parent)
        except OSError as exc:
            raise ConfigFileError("operation_unavailable") from exc
        try:
            with os.fdopen(descriptor, "wb") as stream:
                if original is not None:
                    os.chmod(temporary, stat.S_IMODE(path.stat().st_mode))
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            if _read(path) != original:
                raise ConfigFileError("version_conflict")
            os.replace(temporary, path)
            # Exceptions after replacement propagate: the control receipt becomes unknown.
            if os.name == "posix":
                folder = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(folder)
                finally:
                    os.close(folder)
            return _revision(content)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
