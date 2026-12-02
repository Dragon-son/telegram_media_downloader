"""Optional package rules seed safely without executing or replacing saved code."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

from organizer import OrganizerEngine
from organizer._filesystem import SecureFS
from organizer.errors import OrganizerError, PluginNotFoundError, VersionConflictError
from organizer.packages import PackageCatalog
from organizer.plugins import PluginRegistry


RULE_V1 = '''def parse(message, options):
    return {"metadata": {"title": "seed-v1", "author": "", "plot": ""}}

def plan(message, parsed, options):
    return {"items": [{"key": "note", "directory": "journal", "files": [
        {"path": "note.txt", "text": "seed-v1", "role": "note"}
    ]}]}
'''
RULE_V2 = RULE_V1.replace("seed-v1", "saved-custom")


class PackageSeedingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="package-rule-seeding-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.packages = self.root / "packages"
        self.package = self.packages / "packaged"
        (self.package / "defaults").mkdir(parents=True)
        self.manifest = {
            "id": "packaged", "name": "Packaged", "package_version": "1.0.0",
            "api_version": 1, "schema_version": 1,
            "default_rule": {"path": "defaults/initial.py", "filename": "archive.py", "name": "包归档"},
        }
        self._write_manifest()
        self.source = self.package / "defaults" / "initial.py"
        self.source.write_text(RULE_V1, encoding="utf-8")
        self.state = self.root / "state"
        self.active = self.state / "data" / "plugins" / "packaged"
        self.working = self.active / "settings" / "archive.py"
        self.history = self.active / "state" / "versions"
        self.message = {"chat_id": "synthetic", "message_id": 1, "caption": "test", "media": []}

    def _write_manifest(self):
        (self.package / "manifest.json").write_text(json.dumps(self.manifest), encoding="utf-8")

    def _registry(self, state=None):
        return PluginRegistry(state or self.state, catalog=PackageCatalog(self.packages))

    def test_present_declared_file_seeds_real_active_source_and_immutable_snapshot(self):
        source_bytes = self.source.read_bytes()
        engine = OrganizerEngine(self.state, packages=PackageCatalog(self.packages))
        current = engine.plugins.get("packaged")
        self.assertEqual((current["name"], current["filename"], current["version"]), ("包归档", "archive.py", 1))
        self.assertEqual(current["code"], RULE_V1)
        self.assertEqual(current["sha256"], hashlib.sha256(source_bytes).hexdigest())
        self.assertEqual(self.working.read_bytes(), source_bytes)
        self.assertEqual(engine.plugins.resolve("packaged", 1)["code"], RULE_V1)
        self.assertEqual([path.name for path in self.history.iterdir()], ["1.json"])
        self.assertTrue((self.active / "state" / "registry.json").is_file())
        self.assertTrue((self.active / "generated").is_dir())
        self.assertFalse((self.state / "plugins").exists())
        self.assertEqual(self.source.read_bytes(), source_bytes)
        preview = engine.preview("packaged", self.message)
        result = engine.organize("packaged", self.message, {}, self.root / "out",
                                 {"plugin_version": preview["plugin_version"]})
        self.assertEqual(Path(result["items"][0]["note"]).read_text(encoding="utf-8"), "seed-v1")

    def test_rule_path_is_package_declared_not_assumed_to_be_defaults_rule(self):
        target = self.package / "templates" / "custom.py"
        target.parent.mkdir()
        self.source.rename(target)
        self.manifest["default_rule"]["path"] = "templates/custom.py"
        self._write_manifest()
        self.assertEqual(self._registry().get("packaged")["code"], RULE_V1)

    def test_absent_optional_file_does_not_register_or_fail(self):
        self.source.unlink()
        registry = self._registry()
        self.assertEqual(registry.list(), [])
        with self.assertRaises(PluginNotFoundError):
            registry.get("packaged")
        self.assertFalse(self.working.exists())
        self.assertFalse((self.active / "state" / "registry.json").exists())
        self.assertEqual(self._registry().list(), [])
        # An optional file supplied on a later startup is eligible to seed.
        self.source.write_text(RULE_V1, encoding="utf-8")
        self.assertEqual(self._registry().get("packaged")["version"], 1)

    def test_missing_optional_parent_directory_is_not_a_failure(self):
        self.source.unlink()
        self.source.parent.rmdir()
        self.assertEqual(self._registry().list(), [])

    def test_undeclared_rule_file_is_not_discovered_or_executed(self):
        self.manifest.pop("default_rule")
        self._write_manifest()
        self.assertEqual(self._registry().list(), [])
        self.assertFalse(self.working.exists())

    def test_initialization_only_ast_validates_and_does_not_load_rule_or_provider(self):
        code = RULE_V1 + "\n1 / 0\n"
        self.assertTrue(PluginRegistry.validate(code)["valid"])
        self.source.write_text(code, encoding="utf-8")
        self.manifest["backend"] = "provider.py"
        self._write_manifest()
        (self.package / "provider.py").write_text("raise AssertionError('provider was imported')\n", encoding="utf-8")
        self.assertEqual(self._registry().get("packaged")["code"], code)

    def test_restarts_do_not_reseed_or_modify_original_version(self):
        current = self._registry().get("packaged")
        before = (self.history / "1.json").read_bytes()
        self.source.write_text(RULE_V2, encoding="utf-8")
        for _ in range(3):
            self.assertEqual(self._registry().get("packaged"), current)
        self.source.unlink()
        self.assertEqual(self._registry().get("packaged"), current)
        self.assertEqual((self.history / "1.json").read_bytes(), before)
        self.assertEqual(self.working.read_text(encoding="utf-8"), RULE_V1)

    def test_existing_customized_id_name_filename_and_all_versions_are_preserved(self):
        registry = PluginRegistry(self.state, catalog=PackageCatalog(self.root / "empty"))
        original = registry.create("packaged", "User name", "custom.py", RULE_V1)
        updated = registry.update("packaged", RULE_V2, expected_version=original["version"])
        before = {path.name: path.read_bytes() for path in self.history.iterdir()}
        # A packaged rule is irrelevant to initialized state, even if invalid.
        self.source.write_text("import os\n", encoding="utf-8")
        restarted = self._registry()
        self.assertEqual(restarted.get("packaged"), updated)
        self.assertEqual(restarted.resolve("packaged", 1)["code"], RULE_V1)
        self.assertEqual(restarted.resolve("packaged", 2)["code"], RULE_V2)
        self.assertFalse(self.working.exists())
        self.assertEqual({path.name: path.read_bytes() for path in self.history.iterdir()}, before)

    def test_initialized_legacy_owner_does_not_revalidate_unused_default_declaration(self):
        registry = PluginRegistry(self.state, catalog=PackageCatalog(self.root / "empty"))
        saved = registry.create("packaged", "User name", "custom.py", RULE_V2)
        self.manifest["legacy_owner"] = True
        self.manifest["default_rule"]["filename"] = "../invalid.py"
        self._write_manifest()
        self.assertEqual(self._registry().get("packaged"), saved)
        self.assertFalse(self.working.exists())

    def test_direct_disk_edit_is_versioned_and_old_pins_and_conflicts_survive_restart(self):
        original = self._registry().get("packaged")
        pinned_bytes = (self.history / "1.json").read_bytes()
        self.working.write_text(RULE_V2, encoding="utf-8")
        restarted = self._registry()
        self.assertEqual(self.working.read_text(encoding="utf-8"), RULE_V2)
        with self.assertRaises(VersionConflictError):
            restarted.update("packaged", RULE_V1, expected_version=original["version"])
        updated = restarted.get("packaged")
        self.assertEqual((updated["version"], updated["code"]), (2, RULE_V2))
        self.assertEqual(restarted.resolve("packaged", 1)["code"], RULE_V1)
        self.assertEqual((self.history / "1.json").read_bytes(), pinned_bytes)
        self.assertEqual(self._registry().get("packaged"), updated)

    def test_invalid_disk_edit_is_not_reset_and_pinned_version_remains_usable(self):
        engine = OrganizerEngine(self.state, packages=PackageCatalog(self.packages))
        original = engine.plugins.get("packaged")
        pinned_bytes = (self.history / "1.json").read_bytes()
        self.working.write_text("import os\n", encoding="utf-8")
        restarted = OrganizerEngine(self.state, packages=PackageCatalog(self.packages))
        self.assertEqual(self.working.read_text(encoding="utf-8"), "import os\n")
        with self.assertRaises(OrganizerError):
            restarted.plugins.get("packaged")
        preview = restarted.preview("packaged", self.message, {"plugin_version": original["version"]})
        self.assertEqual(preview["metadata"]["title"], "seed-v1")
        repaired = restarted.plugins.rollback("packaged", original["version"])
        self.assertEqual((repaired["version"], repaired["code"]), (2, RULE_V1))
        self.assertEqual((self.history / "1.json").read_bytes(), pinned_bytes)

    def test_existing_unregistered_working_source_is_a_conflict_not_an_overwrite(self):
        self.working.parent.mkdir(parents=True)
        self.working.write_text(RULE_V2, encoding="utf-8")
        with self.assertRaises(OrganizerError):
            self._registry()
        self.assertEqual(self.working.read_text(encoding="utf-8"), RULE_V2)
        self.assertFalse((self.active / "state" / "registry.json").exists())
        self.assertFalse((self.history / "1.json").exists())

    def test_unregistered_custom_filename_is_not_shadowed_by_package_default(self):
        self.working.parent.mkdir(parents=True)
        customized = self.working.with_name("customized.py")
        customized.write_text(RULE_V2, encoding="utf-8")
        with self.assertRaises(OrganizerError):
            self._registry()
        self.assertEqual(customized.read_text(encoding="utf-8"), RULE_V2)
        self.assertFalse(self.working.exists())
        self.assertFalse((self.active / "state" / "registry.json").exists())

    def test_unregistered_historical_snapshot_is_not_overwritten_or_rebased(self):
        self.history.mkdir(parents=True)
        orphan = self.history / "7.json"
        orphan.write_text('{"saved":"recovery evidence"}', encoding="utf-8")
        before = orphan.read_bytes()
        with self.assertRaises(OrganizerError):
            self._registry()
        self.assertEqual(orphan.read_bytes(), before)
        self.assertFalse(self.working.exists())
        self.assertFalse((self.active / "state" / "registry.json").exists())

    def test_same_default_filename_is_isolated_between_package_ids(self):
        second = self.packages / "second"
        (second / "defaults").mkdir(parents=True)
        (second / "defaults" / "initial.py").write_text(RULE_V2, encoding="utf-8")
        (second / "manifest.json").write_text(json.dumps({**self.manifest, "id": "second"}), encoding="utf-8")
        registry = self._registry()
        self.assertEqual([item["id"] for item in registry.list()], ["packaged", "second"])
        self.assertEqual(registry.get("packaged")["code"], RULE_V1)
        self.assertEqual(registry.get("second")["code"], RULE_V2)
        self.assertEqual((self.state / "data/plugins/second/settings/archive.py").read_text(encoding="utf-8"), RULE_V2)

    def test_invalid_declarations_fail_even_when_optional_source_is_absent(self):
        self.source.unlink()
        declaration = self.manifest["default_rule"]
        invalid = [
            None, [], "defaults/initial.py", {},
            {**declaration, "path": "../outside.py"},
            {**declaration, "path": "/absolute.py"},
            {**declaration, "path": "defaults\\initial.py"},
            {**declaration, "path": "defaults/initial.json"},
            {**declaration, "path": 1},
            {**declaration, "filename": "../outside.py"},
            {**declaration, "filename": ".hidden.py"},
            {**declaration, "name": " "},
        ]
        for index, value in enumerate(invalid):
            with self.subTest(declaration=value):
                self.manifest["default_rule"] = value
                self._write_manifest()
                with self.assertRaises(OrganizerError):
                    self._registry(self.root / ("invalid-" + str(index)))
        self.assertFalse((self.root / "outside.py").exists())

    def test_invalid_or_oversized_or_non_utf8_source_fails_before_active_writes(self):
        for index, payload in enumerate((b"import os\n", b"def parse(\n", b"\xff", b"#" * 65537)):
            with self.subTest(payload_kind=index):
                self.source.write_bytes(payload)
                state = self.root / ("invalid-code-" + str(index))
                with self.assertRaises(OrganizerError):
                    self._registry(state)
                base = state / "data/plugins/packaged"
                self.assertFalse((base / "settings/archive.py").exists())
                self.assertFalse((base / "state/registry.json").exists())
                self.assertFalse((base / "state/versions/1.json").exists())

    def test_source_file_symlink_including_dangling_link_is_refused(self):
        self.source.unlink()
        outside = self.root / "outside.py"
        outside.write_text(RULE_V2, encoding="utf-8")
        for index, target in enumerate((outside, self.root / "absent.py")):
            with self.subTest(target=target.name):
                self.source.symlink_to(target)
                with self.assertRaises(OrganizerError):
                    self._registry(self.root / ("source-link-" + str(index)))
                self.assertTrue(self.source.is_symlink())
                self.source.unlink()
        self.assertEqual(outside.read_text(encoding="utf-8"), RULE_V2)

    def test_source_directory_symlink_is_refused_without_reading_outside(self):
        self.source.unlink()
        self.source.parent.rmdir()
        outside = self.root / "outside"
        outside.mkdir()
        (outside / "initial.py").write_text(RULE_V2, encoding="utf-8")
        self.source.parent.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OrganizerError):
            self._registry()
        self.assertEqual((outside / "initial.py").read_text(encoding="utf-8"), RULE_V2)
        self.assertFalse(self.working.exists())

    def test_cached_package_root_replaced_by_symlink_is_refused(self):
        catalog = PackageCatalog(self.packages)
        self.assertIsNotNone(catalog.get("packaged"))
        moved = self.root / "moved-package"
        self.package.rename(moved)
        self.package.symlink_to(moved, target_is_directory=True)
        with self.assertRaises(OrganizerError):
            PluginRegistry(self.state, catalog=catalog)
        self.assertFalse(self.working.exists())
        self.assertEqual((moved / "defaults/initial.py").read_text(encoding="utf-8"), RULE_V1)

    def test_active_target_symlink_is_refused_without_touching_outside(self):
        self.working.parent.mkdir(parents=True)
        outside = self.root / "outside.py"
        outside.write_text(RULE_V2, encoding="utf-8")
        self.working.symlink_to(outside)
        with self.assertRaises(OrganizerError):
            self._registry()
        self.assertTrue(self.working.is_symlink())
        self.assertEqual(outside.read_text(encoding="utf-8"), RULE_V2)

    def test_non_regular_optional_source_is_refused(self):
        self.source.unlink()
        for kind in ("directory", "fifo"):
            with self.subTest(kind=kind):
                if kind == "directory":
                    self.source.mkdir()
                else:
                    os.mkfifo(self.source)
                with self.assertRaises(OrganizerError):
                    self._registry(self.root / kind)
                if kind == "directory":
                    self.source.rmdir()
                else:
                    self.source.unlink()

    def test_concurrent_initializers_seed_exactly_one_revision(self):
        def initialize(_):
            return self._registry().get("packaged")["version"]
        with ThreadPoolExecutor(max_workers=4) as pool:
            versions = list(pool.map(initialize, range(8)))
        self.assertEqual(versions, [1] * 8)
        self.assertEqual([path.name for path in self.history.iterdir()], ["1.json"])

    def test_process_crashes_after_each_seed_write_retry_with_frozen_original_code(self):
        child = '''import os, sys
from organizer._filesystem import SecureFS
from organizer.packages import PackageCatalog
from organizer.plugins import PluginRegistry
state, packages, stop = sys.argv[1:]
original = SecureFS.write_bytes
writes = 0
def crash(fs, path, payload):
    global writes
    original(fs, path, payload)
    if path.startswith("data/plugins/packaged/"):
        writes += 1
        if writes == int(stop):
            os._exit(73)
SecureFS.write_bytes = crash
PluginRegistry(state, catalog=PackageCatalog(packages))
'''
        for stop in (1, 2, 3, 4):
            with self.subTest(write=stop):
                self.source.write_text(RULE_V1, encoding="utf-8")
                state = self.root / ("crash-" + str(stop))
                run = subprocess.run([sys.executable, "-c", child, str(state), str(self.packages), str(stop)],
                                     capture_output=True, text=True, timeout=15)
                self.assertEqual(run.returncode, 73, run.stderr)
                history = state / "data/plugins/packaged/state/versions"
                before = {path.name: path.read_bytes() for path in history.glob("*.json")}
                # Restart cannot depend on a mutable or still-present default.
                self.source.unlink()
                registry = self._registry(state)
                current = registry.get("packaged")
                self.assertEqual((current["version"], current["code"]), (1, RULE_V1))
                self.assertEqual([item["version"] for item in current["versions"]], [1])
                self.assertEqual([path.name for path in history.iterdir()], ["1.json"])
                self.assertEqual(registry.resolve("packaged", 1)["code"], RULE_V1)
                for filename, payload in before.items():
                    self.assertEqual((history / filename).read_bytes(), payload)
                self.assertEqual(self._registry(state).get("packaged"), current)

    def test_corrupt_partial_seed_digest_fails_without_committing_active_registry(self):
        from unittest import mock
        original = SecureFS.write_json
        def stop(fs, path, value):
            if path.endswith("/state/versions/1.json"):
                raise OSError("injected pre-snapshot failure")
            return original(fs, path, value)
        with mock.patch.object(SecureFS, "write_json", stop):
            with self.assertRaises(OrganizerError):
                self._registry()
        journal = self.active / "state/default-rule-seed.json"
        value = json.loads(journal.read_text(encoding="utf-8"))
        value["code"] = RULE_V2
        journal.write_text(json.dumps(value), encoding="utf-8")
        with self.assertRaises(OrganizerError):
            self._registry()
        self.assertFalse(self.working.exists())
        self.assertFalse((self.active / "state/registry.json").exists())

    def test_source_readback_failure_does_not_commit_registry_and_retry_keeps_snapshot(self):
        from unittest import mock
        original = SecureFS.read_bytes
        def bad_readback(fs, path, *args, **kwargs):
            if path == "data/plugins/packaged/settings/archive.py":
                return b"corrupt readback"
            return original(fs, path, *args, **kwargs)
        with mock.patch.object(SecureFS, "read_bytes", bad_readback):
            with self.assertRaises(OrganizerError):
                self._registry()
        self.assertFalse((self.active / "state/registry.json").exists())
        before = (self.history / "1.json").read_bytes()
        self.source.unlink()
        current = self._registry().get("packaged")
        self.assertEqual((current["version"], current["code"]), (1, RULE_V1))
        self.assertEqual((self.history / "1.json").read_bytes(), before)

    def test_failed_registry_write_retries_without_rewriting_seed_snapshot(self):
        from unittest import mock
        original = SecureFS.write_json
        def fail(fs, path, value):
            if path.endswith("/state/registry.json"):
                raise OSError("injected registry write failure")
            return original(fs, path, value)
        with mock.patch.object(SecureFS, "write_json", fail):
            with self.assertRaises(OrganizerError):
                self._registry()
        before = (self.history / "1.json").read_bytes()
        self.source.write_text(RULE_V2, encoding="utf-8")
        current = self._registry().get("packaged")
        self.assertEqual((current["version"], current["code"]), (1, RULE_V1))
        self.assertEqual((self.history / "1.json").read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
