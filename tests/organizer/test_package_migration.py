"""Safe, idempotent migration from aggregate plugin storage."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor

from organizer.errors import OrganizerError, VersionConflictError
from organizer.packages import PackageCatalog
from organizer.plugins import PluginRegistry
from organizer._filesystem import SecureFS


CODE_V1 = '''def parse(message, options):
    return {"metadata": {"title": "old", "author": "", "plot": ""}, "items": []}

def plan(message, parsed, options):
    return {"items": []}
'''
CODE_V2 = CODE_V1.replace('"old"', '"new"')


def snapshot(plugin_id, version, code, filename):
    digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
    summary = {"version": version, "name": "Rule " + plugin_id, "filename": filename,
               "created_at": "2026-01-01T00:00:00+00:00", "sha256": digest}
    return {"id": plugin_id, **summary, "code": code}, summary


class PackageMigrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="plugin-migration-")
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name) / "state"
        self.catalog = PackageCatalog(Path(self.temp.name) / "empty-packages")
        self._write_legacy("notes", "notes.py", [CODE_V1, CODE_V2])
        self._write_legacy("second-rule", "second.py", [CODE_V1])

    def _write_legacy(self, plugin_id, filename, codes):
        summaries = []
        snapshots = []
        for version, code in enumerate(codes, 1):
            value, summary = snapshot(plugin_id, version, code, filename)
            summaries.append(summary)
            snapshots.append(value)
        active = summaries[-1]
        record = {"id": plugin_id, "name": "Rule " + plugin_id, "filename": filename,
                  "version": active["version"], "sha256": active["sha256"],
                  "updated_at": active["created_at"], "versions": summaries}
        with SecureFS(self.state) as fs:
            fs.write_bytes("plugins/scripts/" + filename, codes[-1].encode("utf-8"))
            for value in snapshots:
                fs.write_json("plugins/versions/{}/{}.json".format(plugin_id, value["version"]), value)
            index = fs.read_json("plugins/index.json", {"schema": 1, "plugins": {}})
            index["plugins"][plugin_id] = record
            fs.write_json("plugins/index.json", index)

    def test_all_rule_ids_and_history_move_to_active_namespaces_and_retain_backup(self):
        registry = PluginRegistry(self.state, catalog=self.catalog)
        self.assertEqual(registry.get("notes")["code"], CODE_V2)
        self.assertEqual(registry.get("second-rule")["code"], CODE_V1)
        self.assertEqual([item["id"] for item in registry.list()], ["notes", "second-rule"])
        self.assertEqual(registry.resolve("notes", 1)["code"], CODE_V1)
        self.assertEqual(registry.resolve("notes", 2)["sha256"], hashlib.sha256(CODE_V2.encode()).hexdigest())
        base = self.state / "data" / "plugins" / "notes"
        self.assertEqual((base / "settings" / "notes.py").read_text(encoding="utf-8"), CODE_V2)
        self.assertTrue((base / "state" / "registry.json").is_file())
        self.assertTrue((base / "state" / "versions" / "1.json").is_file())
        self.assertTrue((base / "generated").is_dir())
        self.assertTrue((self.state / "plugins" / "index.json").is_file())
        self.assertEqual((self.state / "plugins" / "scripts" / "notes.py").read_text(encoding="utf-8"), CODE_V2)
        revised = registry.update("notes", CODE_V1, expected_version=2)
        self.assertEqual(revised["version"], 3)
        with self.assertRaises(VersionConflictError):
            registry.update("notes", CODE_V2, expected_version=2)
        self.assertEqual(registry.resolve("notes", 2)["code"], CODE_V2)

    def test_partial_copy_retries_idempotently(self):
        old_snapshot, _ = snapshot("notes", 1, CODE_V1, "notes.py")
        base = self.state / "data" / "plugins" / "notes"
        (base / "settings").mkdir(parents=True)
        (base / "settings" / "notes.py").write_text(CODE_V2, encoding="utf-8")
        (base / "state" / "versions").mkdir(parents=True)
        (base / "state" / "versions" / "1.json").write_text(json.dumps(old_snapshot), encoding="utf-8")
        registry = PluginRegistry(self.state, catalog=self.catalog)
        self.assertEqual(registry.get("notes")["code"], CODE_V2)
        self.assertEqual(registry.resolve("notes", 1)["code"], CODE_V1)

    def test_conflicting_target_fails_closed_without_replacing_either_side(self):
        base = self.state / "data" / "plugins" / "notes" / "settings"
        base.mkdir(parents=True)
        base.joinpath("notes.py").write_text("user data", encoding="utf-8")
        with self.assertRaises(OrganizerError):
            PluginRegistry(self.state, catalog=self.catalog)
        self.assertEqual(base.joinpath("notes.py").read_text(encoding="utf-8"), "user data")
        self.assertTrue((self.state / "plugins" / "index.json").is_file())
        self.assertFalse((self.state / "data" / "plugins" / "notes" / "state" / "registry.json").exists())

    def test_migration_rejects_symlinked_legacy_script(self):
        with tempfile.TemporaryDirectory(prefix="plugin-symlink-") as other:
            source = self.state / "plugins" / "scripts" / "notes.py"
            source.unlink()
            target = Path(other) / "outside.py"
            target.write_text(CODE_V2, encoding="utf-8")
            source.symlink_to(target)
            with self.assertRaises((OrganizerError, OSError)):
                PluginRegistry(self.state, catalog=self.catalog)
            self.assertEqual(target.read_text(encoding="utf-8"), CODE_V2)

    def test_concurrent_initializers_serialize_migration(self):
        def initialize(_):
            return PluginRegistry(self.state, catalog=self.catalog).get("notes")["version"]
        with ThreadPoolExecutor(max_workers=4) as pool:
            versions = list(pool.map(initialize, range(8)))
        self.assertEqual(versions, [2] * 8)
        self.assertTrue((self.state / "data/plugins/notes/state/registry.json").is_file())

    def test_present_package_default_never_replaces_migrated_custom_history(self):
        package_root = Path(self.temp.name) / "packages" / "notes"
        (package_root / "defaults").mkdir(parents=True)
        (package_root / "manifest.json").write_text(json.dumps({
            "id": "notes", "legacy_owner": True,
            "default_rule": {"path": "defaults/rule.py", "filename": "notes.py", "name": "Package name"},
        }), encoding="utf-8")
        (package_root / "defaults/rule.py").write_text(CODE_V1, encoding="utf-8")
        catalog = PackageCatalog(package_root.parent)
        legacy = self.state / "plugins/versions/notes"
        before = {path.name: path.read_bytes() for path in legacy.iterdir()}
        registry = PluginRegistry(self.state, catalog=catalog)
        current = registry.get("notes")
        self.assertEqual((current["name"], current["version"], current["code"]), ("Rule notes", 2, CODE_V2))
        history = self.state / "data/plugins/notes/state/versions"
        self.assertEqual({path.name: path.read_bytes() for path in history.iterdir()}, before)
        revised = registry.update("notes", CODE_V1, name="Customized", filename="custom.py", expected_version=2)
        restarted = PluginRegistry(self.state, catalog=catalog)
        self.assertEqual(restarted.get("notes"), revised)
        self.assertEqual(restarted.resolve("notes", 1)["code"], CODE_V1)
        self.assertEqual(restarted.resolve("notes", 2)["code"], CODE_V2)
        for filename, payload in before.items():
            self.assertEqual((history / filename).read_bytes(), payload)
            self.assertEqual((legacy / filename).read_bytes(), payload)
        self.assertEqual((self.state / "plugins/scripts/notes.py").read_text(encoding="utf-8"), CODE_V2)
        self.assertFalse((self.state / "data/plugins/notes/settings/notes.py").exists())

    def test_declared_legacy_script_precedes_present_package_default(self):
        package_root = Path(self.temp.name) / "packages" / "adopted"
        (package_root / "defaults").mkdir(parents=True)
        (package_root / "manifest.json").write_text(json.dumps({
            "id": "adopted", "legacy_owner": True,
            "default_rule": {"path": "defaults/rule.py", "filename": "adopted.py", "name": "Adopted"},
        }), encoding="utf-8")
        (package_root / "defaults/rule.py").write_text(CODE_V1, encoding="utf-8")
        state = Path(self.temp.name) / "adopted-state"
        with SecureFS(state) as fs:
            fs.write_bytes("plugins/scripts/adopted.py", CODE_V2.encode("utf-8"))
        catalog = PackageCatalog(package_root.parent)
        registry = PluginRegistry(state, catalog=catalog)
        current = registry.get("adopted")
        self.assertEqual((current["version"], current["code"]), (1, CODE_V2))
        self.assertEqual(PluginRegistry(state, catalog=catalog).get("adopted"), current)
        self.assertEqual((state / "plugins/scripts/adopted.py").read_text(encoding="utf-8"), CODE_V2)
        self.assertEqual((state / "data/plugins/adopted/settings/adopted.py").read_text(encoding="utf-8"), CODE_V2)

    def test_active_disk_edits_do_not_readopt_modified_legacy_backups(self):
        registry = PluginRegistry(self.state, catalog=self.catalog)
        original = registry.get("notes")
        active = self.state / "data/plugins/notes/settings/notes.py"
        active.write_text(CODE_V1, encoding="utf-8")
        # The old path is recovery data, not active editor input after migration.
        legacy = self.state / "plugins/scripts/notes.py"
        legacy.write_text("import os\n", encoding="utf-8")
        restarted = PluginRegistry(self.state, catalog=self.catalog)
        self.assertEqual(restarted.get("notes")["code"], CODE_V1)
        self.assertEqual(restarted.get("notes")["version"], original["version"] + 1)
        self.assertEqual(restarted.resolve("notes", 2)["code"], CODE_V2)
        self.assertEqual(legacy.read_text(encoding="utf-8"), "import os\n")

    def test_package_declaration_controls_generic_legacy_rule_adoption(self):
        package_root = Path(self.temp.name) / "packages" / "declared"
        package_root.mkdir(parents=True)
        (package_root / "manifest.json").write_text(json.dumps({
            "id": "declared", "name": "Declared", "package_version": "1.0.0",
            "api_version": 1, "schema_version": 1, "legacy_owner": True,
            "default_rule": {"path": "defaults/rule.py", "filename": "declared.py", "name": "Declared legacy"},
            "assets": {"scripts": [], "styles": []},
        }), encoding="utf-8")
        state = Path(self.temp.name) / "declared-state"
        with SecureFS(state) as fs:
            fs.write_bytes("plugins/scripts/declared.py", CODE_V1.encode("utf-8"))
        registry = PluginRegistry(state, catalog=PackageCatalog(Path(self.temp.name) / "packages"))
        self.assertEqual(registry.get("declared")["code"], CODE_V1)
        self.assertEqual(registry.get("declared")["version"], 1)
        self.assertTrue((state / "data/plugins/declared/settings/declared.py").is_file())


if __name__ == "__main__":
    unittest.main()
