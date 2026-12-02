"""Plugin package discovery, allowlisted resources, and isolated JSON storage."""
import json
import tempfile
from pathlib import Path
import unittest

from organizer.errors import OrganizerError
from organizer.packages import PackageCatalog


class PackageCatalogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="package-catalog-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "packages"
        self.package = self.root / "notes"
        (self.package / "defaults").mkdir(parents=True)
        (self.package / "assets").mkdir()
        (self.package / "assets" / "main.js").write_text("window.notes = true;", encoding="utf-8")
        (self.package / "defaults" / "options.json").write_text('{"prefix":""}', encoding="utf-8")
        (self.package / "provider.py").write_text(
            "def validate_options(value):\n    return value\n", encoding="utf-8"
        )
        (self.package / "manifest.json").write_text(json.dumps({
            "id": "notes", "name": "Notes", "package_version": "1.0.0",
            "api_version": 1, "schema_version": 1, "backend": "provider.py",
            "legacy_owner": True,
            "assets": {"scripts": ["assets/main.js"], "styles": []},
            "capabilities": ["test"],
            "channel_fields": [{"key": "prefix", "type": "text", "default": ""}],
        }), encoding="utf-8")
        self.catalog = PackageCatalog(self.root)

    def test_package_descriptor_hooks_assets_and_allowlist(self):
        package = self.catalog.get("notes")
        self.assertIsNotNone(package)
        assert package is not None
        descriptor = self.catalog.list()[0]
        self.assertEqual(descriptor["assets"]["scripts"], [
            "/api/organizer/plugin-packages/notes/assets/assets/main.js"
        ])
        self.assertTrue(package.asset("assets/main.js").is_file())
        with self.assertRaises(OrganizerError):
            package.asset("provider.py")
        with self.assertRaises(OrganizerError):
            package.asset("../outside.js")
        self.assertEqual(package.hooks.validate_options({"prefix": "x"}), {"prefix": "x"})

    def test_explicit_owner_wins_and_invalid_ids_never_fall_back(self):
        self.assertEqual(self.catalog.owner({"plugin_id": "notes"}), "notes")
        self.assertIsNone(self.catalog.owner({"plugin_id": "../emby"}))
        self.assertIsNone(self.catalog.owner({"plugin_id": "missing"}))
        self.assertEqual(self.catalog.owner({}, {"plugin_id": "notes"}), "notes")
        self.assertEqual(self.catalog.owner({}), "notes")

    def test_data_seeds_defaults_once_and_reads_back_writes(self):
        package = self.catalog.get("notes")
        assert package is not None
        data = package.data(Path(self.temp.name) / "state")
        data.ensure()
        for bucket in ("settings", "generated", "state"):
            self.assertTrue((data.root / bucket).is_dir())
        self.assertEqual(data.read_json("settings", "options.json"), {"prefix": ""})
        self.assertEqual(data.write_json("settings", "options.json", {"prefix": "saved"}), {"prefix": "saved"})
        # Defaults must not overwrite saved values on later ensure calls.
        data.ensure()
        self.assertEqual(data.read_json("settings", "options.json"), {"prefix": "saved"})

    def test_data_refuses_traversal_and_symlink_targets(self):
        package = self.catalog.get("notes")
        assert package is not None
        data = package.data(Path(self.temp.name) / "state")
        with self.assertRaises(OrganizerError):
            data.write_json("settings", "../escape.json", {})
        data.ensure()
        outside = Path(self.temp.name) / "outside.json"
        outside.write_text("{}", encoding="utf-8")
        (data.root / "settings" / "linked.json").symlink_to(outside)
        with self.assertRaises((OrganizerError, OSError)):
            data.write_json("settings", "linked.json", {"bad": True})
        self.assertEqual(outside.read_text(encoding="utf-8"), "{}")

    def test_repository_emby_defaults_are_real_and_package_wide(self):
        package = PackageCatalog().get("emby")
        self.assertIsNotNone(package)
        assert package is not None
        rating = package.manifest["channel_fields"][0]
        self.assertEqual((rating["key"], rating["legacy_key"], rating["type"], rating["default"]),
                         ("rating", "rating", "select", ""))
        self.assertTrue(all(isinstance(item, dict) and {"value", "label"} <= set(item)
                            for item in rating["options"]))
        self.assertEqual([item["value"] for item in rating["options"]],
                         ["", "G", "PG", "PG-13", "R", "NC-17", "TV-Y", "TV-Y7", "TV-G", "TV-PG", "TV-14", "TV-MA"])
        with tempfile.TemporaryDirectory(prefix="emby-defaults-") as temp:
            data = package.data(Path(temp) / "state")
            self.assertEqual(data.read_json("settings", "options.json"), {"rating": ""})
            self.assertEqual(package.asset("editor/editor.js").name, "editor.js")
            self.assertEqual(package.asset("archive-card/archive-card.js").name, "archive-card.js")


if __name__ == "__main__":
    unittest.main()
