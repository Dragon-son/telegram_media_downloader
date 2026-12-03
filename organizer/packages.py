"""Discoverable plugin packages and isolated per-plugin data storage.

The package tree is repository-owned code and metadata.  Runtime data is kept
under ``state/data/plugins/<id>`` and is never read from the legacy registry
paths after migration.
"""
from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import sys
import threading
import uuid

from ._filesystem import MAX_MANAGED_JSON_BYTES, SecureFS, absolute_path, validate_relative
from .errors import OrganizerError

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_BUCKETS = frozenset(("settings", "generated", "state"))
_ASSET_KINDS = frozenset(("scripts", "styles"))
_MAX_MANIFEST_BYTES = 1024 * 1024


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise OrganizerError("Plugin ID must be 1-64 ASCII identifier characters")
    return value


def _safe_package_path(root: Path, relative: str, *, require_file: bool = False) -> Path:
    """Return a package-local path without following a symlink component."""
    validate_relative(relative, internal=True)
    current = root
    for part in relative.split("/"):
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            if require_file:
                raise
            continue
        if stat.S_ISLNK(info.st_mode):
            raise OrganizerError("Refusing symlink in plugin package")
    if require_file and not current.is_file():
        raise OrganizerError("Plugin package asset is not a regular file")
    return current


class PluginData:
    """Atomic, locked JSON data for one plugin namespace."""

    def __init__(self, state_dir, plugin_id: str, defaults_root=None):
        self.state_dir = Path(absolute_path(state_dir))
        self.plugin_id = _identifier(plugin_id)
        self.root = self.state_dir / "data" / "plugins" / self.plugin_id
        self.defaults_root = Path(defaults_root) if defaults_root is not None else None

    def _default_json_files(self):
        if self.defaults_root is None or not self.defaults_root.exists():
            return []
        package_root = self.defaults_root.parent
        found = []
        for source in sorted(self.defaults_root.rglob("*.json")):
            relative = source.relative_to(package_root).as_posix()
            safe = _safe_package_path(package_root, relative, require_file=True)
            payload = safe.read_bytes()
            if len(payload) > MAX_MANAGED_JSON_BYTES:
                raise OrganizerError("Plugin default JSON exceeds managed capacity")
            try:
                json.loads(payload.decode("utf-8"))
            except (UnicodeError, ValueError) as error:
                raise OrganizerError("Invalid plugin default JSON") from error
            found.append((relative[len("defaults/"):], payload))
        return found

    def _path(self, bucket: str, relative: str) -> str:
        if bucket not in _BUCKETS:
            raise OrganizerError("Unknown plugin data bucket")
        validate_relative(relative, internal=True)
        return "data/plugins/{}/{}/{}".format(self.plugin_id, bucket, relative)

    def _lock_path(self) -> str:
        return "data/plugins/{}/.lock".format(self.plugin_id)

    def ensure(self):
        with SecureFS(self.state_dir) as fs, fs.lock(self._lock_path()):
            for bucket in ("settings", "generated", "state"):
                fs.mkdir("data/plugins/{}/{}".format(self.plugin_id, bucket))
            # Defaults are copied only when absent: upgrades never overwrite
            # user settings.  Atomic SecureFS writes make retries idempotent.
            for relative, payload in self._default_json_files():
                target = self._path("settings", relative)
                if not fs.exists(target):
                    fs.write_bytes(target, payload)
            fs.assert_directory("data/plugins/{}".format(self.plugin_id))
        return self.root

    def read_json(self, bucket: str, relative: str, default=None):
        path = self._path(bucket, relative)
        self.ensure()
        with SecureFS(self.state_dir) as fs, fs.lock(self._lock_path()):
            return fs.read_json(path, default)

    def write_json(self, bucket: str, relative: str, value):
        path = self._path(bucket, relative)
        try:
            payload = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")
        except (TypeError, ValueError, RecursionError) as error:
            raise OrganizerError("Plugin data must be finite JSON") from error
        if len(payload) > MAX_MANAGED_JSON_BYTES:
            raise OrganizerError("Plugin data exceeds managed JSON capacity")
        self.ensure()
        with SecureFS(self.state_dir) as fs, fs.lock(self._lock_path()):
            fs.write_bytes(path, payload)
            result = fs.read_json(path)
        return result


class PluginPackage:
    """One validated repository package."""

    def __init__(self, package_root: Path, manifest: dict):
        self.root = package_root
        self.manifest = copy.deepcopy(manifest)
        self._hooks = ...
        self._hooks_lock = threading.Lock()

    @property
    def hooks(self):
        """Load the declared trusted provider module, if it is present."""
        if self._hooks is not ...:
            return self._hooks
        with self._hooks_lock:
            if self._hooks is not ...:
                return self._hooks
            backend = self.manifest.get("backend")
            if not isinstance(backend, str):
                self._hooks = None
                return self._hooks
            try:
                path = _safe_package_path(self.root, backend, require_file=True)
            except FileNotFoundError:
                self._hooks = None
                return self._hooks
            if path.suffix != ".py":
                raise OrganizerError("Plugin backend must be a Python module")
            digest = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:20]
            # Separate attempts also isolate two catalogs loading the same path:
            # a failed import must not evict another catalog's live modules.
            module_name = "organizer_plugin_{}_{}_{}".format(
                self.manifest["id"], digest, uuid.uuid4().hex
            )
            spec = importlib.util.spec_from_file_location(
                module_name, str(path), submodule_search_locations=[str(self.root)]
            )
            if spec is None or spec.loader is None:
                raise OrganizerError("Unable to load plugin backend")
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            try:
                spec.loader.exec_module(module)
            except BaseException:
                prefix = module_name + "."
                for name, loaded in tuple(sys.modules.items()):
                    if name.startswith(prefix) and sys.modules.get(name) is loaded:
                        sys.modules.pop(name, None)
                if sys.modules.get(module_name) is module:
                    sys.modules.pop(module_name, None)
                raise
            self._hooks = module
            return module

    def describe(self) -> dict:
        descriptor = copy.deepcopy(self.manifest)
        assets = descriptor.get("assets")
        if isinstance(assets, dict):
            public_assets = {}
            for kind, values in assets.items():
                if kind not in _ASSET_KINDS or not isinstance(values, list):
                    continue
                safe_urls = []
                for value in values:
                    if not isinstance(value, str):
                        continue
                    try:
                        self.asset(value)
                    except (FileNotFoundError, OrganizerError):
                        continue
                    safe_urls.append(
                        "/api/organizer/plugin-packages/{}/assets/{}".format(self.manifest["id"], value)
                    )
                public_assets[kind] = safe_urls
            descriptor["assets"] = public_assets
        return descriptor

    def asset(self, relative: str) -> Path:
        if not isinstance(relative, str):
            raise OrganizerError("Plugin asset path must be text")
        allowed = []
        assets = self.manifest.get("assets", {})
        if isinstance(assets, dict):
            for kind in _ASSET_KINDS:
                values = assets.get(kind, [])
                if isinstance(values, list):
                    allowed.extend(value for value in values if isinstance(value, str))
        validate_relative(relative, internal=True)
        if relative not in allowed:
            raise OrganizerError("Plugin asset is not allowlisted")
        return _safe_package_path(self.root, relative, require_file=True)

    def read_default_rule(self, relative: str):
        """Read optional rule text without importing it or following links."""
        validate_relative(relative, internal=True)
        if not relative.endswith(".py"):
            raise OrganizerError("Plugin default rule must be a Python source path")
        try:
            # Descriptor-relative reads also reject a package/parent symlink
            # swapped in after catalog discovery.  Only genuine absence is
            # optional; unsafe, oversized and non-UTF-8 files fail closed.
            with SecureFS(self.root, create=False) as fs:
                return fs.read_bytes(relative, 65536).decode("utf-8")
        except FileNotFoundError:
            return None
        except (OSError, UnicodeError) as error:
            raise OrganizerError("Unable to read safe package default rule") from error

    def data(self, state_dir) -> PluginData:
        return PluginData(state_dir, self.manifest["id"], self.root / "defaults")


class PackageCatalog:
    """Discover plugin manifests and resolve ownership without host special cases."""

    def __init__(self, root=None, *, rule_state_dir=None):
        if root is None:
            root = Path(__file__).resolve().parents[1] / "plugins"
        self.root = Path(absolute_path(root))
        if self.root.is_symlink():
            raise OrganizerError("Plugin package root cannot be a symlink")
        self._packages = None
        self.rule_state_dir = absolute_path(rule_state_dir) if rule_state_dir is not None else None

    def _discover(self):
        packages = {}
        try:
            entries = sorted(self.root.iterdir(), key=lambda item: item.name)
        except FileNotFoundError:
            return packages
        except OSError as error:
            raise OrganizerError("Unable to discover plugin packages") from error
        for directory in entries:
            if not directory.is_dir() or directory.is_symlink() or not _IDENTIFIER.fullmatch(directory.name):
                continue
            manifest_path = directory / "manifest.json"
            try:
                info = os.lstat(manifest_path)
                if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_MANIFEST_BYTES:
                    continue
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                json.dumps(manifest, ensure_ascii=False, allow_nan=False)
            except (FileNotFoundError, UnicodeError, ValueError, OSError):
                continue
            if not isinstance(manifest, dict) or manifest.get("id") != directory.name:
                continue
            try:
                _identifier(manifest["id"])
            except (KeyError, OrganizerError):
                continue
            packages[manifest["id"]] = PluginPackage(directory, manifest)
        return packages

    @property
    def _by_id(self):
        if self._packages is None:
            self._packages = self._discover()
        return self._packages

    def get(self, plugin_id):
        if not isinstance(plugin_id, str) or not _IDENTIFIER.fullmatch(plugin_id):
            return None
        return self._by_id.get(plugin_id)

    def list(self) -> list[dict]:
        return [self._by_id[plugin_id].describe() for plugin_id in sorted(self._by_id)]

    def for_state(self, state_dir):
        """Share trusted packages, but never leak a rule binding across states."""
        catalog = PackageCatalog(self.root, rule_state_dir=state_dir)
        catalog._packages = self._by_id
        return catalog

    def rule_owner(self, rule_id):
        """Read an explicit trusted registry association; never inspect rule code."""
        if not isinstance(rule_id, str) or not _IDENTIFIER.fullmatch(rule_id):
            return None
        if self.rule_state_dir is not None:
            try:
                with SecureFS(self.rule_state_dir, create=False) as fs:
                    index = fs.read_json('data/plugins/' + rule_id + '/state/registry.json', None)
                if index is not None:
                    record = index.get('plugins', {}).get(rule_id) if isinstance(index, dict) and index.get('schema') == 1 else None
                    if not isinstance(record, dict) or record.get('id') != rule_id:
                        return None
                    if 'package_id' in record:
                        owner = record['package_id']
                        if not isinstance(owner, str) or not self.get(owner):
                            return None
                        # Native package IDs cannot be aliased to another owner.
                        return owner if self.get(rule_id) is None or owner == rule_id else None
            except FileNotFoundError:
                pass  # A fresh, not-yet-created state still supports native IDs.
            except (OSError, ValueError, TypeError, AttributeError):
                return None
        return rule_id if self.get(rule_id) is not None else None

    def rule_info(self, rule_id, version=None):
        """Expose labels from registry metadata without executing/editing code."""
        if not isinstance(rule_id, str) or not _IDENTIFIER.fullmatch(rule_id) or self.rule_state_dir is None:
            return {}
        try:
            with SecureFS(self.rule_state_dir, create=False) as fs:
                index = fs.read_json('data/plugins/' + rule_id + '/state/registry.json', None)
            if not isinstance(index, dict) or index.get('schema') != 1:
                return {}
            record = index.get('plugins', {}).get(rule_id)
            if not isinstance(record, dict) or record.get('id') != rule_id:
                return {}
            label = record
            if version is not None:
                label = next((item for item in record.get('versions', [])
                              if isinstance(item, dict) and item.get('version') == version), {})
            name = label.get('name')
            return {'name': name} if isinstance(name, str) and len(name.encode('utf-8')) <= 512 else {}
        except (OSError, ValueError, TypeError, AttributeError):
            return {}

    def for_rule(self, rule_id):
        owner = self.rule_owner(rule_id)
        return self.get(owner) if owner else None

    def owner(self, result, job=None, *, resolve_rules=True):
        """Resolve explicit ownership, then a declared legacy owner.

        An explicit malformed or unknown ID is never converted to a package
        merely because a legacy package exists.
        """
        for source in (result, job):
            if isinstance(source, dict) and "plugin_id" in source:
                value = source.get("plugin_id")
                if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
                    return None
                # The old direct-ID calculation remains available exclusively
                # for stable archive identity, independent of display binding.
                if not resolve_rules:
                    return value if self.get(value) is not None else None
                owner = self.rule_owner(value)
                for frozen in (result, job):
                    if isinstance(frozen, dict) and 'package_id' in frozen:
                        if not isinstance(frozen['package_id'], str) or frozen['package_id'] != owner:
                            return None
                return owner
        if resolve_rules and any(isinstance(source, dict) and 'package_id' in source for source in (result, job)):
            return None
        for plugin_id, package in self._by_id.items():
            if package.manifest.get("legacy_owner") is True:
                return plugin_id
        return None


__all__ = ["PackageCatalog", "PluginData", "PluginPackage"]
