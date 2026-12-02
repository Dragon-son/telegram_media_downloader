"""Persistent stable-ID script registry with immutable execution snapshots."""
import hashlib
import re
from datetime import datetime, timezone

from ._filesystem import SecureFS, validate_relative
from ._policy import validate_code
from .errors import OrganizerError, PluginNotFoundError, PluginValidationError, VersionConflictError


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", value):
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


class PluginRegistry:
    def __init__(self, state_dir):
        self.state_dir = state_dir
        try:
            with SecureFS(state_dir) as fs, fs.lock("plugins/registry.lock"):
                index = self._load(fs)
                if "emby" not in index["plugins"]:
                    path = "plugins/scripts/emby.py"
                    # A separately supplied script may be adopted, but the
                    # repository intentionally does not ship a built-in rule.
                    if fs.exists(path):
                        code = fs.read_bytes(path, 65536).decode("utf-8")
                        self._checked(code)
                        self._revise(fs, index, "emby", "Emby 电影归档", "emby.py", code, adopt=True)
        except OSError as error:
            raise OrganizerError("Unable to initialize safe plugin storage") from error

    @staticmethod
    def validate(code):
        return validate_code(code)

    def _checked(self, code):
        result = self.validate(code)
        if not result["valid"]:
            raise PluginValidationError("; ".join(result["errors"]))

    @staticmethod
    def _load(fs):
        value = fs.read_json("plugins/index.json", {"schema": 1, "plugins": {}})
        if not isinstance(value, dict) or value.get("schema") != 1 or not isinstance(value.get("plugins"), dict):
            raise OrganizerError("Invalid plugin registry")
        return value

    @staticmethod
    def _record(index, plugin_id):
        _identifier(plugin_id)
        try:
            return index["plugins"][plugin_id]
        except KeyError:
            raise PluginNotFoundError("Unknown plugin ID: " + plugin_id) from None

    def _revise(self, fs, index, plugin_id, name, filename, code, adopt=False):
        old = index["plugins"].get(plugin_id)
        for other_id, record in index["plugins"].items():
            if other_id != plugin_id and record["filename"].casefold() == filename.casefold():
                raise OrganizerError("Plugin filename already belongs to another stable ID")
        path = "plugins/scripts/" + filename
        if (old is None or old["filename"] != filename) and fs.exists(path) and not adopt:
            raise OrganizerError("Plugin filename already exists")
        history_dir = "plugins/versions/" + plugin_id
        fs.mkdir(history_dir)
        existing_versions = [int(name[:-5]) for name in fs.list_names(history_dir) if re.fullmatch(r"[1-9][0-9]*\.json", name)]
        version = max(existing_versions, default=0) + 1
        stamp = datetime.now(timezone.utc).isoformat()
        summary = {"version": version, "name": name, "filename": filename, "created_at": stamp, "sha256": hashlib.sha256(code.encode("utf-8")).hexdigest()}
        snapshot = {"id": plugin_id, **summary, "code": code}
        fs.write_json(history_dir + "/" + str(version) + ".json", snapshot)
        fs.write_bytes(path, code.encode("utf-8"))
        record = {"id": plugin_id, "name": name, "filename": filename, "version": version, "sha256": summary["sha256"], "updated_at": stamp, "versions": (old["versions"] if old else []) + [summary]}
        index["plugins"][plugin_id] = record
        fs.write_json("plugins/index.json", index)
        if old and old["filename"] != filename:
            fs.unlink("plugins/scripts/" + old["filename"])
        return {**record, "code": code}

    def _sync(self, fs, index, plugin_id):
        record = self._record(index, plugin_id)
        # Direct disk edits are versioned when first observed, not discarded.
        try:
            code = fs.read_bytes("plugins/scripts/" + _filename(record["filename"]), 65536).decode("utf-8")
        except FileNotFoundError:
            raise OrganizerError("Editable plugin script is missing; restore it or roll back") from None
        digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
        if digest != record["sha256"]:
            self._checked(code)
            return self._revise(fs, index, plugin_id, record["name"], record["filename"], code)
        return {**record, "code": code}

    def list(self):
        try:
            with SecureFS(self.state_dir) as fs, fs.lock("plugins/registry.lock"):
                index = self._load(fs)
                result = [self._sync(fs, index, plugin_id) for plugin_id in sorted(index["plugins"])]
                return [{key: value for key, value in item.items() if key != "code"} for item in result]
        except (OSError, UnicodeError) as error:
            raise OrganizerError("Unable to read safe plugin storage") from error

    def get(self, plugin_id):
        try:
            with SecureFS(self.state_dir) as fs, fs.lock("plugins/registry.lock"):
                return self._sync(fs, self._load(fs), plugin_id)
        except (OSError, UnicodeError) as error:
            raise OrganizerError("Unable to read safe plugin script") from error

    def create(self, plugin_id, name, filename, code):
        _identifier(plugin_id)
        _name(name)
        _filename(filename)
        self._checked(code)
        try:
            with SecureFS(self.state_dir) as fs, fs.lock("plugins/registry.lock"):
                index = self._load(fs)
                if plugin_id in index["plugins"]:
                    raise OrganizerError("Plugin ID already exists")
                return self._revise(fs, index, plugin_id, name, filename, code)
        except OSError as error:
            raise OrganizerError("Unable to create safe plugin script") from error

    def update(self, plugin_id, code, name=None, filename=None, expected_version=None):
        self._checked(code)
        if name is not None:
            _name(name)
        if filename is not None:
            _filename(filename)
        if expected_version is not None:
            _version(expected_version)
        try:
            with SecureFS(self.state_dir) as fs, fs.lock("plugins/registry.lock"):
                index = self._load(fs)
                record = self._record(index, plugin_id)
                if expected_version is not None and record["version"] != expected_version:
                    raise VersionConflictError("Plugin was changed by another editor")
                # Do not silently lose a directly edited script to an API edit.
                if fs.exists("plugins/scripts/" + record["filename"]):
                    current = self._sync(fs, index, plugin_id)
                    if expected_version is not None and current["version"] != expected_version:
                        raise VersionConflictError("Plugin script changed on disk")
                return self._revise(fs, index, plugin_id, name if name is not None else record["name"], filename if filename is not None else record["filename"], code)
        except (OSError, UnicodeError) as error:
            raise OrganizerError("Unable to update safe plugin script") from error

    def rename(self, plugin_id, name, filename=None):
        _name(name)
        if filename is not None:
            _filename(filename)
        current = self.get(plugin_id)
        return self.update(plugin_id, current["code"], name=name, filename=filename, expected_version=current["version"])

    def resolve(self, plugin_id, version=None):
        if version is None:
            return self.get(plugin_id)
        _version(version)
        try:
            with SecureFS(self.state_dir) as fs, fs.lock("plugins/registry.lock"):
                record = self._record(self._load(fs), plugin_id)
                summary = next((item for item in record["versions"] if item["version"] == version), None)
                if summary is None:
                    raise PluginNotFoundError("Unknown plugin version")
                snapshot = fs.read_json("plugins/versions/" + plugin_id + "/" + str(version) + ".json")
                if not snapshot or snapshot.get("id") != plugin_id or snapshot.get("version") != version or hashlib.sha256(snapshot["code"].encode("utf-8")).hexdigest() != snapshot.get("sha256") or snapshot.get("sha256") != summary["sha256"]:
                    raise OrganizerError("Plugin version snapshot is missing or corrupt")
                return snapshot
        except (OSError, UnicodeError) as error:
            raise OrganizerError("Unable to read pinned plugin version") from error

    def rollback(self, plugin_id, version):
        snapshot = self.resolve(plugin_id, version)
        # A rollback is a NEW revision, retaining stable ID and current filename.
        # This also repairs an invalid/missing directly edited working script.
        try:
            with SecureFS(self.state_dir) as fs, fs.lock("plugins/registry.lock"):
                index = self._load(fs)
                record = self._record(index, plugin_id)
                return self._revise(fs, index, plugin_id, record["name"], record["filename"], snapshot["code"])
        except OSError as error:
            raise OrganizerError("Unable to roll back plugin version") from error
