"""Managed text-sidecar updates: synthetic rules, real archives, no network."""
import copy
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from organizer import OrganizerEngine, OrganizerError
from organizer.packages import PackageCatalog


SYNTHETIC_RULE = '''
def parse(message, options):
    return {"metadata": {"title": "synthetic", "author": "", "plot": ""}}

def plan(message, parsed, options):
    return {"items": [
        {"key": "stable-a", "directory": "synthetic/a", "files": [
            {"path": "one.nfo", "role": "nfo", "text": "<nfo><rating>old</rating></nfo>"},
            {"path": "two.nfo", "role": "nfo", "text": "<nfo><rating>old</rating></nfo>"},
            {"path": "a.mkv", "role": "video", "media_id": "media-a"},
            {"path": "note.txt", "role": "note", "text": "keep note"}
        ]},
        {"key": "stable-b", "directory": "synthetic/b", "files": [
            {"path": "b.nfo", "role": "nfo", "text": "<nfo><rating>old</rating></nfo>"},
            {"path": "b.mkv", "role": "video", "media_id": "media-b"}
        ]}
    ]}
'''


class ArchiveTextUpdateCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="organizer-sidecar-update-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.packages = self.root / "empty-package-catalog"
        self.packages.mkdir()
        self.state = self.root / "state"
        self.engine = self.new_engine()
        self.engine.plugins.create("synthetic-sidecars", "Synthetic", "synthetic.py", SYNTHETIC_RULE)
        self.sources = {}
        self.source_inodes = {}
        for media_id, name, payload in (
            ("media-a", "source-a.mkv", b"source media A"),
            ("media-b", "source-b.mkv", b"source media B"),
        ):
            path = self.root / name
            path.write_bytes(payload)
            self.sources[media_id] = (path, payload)
            self.source_inodes[media_id] = path.stat().st_ino
        self.message = {
            "chat_id": 77, "message_id": 12, "caption": "synthetic archive",
            "media": [
                {"id": "media-a", "type": "video", "file_name": "a.mkv", "size": len(self.sources["media-a"][1])},
                {"id": "media-b", "type": "video", "file_name": "b.mkv", "size": len(self.sources["media-b"][1])},
            ],
        }
        self.paths = {key: str(value[0]) for key, value in self.sources.items()}
        self.output = self.root / "output"
        self.reference = self.engine.organize("synthetic-sidecars", self.message, self.paths, self.output)

    def new_engine(self):
        # An empty catalog prevents tests from reading/depending on private defaults.
        return OrganizerEngine(self.state, packages=PackageCatalog(root=self.packages))

    @staticmethod
    def transform(data):
        return data.replace(b"<rating>old</rating>", b"<rating>7.0</rating>")

    def index(self, output=None):
        return json.loads(((output or self.output) / ".organizer/index.json").read_text(encoding="utf-8"))

    def manifest(self, output=None):
        return next(iter(self.index(output)["archives"].values()))

    def item_path(self, item_index=0, output=None):
        return (output or self.output) / self.reference["items"][item_index]["relative_directory"]

    def assert_sources_unchanged(self):
        for media_id, (path, original) in self.sources.items():
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(path.stat().st_ino, self.source_inodes[media_id])

    def test_updates_every_managed_nfo_and_preserves_archive_identity_siblings_and_sources(self):
        before = copy.deepcopy(self.manifest())
        old_tx = before["_txn"]
        sibling = copy.deepcopy(before["items"][1])
        sibling_bytes = {entry["relative_path"]: Path(self.output / entry["relative_path"]).read_bytes()
                         for entry in sibling["files"]}
        extra = self.item_path() / "unmanaged.txt"
        extra.write_bytes(b"outside the committed file list")
        unrelated = self.output / "unrelated.txt"
        unrelated.write_bytes(b"not a managed item")

        outcome = self.engine.update_archive_text(
            self.output, self.reference, 0, role="nfo", transform=self.transform)

        self.assertTrue(outcome["updated"])
        self.assertEqual(len(outcome["files"]), 2)
        self.assertEqual({entry["relative_path"] for entry in outcome["files"]},
                         {"synthetic/a/one.nfo", "synthetic/a/two.nfo"})
        for entry in outcome["files"]:
            actual = (self.output / entry["relative_path"]).read_bytes()
            self.assertEqual(actual, b"<nfo><rating>7.0</rating></nfo>")
            self.assertEqual(entry["size"], len(actual))
            self.assertEqual(entry["sha256"], hashlib.sha256(actual).hexdigest())

        after = self.manifest()
        self.assertEqual(after["_txn"], old_tx)
        expected = copy.deepcopy(before)
        nfo_paths = {entry["relative_path"] for entry in outcome["files"]}
        for item in expected["items"]:
            for file_record in item["files"]:
                if file_record["relative_path"] in nfo_paths:
                    payload = (self.output / file_record["relative_path"]).read_bytes()
                    file_record["size"] = len(payload)
                    file_record["sha256"] = hashlib.sha256(payload).hexdigest()
        self.assertEqual(after, expected)
        self.assertEqual(after["items"][1], sibling)
        self.assertEqual({path: (self.output / path).read_bytes() for path in sibling_bytes}, sibling_bytes)
        self.assertEqual(extra.read_bytes(), b"outside the committed file list")
        self.assertEqual(unrelated.read_bytes(), b"not a managed item")
        self.assert_sources_unchanged()

        # Retry is idempotent and does not change the publication transaction.
        second = self.engine.update_archive_text(
            self.output, self.reference, 0, role="nfo", transform=self.transform)
        self.assertFalse(second["updated"])
        self.assertEqual(after["_txn"], self.manifest()["_txn"])

        restarted = self.new_engine()
        status = restarted.archive_deletion_status(self.output, self.reference, 0)
        self.assertTrue(status["deletable"], status)
        result = restarted.delete_archive_item(
            self.output, self.reference, 0, status["deletion_revision"])
        self.assertTrue(result["deleted"])
        self.assertFalse(self.item_path().exists())
        self.assertTrue(self.item_path(1).is_dir())
        self.assertEqual({path: (self.output / path).read_bytes() for path in sibling_bytes}, sibling_bytes)
        self.assertFalse(extra.exists())  # the item folder was deleted as a whole
        self.assertEqual(unrelated.read_bytes(), b"not a managed item")
        self.assertEqual([item["key"] for item in self.manifest()["items"]], ["stable-b"])
        self.assertEqual(self.manifest()["_txn"], old_tx)
        self.assert_sources_unchanged()

    def test_generic_generated_text_role_is_supported_but_media_roles_are_rejected(self):
        index_before = (self.output / ".organizer/index.json").read_bytes()
        note = self.engine.update_archive_text(
            self.output, self.reference, 0, role="note",
            transform=lambda data: data + b"\nupdated")
        self.assertTrue(note["updated"])
        self.assertEqual(note["files"][0]["relative_path"], "synthetic/a/note.txt")
        self.assertEqual((self.output / "synthetic/a/note.txt").read_bytes(), b"keep note\nupdated")
        committed_index = (self.output / ".organizer/index.json").read_bytes()
        self.assertNotEqual(committed_index, index_before)
        video_before = (self.output / "synthetic/a/a.mkv").read_bytes()
        with self.assertRaises(OrganizerError):
            self.engine.update_archive_text(
                self.output, self.reference, 0, role="video", transform=lambda data: b"changed")
        self.assertEqual((self.output / "synthetic/a/a.mkv").read_bytes(), video_before)
        self.assertEqual((self.output / ".organizer/index.json").read_bytes(), committed_index)
        self.assert_sources_unchanged()

    def test_untrusted_reference_file_paths_are_ignored(self):
        outside = self.root / "must-not-be-opened.txt"
        outside.write_bytes(b"outside target")
        hostile = copy.deepcopy(self.reference)
        hostile["items"][0]["files"] = [{
            "relative_path": str(outside), "path": str(outside), "role": "nfo",
            "size": len(b"outside target"),
            "sha256": hashlib.sha256(b"outside target").hexdigest(),
        }]
        result = self.engine.update_archive_text(
            self.output, hostile, 0, role="nfo", transform=self.transform)
        self.assertEqual({entry["relative_path"] for entry in result["files"]},
                         {"synthetic/a/one.nfo", "synthetic/a/two.nfo"})
        self.assertEqual(outside.read_bytes(), b"outside target")
        self.assertEqual((self.output / "synthetic/a/one.nfo").read_bytes(),
                         b"<nfo><rating>7.0</rating></nfo>")
        self.assert_sources_unchanged()

    def test_all_nfo_transformations_are_validated_before_any_public_write(self):
        before_index = (self.output / ".organizer/index.json").read_bytes()
        first = self.output / "synthetic/a/one.nfo"
        second = self.output / "synthetic/a/two.nfo"
        before = (first.read_bytes(), second.read_bytes())
        calls = []

        def invalid_on_second(data):
            calls.append(data)
            if len(calls) == 2:
                return "not bytes"
            return b"first transformed but not committed"

        with self.assertRaises(OrganizerError):
            self.engine.update_archive_text(
                self.output, self.reference, 0, role="nfo", transform=invalid_on_second)
        self.assertEqual(len(calls), 2)
        self.assertEqual((first.read_bytes(), second.read_bytes()), before)
        self.assertEqual((self.output / ".organizer/index.json").read_bytes(), before_index)
        self.assertEqual(list((self.output / ".organizer/sidecar-updates").iterdir()), [])
        self.assert_sources_unchanged()

    def test_missing_symlink_tampered_and_oversized_sidecars_fail_closed(self):
        index_before = (self.output / ".organizer/index.json").read_bytes()
        first = self.output / "synthetic/a/one.nfo"
        second = self.output / "synthetic/a/two.nfo"
        external = self.root / "external.txt"
        external.write_bytes(b"external must survive")

        saved = first.read_bytes()
        first.unlink()
        first.symlink_to(external)
        with self.assertRaises(OrganizerError):
            self.engine.update_archive_text(self.output, self.reference, 0, role="nfo", transform=self.transform)
        self.assertEqual(external.read_bytes(), b"external must survive")
        self.assertEqual(second.read_bytes(), b"<nfo><rating>old</rating></nfo>")
        self.assertEqual((self.output / ".organizer/index.json").read_bytes(), index_before)
        first.unlink()
        first.write_bytes(saved)

        second.write_bytes(b"external tampering")
        with self.assertRaises(OrganizerError):
            self.engine.update_archive_text(self.output, self.reference, 0, role="nfo", transform=self.transform)
        self.assertEqual(first.read_bytes(), saved)
        self.assertEqual(second.read_bytes(), b"external tampering")
        self.assertEqual((self.output / ".organizer/index.json").read_bytes(), index_before)
        self.assert_sources_unchanged()

    def test_missing_target_is_not_recreated_and_invalid_roles_are_rejected(self):
        first = self.output / "synthetic/a/one.nfo"
        second = self.output / "synthetic/a/two.nfo"
        index_before = (self.output / ".organizer/index.json").read_bytes()
        first.unlink()
        with self.assertRaises(OrganizerError):
            self.engine.update_archive_text(self.output, self.reference, 0, role="nfo", transform=self.transform)
        self.assertFalse(first.exists())
        self.assertEqual(second.read_bytes(), b"<nfo><rating>old</rating></nfo>")
        self.assertEqual((self.output / ".organizer/index.json").read_bytes(), index_before)
        for role in ("", "../nfo", "bad-role", "directory", "metadata"):
            with self.subTest(role=role), self.assertRaises(OrganizerError):
                self.engine.update_archive_text(self.output, self.reference, 0, role=role, transform=self.transform)
        self.assert_sources_unchanged()

    def test_oversized_and_nonregular_sidecars_fail_without_public_changes(self):
        first = self.output / "synthetic/a/one.nfo"
        second = self.output / "synthetic/a/two.nfo"
        index_before = (self.output / ".organizer/index.json").read_bytes()
        original_first = first.read_bytes()
        second.write_bytes(b"x" * (1024 * 1024 + 1))
        with self.assertRaises(OrganizerError):
            self.engine.update_archive_text(
                self.output, self.reference, 0, role="nfo", transform=self.transform)
        self.assertEqual(first.read_bytes(), original_first)
        self.assertEqual(second.stat().st_size, 1024 * 1024 + 1)
        self.assertEqual((self.output / ".organizer/index.json").read_bytes(), index_before)
        self.assertEqual(list((self.output / ".organizer/staging").iterdir()), [])

        second.unlink()
        os.mkfifo(second, 0o600)
        with self.assertRaises(OrganizerError):
            self.engine.update_archive_text(
                self.output, self.reference, 0, role="nfo", transform=self.transform)
        self.assertTrue(second.is_fifo())
        self.assertEqual(first.read_bytes(), original_first)
        self.assertEqual((self.output / ".organizer/index.json").read_bytes(), index_before)
        self.assert_sources_unchanged()

    def test_replaced_parent_symlink_is_rejected_without_following_it(self):
        item_dir = self.output / "synthetic/a"
        held = self.output / "synthetic/a-held"
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "one.nfo").write_bytes(b"must not be touched")
        item_dir.rename(held)
        item_dir.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OrganizerError):
            self.engine.update_archive_text(self.output, self.reference, 0, role="nfo", transform=self.transform)
        self.assertEqual((outside / "one.nfo").read_bytes(), b"must not be touched")
        self.assertTrue(item_dir.is_symlink())
        self.assertEqual((self.output / ".organizer/index.json").read_text(encoding="utf-8").count('"stable-a"'), 1)
        self.assert_sources_unchanged()

    def test_parent_replacement_between_validation_and_atomic_write_is_rejected(self):
        from organizer._filesystem import SecureFS

        item_dir = self.output / "synthetic/a"
        held = self.output / "synthetic/a-held"
        outside = self.root / "outside-during-write"
        outside.mkdir()
        (outside / "one.nfo").write_bytes(b"external")
        original = SecureFS.replace_bytes_checked

        def swap_parent_then_replace(fs, relative, data, **kwargs):
            item_dir.rename(held)
            item_dir.symlink_to(outside, target_is_directory=True)
            try:
                return original(fs, relative, data, **kwargs)
            finally:
                item_dir.unlink()
                held.rename(item_dir)

        index_before = (self.output / ".organizer/index.json").read_bytes()
        with mock.patch.object(SecureFS, "replace_bytes_checked", swap_parent_then_replace):
            with self.assertRaises(OrganizerError):
                self.engine.update_archive_text(
                    self.output, self.reference, 0, role="nfo", transform=self.transform)
        self.assertEqual((outside / "one.nfo").read_bytes(), b"external")
        self.assertEqual((item_dir / "one.nfo").read_bytes(), b"<nfo><rating>old</rating></nfo>")
        self.assertEqual((item_dir / "two.nfo").read_bytes(), b"<nfo><rating>old</rating></nfo>")
        self.assertEqual((self.output / ".organizer/index.json").read_bytes(), index_before)
        self.assertEqual(list((self.output / ".organizer/sidecar-updates").iterdir()), [])
        self.assert_sources_unchanged()

    def test_source_plugin_version_key_directory_marker_and_publication_are_bound(self):
        index_path = self.output / ".organizer/index.json"
        marker_path = self.item_path() / ".organizer-item.json"
        index_before = index_path.read_bytes()
        marker_before = marker_path.read_bytes()
        nfo_before = [(self.item_path() / name).read_bytes() for name in ("one.nfo", "two.nfo")]

        def changed_plugin(value):
            value["plugin_id"] = "another-rule"

        def changed_version(value):
            value["plugin_version"] += 1

        def changed_source(value):
            value["source"]["chat_id"] += 1

        def changed_key(value):
            value["items"][0]["key"] = "not-stable-a"

        def changed_directory(value):
            value["items"][0]["relative_directory"] = "synthetic/elsewhere"
            value["items"][0]["directory"] = str(self.output / "synthetic/elsewhere")

        for label, change in (("plugin", changed_plugin), ("version", changed_version),
                              ("source", changed_source), ("key", changed_key),
                              ("directory", changed_directory)):
            with self.subTest(identity=label):
                hostile = copy.deepcopy(self.reference)
                change(hostile)
                with self.assertRaises(OrganizerError):
                    self.engine.update_archive_text(
                        self.output, hostile, 0, role="nfo", transform=self.transform)
                self.assertEqual(index_path.read_bytes(), index_before)
                self.assertEqual([(self.item_path() / name).read_bytes() for name in ("one.nfo", "two.nfo")],
                                 nfo_before)

        original_marker = json.loads(marker_before)
        for field, bad in (("source_key", "f" * 64), ("transaction", "e" * 32), ("key", "other-key")):
            with self.subTest(marker_field=field):
                modified = dict(original_marker)
                modified[field] = bad
                marker_path.write_text(json.dumps(modified), encoding="utf-8")
                with self.assertRaises(OrganizerError):
                    self.engine.update_archive_text(
                        self.output, self.reference, 0, role="nfo", transform=self.transform)
                marker_path.write_bytes(marker_before)
                self.assertEqual(index_path.read_bytes(), index_before)
                self.assertEqual([(self.item_path() / name).read_bytes() for name in ("one.nfo", "two.nfo")],
                                 nfo_before)

        changed_index = json.loads(index_before)
        next(iter(changed_index["archives"].values()))["_txn"] = "d" * 32
        index_path.write_text(json.dumps(changed_index), encoding="utf-8")
        with self.assertRaises(OrganizerError):
            self.engine.update_archive_text(
                self.output, self.reference, 0, role="nfo", transform=self.transform)
        index_path.write_bytes(index_before)
        self.assertEqual(marker_path.read_bytes(), marker_before)
        self.assertEqual([(self.item_path() / name).read_bytes() for name in ("one.nfo", "two.nfo")],
                         nfo_before)
        self.assertEqual(list((self.output / ".organizer/sidecar-updates").iterdir()), [])
        self.assert_sources_unchanged()

    def test_recovery_refuses_a_replaced_item_directory_and_recovers_original_inode(self):
        output = self.root / "crash-before-directory-replacement"
        reference = self.engine.organize("synthetic-sidecars", self.message, self.paths, output)
        script = r'''import json, os, sys
from organizer import OrganizerEngine
from organizer._filesystem import SecureFS
from organizer.packages import PackageCatalog
state, output, packages, reference = json.loads(sys.argv[1])
replace = SecureFS.replace_bytes_checked
def crash_replace(fs, path, data, *args, **kwargs):
    result = replace(fs, path, data, *args, **kwargs)
    if path == "synthetic/a/one.nfo":
        os._exit(79)
    return result
SecureFS.replace_bytes_checked = crash_replace
engine = OrganizerEngine(state, packages=PackageCatalog(root=packages))
def transform(data):
    return data.replace(b"<rating>old</rating>", b"<rating>7.0</rating>")
engine.update_archive_text(output, reference, 0, role="nfo", transform=transform)
'''
        child = subprocess.run(
            [sys.executable, "-c", script,
             json.dumps([str(self.state), str(output), str(self.packages), reference])],
            capture_output=True, timeout=15)
        self.assertEqual(child.returncode, 79, child.stderr.decode("utf-8", "replace"))

        item_dir = output / "synthetic/a"
        held = output / "synthetic/a-held"
        item_dir.rename(held)
        shutil.copytree(held, item_dir)
        restarted = self.new_engine()
        status = restarted.archive_deletion_status(output, reference, 0)
        self.assertFalse(status["deletable"], status)
        reason = status.get("deletion_reason")
        self.assertIsInstance(reason, str)
        self.assertIn("directory was replaced", str(reason))
        self.assertEqual((item_dir / "one.nfo").read_bytes(), b"<nfo><rating>7.0</rating></nfo>")
        self.assertEqual((item_dir / "two.nfo").read_bytes(), b"<nfo><rating>old</rating></nfo>")
        self.assertEqual(len(list((output / ".organizer/sidecar-updates").glob("*.json"))), 1)

        shutil.rmtree(item_dir)
        held.rename(item_dir)
        recovered = restarted.archive_deletion_status(output, reference, 0)
        self.assertTrue(recovered["deletable"], recovered)
        self.assertEqual((item_dir / "one.nfo").read_bytes(), b"<nfo><rating>old</rating></nfo>")
        self.assertEqual((item_dir / "two.nfo").read_bytes(), b"<nfo><rating>old</rating></nfo>")
        self.assertEqual(list((output / ".organizer/sidecar-updates").iterdir()), [])
        self.assert_sources_unchanged()

    def test_public_archive_read_recovers_every_sidecar_and_index_write_crash_boundary(self):
        phases = [
            "stage:old:0", "stage:new:0", "stage:old:1", "stage:new:1",
            "journal", "replace:synthetic/a/one.nfo", "replace:synthetic/a/two.nfo", "index",
        ]
        for phase in phases:
            with self.subTest(phase=phase):
                output = self.root / ("crash-" + phase.replace("/", "-"))
                reference = self.engine.organize("synthetic-sidecars", self.message, self.paths, output)
                args = [str(self.state), str(output), str(self.packages), phase,
                        "synthetic/a/one.nfo", "synthetic/a/two.nfo", reference]
                script = r'''import json, os, sys
from organizer import OrganizerEngine
from organizer._filesystem import SecureFS
from organizer.packages import PackageCatalog
state, output, packages, phase, first, second, reference = json.loads(sys.argv[1])
write_bytes = SecureFS.write_bytes
write_json = SecureFS.write_json
replace = SecureFS.replace_bytes_checked
def crash_bytes(fs, path, data):
    result = write_bytes(fs, path, data)
    for slot in ("old", "new"):
        for number in ("0", "1"):
            if phase == "stage:" + slot + ":" + number and path.endswith("/" + slot + "/" + number):
                os._exit(79)
    return result
def crash_json(fs, path, value):
    result = write_json(fs, path, value)
    if phase == "journal" and path.startswith(".organizer/sidecar-updates/"):
        os._exit(79)
    if phase == "index" and path == ".organizer/index.json":
        os._exit(79)
    return result
def crash_replace(fs, path, data, *args, **kwargs):
    result = replace(fs, path, data, *args, **kwargs)
    if phase == "replace:" + path:
        os._exit(79)
    return result
SecureFS.write_bytes = crash_bytes
SecureFS.write_json = crash_json
SecureFS.replace_bytes_checked = crash_replace
engine = OrganizerEngine(state, packages=PackageCatalog(root=packages))
def transform(data):
    return data.replace(b"<rating>old</rating>", b"<rating>7.0</rating>")
engine.update_archive_text(output, reference, 0, role="nfo", transform=transform)
os._exit(0)
'''
                child = subprocess.run(
                    [sys.executable, "-c", script, json.dumps(args)],
                    capture_output=True, timeout=15)
                self.assertEqual(child.returncode, 79, child.stderr.decode("utf-8", "replace"))

                # Reconstruct the engine and use the public archive status/read path;
                # it must recover before calculating the public item revision.
                restarted = self.new_engine()
                status = restarted.archive_deletion_status(output, reference, 0)
                self.assertTrue(status["deletable"], status)
                expected_committed = phase == "index"
                wanted = b"<nfo><rating>7.0</rating></nfo>" if expected_committed else b"<nfo><rating>old</rating></nfo>"
                for name in ("one.nfo", "two.nfo"):
                    self.assertEqual((output / "synthetic/a" / name).read_bytes(), wanted)
                self.assertEqual(list((output / ".organizer/sidecar-updates").iterdir()), [])
                self.assertEqual(list((output / ".organizer/staging").iterdir()), [])
                manifest = next(iter(self.index(output)["archives"].values()))
                indexed_nfos = [record for record in manifest["items"][0]["files"] if record["role"] == "nfo"]
                self.assertEqual(len(indexed_nfos), 2)
                self.assertTrue(all(record["sha256"] == hashlib.sha256(wanted).hexdigest() for record in indexed_nfos))

                retry = restarted.update_archive_text(
                    output, reference, 0, role="nfo", transform=self.transform)
                self.assertEqual(retry["updated"], not expected_committed)
                final_status = restarted.archive_deletion_status(output, reference, 0)
                self.assertTrue(restarted.delete_archive_item(
                    output, reference, 0, final_status["deletion_revision"])["deleted"])
                self.assertFalse((output / "synthetic/a").exists())
                self.assertTrue((output / "synthetic/b").is_dir())
                self.assertEqual((output / "synthetic/b/b.nfo").read_bytes(), b"<nfo><rating>old</rating></nfo>")
                self.assertEqual([item["key"] for item in next(iter(self.index(output)["archives"].values()))["items"]], ["stable-b"])
                self.assert_sources_unchanged()

    def _internal_crash(self, output, reference, scope, event, *, ordinal=1,
                        allow_modified=False, restore_index_bytes=False):
        """Kill within real SecureFS syscalls, not after a helper returns."""
        script = r'''import json, os, sys
import organizer._filesystem as filesystem
from organizer import OrganizerEngine
from organizer._filesystem import SecureFS
from organizer.packages import PackageCatalog
state, output, packages, reference, scope, event, ordinal, allow_modified, restore_index_bytes = json.loads(sys.argv[1])
active = None
seen = 0
write_bytes = SecureFS.write_bytes
replace_bytes = SecureFS.replace_bytes_checked
write = os.write
fsync = os.fsync
replace = os.replace

def fdpath(fd):
    return os.readlink('/proc/self/fd/' + str(fd)) if fd is not None else ''

def enter_write(fs, path, data):
    global active
    previous = active
    if path.startswith('.organizer/sidecar-updates/'):
        active = 'journal'
    elif path == '.organizer/index.json':
        active = 'index'
    elif path.startswith('.organizer/staging/'):
        active = 'stage'
    try:
        return write_bytes(fs, path, data)
    finally:
        active = previous

def enter_replace(fs, path, data, **kwargs):
    global active, seen
    previous = active
    seen += 1
    active = 'target' if seen == ordinal else None
    try:
        return replace_bytes(fs, path, data, **kwargs)
    finally:
        active = previous

def crash_write(fd, data):
    if active == scope and '/.write-' in fdpath(fd):
        if event == 'before_write':
            os._exit(79)
        if event == 'partial_write':
            write(fd, bytes(data[:max(1, len(data) // 2)]))
            os._exit(79)
    return write(fd, data)

def crash_fsync(fd):
    if active == scope and '/.write-' in fdpath(fd) and event == 'before_fsync':
        os._exit(79)
    return fsync(fd)

def crash_replace(src, dst, *args, **kwargs):
    if active == scope and str(src).startswith('.write-'):
        if event == 'before_replace':
            os._exit(79)
        result = replace(src, dst, *args, **kwargs)
        if event == 'after_replace':
            os._exit(79)
        return result
    return replace(src, dst, *args, **kwargs)

SecureFS.write_bytes = enter_write
SecureFS.replace_bytes_checked = enter_replace
filesystem.os.write = crash_write
filesystem.os.fsync = crash_fsync
filesystem.os.replace = crash_replace
engine = OrganizerEngine(state, packages=PackageCatalog(root=packages))
options = {'allow_modified': True} if allow_modified else {}
def transform(data):
    if restore_index_bytes:
        return b'<nfo><rating>old</rating></nfo>'
    return data.replace(b'<rating>old</rating>', b'<rating>7.0</rating>')
engine.update_archive_text(output, reference, 0, role='nfo', transform=transform, **options)
os._exit(0)
'''
        child = subprocess.run(
            [sys.executable, "-c", script, json.dumps([
                str(self.state), str(output), str(self.packages), reference, scope, event, ordinal,
                allow_modified, restore_index_bytes])],
            capture_output=True, timeout=20)
        self.assertEqual(child.returncode, 79, child.stderr.decode("utf-8", "replace"))

    def _assert_no_transaction_temporaries(self, output):
        self.assertEqual(list((output / ".organizer/sidecar-updates").iterdir()), [])
        self.assertEqual(list((output / ".organizer/staging").iterdir()), [])
        self.assertEqual(sorted(str(path.relative_to(output)) for path in output.rglob(".write-*")), [])

    def _verify_internal_crash(self, scope, event, *, ordinal=1):
        output = self.root / ("internal-" + scope + "-" + event + "-" + str(ordinal))
        reference = self.engine.organize("synthetic-sidecars", self.message, self.paths, output)
        index_before = self.index(output)
        sibling = copy.deepcopy(next(iter(index_before["archives"].values()))["items"][1])
        media_before = {record["relative_path"]: (
            (output / record["relative_path"]).read_bytes(),
            (output / record["relative_path"]).stat().st_ino)
            for item in next(iter(index_before["archives"].values()))["items"]
            for record in item["files"] if "media_id" in record}
        self._internal_crash(output, reference, scope, event, ordinal=ordinal)

        # Recovery is reached through the public status ingress on a new engine.
        restarted = self.new_engine()
        status = restarted.archive_deletion_status(output, reference, 0)
        self.assertTrue(status["deletable"], status)
        committed = scope == "index" and event == "after_replace"
        wanted = b"<nfo><rating>7.0</rating></nfo>" if committed else b"<nfo><rating>old</rating></nfo>"
        manifest = next(iter(self.index(output)["archives"].values()))
        self.assertEqual(manifest["items"][1], sibling)
        for record in manifest["items"][0]["files"]:
            data = (output / record["relative_path"]).read_bytes()
            if record["role"] == "nfo":
                self.assertEqual(data, wanted)
            self.assertEqual(record["size"], len(data))
            self.assertEqual(record["sha256"], hashlib.sha256(data).hexdigest())
        if not committed:
            self.assertEqual(self.index(output), index_before)
        self._assert_no_transaction_temporaries(output)
        for relative, (payload, inode) in media_before.items():
            self.assertEqual((output / relative).read_bytes(), payload)
            self.assertEqual((output / relative).stat().st_ino, inode)
        self.assert_sources_unchanged()

        # Public reads are idempotent; neither recovery nor retry changes media.
        self.assertEqual(restarted.archive_deletion_status(output, reference, 0), status)
        retry = restarted.update_archive_text(output, reference, 0, role="nfo", transform=self.transform)
        self.assertEqual(retry["updated"], not committed)
        self._assert_no_transaction_temporaries(output)
        for relative, (payload, inode) in media_before.items():
            self.assertEqual((output / relative).read_bytes(), payload)
            self.assertEqual((output / relative).stat().st_ino, inode)
        final = restarted.archive_deletion_status(output, reference, 0)
        self.assertTrue(restarted.delete_archive_item(
            output, reference, 0, final["deletion_revision"])["deleted"])
        self.assertFalse((output / "synthetic/a").exists())
        self.assertTrue((output / "synthetic/b").is_dir())
        self._assert_no_transaction_temporaries(output)
        self.assert_sources_unchanged()

    def test_public_recovery_cleans_internal_target_write_crashes(self):
        # Second replacement covers a partly updated multi-NFO item, too.
        for ordinal in (1, 2):
            for event in ("before_write", "partial_write", "before_fsync", "before_replace", "after_replace"):
                with self.subTest(ordinal=ordinal, event=event):
                    self._verify_internal_crash("target", event, ordinal=ordinal)

    def test_public_recovery_cleans_internal_stage_journal_and_index_write_crashes(self):
        for scope in ("stage", "journal", "index"):
            for event in ("before_write", "partial_write", "before_fsync", "before_replace", "after_replace"):
                with self.subTest(scope=scope, event=event):
                    self._verify_internal_crash(scope, event)

    def test_both_securefs_temporary_paths_apply_private_mode_immediately(self):
        from organizer._filesystem import SecureFS

        original_open, original_fchmod = os.open, os.fchmod
        pending = set()
        creates = []
        modes = []

        def inherited_mode_open(path, flags, *args, **kwargs):
            fd = original_open(path, flags, *args, **kwargs)
            if str(path).startswith(".write-") and flags & os.O_CREAT:
                # Deterministic ACL behavior even on a POSIX tmpfs test run.
                original_fchmod(fd, 0o700)
                pending.add(fd)
                creates.append(str(path))
            return fd

        def private_mode(fd, mode):
            result = original_fchmod(fd, mode)
            if fd in pending:
                modes.append((mode, stat.S_IMODE(os.fstat(fd).st_mode)))
                pending.remove(fd)
            return result

        def private_before_io(fd, *args):
            self.assertNotIn(fd, pending, "temporary used before immediate fchmod(0600)")

        original_write, original_fsync, original_close = os.write, os.fsync, os.close
        def checked_write(fd, data):
            private_before_io(fd)
            return original_write(fd, data)
        def checked_fsync(fd):
            private_before_io(fd)
            return original_fsync(fd)
        def checked_close(fd):
            private_before_io(fd)
            return original_close(fd)

        with mock.patch.object(os, "open", inherited_mode_open), \
                mock.patch.object(os, "fchmod", private_mode), \
                mock.patch.object(os, "write", checked_write), \
                mock.patch.object(os, "fsync", checked_fsync), \
                mock.patch.object(os, "close", checked_close):
            outcome = self.engine.update_archive_text(
                self.output, self.reference, 0, role="nfo", transform=self.transform)
        self.assertTrue(outcome["updated"])
        self.assertGreaterEqual(len(creates), 8)  # stage, journal, checked replacements, index
        self.assertEqual(modes, [(0o600, 0o600)] * len(creates))
        self.assertEqual(pending, set())
        self._assert_no_transaction_temporaries(self.output)

    def test_allow_modified_updates_scanner_enriched_nfo_without_losing_external_metadata(self):
        from plugins.emby.nfo import set_direct_rating

        old_index = self.index()
        old_manifest = self.manifest()
        enriched = (b'<?xml version="1.0" encoding="utf-8"?>\r\n<movie>\r\n'
                    b'  <rating>4.5</rating>\r\n  <lockdata>true</lockdata>\r\n'
                    b'  <customrating>PG</customrating><!-- scanner --><?keep this?>\r\n'
                    b'  <plot>external &amp; metadata</plot>\r\n</movie>\r\n')
        targets = [self.item_path() / name for name in ("one.nfo", "two.nfo")]
        for path in targets:
            path.write_bytes(enriched)
        with self.assertRaises(OrganizerError):
            self.engine.update_archive_text(self.output, self.reference, 0, role="nfo",
                                            transform=lambda data: set_direct_rating(data, "7.0"))
        self.assertEqual(self.index(), old_index)
        self.assertEqual([path.read_bytes() for path in targets], [enriched, enriched])

        result = self.engine.update_archive_text(
            self.output, self.reference, 0, role="nfo", allow_modified=True,
            transform=lambda data: set_direct_rating(data, "7.0"))
        self.assertTrue(result["updated"])
        wanted = enriched.replace(b"<rating>4.5</rating>", b"<rating>7.0</rating>")
        self.assertEqual([path.read_bytes() for path in targets], [wanted, wanted])
        after = self.manifest()
        self.assertEqual(after["_txn"], old_manifest["_txn"])
        self.assertEqual(after["items"][1], old_manifest["items"][1])
        marker = after["_sidecar_txn"]
        self.assertRegex(marker, r"^[0-9a-f]{32}$")
        for record in after["items"][0]["files"]:
            if record["role"] == "nfo":
                self.assertEqual(record["sha256"], hashlib.sha256(wanted).hexdigest())
                self.assertEqual(record["size"], len(wanted))
        retry = self.engine.update_archive_text(
            self.output, self.reference, 0, role="nfo", allow_modified=True,
            transform=lambda data: set_direct_rating(data, "7.0"))
        self.assertFalse(retry["updated"])
        self.assertEqual(after, self.manifest())
        self._assert_no_transaction_temporaries(self.output)
        self.assert_sources_unchanged()

    def test_allow_modified_crashes_separate_old_index_from_actual_rollback_bytes(self):
        for scope, events in (("target", ("before_write", "partial_write", "before_fsync", "before_replace", "after_replace")),
                              ("journal", ("partial_write", "before_replace", "after_replace")),
                              ("index", ("partial_write", "before_replace", "after_replace"))):
            for event in events:
                with self.subTest(scope=scope, event=event):
                    output = self.root / ("modified-" + scope + "-" + event)
                    reference = self.engine.organize("synthetic-sidecars", self.message, self.paths, output)
                    before_index = self.index(output)
                    before_publication = next(iter(before_index["archives"].values()))["_txn"]
                    enriched = (b'<movie><rating>old</rating><lockdata>true</lockdata>'
                                b'<customrating>PG</customrating><plot>synthetic &amp; scanner</plot></movie>')
                    for name in ("one.nfo", "two.nfo"):
                        (output / "synthetic/a" / name).write_bytes(enriched)
                    self._internal_crash(output, reference, scope, event, ordinal=2, allow_modified=True)
                    journals = list((output / ".organizer/sidecar-updates").glob("*.json"))
                    for journal_path in journals:
                        journal = json.loads(journal_path.read_bytes())
                        self.assertEqual(journal["schema"], 2)
                        for entry in journal["files"]:
                            self.assertEqual(entry["old_size"], len(enriched))
                            self.assertEqual(entry["old_sha256"], hashlib.sha256(enriched).hexdigest())
                            self.assertEqual(entry["index_old_size"], len(b'<nfo><rating>old</rating></nfo>'))
                            self.assertEqual(entry["index_old_sha256"], hashlib.sha256(b'<nfo><rating>old</rating></nfo>').hexdigest())
                    restarted = self.new_engine()
                    status = restarted.archive_deletion_status(output, reference, 0)
                    self.assertTrue(status["deletable"], status)
                    committed = scope == "index" and event == "after_replace"
                    wanted = self.transform(enriched) if committed else enriched
                    manifest = next(iter(self.index(output)["archives"].values()))
                    self.assertEqual(manifest["_txn"], before_publication)
                    self.assertEqual(manifest["items"][1], next(iter(before_index["archives"].values()))["items"][1])
                    for name in ("one.nfo", "two.nfo"):
                        self.assertEqual((output / "synthetic/a" / name).read_bytes(), wanted)
                    if not committed:
                        # Rollback must retain the old *index*, not reindex the scanner's bytes.
                        self.assertEqual(self.index(output), before_index)
                    else:
                        for record in manifest["items"][0]["files"]:
                            if record["role"] == "nfo":
                                self.assertEqual(record["size"], len(wanted))
                                self.assertEqual(record["sha256"], hashlib.sha256(wanted).hexdigest())
                    self._assert_no_transaction_temporaries(output)
                    retry = restarted.update_archive_text(
                        output, reference, 0, role="nfo", transform=self.transform, allow_modified=True)
                    self.assertEqual(retry["updated"], not committed)
                    for name in ("one.nfo", "two.nfo"):
                        self.assertEqual((output / "synthetic/a" / name).read_bytes(), self.transform(enriched))
                    delete_status = restarted.archive_deletion_status(output, reference, 0)
                    self.assertTrue(restarted.delete_archive_item(
                        output, reference, 0, delete_status["deletion_revision"])["deleted"])
                    self._assert_no_transaction_temporaries(output)
                    self.assert_sources_unchanged()

    def test_allow_modified_commit_marker_disambiguates_equal_old_and_new_index_digests(self):
        from organizer._filesystem import SecureFS

        # External changes are valid editing baselines even when the transform
        # brings bytes back to exactly the previously indexed digest.
        for committed in (False, True):
            with self.subTest(committed=committed):
                output = self.root / ("same-index-" + str(committed))
                reference = self.engine.organize("synthetic-sidecars", self.message, self.paths, output)
                before = self.index(output)
                enriched = b'<nfo><rating>7.0</rating><lockdata>true</lockdata></nfo>'
                original = b'<nfo><rating>old</rating></nfo>'
                for name in ("one.nfo", "two.nfo"):
                    (output / "synthetic/a" / name).write_bytes(enriched)
                write_json = SecureFS.write_json
                def fail_index(fs, path, value):
                    if path == ".organizer/index.json":
                        if committed:
                            write_json(fs, path, value)
                        raise OSError("synthetic ambiguous index commit")
                    return write_json(fs, path, value)
                with mock.patch.object(SecureFS, "write_json", fail_index), self.assertRaises(OrganizerError):
                    self.engine.update_archive_text(output, reference, 0, role="nfo", allow_modified=True,
                                                    transform=lambda data: original)
                status = self.new_engine().archive_deletion_status(output, reference, 0)
                self.assertTrue(status["deletable"], status)
                for name in ("one.nfo", "two.nfo"):
                    self.assertEqual((output / "synthetic/a" / name).read_bytes(), original if committed else enriched)
                after = self.index(output)
                if committed:
                    expected = copy.deepcopy(before)
                    expected_manifest = next(iter(expected["archives"].values()))
                    marker = next(iter(after["archives"].values()))["_sidecar_txn"]
                    expected_manifest["_sidecar_txn"] = marker
                    self.assertEqual(after, expected)
                else:
                    self.assertEqual(after, before)
                self._assert_no_transaction_temporaries(output)
                self.assert_sources_unchanged()

    def test_private_journal_cleanup_keeps_strict_mode_owner_link_and_type_checks(self):
        from organizer import _deletion

        folder = self.output / ".organizer/sidecar-updates"
        external = self.root / "synthetic-external"
        external.write_bytes(b"must not be followed or unlinked")
        external.chmod(0o600)
        for kind in ("bad-name", "symlink", "hardlink", "fifo", "directory", "mode-700", "mode-644", "wrong-owner"):
            with self.subTest(kind=kind):
                temporary = folder / (".write-invalid" if kind == "bad-name" else ".write-" + "e" * 32)
                if kind == "symlink":
                    temporary.symlink_to(external)
                elif kind == "hardlink":
                    os.link(external, temporary)
                elif kind == "fifo":
                    os.mkfifo(temporary, 0o600)
                elif kind == "directory":
                    temporary.mkdir()
                else:
                    temporary.write_bytes(b"synthetic private entry")
                    temporary.chmod(0o700 if kind == "mode-700" else 0o644 if kind == "mode-644" else 0o600)
                inode = temporary.lstat().st_ino
                owner = mock.patch.object(_deletion.os, "geteuid", return_value=external.stat().st_uid + 1)
                with owner if kind == "wrong-owner" else mock.patch.object(_deletion.os, "geteuid", wraps=os.geteuid):
                    status = self.new_engine().archive_deletion_status(self.output, self.reference, 0)
                self.assertFalse(status["deletable"], status)
                self.assertIn("temporary", str(status["deletion_reason"]))
                self.assertEqual(temporary.lstat().st_ino, inode)
                self.assertEqual(external.read_bytes(), b"must not be followed or unlinked")
                temporary.rmdir() if kind == "directory" else temporary.unlink()
        self.assertTrue(self.new_engine().archive_deletion_status(self.output, self.reference, 0)["deletable"])
        self._assert_no_transaction_temporaries(self.output)
        self.assert_sources_unchanged()

    def test_recovery_never_scans_public_user_hidden_files_or_sibling_media(self):
        hidden = []
        for relative in ("synthetic/a/.write-" + "a" * 32, "synthetic/a/nested/.write-" + "b" * 32,
                         "synthetic/b/.write-" + "c" * 32, ".write-" + "d" * 32, "synthetic/a/.user-note"):
            path = self.output / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"synthetic user hidden data, not ours to remove")
            path.chmod(0o600)
            hidden.append((path, path.stat().st_ino, path.read_bytes()))
        self._internal_crash(self.output, self.reference, "target", "before_replace")
        status = self.new_engine().archive_deletion_status(self.output, self.reference, 0)
        self.assertTrue(status["deletable"], status)
        for path, inode, payload in hidden:
            self.assertEqual(path.stat().st_ino, inode)
            self.assertEqual(path.read_bytes(), payload)
        self.assertEqual(list((self.output / ".organizer/staging").iterdir()), [])
        self.assertEqual(list((self.output / ".organizer/sidecar-updates").iterdir()), [])
        self.assert_sources_unchanged()

    def test_checked_replacement_rejects_nested_parent_and_staging_substitution(self):
        from organizer._filesystem import SecureFS

        nested_rule = SYNTHETIC_RULE.replace('"path": "one.nfo"', '"path": "nested/deep/one.nfo"')
        self.engine.plugins.create("nested-synthetic", "Synthetic nested", "nested.py", nested_rule)
        for boundary in ("target-before", "target-during", "staging-before", "staging-during"):
            with self.subTest(boundary=boundary):
                output = self.root / boundary
                reference = self.engine.organize("nested-synthetic", self.message, self.paths, output)
                index_before = self.index(output)
                outside = self.root / (boundary + "-outside")
                outside.mkdir()
                (outside / "one.nfo").write_bytes(b"outside must survive")
                (outside / "deep").mkdir()
                (outside / "deep/one.nfo").write_bytes(b"nested outside must survive")
                replace_bytes = SecureFS.replace_bytes_checked
                write = os.write
                def substitute(fs, relative, data, **kwargs):
                    target = (output / "synthetic/a/nested" if boundary.startswith("target") else
                              output / kwargs["temporary_directory"])
                    held = target.with_name(target.name + "-held")
                    swapped = False
                    def swap():
                        nonlocal swapped
                        if not swapped:
                            target.rename(held)
                            target.symlink_to(outside, target_is_directory=True)
                            swapped = True
                    def write_then_swap(fd, payload):
                        result = write(fd, payload)
                        swap()
                        return result
                    try:
                        if boundary.endswith("before"):
                            swap()
                            return replace_bytes(fs, relative, data, **kwargs)
                        with mock.patch.object(os, "write", write_then_swap):
                            return replace_bytes(fs, relative, data, **kwargs)
                    finally:
                        if swapped:
                            target.unlink()
                            held.rename(target)
                with mock.patch.object(SecureFS, "replace_bytes_checked", substitute), self.assertRaises(OrganizerError):
                    self.engine.update_archive_text(output, reference, 0, role="nfo", transform=self.transform)
                self.assertEqual(self.index(output), index_before)
                for name in ("nested/deep/one.nfo", "two.nfo"):
                    self.assertEqual((output / "synthetic/a" / name).read_bytes(), b"<nfo><rating>old</rating></nfo>")
                self.assertEqual((outside / "one.nfo").read_bytes(), b"outside must survive")
                self.assertEqual((outside / "deep/one.nfo").read_bytes(), b"nested outside must survive")
                self.assertEqual(sorted(path.name for path in outside.iterdir()), ["deep", "one.nfo"])
                self._assert_no_transaction_temporaries(output)
                self.assert_sources_unchanged()

    def test_allow_modified_still_rejects_unsafe_targets_non_generated_roles_and_untrusted_options(self):
        first = self.item_path() / "one.nfo"
        saved = first.read_bytes()
        index_before = self.index()
        outside = self.root / "synthetic-modified-external"
        outside.write_bytes(b"outside must survive")
        for kind in ("missing", "symlink", "fifo", "oversized", "non-utf8"):
            with self.subTest(kind=kind):
                first.unlink()
                if kind == "symlink":
                    first.symlink_to(outside)
                elif kind == "fifo":
                    os.mkfifo(first, 0o600)
                elif kind == "oversized":
                    first.write_bytes(b"x" * (1024 * 1024 + 1))
                elif kind == "non-utf8":
                    first.write_bytes(b"\xff\xfe")
                with self.assertRaises(OrganizerError):
                    self.engine.update_archive_text(self.output, self.reference, 0, role="nfo",
                                                    transform=self.transform, allow_modified=True)
                self.assertEqual(self.index(), index_before)
                if first.exists() or first.is_symlink():
                    first.unlink()
                first.write_bytes(saved)
        for invalid in ("true", 1, None, {}):
            with self.subTest(allow_modified=invalid), self.assertRaises(OrganizerError):
                self.engine.update_archive_text(self.output, self.reference, 0, role="nfo",
                                                transform=self.transform, allow_modified=invalid)  # type: ignore[arg-type]
        for field, value in (("transfer", "hardlink"), ("media_id", "media-a")):
            changed_index = copy.deepcopy(index_before)
            record = next(iter(changed_index["archives"].values()))["items"][0]["files"][0]
            record[field] = value
            (self.output / ".organizer/index.json").write_text(json.dumps(changed_index))
            with self.assertRaises(OrganizerError):
                self.engine.update_archive_text(self.output, self.reference, 0, role="nfo",
                                                transform=self.transform, allow_modified=True)
            (self.output / ".organizer/index.json").write_text(json.dumps(index_before))
        self.assertEqual(outside.read_bytes(), b"outside must survive")
        self._assert_no_transaction_temporaries(self.output)
        self.assert_sources_unchanged()

    def test_allow_modified_equal_index_digests_recover_after_hard_exit(self):
        for event in ("partial_write", "before_replace", "after_replace"):
            with self.subTest(event=event):
                output = self.root / ("same-index-hard-exit-" + event)
                reference = self.engine.organize("synthetic-sidecars", self.message, self.paths, output)
                before_index = self.index(output)
                enriched = b'<movie><rating>external</rating><lockdata>true</lockdata></movie>'
                original = b'<nfo><rating>old</rating></nfo>'
                for name in ("one.nfo", "two.nfo"):
                    (output / "synthetic/a" / name).write_bytes(enriched)
                self._internal_crash(output, reference, "index", event,
                                     allow_modified=True, restore_index_bytes=True)
                restarted = self.new_engine()
                status = restarted.archive_deletion_status(output, reference, 0)
                self.assertTrue(status["deletable"], status)
                committed = event == "after_replace"
                for name in ("one.nfo", "two.nfo"):
                    self.assertEqual((output / "synthetic/a" / name).read_bytes(), original if committed else enriched)
                after = self.index(output)
                expected = copy.deepcopy(before_index)
                if committed:
                    next(iter(expected["archives"].values()))["_sidecar_txn"] = next(iter(after["archives"].values()))["_sidecar_txn"]
                self.assertEqual(after, expected)
                self._assert_no_transaction_temporaries(output)
                retry = restarted.update_archive_text(output, reference, 0, role="nfo", allow_modified=True,
                                                      transform=lambda data: original)
                self.assertEqual(retry["updated"], not committed)
                self.assert_sources_unchanged()

    def test_allow_modified_noop_reconciles_index_without_changing_scanner_bytes(self):
        enriched = b'<movie><rating>7.0</rating><lockdata>true</lockdata><customrating>PG</customrating></movie>'
        for name in ("one.nfo", "two.nfo"):
            (self.item_path() / name).write_bytes(enriched)
        result = self.engine.update_archive_text(self.output, self.reference, 0, role="nfo",
                                                allow_modified=True, transform=lambda data: data)
        self.assertTrue(result["updated"])
        for record in self.manifest()["items"][0]["files"]:
            if record["role"] == "nfo":
                self.assertEqual(record["sha256"], hashlib.sha256(enriched).hexdigest())
                self.assertEqual(record["size"], len(enriched))
                self.assertEqual((self.output / record["relative_path"]).read_bytes(), enriched)
        # A later scanner edit has a previous sidecar commit marker; both rollback
        # and roll-forward must remain unambiguous after that first commit.
        for event in ("before_replace", "after_replace"):
            output = self.root / ("prior-sidecar-txn-" + event)
            reference = self.engine.organize("synthetic-sidecars", self.message, self.paths, output)
            for name in ("one.nfo", "two.nfo"):
                (output / "synthetic/a" / name).write_bytes(enriched)
            self.engine.update_archive_text(output, reference, 0, role="nfo", allow_modified=True,
                                            transform=lambda data: data)
            before = self.index(output)
            modified_again = enriched.replace(b"<rating>7.0</rating>", b"<rating>old</rating>") + b"\n<!-- later scanner -->"
            for name in ("one.nfo", "two.nfo"):
                (output / "synthetic/a" / name).write_bytes(modified_again)
            self._internal_crash(output, reference, "index", event, allow_modified=True)
            status = self.new_engine().archive_deletion_status(output, reference, 0)
            self.assertTrue(status["deletable"], status)
            wanted = self.transform(modified_again) if event == "after_replace" else modified_again
            for name in ("one.nfo", "two.nfo"):
                self.assertEqual((output / "synthetic/a" / name).read_bytes(), wanted)
            if event == "before_replace":
                self.assertEqual(self.index(output), before)
            self._assert_no_transaction_temporaries(output)
        self._assert_no_transaction_temporaries(self.output)
        self.assert_sources_unchanged()

    def test_public_recovery_is_restartable_when_rollback_itself_hard_exits(self):
        for allow_modified in (False, True):
            for event in ("before_write", "partial_write", "before_fsync", "before_replace", "after_replace"):
                with self.subTest(allow_modified=allow_modified, event=event):
                    output = self.root / ("recovery-hard-exit-" + str(allow_modified) + "-" + event)
                    reference = self.engine.organize("synthetic-sidecars", self.message, self.paths, output)
                    before = self.index(output)
                    original = b'<nfo><rating>old</rating></nfo>'
                    if allow_modified:
                        original = b'<movie><rating>old</rating><lockdata>true</lockdata><customrating>PG</customrating></movie>'
                        for name in ("one.nfo", "two.nfo"):
                            (output / "synthetic/a" / name).write_bytes(original)
                    # First crash publishes one changed NFO without index commit.
                    self._internal_crash(output, reference, "target", "after_replace", allow_modified=allow_modified)
                    # The next public update ingress must first recover. Kill
                    # inside that recovery replacement, bypassing its finally.
                    self._internal_crash(output, reference, "target", event, allow_modified=allow_modified)
                    restarted = self.new_engine()
                    status = restarted.archive_deletion_status(output, reference, 0)
                    self.assertTrue(status["deletable"], status)
                    for name in ("one.nfo", "two.nfo"):
                        self.assertEqual((output / "synthetic/a" / name).read_bytes(), original)
                    self.assertEqual(self.index(output), before)
                    self._assert_no_transaction_temporaries(output)
                    retry = restarted.update_archive_text(output, reference, 0, role="nfo", transform=self.transform,
                                                          allow_modified=allow_modified)
                    self.assertTrue(retry["updated"])
                    final = restarted.archive_deletion_status(output, reference, 0)
                    self.assertTrue(restarted.delete_archive_item(
                        output, reference, 0, final["deletion_revision"])["deleted"])
                    self._assert_no_transaction_temporaries(output)
                    self.assert_sources_unchanged()


if __name__ == "__main__":
    unittest.main()
