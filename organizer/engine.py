"""Rule-driven archive engine. No application or Emby rules live in this module."""
import hashlib
import json
import math
import os
import re
import uuid
from urllib.parse import urlsplit, urlunsplit
from typing import Any

from . import _deletion
from . import _sidecars
from ._filesystem import SecureFS, SourceFile, absolute_path, validate_relative
from ._policy import safe_component, supports_match
from ._runner import run_rule
from .errors import OrganizerError, RuleMatchSkip
from .plugins import PluginRegistry

MAX_MEDIA = 256
MAX_ITEMS = 128
INDEX = ".organizer/index.json"


def _text(value, label, maximum=512 * 1024):
    if not isinstance(value, str) or len(value.encode("utf-8")) > maximum:
        raise OrganizerError(label + " must be bounded UTF-8 text")
    return value


def _identity(value, label, optional=False):
    if value is None and optional:
        return None
    if type(value) not in (int, str) or not str(value) or len(str(value).encode("utf-8")) > 512:
        raise OrganizerError(label + " must be a nonempty string or integer")
    return value


def _message(value):
    if not isinstance(value, dict):
        raise OrganizerError("Message must be a JSON object")
    clean = {}
    for field in ("chat_id", "message_id", "media_group_id"):
        if field in value:
            clean[field] = _identity(value[field], field, optional=True)
    for field in ("chat_title", "caption", "date"):
        if field in value:
            clean[field] = _text(value[field], field)
    clean.setdefault("caption", "")
    if "chat_type" in value:
        if value["chat_type"] not in ("channel", "group", "private", "bot", "unknown"):
            raise OrganizerError("Invalid chat_type")
        clean["chat_type"] = value["chat_type"]
    if value.get("source_url"):
        try:
            url = urlsplit(_text(value["source_url"], "source_url", 4096))
            if url.scheme in {"https", "http"} and url.hostname in {"t.me", "telegram.me"} and not url.username and not url.password:
                clean["source_url"] = urlunsplit((url.scheme, url.hostname, url.path, "", ""))
        except ValueError:
            raise OrganizerError("Invalid Telegram source URL") from None
    if "reaction_counts" in value:
        counts = value["reaction_counts"]
        if not isinstance(counts, list) or len(counts) > 100:
            raise OrganizerError("reaction_counts must be a bounded list")
        clean["reaction_counts"] = []
        for entry in counts:
            if not isinstance(entry, dict):
                raise OrganizerError("Invalid reaction count")
            count = entry.get("count")
            emoji, label = entry.get("emoji"), entry.get("label")
            if type(count) is not int or count < 0:
                raise OrganizerError("reaction count must be a nonnegative integer")
            if emoji is not None:
                if not isinstance(emoji, str) or not emoji or len(emoji.encode("utf-8")) > 256:
                    raise OrganizerError("Invalid reaction emoji")
                clean["reaction_counts"].append({"emoji": emoji, "count": count})
            elif isinstance(label, str) and label and len(label.encode("utf-8")) <= 512:
                clean["reaction_counts"].append({"label": label, "count": count})
            else:
                raise OrganizerError("Reaction count needs an emoji or label")
    if "reaction_counts_checked_at" in value:
        clean["reaction_counts_checked_at"] = _text(value["reaction_counts_checked_at"], "reaction_counts_checked_at", 64)
    media = value.get("media", [])
    if not isinstance(media, list) or len(media) > MAX_MEDIA:
        raise OrganizerError("Media must be a list with at most 256 entries")
    clean["media"] = []
    ids = set()
    for entry in media:
        if not isinstance(entry, dict):
            raise OrganizerError("Invalid media entry")
        media_id = str(_identity(entry.get("id"), "media.id"))
        if media_id in ids:
            raise OrganizerError("Duplicate media ID")
        ids.add(media_id)
        normalized: dict[str, Any] = {"id": media_id, "type": _text(entry.get("type", "document"), "media.type", 64)}
        for field in ("file_name", "mime_type"):
            if field in entry and entry[field] is not None:
                normalized[field] = _text(entry[field], "media." + field, 4096)
        if entry.get("size") is not None:
            if type(entry["size"]) is not int or entry["size"] < 0:
                raise OrganizerError("media.size must be a nonnegative integer")
            normalized["size"] = entry["size"]
        clean["media"].append(normalized)
    return clean


def _clean_options(value, depth=0) -> Any:
    if depth > 12:
        raise OrganizerError("Options nesting is too deep")
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise OrganizerError("Options keys must be strings")
            lowered = key.lower()
            if any(token in lowered for token in ("secret", "password", "token", "session", "api_hash", "api_id", "credential", "authorization")):
                continue
            result[key] = _clean_options(item, depth + 1)
        return result
    if isinstance(value, list):
        return [_clean_options(item, depth + 1) for item in value]
    if value is None or type(value) in (str, int, bool) or (type(value) is float and math.isfinite(value)):
        return value
    raise OrganizerError("Options must contain finite JSON values only")


def _metadata(value):
    if not isinstance(value, dict):
        raise OrganizerError("parse.metadata must be a JSON object")
    return {field: _text(value.get(field, ""), "metadata." + field) for field in ("title", "author", "plot")}


def _is_ancestor(first, second):
    return second.startswith(first + "/")


def _normalize_plan(parsed, plan, message):
    if not isinstance(parsed, dict):
        raise OrganizerError("parse must return a JSON object")
    metadata = _metadata(parsed.get("metadata"))
    if not isinstance(plan, dict) or set(plan) - {"items", "required_media"}:
        raise OrganizerError("plan must return {items, required_media?}")
    items = plan.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
        raise OrganizerError("plan.items must contain 1-128 entries")
    media_ids = {item["id"] for item in message["media"]}
    required = plan.get("required_media", [])
    if not isinstance(required, list) or any(type(item) not in (str, int) for item in required):
        raise OrganizerError("required_media must be a list of source media IDs")
    required = {str(item) for item in required}
    normalized = []
    directories = []
    keys = set()
    count = 0
    for index, item in enumerate(items):
        if not isinstance(item, dict) or set(item) - {"key", "title", "author", "plot", "video_id", "poster_id", "directory", "files", "metadata"}:
            raise OrganizerError("Invalid declarative item fields")
        directory = validate_relative(item.get("directory"))
        if any(directory == other or _is_ancestor(directory, other) or _is_ancestor(other, directory) for other in directories):
            raise OrganizerError("Item directories must be distinct and non-nested")
        directories.append(directory)
        key = str(item.get("key", item.get("video_id", index)))
        _text(key, "item.key", 512)
        if key in keys:
            raise OrganizerError("Duplicate stable item key")
        keys.add(key)
        normalized_item: dict[str, Any] = {field: _text(item.get(field, metadata[field]), "item." + field) for field in ("title", "author", "plot")}
        normalized_item.update({"key": key, "directory": directory, "files": []})
        for field in ("video_id", "poster_id"):
            if field in item:
                normalized_item[field] = str(item[field])
        if "metadata" in item:
            normalized_item["metadata"] = _clean_options(item["metadata"])
        files = item.get("files")
        if not isinstance(files, list) or not 1 <= len(files) <= 512:
            raise OrganizerError("Each item must declare 1-512 files")
        paths = []
        for entry in files:
            count += 1
            if count > 2048 or not isinstance(entry, dict) or set(entry) - {"path", "media_id", "text", "role"}:
                raise OrganizerError("Invalid declarative file fields or file count")
            path = validate_relative(entry.get("path"))
            if any(path == other or _is_ancestor(path, other) or _is_ancestor(other, path) for other in paths):
                raise OrganizerError("Duplicate or overlapping file paths")
            paths.append(path)
            if ("media_id" in entry) == ("text" in entry):
                raise OrganizerError("Each file needs exactly one of media_id and text")
            role = entry.get("role", "asset")
            if not isinstance(role, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", role) or role in {"key", "title", "author", "plot", "directory", "files", "metadata", "video_id", "poster_id", "relative_directory"}:
                raise OrganizerError("Unsafe or reserved file role")
            file = {"path": path, "role": role}
            if "media_id" in entry:
                if type(entry["media_id"]) not in (int, str):
                    raise OrganizerError("File media_id must reference a source media ID")
                file["media_id"] = str(entry["media_id"])
                required.add(file["media_id"])
            else:
                file["text"] = _text(entry["text"], "file.text", 1024 * 1024)
            normalized_item["files"].append(file)
        normalized.append(normalized_item)
    if required - media_ids:
        raise OrganizerError("Plan references media absent from the source message")
    return metadata, normalized, sorted(required)


def _source_key(plugin_id, message):
    chat = _identity(message.get("chat_id"), "chat_id")
    group = message.get("media_group_id")
    if group is not None and str(group):
        identity = [plugin_id, str(chat), "group", str(group)]
    else:
        identity = [plugin_id, str(chat), "message", str(_identity(message.get("message_id"), "message_id"))]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def _public(manifest):
    return {key: value for key, value in manifest.items() if not key.startswith("_")}


class OrganizerEngine:
    def __init__(self, state_dir, *, timeout=3.0, packages=None):
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0.05 <= timeout <= 30:
            raise OrganizerError("Worker timeout must be between 0.05 and 30 seconds")
        self.state_dir = absolute_path(state_dir)
        self.timeout = float(timeout)
        from .packages import PackageCatalog
        self.packages = (packages if packages is not None else PackageCatalog()).for_state(self.state_dir)
        self.plugins = PluginRegistry(self.state_dir, catalog=self.packages)

    def _execution_input(self, plugin_id, message, options):
        message = _message(message)
        if options is not None and not isinstance(options, dict):
            raise OrganizerError("Options must be a JSON object")
        options = _clean_options(options or {})
        snapshot = self.plugins.resolve(plugin_id, options.pop("plugin_version", None))
        # A historical unbound snapshot keeps its original execution contract;
        # attaching its display owner must not inject new execution defaults.
        package = self.packages.get(snapshot.get('package_id', plugin_id))
        if package:
            validator = getattr(package.hooks, 'validate_options', None)
            if callable(validator):
                reserved = {'authors', 'expected_media_count', 'expected_media_ids'}
                specific = {key: value for key, value in options.items() if key not in reserved}
                try:
                    normalized = validator(specific)
                    if not isinstance(normalized, dict) or set(normalized).intersection(reserved | {'plugin_version'}):
                        raise ValueError('package returned reserved execution options')
                    options.update(_clean_options(normalized))
                except (ValueError, TypeError, KeyError) as exc:
                    raise OrganizerError('Invalid plugin options: ' + str(exc)) from exc
        expected_count = options.get("expected_media_count")
        if expected_count is not None and (type(expected_count) is not int or expected_count != len(message["media"])):
            raise OrganizerError("Source album is incomplete (expected_media_count)")
        expected_ids = options.get("expected_media_ids")
        if expected_ids is not None and (not isinstance(expected_ids, list) or {str(item) for item in expected_ids} != {item["id"] for item in message["media"]}):
            raise OrganizerError("Source album is incomplete (expected_media_ids)")
        return snapshot, message, options

    def match(self, plugin_id, message, options=None):
        snapshot, message, options = self._execution_input(plugin_id, message, options)
        if supports_match(snapshot["code"]):
            decision = run_rule(snapshot["code"], message, options, self.state_dir,
                                self.timeout, action="match")["decision"]
        else:
            decision = {"status": "unsupported", "reason": "Rule has no match entry point"}
        return dict(decision, plugin_id=plugin_id, plugin_version=snapshot["version"])

    def _prepare(self, plugin_id, message, options):
        snapshot, message, options = self._execution_input(plugin_id, message, options)
        response = run_rule(snapshot["code"], message, options, self.state_dir, self.timeout)
        if "decision" in response:
            raise RuleMatchSkip(dict(response["decision"], plugin_id=plugin_id,
                                     plugin_version=snapshot["version"]))
        metadata, items, required = _normalize_plan(response["parsed"], response["plan"], message)
        return snapshot, message, metadata, items, required

    def preview(self, plugin_id, message, options=None):
        snapshot, _message_value, metadata, items, required = self._prepare(plugin_id, message, options)
        result = {"metadata": metadata, "items": items, "required_media": required,
                  "plugin_id": plugin_id, "plugin_version": snapshot["version"]}
        if snapshot.get('package_id'):
            result['package_id'] = snapshot['package_id']
        return result

    def organize(self, plugin_id, message, media_paths, output_dir, options=None):
        try:
            snapshot, message, metadata, items, required = self._prepare(plugin_id, message, options)
            source_key = _source_key(plugin_id, message)
            if not isinstance(media_paths, dict):
                raise OrganizerError("media_paths must map media IDs to local paths")
            paths = {}
            for key, value in media_paths.items():
                normalized = str(_identity(key, "media_paths key"))
                if normalized in paths:
                    raise OrganizerError("Duplicate normalized media_paths key")
                paths[normalized] = value
            with SecureFS(output_dir) as fs, fs.lock(".organizer/archive.lock"):
                fs.mkdir(".organizer/transactions")
                fs.mkdir(".organizer/staging")
                index = fs.read_json(INDEX, {"schema": 1, "archives": {}})
                if not isinstance(index, dict) or index.get("schema") != 1 or not isinstance(index.get("archives"), dict):
                    raise OrganizerError("Invalid archive index")
                self._recover(fs, index)
                previous = index["archives"].get(source_key)
                if previous and previous.get('plugin_version', 0) > snapshot['version']:
                    raise OrganizerError('A newer rule already published this source; retry the latest rule')
                if previous:
                    known_ids = {entry["id"] for entry in previous["source"]["media"]}
                    current_ids = {entry["id"] for entry in message["media"]}
                    if known_ids - current_ids:
                        raise OrganizerError("Source album lost known media; refusing an incomplete/destructive refresh")
                # Durable item tombstones survive historical jobs and source refreshes.
                if previous and previous.get("_deleted"):
                    removed = [i for i in items if i["key"] in previous["_deleted"]]
                    items = [i for i in items if i["key"] not in previous["_deleted"]]
                    if not items:
                        if previous['items']:
                            raise OrganizerError('Latest plan omitted every live work; refusing a tombstone-only refresh')
                        return _public(previous)
                    removed_media = {f["media_id"] for i in removed for f in i["files"] if "media_id" in f}
                    kept_media = {f["media_id"] for i in items for f in i["files"] if "media_id" in f}
                    required = sorted(set(required) - (removed_media - kept_media))
                if previous and ({item['key'] for item in previous['items']} -
                                 {item['key'] for item in items}):
                    raise OrganizerError("Latest plan omitted an existing work; refusing to delete sibling archives")
                for old in previous["items"] if previous else []:
                    self._assert_owned(fs, old["relative_directory"], source_key)
                sources = self._sources(fs, message, required, paths, previous)
                try:
                    return self._publish(fs, index, source_key, snapshot, message, metadata, items, sources, previous)
                finally:
                    for source in sources.values():
                        source.close()
        except OSError as error:
            raise OrganizerError("Archive I/O failed; no unfinished post was intentionally published") from error
        except (TypeError, UnicodeError) as error:
            raise OrganizerError("Invalid JSON or filesystem input") from error

    def read_archive(self, output_dir, reference):
        """Recover and read a committed source for trusted job reconciliation.

        A saved job may lag an index commit. Version equality is deliberately
        not required here, but source, stable keys, directories and every live
        transaction-bound ownership marker still are. No rules are executed.
        """
        source_key = _source_key(reference['plugin_id'], reference['source'])
        with SecureFS(output_dir, create=False) as fs, fs.lock('.organizer/archive.lock'):
            index = fs.read_json(INDEX, None)
            if index is None:
                return None
            if not isinstance(index, dict) or index.get('schema') != 1 or not isinstance(index.get('archives'), dict):
                raise OrganizerError('Invalid archive index')
            fs.mkdir('.organizer/transactions')
            fs.mkdir('.organizer/staging')
            self._recover(fs, index)
            index = fs.read_json(INDEX)
            if not isinstance(index, dict) or not isinstance(index.get('archives'), dict):
                raise OrganizerError('Invalid recovered archive index')
            committed = index['archives'].get(source_key)
            if committed is None:
                return None
            if (committed.get('plugin_id') != reference['plugin_id'] or
                    type(committed.get('plugin_version')) is not int or
                    committed['plugin_version'] < reference.get('plugin_version', 1)):
                raise OrganizerError('Committed archive rule identity changed')
            records = {item['key']: item for item in committed['items']}
            for item in reference['items']:
                record = records.get(item.get('key'))
                if record is None:
                    receipt = committed.get('_deleted', {}).get(item.get('key'))
                    if (not isinstance(receipt, dict) or
                            set(receipt) != {'transaction', 'revision', 'journal_digest'} or
                            not _deletion._hex(receipt.get('transaction'), 32) or
                            not _deletion._hex(receipt.get('revision'), 64) or
                            not _deletion._hex(receipt.get('journal_digest'), 64)):
                        raise OrganizerError('Committed archive lost a stable item key')
                elif any(item.get(field) != record.get(field) for field in ('directory', 'relative_directory')):
                    raise OrganizerError('Committed archive directory changed')
            for record in committed['items']:
                directory = validate_relative(record['relative_directory'])
                if record['directory'] != os.path.join(fs.root, directory):
                    raise OrganizerError('Invalid committed archive directory')
                marker = self._assert_owned(fs, directory, source_key, committed['_txn'])
                if marker.get('key') != record['key']:
                    raise OrganizerError('Committed archive stable key mismatch')
            return committed

    def _archive_item_operation(self, output_dir, reference, item_index, revision=None):
        if (not isinstance(reference, dict) or not isinstance(reference.get("items"), list) or
                type(item_index) is not int or not 0 <= item_index < len(reference["items"])):
            raise OrganizerError("Invalid archive item reference")
        item = reference["items"][item_index]
        source_key = _source_key(reference["plugin_id"], reference["source"])
        with SecureFS(output_dir, create=False) as fs, fs.lock(".organizer/archive.lock"):
            index = fs.read_json(INDEX)
            if not isinstance(index, dict) or index.get("schema") != 1 or not isinstance(index.get("archives"), dict):
                raise OrganizerError("缺少真实引擎归档索引，不能安全删除兼容归档")
            fs.mkdir(".organizer/transactions")
            fs.mkdir(".organizer/staging")
            self._recover(fs, index)
            if revision is None:
                return _deletion.inspect(fs, index, source_key, reference, item)
            return _deletion.delete(fs, index, source_key, reference, item, revision)

    def update_archive_text(self, output_dir, reference, item_index, *, role, transform,
                            allow_modified=False):
        """Safely update generated text files for one committed archive item.

        ``transform`` receives each verified UTF-8 sidecar as bytes and must
        return bytes. All files for the selected role are transformed and
        validated before any public replacement. A durable journal makes
        sidecar/index changes recoverable through normal archive read paths.
        Trusted callers may opt into ``allow_modified=True`` to edit bounded,
        no-follow generated text enriched by an external scanner. Ownership and
        file/parent identity remain mandatory; rollback uses actual old bytes,
        not the potentially stale size/digest in the committed index.
        """
        try:
            with SecureFS(output_dir, create=False) as fs, fs.lock(".organizer/archive.lock"):
                index = fs.read_json(INDEX)
                if (not isinstance(index, dict) or type(index.get("schema")) is not int or
                        index.get("schema") != 1 or not isinstance(index.get("archives"), dict)):
                    raise OrganizerError("Invalid or missing committed archive index")
                fs.mkdir(".organizer/transactions")
                fs.mkdir(".organizer/staging")
                self._recover(fs, index)
                index = fs.read_json(INDEX)
                if (not isinstance(index, dict) or type(index.get("schema")) is not int or
                        index.get("schema") != 1 or not isinstance(index.get("archives"), dict)):
                    raise OrganizerError("Invalid or missing committed archive index")
                return _sidecars.update(
                    fs, index, reference, item_index, role, transform,
                    assert_owned=self._assert_owned,
                    source_key_for=_source_key,
                    recover_callback=self._recover,
                    allow_modified=allow_modified,
                )
        except OSError as error:
            raise OrganizerError("Archive text update I/O failed; retry after recovery") from error
        except (TypeError, UnicodeError) as error:
            raise OrganizerError("Invalid archive text update input") from error

    def archive_deletion_status(self, output_dir, reference, item_index):
        try:
            return self._archive_item_operation(output_dir, reference, item_index)
        except (OrganizerError, OSError, KeyError, TypeError, ValueError, AttributeError) as error:
            return {"present": True, "deletable": False, "deletion_revision": None,
                    "deletion_reason": "无法安全删除：" + str(error)}

    def delete_archive_item(self, output_dir, reference, item_index, expected_revision):
        if not isinstance(expected_revision, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_revision):
            raise OrganizerError("expected_revision must be a SHA-256 revision token")
        try:
            return self._archive_item_operation(output_dir, reference, item_index, expected_revision)
        except OSError as error:
            raise OrganizerError("Archive deletion I/O failed; retry with the same revision to recover") from error

    @staticmethod
    def _assert_owned(fs, directory, source_key, transaction=None, *, internal=False):
        validate_relative(directory, internal=internal)
        fs.assert_directory(directory)
        marker = fs.read_json(directory + "/.organizer-item.json")
        if not isinstance(marker, dict) or marker.get("source_key") != source_key or (transaction and marker.get("transaction") != transaction):
            raise OrganizerError("Archive directory ownership marker mismatch")
        return marker

    @staticmethod
    def _sources(fs, message, required, paths, previous):
        cached = {}
        if previous:
            for item in previous["items"]:
                for file in item["files"]:
                    if "media_id" in file:
                        relative = validate_relative(file["relative_path"])
                        if not relative.startswith(item["relative_directory"] + "/"):
                            raise OrganizerError("Invalid cached archive media path")
                        cached.setdefault(file["media_id"], (os.path.join(fs.root, relative), file["size"]))
        descriptors = {}
        media = {item["id"]: item for item in message["media"]}
        try:
            for media_id in required:
                declared = media[media_id].get("size")
                if media_id in cached:
                    path, archived_size = cached[media_id]
                    descriptors[media_id] = SourceFile(path, declared if declared is not None else archived_size, reused=True)
                elif media_id in paths:
                    descriptors[media_id] = SourceFile(paths[media_id], declared)
                else:
                    raise OrganizerError("Required media is missing: " + media_id)
            return descriptors
        except BaseException:
            for source in descriptors.values():
                source.close()
            raise

    def _directories(self, fs, index, source_key, items, previous):
        old_by_key = {item["key"]: item["relative_directory"] for item in previous["items"]} if previous else {}
        all_owned = {item["relative_directory"]: key for key, manifest in index["archives"].items() for item in manifest["items"]}
        selected = []
        for item in items:
            directory = old_by_key.get(item["key"], item["directory"])
            # Validate each existing prefix without ever resolving symlinks.
            try:
                fs.assert_directory(directory.rpartition("/")[0])
            except FileNotFoundError:
                pass
            if item["key"] not in old_by_key and (fs.exists(directory) or directory in all_owned):
                fs.assert_directory(directory)
                parent, _, leaf = directory.rpartition("/")
                suffix = " [" + hashlib.sha256((source_key + ":" + item["key"]).encode()).hexdigest()[:12] + "]"
                leaf = safe_component(leaf, max_bytes=220 - len(suffix)) + suffix
                directory = (parent + "/" if parent else "") + leaf
                if fs.exists(directory) or directory in all_owned:
                    raise OrganizerError("Deterministic collision directory already exists without matching ownership")
            validate_relative(directory)
            for other, owner in all_owned.items():
                if other != directory and (_is_ancestor(other, directory) or _is_ancestor(directory, other)):
                    raise OrganizerError("Output would nest inside another managed archive")
                if other == directory and owner != source_key:
                    raise OrganizerError("Output belongs to a different source post")
            if any(directory == other or _is_ancestor(directory, other) or _is_ancestor(other, directory) for other in selected):
                raise OrganizerError("Resolved archive directories overlap")
            selected.append(directory)
        return selected

    def _publish(self, fs, index, source_key, snapshot, message, metadata, items, sources, previous):
        directories = self._directories(fs, index, source_key, items, previous)
        transaction = uuid.uuid4().hex
        stage = ".organizer/staging/" + transaction
        journal_path = ".organizer/transactions/" + transaction + ".json"
        fs.mkdir(stage + "/new")
        fs.mkdir(stage + "/old")
        manifest = {"plugin_id": snapshot["id"], "plugin_version": snapshot["version"], "metadata": metadata, "source": message, "items": [], "_txn": transaction}
        if snapshot.get('package_id'):
            manifest['package_id'] = snapshot['package_id']
        if previous and previous.get("_deleted"):
            manifest["_deleted"] = previous["_deleted"]
        journal_written = False
        text_checks = {}
        previous_by_key = {item['key']: item for item in previous['items']} if previous else {}
        try:
            package = self.packages.get(snapshot.get('package_id', snapshot['id']))
            hooks = package.hooks if package and previous else None
            merge_text = getattr(hooks, 'merge_archive_text', None)
            merge_roles = getattr(hooks, 'preserved_text_roles', ())
            for index_number, (item, directory) in enumerate(zip(items, directories)):
                staging_directory = stage + "/new/" + str(index_number)
                fs.mkdir(staging_directory)
                result = {key: value for key, value in item.items() if key not in {"directory", "files"}}
                result.update({"directory": os.path.join(fs.root, directory), "relative_directory": directory, "files": []})
                for file in item["files"]:
                    staged_file = staging_directory + "/" + file["path"]
                    relative = directory + "/" + file["path"]
                    record = {"path": os.path.join(fs.root, relative), "relative_path": relative, "role": file["role"]}
                    if "media_id" in file:
                        source = sources[file["media_id"]]
                        record.update({"media_id": file["media_id"], "size": source.before.st_size, "transfer": fs.transfer(source, staged_file)})
                    else:
                        data = file["text"].encode("utf-8")
                        old_item = previous_by_key.get(item['key'])
                        if old_item and file['role'] in merge_roles and callable(merge_text):
                            candidates = [relative]
                            old_files = [entry for entry in old_item['files'] if entry.get('role') == file['role']]
                            if any(entry.get('relative_path') == relative and entry not in old_files for entry in old_item['files']):
                                raise OrganizerError('Preserved text target was owned by a different role')
                            if any(entry.get('transfer') != 'generated' or 'media_id' in entry for entry in old_files):
                                raise OrganizerError('Only generated text can be preserved during replan')
                            candidates.extend(entry['relative_path'] for entry in old_files)
                            existing = []
                            for candidate in dict.fromkeys(candidates):
                                validate_relative(candidate)
                                if not candidate.startswith(directory + '/'):
                                    raise OrganizerError('Preserved text escaped its stable archive directory')
                                try:
                                    content, parent_sig, file_sig = fs.read_bytes_checked(candidate, 1024 * 1024)
                                except FileNotFoundError:
                                    if candidate == relative and not any(entry['relative_path'] == candidate for entry in old_files):
                                        continue
                                    raise
                                existing.append(content)
                                text_checks[candidate] = (parent_sig, file_sig)
                            data = merge_text(file['role'], data, existing)
                            if type(data) is not bytes or len(data) > 1024 * 1024:
                                raise OrganizerError('Merged archive text must be bounded bytes')
                        fs.write_bytes(staged_file, data)
                        record.update({"size": len(data), "transfer": "generated"})
                    record["sha256"] = _deletion.digest_file(fs, staged_file)
                    result["files"].append(record)
                    role = file["role"]
                    if role in result:
                        current = result[role]
                        result[role] = current + [record["path"]] if isinstance(current, list) else [current, record["path"]]
                    else:
                        result[role] = record["path"]
                fs.write_json(staging_directory + "/.organizer-item.json", {"source_key": source_key, "transaction": transaction, "key": item["key"]})
                manifest["items"].append(result)
            for source in sources.values():
                source.unchanged()
            for path, signatures in text_checks.items():
                _data, parent_sig, file_sig = fs.read_bytes_checked(path, 1024 * 1024)
                if (parent_sig, file_sig) != signatures:
                    raise OrganizerError('Archive text changed during replan; retry')
            # ALL files and ALL items exist and have been fsynced before the
            # first public rename. A durable journal supports crash recovery.
            moves = []
            old_directories = {item["relative_directory"] for item in previous["items"]} if previous else set()
            for number, directory in enumerate(directories):
                moves.append({"target": directory, "new": stage + "/new/" + str(number), "old": stage + "/old/" + str(len(moves)), "had_old": directory in old_directories})
            for directory in sorted(old_directories - set(directories)):
                moves.append({"target": directory, "new": None, "old": stage + "/old/" + str(len(moves)), "had_old": True})
            journal = {"transaction": transaction, "source_key": source_key, "moves": moves}
            fs.write_json(journal_path, journal)
            journal_written = True
            for move in moves:
                if move["had_old"]:
                    self._assert_owned(fs, move["target"], source_key)
                    fs.rename(move["target"], move["old"])
                if move["new"]:
                    fs.rename(move["new"], move["target"])
            index["archives"][source_key] = manifest
            fs.write_json(INDEX, index)
            self._recover(fs, index)
            return _public(manifest)
        except BaseException:
            if journal_written:
                # Reload committed state: errors before index commit roll back;
                # errors after commit retain the complete new post.
                committed_index = fs.read_json(INDEX, {"schema": 1, "archives": {}})
                self._recover(fs, committed_index)
            elif fs.exists(stage):
                fs.remove_tree(stage)
            raise

    def _recover(self, fs, index):
        _deletion.recover(fs, index)
        _sidecars.recover(fs, index, assert_owned=self._assert_owned,
                          source_key_for=_source_key)
        for name in fs.list_names(".organizer/transactions"):
            if not re.fullmatch(r"[0-9a-f]{32}\.json", name):
                raise OrganizerError("Unexpected archive transaction file")
            transaction = name[:-5]
            stage = ".organizer/staging/" + transaction
            journal_path = ".organizer/transactions/" + name
            journal = fs.read_json(journal_path)
            if not isinstance(journal, dict) or journal.get("transaction") != transaction or not re.fullmatch(r"[0-9a-f]{64}", str(journal.get("source_key"))) or not isinstance(journal.get("moves"), list):
                raise OrganizerError("Invalid archive recovery journal")
            source_key = journal["source_key"]
            committed = index["archives"].get(source_key, {}).get("_txn") == transaction
            for number, move in reversed(list(enumerate(journal["moves"]))):
                target = validate_relative(move["target"])
                if move.get("old") != stage + "/old/" + str(number) or (move.get("new") is not None and not re.fullmatch(re.escape(stage) + r"/new/[0-9]+", move["new"])) or type(move.get("had_old")) is not bool:
                    raise OrganizerError("Invalid recovery move")
                if not committed:
                    if fs.exists(move["old"]):
                        self._assert_owned(fs, move["old"], source_key, internal=True)
                        if fs.exists(target):
                            self._assert_owned(fs, target, source_key, transaction)
                            fs.remove_tree(target)
                        fs.rename(move["old"], target)
                    elif not move["had_old"] and fs.exists(target):
                        self._assert_owned(fs, target, source_key, transaction)
                        fs.remove_tree(target)
                    fs.prune_parents(target)
            if fs.exists(stage):
                fs.remove_tree(stage)
            fs.unlink(journal_path)
        # A kill during staging (before journal creation) leaves no public
        # changes. Such abandoned private staging trees can be removed safely.
        for name in fs.list_names(".organizer/staging"):
            if re.fullmatch(r"[0-9a-f]{32}", name):
                fs.remove_tree(".organizer/staging/" + name)
            else:
                raise OrganizerError("Unexpected archive staging entry")
