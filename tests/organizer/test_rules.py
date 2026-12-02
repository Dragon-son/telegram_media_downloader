"""Registry persistence, immutable versions, and capability-reduction tests."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from organizer import OrganizerEngine, OrganizerError, PluginExecutionError, PluginTimeoutError, PluginNotFoundError
from organizer.packages import PackageCatalog
from organizer._runner import run_rule
from test_engine import TEXT_PLUGIN


class RuleBoundaryCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="organizer-boundary-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.engine = OrganizerEngine(self.root / "state", timeout=0.5)
        self.message = {"chat_id": "channel", "message_id": 3, "caption": "标题", "media": []}
        self.engine.plugins.create("notes", "Notes", "notes.py", TEXT_PLUGIN)

    def test_separate_plan_phase_is_editable_and_versioned(self):
        original = self.engine.preview("notes", self.message)
        new_code = TEXT_PLUGIN.replace('"自定义/笔记"', '"全新/JSON归档"').replace('"note.txt"', '"caption.md"')
        revised = self.engine.plugins.update("notes", new_code)
        result = self.engine.organize("notes", self.message, {}, self.root / "out")
        self.assertEqual(Path(result["items"][0]["directory"]).name, "JSON归档")
        self.assertTrue((Path(result["items"][0]["directory"]) / "caption.md").is_file())
        self.assertEqual(result["plugin_version"], revised["version"])
        pinned = self.engine.preview("notes", self.message, {"plugin_version": original["plugin_version"]})
        self.assertEqual(pinned["items"][0]["directory"], "自定义/笔记")

    def test_unsaved_disk_edits_are_adopted_not_overwritten_on_restart(self):
        working = self.root / "state/data/plugins/notes/settings/notes.py"
        working.write_text(TEXT_PLUGIN.replace('"自定义"', '"磁盘编辑"'), encoding="utf-8")
        restarted = OrganizerEngine(self.root / "state")
        result = restarted.preview("notes", self.message)
        self.assertEqual(result["metadata"]["author"], "磁盘编辑")
        self.assertGreater(result["plugin_version"], 1)

    def test_fresh_state_has_no_optional_emby_plugin(self):
        packages = self.root / "optional-packages"
        package = packages / "emby"
        package.mkdir(parents=True)
        (package / "manifest.json").write_text(json.dumps({
            "id": "emby", "default_rule": {
                "path": "defaults/absent.py", "filename": "emby.py", "name": "Optional rule",
            },
        }), encoding="utf-8")
        fresh = OrganizerEngine(self.root / "fresh", packages=PackageCatalog(packages))
        self.assertEqual([], fresh.plugins.list())
        with self.assertRaises(PluginNotFoundError):
            fresh.plugins.get("emby")

    def test_existing_emby_script_without_registry_is_adopted(self):
        state = self.root / "adopt"
        scripts = state / "plugins/scripts"
        scripts.mkdir(parents=True)
        (scripts / "emby.py").write_text(TEXT_PLUGIN, encoding="utf-8")
        engine = OrganizerEngine(state)
        self.assertEqual(engine.plugins.get("emby")["code"], TEXT_PLUGIN)

    def test_invalid_disk_edit_does_not_break_pinned_job_and_rollback_repairs(self):
        current = self.engine.plugins.get("notes")
        working = self.root / "state/data/plugins/notes/settings/notes.py"
        working.write_text("import os\n", encoding="utf-8")
        with self.assertRaises(OrganizerError):
            self.engine.preview("notes", self.message)
        result = self.engine.preview("notes", self.message, {"plugin_version": current["version"]})
        self.assertEqual(result["metadata"]["author"], "自定义")
        self.engine.plugins.rollback("notes", current["version"])
        self.assertEqual(self.engine.plugins.get("notes")["code"], TEXT_PLUGIN)

    def test_version_remains_fixed_if_rule_is_edited_during_execution(self):
        current = self.engine.plugins.get("notes")
        edited = TEXT_PLUGIN.replace('"自定义"', '"未来版本"')
        def edit_after_snapshot(code, message, options, state, timeout):
            self.engine.plugins.update("notes", edited)
            return run_rule(code, message, options, state, timeout)
        with mock.patch("organizer.engine.run_rule", side_effect=edit_after_snapshot):
            result = self.engine.preview("notes", self.message)
        self.assertEqual(result["plugin_version"], current["version"])
        self.assertEqual(result["metadata"]["author"], "自定义")
        self.assertEqual(self.engine.preview("notes", self.message)["metadata"]["author"], "未来版本")

    def test_plan_timeout_and_memory_limit_never_publish(self):
        timeout_code = TEXT_PLUGIN.replace('def plan(message, parsed, options):', 'def plan(message, parsed, options):\n    while True:\n        pass')
        self.engine.plugins.create("plan-loop", "Loop", "plan-loop.py", timeout_code)
        with self.assertRaises(PluginTimeoutError):
            self.engine.organize("plan-loop", self.message, {}, self.root / "out")
        memory_code = TEXT_PLUGIN.replace('def plan(message, parsed, options):', 'def plan(message, parsed, options):\n    huge = "x" * 1000000000')
        self.engine.plugins.create("memory", "Memory", "memory.py", memory_code)
        with self.assertRaises(PluginExecutionError):
            self.engine.organize("memory", self.message, {}, self.root / "out")
        self.assertFalse((self.root / "out").exists())

    def test_payload_options_and_source_url_strip_secrets(self):
        code = TEXT_PLUGIN.replace('"author": "自定义"', '"author": json.dumps(options, sort_keys=True)')
        self.engine.plugins.update("notes", code)
        message = {**self.message, "source_url": "https://t.me/channel/3?token=hidden#session", "api_hash": "do-not-leak"}
        result = self.engine.organize("notes", message, {}, self.root / "out", {"custom": "yes", "password": "hidden", "nested": {"bot_token": "hidden", "visible": 1}})
        self.assertEqual(json.loads(result["metadata"]["author"]), {"custom": "yes", "nested": {"visible": 1}})
        saved = json.loads((Path(result["items"][0]["directory"]) / "source.json").read_text())
        self.assertEqual(saved["source_url"], "https://t.me/channel/3")
        self.assertNotIn("api_hash", saved)

    def test_worker_uses_isolated_python_minimal_environment_and_closed_fds(self):
        import organizer._runner as runner
        original = runner.subprocess.Popen
        with mock.patch.object(runner.subprocess, "Popen", wraps=original) as spawn:
            self.engine.preview("notes", self.message)
        args, kwargs = spawn.call_args
        self.assertIn("-I", args[0])
        self.assertIn("-S", args[0])
        self.assertEqual(set(kwargs["env"]), {"LANG", "LC_ALL"})
        self.assertTrue(kwargs["close_fds"])
        self.assertTrue(kwargs["start_new_session"])

    def test_state_and_script_symlinks_are_refused(self):
        outside = self.root / "outside"
        outside.mkdir()
        state_alias = self.root / "alias"
        state_alias.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OrganizerError):
            OrganizerEngine(state_alias)
        working = self.root / "state/data/plugins/notes/settings/notes.py"
        working.unlink()
        target = outside / "script.py"
        target.write_text(TEXT_PLUGIN, encoding="utf-8")
        working.symlink_to(target)
        with self.assertRaises(OrganizerError):
            self.engine.plugins.get("notes")
        with self.assertRaises(OrganizerError):
            self.engine.plugins.update("notes", TEXT_PLUGIN)
        self.assertEqual(target.read_text(), TEXT_PLUGIN)
        self.assertEqual([path.name for path in outside.iterdir()], ["script.py"])

    def test_frame_traceback_and_generator_introspection_are_forbidden(self):
        # Generator frames can otherwise expose the worker caller's globals,
        # even when dunder attributes/getattr/imports are blocked.
        for expression in (
            '(x for x in [1]).gi_frame',
            '(x for x in [1]).gi_code',
            'message.f_globals',
            'message.f_back',
            'message.tb_frame',
            'message.cr_frame',
            'message.ag_frame',
        ):
            code = TEXT_PLUGIN.replace('message["caption"]', expression)
            with self.subTest(expression=expression):
                self.assertFalse(self.engine.plugins.validate(code)["valid"])

    def test_duplicate_normalized_media_id_and_nonfinite_options_rejected(self):
        message = {**self.message, "media": [{"id": 1, "type": "video"}, {"id": "1", "type": "photo"}]}
        with self.assertRaises(OrganizerError):
            self.engine.preview("notes", message)
        with self.assertRaises(OrganizerError):
            self.engine.preview("notes", self.message, {"number": float("nan")})

    def test_worker_revalidates_even_if_validation_is_bypassed(self):
        code = "import os\n" + TEXT_PLUGIN
        with self.assertRaises(PluginExecutionError):
            run_rule(code, self.message, {}, str(self.root / "state"), 1)

    def test_unicode_script_filename_and_invalid_unicode_code(self):
        renamed = self.engine.plugins.rename("notes", "中文名称", "中文归档.py")
        self.assertEqual(renamed["id"], "notes")
        self.assertEqual(self.engine.plugins.get("notes")["filename"], "中文归档.py")
        self.assertFalse(self.engine.plugins.validate("\ud800")["valid"])
        self.assertTrue(self.engine.preview("notes", self.message)["items"])

    def test_snapshot_digest_is_checked_against_registered_history(self):
        import hashlib
        current = self.engine.plugins.get("notes")
        path = self.root / "state/data/plugins/notes/state/versions" / (str(current["version"]) + ".json")
        snapshot = json.loads(path.read_text())
        snapshot["code"] = TEXT_PLUGIN.replace('"自定义"', '"篡改"')
        snapshot["sha256"] = hashlib.sha256(snapshot["code"].encode()).hexdigest()
        path.write_text(json.dumps(snapshot), encoding="utf-8")
        with self.assertRaises(OrganizerError):
            self.engine.preview("notes", self.message, {"plugin_version": current["version"]})

    def test_import_alias_from_import_and_organize_plan_alias(self):
        code = TEXT_PLUGIN.replace("import json", "from json import dumps as encode").replace("json.dumps(message, ensure_ascii=False)", "encode(message, ensure_ascii=False)").replace("def plan(", "def organize_plan(")
        self.engine.plugins.update("notes", code)
        self.assertEqual(self.engine.preview("notes", self.message)["metadata"]["author"], "自定义")


if __name__ == "__main__":
    unittest.main()
