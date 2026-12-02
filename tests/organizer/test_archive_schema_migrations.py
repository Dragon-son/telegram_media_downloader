"""Emby archive metadata migrations are pure, versioned transformations."""
import copy
import unittest

from plugins.emby.migrations import migrate_archive
from organizer.packages import PackageCatalog


class ArchiveMigrationTests(unittest.TestCase):
    def test_empty_legacy_values_become_schema_one(self):
        self.assertEqual(migrate_archive(None), {"schema_version": 1})
        self.assertEqual(migrate_archive({}), {"schema_version": 1})

    def test_unversioned_and_version_zero_data_keep_all_keys_without_mutating_input(self):
        legacy = {"rating": "PG-13", "nested": {"x": [1]}}
        before = copy.deepcopy(legacy)
        self.assertEqual(migrate_archive(legacy), {**legacy, "schema_version": 1})
        self.assertEqual(legacy, before)
        zero = {"schema_version": 0, "rating": "R", "layout": {"directory": "unchanged"}}
        before_zero = copy.deepcopy(zero)
        self.assertEqual(migrate_archive(zero), {**zero, "schema_version": 1})
        self.assertEqual(zero, before_zero)

    def test_current_schema_is_copied_and_future_or_malformed_version_rejected(self):
        current = {"schema_version": 1, "card": {"title": "Film"}}
        migrated = migrate_archive(current)
        self.assertEqual(migrated, current)
        self.assertIsNot(migrated, current)
        for invalid in (
            {"schema_version": 2, "card": {}},
            {"schema_version": -1},
            {"schema_version": True},
            {"schema_version": "1"},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                migrate_archive(invalid)

    def test_provider_projection_calls_schema_migration(self):
        package = PackageCatalog().get("emby")
        self.assertIsNotNone(package)
        assert package is not None
        projection = package.hooks.project_archive(
            {"title": "Film", "author": "", "plot": "", "metadata": {"rating": "PG-13"}},
            {}, {"poster_url": None},
        )
        self.assertEqual(projection["schema_version"], 1)
        self.assertEqual(projection["card"]["metadata"], {"rating": "PG-13"})
        with self.assertRaises(ValueError):
            package.hooks.project_archive(
                {"title": "Film", "author": "", "plot": "", "metadata": {"schema_version": 2}},
                {}, {},
            )

    def test_metadata_conversion_does_not_claim_to_relocate_media(self):
        data = {"version": 0, "layout": {"directory": "existing/film"}, "media": ["existing/film/movie.mkv"]}
        result = migrate_archive(data)
        self.assertEqual(result["layout"], data["layout"])
        self.assertEqual(result["media"], data["media"])
        self.assertEqual(data["version"], 0)


if __name__ == "__main__":
    unittest.main()
