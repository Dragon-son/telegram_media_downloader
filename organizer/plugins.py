"""Stable-ID rule registry with immutable snapshots in package namespaces.

The legacy ``state_dir/plugins`` tree is read only by the one-time migration
below.  The active source, registry, and versions all live under
``state_dir/data/plugins/<id>``; old files remain untouched as recovery copies.
"""
import hashlib
import json
import re
from datetime import datetime, timezone

from ._filesystem import SecureFS, validate_relative
from ._policy import validate_code, supports_match
from .errors import OrganizerError, PluginNotFoundError, PluginValidationError, VersionConflictError
from .packages import PackageCatalog, PluginData

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_VERSION_FILE = re.compile(r"[1-9][0-9]*\.json\Z")
_UNSET = object()


def _identifier(value):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise OrganizerError("Plugin ID must be 1-64 ASCII identifier characters")
    return value


def _filename(value):
    if not isinstance(value, str) or not value.endswith(".py") or value.startswith(".") or "/" in value:
        raise OrganizerError("Plugin filename must be a safe .py basename")
    validate_relative(value)
    return value


def _name(value):
    if not isinstance(value, str) or not value.strip() or len(value.encode("utf-8")) > 512:
        raise OrganizerError("Plugin name must be nonempty text of at most 512 bytes")
    return value


def _version(value):
    if type(value) is not int or value < 1:
        raise OrganizerError("Plugin version must be a positive integer")
    return value


def _plugin_root(plugin_id):
    return "data/plugins/" + _identifier(plugin_id)


def _registry_path(plugin_id):
    return _plugin_root(plugin_id) + "/state/registry.json"


def _versions_path(plugin_id):
    return _plugin_root(plugin_id) + "/state/versions"


def _script_path(plugin_id, filename):
    return _plugin_root(plugin_id) + "/settings/" + _filename(filename)


def _read_snapshot(fs, path, plugin_id, version):
    snapshot = fs.read_json(path)
    if (not isinstance(snapshot, dict) or snapshot.get("id") != plugin_id
            or snapshot.get("version") != version or not isinstance(snapshot.get("code"), str)):
        raise OrganizerError("Plugin version snapshot is missing or corrupt")
    digest = hashlib.sha256(snapshot["code"].encode("utf-8")).hexdigest()
    if snapshot.get("sha256") != digest:
        raise OrganizerError("Plugin version snapshot is missing or corrupt")
    return snapshot


class PluginRegistry:
    def __init__(self, state_dir, catalog=None):
        self.state_dir = state_dir
        self.catalog = (catalog if catalog is not None else PackageCatalog()).for_state(state_dir)
        try:
            with SecureFS(state_dir) as fs, fs.lock("data/plugins/.registry.lock"):
                self._migrate_legacy(fs)
                self._adopt_declared_legacy(fs)
                packages = {item.get("id"): self.catalog.get(item.get("id")) for item in self.catalog.list()}
                registered = set(self._registered_ids(fs))
                for plugin_id in registered:
                    package = packages.get(plugin_id)
                    data = package.data(state_dir) if package is not None else PluginData(state_dir, plugin_id)
                    data.ensure()
                for plugin_id, package in packages.items():
                    if plugin_id not in registered and package is not None:
                        package.data(state_dir).ensure()
                self._seed_declared_defaults(fs, packages)
        except (OSError, UnicodeError) as error:
            raise OrganizerError("Unable to initialize safe plugin storage") from error

    @staticmethod
    def validate(code):
        return validate_code(code)

    def _checked(self, code):
        result = self.validate(code)
        if not result["valid"]:
            raise PluginValidationError("; ".join(result["errors"]))

    @staticmethod
    def _empty_index():
        return {"schema": 1, "plugins": {}}

    @staticmethod
    def _load(fs, plugin_id):
        value = fs.read_json(_registry_path(plugin_id), None)
        if value is None:
            return PluginRegistry._empty_index()
        if (not isinstance(value, dict) or value.get("schema") != 1
                or not isinstance(value.get("plugins"), dict)
                or set(value["plugins"]) - {plugin_id}):
            raise OrganizerError("Invalid plugin registry")
        record = value["plugins"].get(plugin_id)
        if record is not None and (not isinstance(record, dict) or record.get("id") != plugin_id):
            raise OrganizerError("Invalid plugin registry record")
        return value

    @staticmethod
    def _save(fs, plugin_id, index):
        record = index["plugins"].get(plugin_id)
        fs.write_json(_registry_path(plugin_id), {"schema": 1, "plugins": ({plugin_id: record} if record else {})})

    @staticmethod
    def _record(index, plugin_id):
        _identifier(plugin_id)
        try:
            return index["plugins"][plugin_id]
        except KeyError:
            raise PluginNotFoundError("Unknown plugin ID: " + plugin_id) from None

    @staticmethod
    def _install_bytes(fs, target, payload):
        if fs.exists(target):
            existing = fs.read_bytes(target)
            if existing != payload:
                raise OrganizerError("Plugin migration target conflicts with existing data")
            return
        fs.write_bytes(target, payload)
        if fs.read_bytes(target) != payload:
            raise OrganizerError("Plugin migration readback failed")

    @staticmethod
    def _install_json(fs, target, value):
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")
        if fs.exists(target):
            if fs.read_json(target) != value:
                raise OrganizerError("Plugin migration target conflicts with existing data")
            return
        fs.write_json(target, value)
        if fs.read_json(target) != value:
            raise OrganizerError("Plugin migration readback failed")

    def _validate_legacy_record(self, plugin_id, record):
        _identifier(plugin_id)
        if not isinstance(record, dict) or record.get("id") != plugin_id:
            raise OrganizerError("Invalid legacy plugin registry record")
        _name(record.get("name"))
        _filename(record.get("filename"))
        _version(record.get("version"))
        if not isinstance(record.get("sha256"), str) or not re.fullmatch(r"[0-9a-f]{64}", record["sha256"]):
            raise OrganizerError("Invalid legacy plugin digest")
        versions = record.get("versions")
        if not isinstance(versions, list) or not versions:
            raise OrganizerError("Legacy plugin history is missing")
        seen = set()
        for summary in versions:
            if not isinstance(summary, dict):
                raise OrganizerError("Invalid legacy plugin history")
            version = _version(summary.get("version"))
            if version in seen or not isinstance(summary.get("sha256"), str):
                raise OrganizerError("Invalid legacy plugin history")
            seen.add(version)
        current_summary = next((item for item in versions if item["version"] == record["version"]), None)
        if current_summary is None or current_summary.get("sha256") != record["sha256"]:
            raise OrganizerError("Current plugin digest does not match history")

    def _migrate_one(self, fs, plugin_id, record):
        self._validate_legacy_record(plugin_id, record)
        registry_path = _registry_path(plugin_id)
        migration_path = _plugin_root(plugin_id) + "/state/legacy-migration.json"
        marker = fs.read_json(migration_path, None)
        if marker is not None:
            if not isinstance(marker, dict) or marker.get("schema") != 1:
                raise OrganizerError("Invalid plugin migration marker")
            return

        existing_index = self._load(fs, plugin_id)
        existing_record = existing_index["plugins"].get(plugin_id)
        if existing_record is not None and existing_record != record:
            raise OrganizerError("Plugin migration registry conflicts with legacy backup")

        legacy_script = "plugins/scripts/" + _filename(record["filename"])
        code_bytes = fs.read_bytes(legacy_script, 65536)
        try:
            code = code_bytes.decode("utf-8")
        except UnicodeError as error:
            raise OrganizerError("Legacy plugin script is not UTF-8") from error
        self._install_bytes(fs, _script_path(plugin_id, record["filename"]), code_bytes)
        summaries = {item["version"]: item for item in record["versions"]}
        legacy_history = "plugins/versions/" + plugin_id
        names = fs.list_names(legacy_history)
        copied_versions = set()
        for filename in names:
            if not _VERSION_FILE.fullmatch(filename):
                continue
            version = int(filename[:-5])
            source = legacy_history + "/" + filename
            snapshot = fs.read_json(source)
            if (not isinstance(snapshot, dict) or snapshot.get("id") != plugin_id
                    or snapshot.get("version") != version or not isinstance(snapshot.get("code"), str)):
                raise OrganizerError("Legacy plugin version snapshot is missing or corrupt")
            digest = hashlib.sha256(snapshot["code"].encode("utf-8")).hexdigest()
            if snapshot.get("sha256") != digest:
                raise OrganizerError("Legacy plugin version snapshot is missing or corrupt")
            summary = summaries.get(version)
            if summary is not None and summary.get("sha256") != digest:
                raise OrganizerError("Legacy plugin version does not match its history digest")
            self._install_json(fs, _versions_path(plugin_id) + "/" + filename, snapshot)
            copied_versions.add(version)
        if set(summaries) - copied_versions:
            raise OrganizerError("Legacy plugin history snapshot is missing")

        # Active metadata is committed after every source and immutable version
        # has been copied and read back.  A process crash before this point can
        # retry safely because each copy is content-checked and idempotent.
        index = self._empty_index()
        index["plugins"][plugin_id] = record
        self._save(fs, plugin_id, index)
        if self._load(fs, plugin_id)["plugins"].get(plugin_id) != record:
            raise OrganizerError("Plugin migration registry readback failed")
        self._install_json(fs, migration_path, {"schema": 1, "legacy_id": plugin_id})

    def _migrate_legacy(self, fs):
        if not fs.exists("plugins/index.json"):
            return
        value = fs.read_json("plugins/index.json")
        if (not isinstance(value, dict) or value.get("schema") != 1
                or not isinstance(value.get("plugins"), dict)):
            raise OrganizerError("Invalid legacy plugin registry")
        for plugin_id in sorted(value["plugins"]):
            self._migrate_one(fs, plugin_id, value["plugins"][plugin_id])

    def _adopt_declared_legacy(self, fs):
        for description in self.catalog.list():
            plugin_id = description.get("id")
            package = self.catalog.get(plugin_id)
            declaration = description.get("default_rule")
            if (not package or package.manifest.get("legacy_owner") is not True
                    or not isinstance(declaration, dict)):
                continue
            if plugin_id in self._load(fs, plugin_id)["plugins"]:
                continue
            filename = declaration.get("filename")
            name = declaration.get("name")
            try:
                filename = _filename(filename)
                name = _name(name)
            except OrganizerError:
                raise OrganizerError("Invalid package legacy rule declaration") from None
            legacy_script = "plugins/scripts/" + filename
            if not fs.exists(legacy_script):
                continue
            code = fs.read_bytes(legacy_script, 65536).decode("utf-8")
            self._checked(code)
            index = self._load(fs, plugin_id)
            self._revise(fs, index, plugin_id, name, filename, code)

    @staticmethod
    def _default_rule_declaration(package):
        if "default_rule" not in package.manifest:
            return None
        declaration = package.manifest["default_rule"]
        try:
            if not isinstance(declaration, dict):
                raise OrganizerError("Invalid package default rule declaration")
            relative = validate_relative(declaration.get("path"), internal=True)
            if not relative.endswith(".py"):
                raise OrganizerError("Invalid package default rule path")
            return {"path": relative, "filename": _filename(declaration.get("filename")),
                    "name": _name(declaration.get("name"))}
        except OrganizerError:
            raise OrganizerError("Invalid package default rule declaration") from None

    def _seed_declared_defaults(self, fs, packages):
        for plugin_id, package in packages.items():
            if package is None:
                continue
            index = self._load(fs, plugin_id)
            if plugin_id in index["plugins"]:
                # Saved metadata, direct disk edits and historical job pins
                # always take precedence over an upgraded package default.
                continue
            seed_path = _plugin_root(plugin_id) + "/state/default-rule-seed.json"
            history_dir = _versions_path(plugin_id)
            existing_versions = (fs.list_names(history_dir) if fs.exists(history_dir) else [])
            existing_versions = [item for item in existing_versions if _VERSION_FILE.fullmatch(item)]
            if fs.exists(seed_path):
                # The immutable intent freezes code and metadata before any
                # active writes.  Recovery never rereads a changed/absent rule.
                snapshot = _read_snapshot(fs, seed_path, plugin_id, 1)
                _version(snapshot["version"])
                name = _name(snapshot.get("name"))
                filename = _filename(snapshot.get("filename"))
                stamp = snapshot.get("created_at")
                if not isinstance(stamp, str) or not stamp:
                    raise OrganizerError("Invalid package default rule seed")
                if set(existing_versions) - {"1.json"}:
                    raise OrganizerError("Package default rule conflicts with existing history")
            else:
                declaration = self._default_rule_declaration(package)
                if declaration is None:
                    continue
                code = package.read_default_rule(declaration["path"])
                if code is None:
                    continue
                self._checked(code)
                name, filename = declaration["name"], declaration["filename"]
                existing_scripts = [item for item in fs.list_names(_plugin_root(plugin_id) + "/settings")
                                    if item.endswith(".py")]
                if existing_scripts or fs.exists(_script_path(plugin_id, filename)) or existing_versions:
                    raise OrganizerError("Package default rule conflicts with existing data")
                stamp = datetime.now(timezone.utc).isoformat()
                snapshot = {"id": plugin_id, "version": 1, "name": name, "filename": filename,
                            "created_at": stamp, "sha256": hashlib.sha256(code.encode("utf-8")).hexdigest(),
                            "code": code}
                self._install_json(fs, seed_path, snapshot)
            self._checked(snapshot["code"])
            self._install_json(fs, history_dir + "/1.json", snapshot)
            self._install_bytes(fs, _script_path(plugin_id, filename), snapshot["code"].encode("utf-8"))
            summary = {key: snapshot[key] for key in ("version", "name", "filename", "created_at", "sha256")}
            record = {"id": plugin_id, "name": name, "filename": filename, "version": 1,
                      "sha256": snapshot["sha256"], "updated_at": stamp, "versions": [summary]}
            index["plugins"][plugin_id] = record
            self._save(fs, plugin_id, index)
            if self._load(fs, plugin_id)["plugins"].get(plugin_id) != record:
                raise OrganizerError("Package default rule registry readback failed")

    def _package_assignment(self, plugin_id, old, package_id):
        current = old.get('package_id') if old else None
        if current is None and (old is None or 'package_id' not in old) and self.catalog.get(plugin_id) is not None:
            current = plugin_id
        if package_id is _UNSET:
            return current
        if package_id is not None:
            _identifier(package_id)
            if self.catalog.get(package_id) is None:
                raise OrganizerError("Unknown rule package ID")
        if current is not None and package_id != current:
            raise OrganizerError("Rule package ownership is immutable")
        return package_id

    def _describe(self, current):
        return dict(current, package_id=self.catalog.rule_owner(current['id']),
                    supports_match=supports_match(current['code']))

    def _revise(self, fs, index, plugin_id, name, filename, code, package_id=_UNSET):
        plugin_id = _identifier(plugin_id)
        name = _name(name)
        filename = _filename(filename)
        old = index["plugins"].get(plugin_id)
        package_id = self._package_assignment(plugin_id, old, package_id)
        self._checked(code)
        history_dir = _versions_path(plugin_id)
        fs.mkdir(history_dir)
        existing_versions = [int(item[:-5]) for item in fs.list_names(history_dir) if _VERSION_FILE.fullmatch(item)]
        version = max(existing_versions + [item["version"] for item in old["versions"]] if old else existing_versions, default=0) + 1
        stamp = datetime.now(timezone.utc).isoformat()
        digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
        summary = {"version": version, "name": name, "filename": filename, "created_at": stamp, "sha256": digest}
        # Explicit null freezes an intentionally unbound rule, including when
        # a same-named package is installed on a later restart.
        summary['package_id'] = package_id
        snapshot = {"id": plugin_id, **summary, "code": code}
        path = _script_path(plugin_id, filename)
        if (old is None or old["filename"] != filename) and fs.exists(path):
            raise OrganizerError("Plugin filename already exists")
        self._install_json(fs, history_dir + "/" + str(version) + ".json", snapshot)
        fs.write_bytes(path, code.encode("utf-8"))
        record = {"id": plugin_id, "name": name, "filename": filename, "version": version,
                  "sha256": digest, "updated_at": stamp,
                  "versions": (old["versions"] if old else []) + [summary]}
        record['package_id'] = package_id
        index["plugins"][plugin_id] = record
        self._save(fs, plugin_id, index)
        if old and old["filename"] != filename:
            fs.unlink(_script_path(plugin_id, old["filename"]))
        return self._describe({**record, "code": code})

    def _sync(self, fs, index, plugin_id):
        record = self._record(index, plugin_id)
        try:
            code = fs.read_bytes(_script_path(plugin_id, record["filename"]), 65536).decode("utf-8")
        except FileNotFoundError:
            raise OrganizerError("Editable plugin script is missing; restore it or roll back") from None
        digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
        if digest != record["sha256"]:
            self._checked(code)
            return self._revise(fs, index, plugin_id, record["name"], record["filename"], code)
        return {**record, "code": code}

    def _registered_ids(self, fs):
        try:
            candidates = fs.list_names("data/plugins")
        except FileNotFoundError:
            return []
        result = []
        for plugin_id in candidates:
            if not _ID.fullmatch(plugin_id):
                continue
            if plugin_id in self._load(fs, plugin_id)["plugins"]:
                result.append(plugin_id)
        return result

    def list(self):
        try:
            with SecureFS(self.state_dir) as fs, fs.lock("data/plugins/.registry.lock"):
                result = []
                for plugin_id in self._registered_ids(fs):
                    index = self._load(fs, plugin_id)
                    current = self._sync(fs, index, plugin_id)
                    described = self._describe(current)
                    result.append({key: value for key, value in described.items() if key != "code"})
                return sorted(result, key=lambda item: item["id"])
        except (OSError, UnicodeError) as error:
            raise OrganizerError("Unable to read safe plugin storage") from error

    def get(self, plugin_id):
        try:
            with SecureFS(self.state_dir) as fs, fs.lock("data/plugins/.registry.lock"):
                current = self._sync(fs, self._load(fs, plugin_id), plugin_id)
                return self._describe(current)
        except (OSError, UnicodeError) as error:
            raise OrganizerError("Unable to read safe plugin script") from error

    def create(self, plugin_id, name, filename, code, *, package_id=_UNSET):
        _identifier(plugin_id)
        _name(name)
        _filename(filename)
        self._checked(code)
        try:
            with SecureFS(self.state_dir) as fs, fs.lock("data/plugins/.registry.lock"):
                index = self._load(fs, plugin_id)
                if plugin_id in index["plugins"]:
                    raise OrganizerError("Plugin ID already exists")
                package = self.catalog.get(plugin_id)
                data = package.data(self.state_dir) if package is not None else PluginData(self.state_dir, plugin_id)
                data.ensure()
                return self._revise(fs, index, plugin_id, name, filename, code, package_id=package_id)
        except OSError as error:
            raise OrganizerError("Unable to create safe plugin script") from error

    def update(self, plugin_id, code, name=None, filename=None, expected_version=None, *, package_id=_UNSET):
        self._checked(code)
        if package_id is not _UNSET and expected_version is None:
            raise VersionConflictError("Rule package assignment requires expected_version")
        if name is not None:
            _name(name)
        if filename is not None:
            _filename(filename)
        if expected_version is not None:
            _version(expected_version)
        try:
            with SecureFS(self.state_dir) as fs, fs.lock("data/plugins/.registry.lock"):
                index = self._load(fs, plugin_id)
                record = self._record(index, plugin_id)
                if expected_version is not None and record["version"] != expected_version:
                    raise VersionConflictError("Plugin was changed by another editor")
                path = _script_path(plugin_id, record["filename"])
                if fs.exists(path):
                    current = self._sync(fs, index, plugin_id)
                    if expected_version is not None and current["version"] != expected_version:
                        raise VersionConflictError("Plugin script changed on disk")
                    record = index["plugins"][plugin_id]
                return self._revise(fs, index, plugin_id,
                                    name if name is not None else record["name"],
                                    filename if filename is not None else record["filename"], code, package_id=package_id)
        except (OSError, UnicodeError) as error:
            raise OrganizerError("Unable to update safe plugin script") from error

    def rename(self, plugin_id, name, filename=None):
        _name(name)
        if filename is not None:
            _filename(filename)
        current = self.get(plugin_id)
        return self.update(plugin_id, current["code"], name=name, filename=filename,
                           expected_version=current["version"])

    def resolve(self, plugin_id, version=None):
        if version is None:
            return self.get(plugin_id)
        _identifier(plugin_id)
        _version(version)
        try:
            with SecureFS(self.state_dir) as fs, fs.lock("data/plugins/.registry.lock"):
                record = self._record(self._load(fs, plugin_id), plugin_id)
                summary = next((item for item in record["versions"] if item["version"] == version), None)
                if summary is None:
                    raise PluginNotFoundError("Unknown plugin version")
                path = _versions_path(plugin_id) + "/" + str(version) + ".json"
                snapshot = _read_snapshot(fs, path, plugin_id, version)
                if snapshot.get("sha256") != summary["sha256"]:
                    raise OrganizerError("Plugin version snapshot is missing or corrupt")
                return snapshot
        except (OSError, UnicodeError) as error:
            raise OrganizerError("Unable to read pinned plugin version") from error

    def rollback(self, plugin_id, version):
        snapshot = self.resolve(plugin_id, version)
        try:
            with SecureFS(self.state_dir) as fs, fs.lock("data/plugins/.registry.lock"):
                index = self._load(fs, plugin_id)
                record = self._record(index, plugin_id)
                return self._revise(fs, index, plugin_id, record["name"], record["filename"], snapshot["code"])
        except OSError as error:
            raise OrganizerError("Unable to roll back plugin version") from error
