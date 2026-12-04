"""Transactional updates for engine-owned generated text files."""
import copy
import hashlib
import json
import os
import re
import uuid

from . import _deletion
from ._filesystem import SecureFS, validate_relative
from .errors import OrganizerError

JOURNALS = ".organizer/sidecar-updates"
INDEX = ".organizer/index.json"
MAX_TEXT_BYTES = 1024 * 1024
MAX_ROLE_FILES = 512
_ROLE = re.compile(r"[a-z][a-z0-9_]{0,31}\Z")
_PLUGIN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_HEX_32 = re.compile(r"[0-9a-f]{32}\Z")
_HEX_64 = re.compile(r"[0-9a-f]{64}\Z")
_RESERVED_ROLES = frozenset((
    "key", "title", "author", "plot", "directory", "files", "metadata",
    "video_id", "poster_id", "relative_directory",
))
_MEDIA_ROLES = frozenset(("video", "audio", "photo", "image", "poster", "media", "thumbnail", "subtitle"))
_JOURNAL_FIELDS = frozenset((
    "schema", "transaction", "source_key", "plugin_id", "plugin_version",
    "publication", "item_key", "directory", "directory_identity", "role", "files",
))
_FILE_FIELDS = frozenset((
    "relative_path", "old_size", "old_sha256", "new_size", "new_sha256",
))
_JOURNAL_FIELDS_V2 = _JOURNAL_FIELDS | {"old_sidecar_txn"}
_FILE_FIELDS_V2 = _FILE_FIELDS | {"index_old_size", "index_old_sha256"}


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _role(value):
    if (not isinstance(value, str) or not _ROLE.fullmatch(value) or
            value in _RESERVED_ROLES or value in _MEDIA_ROLES):
        raise OrganizerError("Invalid or non-text archive role")
    return value


def _manifest_item(fs, index, source_key, plugin_id, plugin_version,
                   publication, item_key, directory, source_key_for):
    if (not isinstance(index, dict) or type(index.get("schema")) is not int or
            index.get("schema") != 1 or not isinstance(index.get("archives"), dict)):
        raise OrganizerError("Invalid archive index during sidecar recovery")
    manifest = index["archives"].get(source_key)
    if not isinstance(manifest, dict):
        raise OrganizerError("Sidecar journal source no longer exists")
    if (manifest.get("plugin_id") != plugin_id or
            type(manifest.get("plugin_version")) is not int or
            manifest.get("plugin_version") != plugin_version or
            manifest.get("_txn") != publication or
            not _HEX_32.fullmatch(str(manifest.get("_txn")))):
        raise OrganizerError("Sidecar journal publication identity changed")
    if source_key_for(manifest.get("plugin_id"), manifest.get("source")) != source_key:
        raise OrganizerError("Sidecar journal source identity changed")
    matches = [item for item in manifest.get("items", [])
               if isinstance(item, dict) and item.get("key") == item_key]
    if len(matches) != 1:
        raise OrganizerError("Sidecar journal item identity is ambiguous or missing")
    item = matches[0]
    actual_directory = validate_relative(item.get("relative_directory"))
    if (actual_directory != directory or
            item.get("directory") != os.path.join(fs.root, actual_directory)):
        raise OrganizerError("Sidecar journal directory identity changed")
    return manifest, item


def _assert_marker(fs, item, source_key, publication, assert_owned):
    marker = assert_owned(fs, item["relative_directory"], source_key, publication)
    if marker.get("key") != item.get("key"):
        raise OrganizerError("Archive item owner marker key mismatch")
    directory_signature = fs.directory_signature(item["relative_directory"])
    marker_bytes, marker_parent, _ = fs.read_bytes_checked(
        item["relative_directory"] + "/.organizer-item.json", 16 * 1024 * 1024)
    if marker_parent != directory_signature:
        raise OrganizerError("Archive item directory changed during owner marker validation")
    try:
        reread_marker = json.loads(marker_bytes.decode("utf-8"))
    except (UnicodeError, ValueError) as error:
        raise OrganizerError("Invalid archive item owner marker") from error
    if reread_marker != marker:
        raise OrganizerError("Archive item owner marker changed during validation")
    return directory_signature


def _role_records(fs, item, role):
    directory = validate_relative(item.get("relative_directory"))
    files = item.get("files")
    if not isinstance(files, list):
        raise OrganizerError("Committed archive item has no file list")
    selected = []
    seen = set()
    for record in files:
        if not isinstance(record, dict):
            raise OrganizerError("Invalid committed archive file record")
        if record.get("role") != role:
            continue
        if record.get("transfer") != "generated" or "media_id" in record:
            raise OrganizerError("Archive role is not a generated text sidecar")
        relative = validate_relative(record.get("relative_path"))
        if not relative.startswith(directory + "/"):
            raise OrganizerError("Generated sidecar is outside its committed item directory")
        if record.get("path") != os.path.join(fs.root, relative):
            raise OrganizerError("Generated sidecar absolute path disagrees with the committed index")
        size = record.get("size")
        digest = record.get("sha256")
        if type(size) is not int or not 0 <= size <= MAX_TEXT_BYTES:
            raise OrganizerError("Generated text sidecar is missing a valid bounded size")
        if not isinstance(digest, str) or not _HEX_64.fullmatch(digest):
            raise OrganizerError("Generated text sidecar is missing a valid committed digest")
        if relative in seen:
            raise OrganizerError("Duplicate committed sidecar path")
        seen.add(relative)
        selected.append(record)
    if not selected:
        raise OrganizerError("No committed generated files exist for the requested role")
    if len(selected) > MAX_ROLE_FILES:
        raise OrganizerError("Too many generated text files for one archive role")
    return selected


def _validate_reference(reference, item_index, source_key_for):
    if (not isinstance(reference, dict) or
            not isinstance(reference.get("items"), list) or
            type(item_index) is not int or
            not 0 <= item_index < len(reference["items"])):
        raise OrganizerError("Invalid archive item reference")
    plugin_id = reference.get("plugin_id")
    plugin_version = reference.get("plugin_version")
    source = reference.get("source")
    if not isinstance(plugin_id, str) or not _PLUGIN_ID.fullmatch(plugin_id):
        raise OrganizerError("Invalid archive plugin identity")
    if type(plugin_version) is not int or plugin_version < 1:
        raise OrganizerError("Invalid archive plugin version")
    if not isinstance(source, dict):
        raise OrganizerError("Invalid archive source identity")
    source_key = source_key_for(plugin_id, source)
    if not isinstance(source_key, str) or not _HEX_64.fullmatch(source_key):
        raise OrganizerError("Invalid archive source key")
    item = reference["items"][item_index]
    if not isinstance(item, dict):
        raise OrganizerError("Invalid archive item reference")
    item_key = item.get("key")
    if not isinstance(item_key, str) or not item_key or len(item_key.encode("utf-8")) > 512:
        raise OrganizerError("Invalid stable archive item key")
    return source_key, plugin_id, plugin_version, item_key, item


def _stage_bytes(fs, path, expected_size, expected_digest):
    data = fs.read_bytes(path, MAX_TEXT_BYTES)
    if len(data) != expected_size or _digest(data) != expected_digest:
        raise OrganizerError("Sidecar recovery stage content failed verification")
    try:
        data.decode("utf-8")
    except UnicodeError as error:
        raise OrganizerError("Sidecar recovery stage is not UTF-8 text") from error
    return data


def _sync_target(fs, record, stage_path, expected_size, expected_digest,
                 alternate_size, alternate_digest):
    relative = record["relative_path"]
    current, parent_signature, file_signature = fs.read_bytes_checked(relative, MAX_TEXT_BYTES)
    current_size = len(current)
    current_digest = _digest(current)
    if current_size == expected_size and current_digest == expected_digest:
        return
    if current_size != alternate_size or current_digest != alternate_digest:
        raise OrganizerError("Managed sidecar changed outside the recoverable transaction")
    desired = _stage_bytes(fs, stage_path, expected_size, expected_digest)
    temporary_directory = stage_path.rsplit("/", 2)[0] + "/writes"
    fs.mkdir(temporary_directory)
    fs.replace_bytes_checked(
        relative, desired,
        expected_parent_signature=parent_signature,
        expected_file_signature=file_signature,
        temporary_directory=temporary_directory,
    )
    check, checked_parent, _ = fs.read_bytes_checked(relative, MAX_TEXT_BYTES)
    if check != desired or checked_parent != parent_signature:
        raise OrganizerError("Managed sidecar atomic replacement failed exact readback")


def recover(fs, index, *, assert_owned, source_key_for):
    """Complete or roll back durable sidecar transactions under archive.lock."""
    fs.mkdir(JOURNALS)
    _deletion._discard_unpublished_writes(fs, JOURNALS)
    for name in fs.list_names(JOURNALS):
        if not re.fullmatch(r"[0-9a-f]{32}\.json", name):
            raise OrganizerError("Unexpected sidecar update journal")
        transaction = name[:-5]
        journal_path = JOURNALS + "/" + name
        journal = fs.read_json(journal_path)
        schema = journal.get("schema") if isinstance(journal, dict) else None
        journal_fields = _JOURNAL_FIELDS_V2 if schema == 2 else _JOURNAL_FIELDS
        file_fields = _FILE_FIELDS_V2 if schema == 2 else _FILE_FIELDS
        if (not isinstance(journal, dict) or set(journal) != journal_fields or
                type(schema) is not int or schema not in (1, 2) or journal.get("transaction") != transaction or
                not isinstance(journal.get("source_key"), str) or
                not _HEX_64.fullmatch(journal["source_key"]) or
                not isinstance(journal.get("plugin_id"), str) or
                not _PLUGIN_ID.fullmatch(journal["plugin_id"]) or
                type(journal.get("plugin_version")) is not int or journal["plugin_version"] < 1 or
                not isinstance(journal.get("publication"), str) or
                not _HEX_32.fullmatch(journal["publication"]) or
                not isinstance(journal.get("item_key"), str) or not journal["item_key"] or
                len(journal["item_key"].encode("utf-8")) > 512 or
                not isinstance(journal.get("directory"), str) or
                not isinstance(journal.get("directory_identity"), list) or
                len(journal["directory_identity"]) != 2 or
                any(type(value) is not int or value < 0 for value in journal["directory_identity"]) or
                not isinstance(journal.get("role"), str) or
                not isinstance(journal.get("files"), list)):
            raise OrganizerError("Invalid sidecar update journal")
        old_sidecar_txn = journal.get("old_sidecar_txn")
        if schema == 2 and old_sidecar_txn is not None and (
                not isinstance(old_sidecar_txn, str) or not _HEX_32.fullmatch(old_sidecar_txn) or
                old_sidecar_txn == transaction):
            raise OrganizerError("Invalid prior sidecar transaction marker")
        role = _role(journal["role"])
        directory = validate_relative(journal["directory"])
        files = journal["files"]
        if not 1 <= len(files) <= MAX_ROLE_FILES:
            raise OrganizerError("Invalid sidecar journal file count")
        manifest, item = _manifest_item(
            fs, index, journal["source_key"], journal["plugin_id"],
            journal["plugin_version"], journal["publication"],
            journal["item_key"], directory, source_key_for,
        )
        directory_signature = _assert_marker(
            fs, item, journal["source_key"], journal["publication"], assert_owned)
        if list(directory_signature[-1]) != journal["directory_identity"]:
            raise OrganizerError("Sidecar journal item directory was replaced")
        current_records = _role_records(fs, item, role)
        if len(current_records) != len(files):
            raise OrganizerError("Sidecar journal scope no longer matches committed index")

        all_old = True
        all_new = True
        validated_files = []
        for slot, (record, entry) in enumerate(zip(current_records, files)):
            if not isinstance(entry, dict) or set(entry) != file_fields:
                raise OrganizerError("Invalid sidecar journal file entry")
            if record["relative_path"] != entry.get("relative_path"):
                raise OrganizerError("Sidecar journal path no longer matches committed index")
            for size_name in (("old_size", "new_size", "index_old_size") if schema == 2 else ("old_size", "new_size")):
                if type(entry.get(size_name)) is not int or not 0 <= entry[size_name] <= MAX_TEXT_BYTES:
                    raise OrganizerError("Invalid sidecar journal size")
            for digest_name in (("old_sha256", "new_sha256", "index_old_sha256") if schema == 2 else ("old_sha256", "new_sha256")):
                if not isinstance(entry.get(digest_name), str) or not _HEX_64.fullmatch(entry[digest_name]):
                    raise OrganizerError("Invalid sidecar journal digest")
            old_index = ((entry["index_old_size"], entry["index_old_sha256"]) if schema == 2 else
                         (entry["old_size"], entry["old_sha256"]))
            if (record.get("size"), record.get("sha256")) != old_index:
                all_old = False
            if (record.get("size"), record.get("sha256")) != (entry["new_size"], entry["new_sha256"]):
                all_new = False
            validated_files.append((slot, record, entry))
        if not all_old and not all_new:
            raise OrganizerError("Committed index is neither the old nor new sidecar transaction state")
        commit_new = all_new and not all_old
        if schema == 2:
            # Stale index digests and actual old bytes are different evidence.
            # An independent marker disambiguates a transform returning exactly
            # to the old indexed digest, without changing publication identity.
            current_sidecar_txn = manifest.get("_sidecar_txn")
            if current_sidecar_txn == transaction and all_new:
                commit_new = True
            elif current_sidecar_txn == old_sidecar_txn and all_old:
                commit_new = False
            else:
                raise OrganizerError("Sidecar transaction marker conflicts with committed index")

        stage = ".organizer/staging/" + transaction
        for slot, record, entry in validated_files:
            if commit_new:
                desired = (entry["new_size"], entry["new_sha256"])
                alternate = (entry["old_size"], entry["old_sha256"])
                stage_path = stage + "/new/" + str(slot)
            else:
                desired = (entry["old_size"], entry["old_sha256"])
                alternate = (entry["new_size"], entry["new_sha256"])
                stage_path = stage + "/old/" + str(slot)
            _sync_target(fs, record, stage_path, desired[0], desired[1], alternate[0], alternate[1])

        # Targets now reflect the index commit state. Repeated recovery can
        # verify public bytes even if a crash interrupts staging cleanup.
        if fs.exists(stage):
            fs.remove_tree(stage)
        fs.unlink(journal_path)


def update(fs, index, reference, item_index, role, transform, *,
           assert_owned, source_key_for, recover_callback, allow_modified=False):
    """Update every committed generated file for one item/role.

    The caller must hold ``.organizer/archive.lock``. Only committed index paths
    are considered; the caller's item contributes identity fields, never paths.
    """
    role = _role(role)
    if type(allow_modified) is not bool:
        raise OrganizerError("allow_modified must be a trusted boolean option")
    if not callable(transform):
        raise OrganizerError("transform must be callable")
    source_key, plugin_id, plugin_version, item_key, reference_item = _validate_reference(
        reference, item_index, source_key_for)
    try:
        manifest, item = _deletion._select(fs, index, source_key, reference, reference_item)
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise OrganizerError("Invalid committed archive item reference") from error
    if manifest is None or item is None:
        raise OrganizerError("Committed archive item no longer exists")
    if (manifest.get("plugin_id") != plugin_id or
            type(manifest.get("plugin_version")) is not int or
            manifest.get("plugin_version") != plugin_version or
            item.get("key") != item_key):
        raise OrganizerError("Committed archive identity changed")
    publication = manifest.get("_txn")
    if not isinstance(publication, str) or not _HEX_32.fullmatch(publication):
        raise OrganizerError("Invalid archive publication transaction")
    old_sidecar_txn = manifest.get("_sidecar_txn")
    if allow_modified and old_sidecar_txn is not None and (
            not isinstance(old_sidecar_txn, str) or not _HEX_32.fullmatch(old_sidecar_txn)):
        raise OrganizerError("Invalid prior sidecar transaction marker")
    directory = validate_relative(item.get("relative_directory"))
    if item.get("directory") != os.path.join(fs.root, directory):
        raise OrganizerError("Committed archive directory mismatch")
    directory_signature = _assert_marker(fs, item, source_key, publication, assert_owned)
    records = _role_records(fs, item, role)

    transaction = uuid.uuid4().hex
    stage = ".organizer/staging/" + transaction
    journal_path = JOURNALS + "/" + transaction + ".json"
    staged_records = []
    journal_attempted = False
    stage_created = False
    try:
        stage_created = True
        fs.mkdir(stage + "/old")
        fs.mkdir(stage + "/new")
        fs.mkdir(stage + "/writes")
        for slot, record in enumerate(records):
            relative = record["relative_path"]
            original, parent_signature, file_signature = fs.read_bytes_checked(relative, MAX_TEXT_BYTES)
            if parent_signature[:len(directory_signature)] != directory_signature:
                raise OrganizerError("Managed sidecar parent is not the owned item directory")
            if not allow_modified and (len(original) != record["size"] or _digest(original) != record["sha256"]):
                raise OrganizerError("Managed sidecar differs from its committed size or digest")
            try:
                original.decode("utf-8")
            except UnicodeError as error:
                raise OrganizerError("Managed generated file is not UTF-8 text") from error
            changed = transform(original)
            if type(changed) is not bytes or len(changed) > MAX_TEXT_BYTES:
                raise OrganizerError("transform must return bounded UTF-8 bytes")
            try:
                changed.decode("utf-8")
            except UnicodeError as error:
                raise OrganizerError("transform must return bounded UTF-8 bytes") from error
            old_digest = _digest(original)
            new_digest = _digest(changed)
            fs.write_bytes(stage + "/old/" + str(slot), original)
            fs.write_bytes(stage + "/new/" + str(slot), changed)
            staged_records.append({
                "relative_path": relative,
                "old_size": len(original), "old_sha256": old_digest,
                "new_size": len(changed), "new_sha256": new_digest,
                "index_old_size": record["size"], "index_old_sha256": record["sha256"],
                "parent_signature": parent_signature,
                "file_signature": file_signature,
            })

        changed_any = any(
            (entry["old_size"], entry["old_sha256"]) != (entry["new_size"], entry["new_sha256"]) or
            (entry["index_old_size"], entry["index_old_sha256"]) != (entry["new_size"], entry["new_sha256"])
            for entry in staged_records)
        if not changed_any:
            fs.remove_tree(stage)
            return {
                "updated": False,
                "no_op": True,
                "files": [{"relative_path": entry["relative_path"],
                           "size": entry["old_size"], "sha256": entry["old_sha256"]}
                          for entry in staged_records],
            }

        journal = {
            "schema": 2 if allow_modified else 1,
            "transaction": transaction,
            "source_key": source_key,
            "plugin_id": plugin_id,
            "plugin_version": plugin_version,
            "publication": publication,
            "item_key": item_key,
            "directory": directory,
            "directory_identity": list(directory_signature[-1]),
            "role": role,
            "files": [{key: entry[key] for key in (_FILE_FIELDS_V2 if allow_modified else _FILE_FIELDS)}
                      for entry in staged_records],
        }
        if allow_modified:
            journal["old_sidecar_txn"] = old_sidecar_txn
        fs.mkdir(JOURNALS)
        journal_attempted = True
        fs.write_json(journal_path, journal)

        updated_files = []
        for slot, entry in enumerate(staged_records):
            changed = _stage_bytes(
                fs, stage + "/new/" + str(slot), entry["new_size"], entry["new_sha256"])
            fs.replace_bytes_checked(
                entry["relative_path"], changed,
                expected_parent_signature=entry["parent_signature"],
                expected_file_signature=entry["file_signature"],
                temporary_directory=stage + "/writes",
            )
            readback, parent_signature, _ = fs.read_bytes_checked(
                entry["relative_path"], MAX_TEXT_BYTES)
            if (readback != changed or
                    parent_signature != entry["parent_signature"] or
                    len(readback) != entry["new_size"] or
                    _digest(readback) != entry["new_sha256"]):
                raise OrganizerError("Managed sidecar replacement failed exact readback")
            updated_files.append({"relative_path": entry["relative_path"],
                                  "size": entry["new_size"],
                                  "sha256": entry["new_sha256"]})

        current_index = fs.read_json(INDEX)
        if current_index != index:
            raise OrganizerError("Archive index changed during sidecar update")
        current_directory_signature = _assert_marker(
            fs, item, source_key, publication, assert_owned)
        if current_directory_signature != directory_signature:
            raise OrganizerError("Archive item directory changed during sidecar update")
        updated_index = copy.deepcopy(index)
        updated_manifest = updated_index["archives"][source_key]
        if allow_modified:
            updated_manifest["_sidecar_txn"] = transaction
        updated_items = [candidate for candidate in updated_manifest["items"]
                         if candidate.get("key") == item_key]
        if len(updated_items) != 1:
            raise OrganizerError("Committed archive item changed during sidecar update")
        path_to_new = {entry["relative_path"]: entry for entry in staged_records}
        committed_paths = []
        for record in updated_items[0]["files"]:
            if record.get("role") == role:
                replacement = path_to_new.get(record.get("relative_path"))
                if replacement is None:
                    raise OrganizerError("Committed sidecar set changed during update")
                record["size"] = replacement["new_size"]
                record["sha256"] = replacement["new_sha256"]
                committed_paths.append(record["relative_path"])
        if committed_paths != [entry["relative_path"] for entry in staged_records]:
            raise OrganizerError("Committed sidecar ordering or scope changed during update")

        fs.write_json(INDEX, updated_index)
        committed_index = fs.read_json(INDEX)
        if committed_index != updated_index:
            raise OrganizerError("Archive index failed exact sidecar metadata readback")
        recover_callback(fs, committed_index)
        return {"updated": True, "files": updated_files}
    except BaseException:
        if journal_attempted:
            # Re-read the atomic index commit point: roll back when old and
            # finish forward when new, including post-replace fsync failures.
            committed_index = fs.read_json(INDEX)
            recover_callback(fs, committed_index)
        elif stage_created and fs.exists(stage):
            fs.remove_tree(stage)
        raise
