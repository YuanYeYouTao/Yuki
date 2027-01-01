"""Trusted in-process plugin entrypoint loader with module-name isolation."""

from __future__ import annotations

import importlib.util
import inspect
import sys
from dataclasses import dataclass, replace
from importlib.abc import PathEntryFinder
from importlib.machinery import ModuleSpec, SourceFileLoader
from pathlib import Path
from types import CodeType, ModuleType
from uuid import uuid4

from yuki.plugin_host.manifest import PluginManifest
from yuki.plugin_host.source import PluginSource
from yuki_plugin_sdk.errors import PluginLifecycleError
from yuki_plugin_sdk.plugin import Plugin


class _ReviewedModule(SourceFileLoader):
    """Use the exact reviewed bytes even for late imports and stale .pyc files."""

    def __init__(self, name: str, path: Path, source: bytes) -> None:
        super().__init__(name, str(path))
        self._source = source

    def get_code(self, fullname: str) -> CodeType:
        return self.source_to_code(self._source, self.path)

    def get_source(self, fullname: str) -> str:
        return importlib.util.decode_source(self._source)


class _PackageImports(PathEntryFinder):
    """Only this definition's package path uses the in-memory source tree."""

    def __init__(self, root: Path, source: PluginSource):
        self.name = f"_yuki_plugin_{uuid4().hex}"
        self.root = root
        self.source = source
        self.search_path = str(root / self.name)

    def find_spec(self, fullname: str, target: ModuleType | None = None) -> ModuleSpec | None:
        if fullname == self.name:
            file = self.source.entry
        else:
            module = self.source.entry.parent.joinpath(*fullname.split(".")[1:])
            file = module / "__init__.py"
            if file not in self.source.files:
                file = module.with_suffix(".py")
            if file not in self.source.files:
                if not any(module in path.parents for path in self.source.files):
                    return None
                # A directory of nested modules may be a namespace package.
                spec = ModuleSpec(fullname, loader=None, is_package=True)
                spec.submodule_search_locations = [self.search_path]
                return spec
        loader = _ReviewedModule(fullname, self.root / file, self.source.files[file])
        return importlib.util.spec_from_file_location(
            fullname,
            self.root / file,
            loader=loader,
            submodule_search_locations=[self.search_path] if file.name == "__init__.py" else None,
        )

    def unload(self) -> None:
        sys.path_importer_cache.pop(self.search_path, None)
        for name in tuple(sys.modules):
            if name == self.name or name.startswith(self.name + "."):
                sys.modules.pop(name, None)


@dataclass(frozen=True, slots=True)
class LoadedPlugin:
    manifest: PluginManifest
    root: Path
    imports: _PackageImports
    module: ModuleType
    instance: Plugin


class PluginLoader:
    @staticmethod
    def instantiate(plugin: LoadedPlugin) -> LoadedPlugin:
        """Create a runtime instance from the already approved module definition."""
        _, symbol = plugin.manifest.entrypoint_parts
        try:
            instance = getattr(plugin.module, symbol)()
        except Exception as exc:
            raise PluginLifecycleError("plugin entrypoint initialization failed") from exc
        return replace(plugin, instance=instance)

    def load(self, root: Path, manifest: PluginManifest) -> LoadedPlugin:
        imports = _PackageImports(root.resolve(), manifest.source)
        spec = imports.find_spec(imports.name)
        if spec is None or spec.loader is None:
            raise PluginLifecycleError("plugin entrypoint could not be loaded")
        module = importlib.util.module_from_spec(spec)
        sys.modules[imports.name] = module
        if spec.submodule_search_locations is not None:
            sys.path_importer_cache[imports.search_path] = imports
        try:
            spec.loader.exec_module(module)
            target = getattr(module, manifest.entrypoint_parts[1])
            instance = target()
        except Exception as exc:
            imports.unload()
            raise PluginLifecycleError("plugin entrypoint initialization failed") from exc
        if not isinstance(instance, Plugin) or not all(
            inspect.iscoroutinefunction(getattr(instance, name, None))
            for name in ("register", "start", "stop")
        ):
            imports.unload()
            raise PluginLifecycleError("entrypoint does not implement async Plugin lifecycle")
        return LoadedPlugin(
            manifest=manifest,
            root=imports.root,
            imports=imports,
            module=module,
            instance=instance,
        )

    @staticmethod
    def unload(plugin: LoadedPlugin) -> None:
        plugin.imports.unload()
