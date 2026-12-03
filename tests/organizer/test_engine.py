"""Domain acceptance tests; no Telegram, containers, or non-stdlib packages."""
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

from organizer import OrganizerEngine, OrganizerError, PluginValidationError, PluginTimeoutError, RuleMatchSkip


TEXT_PLUGIN = '''import json

def parse(message, options):
    return {"metadata": {"title": message["caption"].splitlines()[0], "author": "自定义", "plot": message["caption"]}, "items": []}

def plan(message, parsed, options):
    return {"items": [{"key": "note", "title": parsed["metadata"]["title"], "directory": "自定义/笔记", "files": [{"path": "note.txt", "text": message["caption"], "role": "note"}, {"path": "source.json", "text": json.dumps(message, ensure_ascii=False), "role": "json"}]}]}
'''


class EngineCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="organizer-tests-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.engine = OrganizerEngine(self.root / "state")
        self.output = self.root / "output"
        self.message = {
            "chat_id": -100123,
            "chat_title": "测试频道",
            "message_id": 42,
            "media_group_id": "album-42",
            "caption": "\n春日 & <风>\n社区作者： #小智\n第一行 <测试> & 花\n第二行\n\n第四行",
            "date": "2026-11-30T10:00:00+08:00",
            "source_url": "https://t.me/example/42",
            "media": [
                {"id": 1, "type": "video", "file_name": "a.MKV", "size": 12},
                {"id": 2, "type": "photo", "file_name": "cover.jpg", "size": 8},
            ],
            "api_hash": "DO-NOT-LEAK",
            "session": {"secret": "DO-NOT-LEAK"},
        }
        self.video = self.root / "a.MKV"
        self.video.write_bytes(b"video-data12")
        self.poster = self.root / "cover.jpg"
        self.poster.write_bytes(b"jpegdata")
        self.paths = {"1": self.video, "2": self.poster}

    def organize(self, **kwargs):
        return self.engine.organize("emby", kwargs.pop("message", self.message), kwargs.pop("paths", self.paths), kwargs.pop("output", self.output), **kwargs)

    def test_preview_author_plot_and_no_side_effect(self):
        result = self.engine.preview("emby", self.message)
        self.assertEqual(result["metadata"], {"title": "春日 & <风>", "author": "小智", "plot": "第一行 <测试> & 花\n第二行\n\n第四行"})
        self.assertEqual(result["items"][0]["video_id"], "1")
        self.assertEqual(result["items"][0]["poster_id"], "2")
        self.assertFalse(self.output.exists())

    def test_arbitrary_plot_tag_and_sender_are_not_author(self):
        message = copy.deepcopy(self.message)
        message["caption"] = "作品\n简介 #不是作者\n正文 #也不是作者"
        message["sender"] = "sender-is-not-author"
        # The explicit matcher must not treat body tags or sender as authors.
        decision = self.engine.match("emby", message)
        self.assertEqual(decision["status"], "unmatched")
        metadata = decision.get("metadata", {})
        assert isinstance(metadata, dict)
        self.assertEqual(metadata.get("author", ""), "")
        for operation in (
            lambda: self.engine.preview("emby", message),
            lambda: self.organize(message=message),
        ):
            with self.assertRaises(RuleMatchSkip) as skipped:
                operation()
            self.assertEqual(skipped.exception.decision["status"], "unmatched")
        self.assertFalse(self.output.exists())
        self.assertEqual(self.video.read_bytes(), b"video-data12")

    def test_multiple_videos_independent_movies_original_extensions(self):
        message = copy.deepcopy(self.message)
        message["media"].append({"id": "3", "type": "video", "file_name": "b.mp4", "size": 7})
        second = self.root / "b.mp4"
        second.write_bytes(b"video-3")
        result = self.organize(message=message, paths={**self.paths, "3": second})
        self.assertEqual([item["title"] for item in result["items"]], ["春日 & <风> 第一部", "春日 & <风> 第二部"])
        self.assertEqual([Path(item["video"]).suffix for item in result["items"]], [".MKV", ".mp4"])
        self.assertEqual([Path(item["video"]).name for item in result["items"]], ["春日 & _风_ 第一部.MKV", "春日 & _风_ 第二部.mp4"])
        self.assertEqual([Path(item["video"]).read_bytes() for item in result["items"]], [self.video.read_bytes(), second.read_bytes()])
        self.assertEqual(Path(result["items"][0]["directory"]).parent.name, "小智")
        for item in result["items"]:
            self.assertEqual(Path(item["poster"]).name, "poster.jpg")
            self.assertTrue(Path(item["nfo"]).is_file())

    def test_nfo_xml_escaping_and_sanitized_original_message(self):
        result = self.organize()
        item = result["items"][0]
        xml = ET.parse(item["nfo"]).getroot()
        self.assertEqual(xml.findtext("title"), "春日 & <风>")
        self.assertEqual(xml.findtext("director"), "小智")
        self.assertEqual(xml.findtext("actor/name"), "小智")
        self.assertEqual(xml.findtext("plot"), "第一行 <测试> & 花\n第二行\n\n第四行")
        self.assertIsNone(xml.find("uniqueid"))
        directory = Path(item["directory"])
        self.assertEqual((directory / "message.txt").read_text(), self.message["caption"])
        saved = json.loads((directory / "message.json").read_text())
        self.assertEqual(saved["chat_id"], -100123)
        self.assertEqual(saved["media"][0]["id"], "1")
        self.assertNotIn("api_hash", saved)
        self.assertNotIn("session", saved)
        self.assertNotIn("DO-NOT-LEAK", json.dumps(result))

    def test_nfo_rating_and_message_date_metadata(self):
        result = self.organize(options={"rating": "PG-13"})
        xml = ET.parse(result["items"][0]["nfo"])
        self.assertEqual("PG-13", xml.findtext("customrating"))
        self.assertIsNone(xml.find("rating"))
        self.assertEqual("2026-11-30", xml.findtext("premiered"))
        self.assertEqual("2026", xml.findtext("year"))

        without_metadata = copy.deepcopy(self.message)
        without_metadata["date"] = "not-a-date"
        result = self.organize(message=without_metadata, options={"rating": ""}, output=self.output / "without")
        xml = ET.parse(result["items"][0]["nfo"])
        self.assertIsNone(xml.find("rating"))
        self.assertIsNone(xml.find("premiered"))
        self.assertIsNone(xml.find("year"))

    def test_generic_text_json_archiver_needs_no_media_or_emby(self):
        self.engine.plugins.create("notes", "文本归档", "notes.py", TEXT_PLUGIN)
        message = {"chat_id": "notes", "message_id": 1, "caption": "记录标题\n记录正文", "media": [], "password": "hidden"}
        preview = self.engine.preview("notes", message)
        result = self.engine.organize("notes", message, {}, self.output)
        self.assertEqual(preview["metadata"]["author"], "自定义")
        directory = Path(result["items"][0]["directory"])
        self.assertEqual((directory / "note.txt").read_text(), message["caption"])
        self.assertNotIn("password", json.loads((directory / "source.json").read_text()))
        self.assertFalse(list(directory.glob("*.nfo")))

    def test_idempotent_rerun_and_metadata_refresh_without_downloads(self):
        first = self.organize()
        original = first["items"][0]
        inode = Path(original["video"]).stat().st_ino
        again = self.organize()
        self.assertEqual(again["items"][0]["directory"], original["directory"])
        self.assertEqual(Path(again["items"][0]["video"]).stat().st_ino, inode)
        self.video.unlink()
        self.poster.unlink()
        changed = copy.deepcopy(self.message)
        changed["caption"] = "新标题\n社区作者： #小智\n更新\n文案"
        refreshed = self.organize(message=changed, paths={})["items"][0]
        self.assertEqual(refreshed["directory"], original["directory"])
        self.assertEqual(Path(refreshed["video"]).stat().st_ino, inode)
        self.assertEqual(Path(refreshed["video"]).name, "新标题.MKV")
        self.assertNotEqual(refreshed["video"], original["video"])
        self.assertFalse(Path(original["video"]).exists())
        self.assertEqual(ET.parse(refreshed["nfo"]).findtext("title"), "新标题")
        self.assertEqual(ET.parse(refreshed["nfo"]).findtext("plot"), "更新\n文案")
        self.assertEqual(Path(refreshed["video"]).read_bytes(), b"video-data12")

    def test_same_title_different_post_never_overwrites(self):
        first = self.organize()["items"][0]
        message = copy.deepcopy(self.message)
        message["media_group_id"] = "album-other"
        message["message_id"] = 99
        second = self.organize(message=message)["items"][0]
        self.assertNotEqual(first["directory"], second["directory"])
        self.assertTrue(Path(first["directory"]).is_dir())
        self.assertEqual(self.organize(message=message)["items"][0]["directory"], second["directory"])

    def test_missing_poster_or_video_never_publishes(self):
        for paths in ({"1": self.video}, {"2": self.poster}):
            with self.subTest(paths=list(paths)):
                with self.assertRaises(OrganizerError):
                    self.organize(paths=paths)
                self.assertFalse(list(self.output.rglob("*.nfo")))

    def test_missing_photo_in_message_is_rejected(self):
        message = copy.deepcopy(self.message)
        message["media"] = message["media"][:1]
        with self.assertRaises(OrganizerError):
            self.organize(message=message)

    def test_incomplete_size_and_partial_name_never_publish(self):
        self.video.write_bytes(b"short")
        with self.assertRaises(OrganizerError):
            self.organize()
        self.video.write_bytes(b"video-data12")
        part = self.root / "a.MKV.part"
        self.video.rename(part)
        with self.assertRaises(OrganizerError):
            self.organize(paths={"1": part, "2": self.poster})
        self.assertFalse(list(self.output.rglob("*.nfo")))

    def test_full_album_required_even_if_poster_unused(self):
        message = copy.deepcopy(self.message)
        message["media"].append({"id": "another-photo", "type": "photo", "size": 5})
        with self.assertRaises(OrganizerError):
            self.organize(message=message)
        self.assertFalse(list(self.output.rglob("*.nfo")))

    def test_hardlink_fallback_copy_preserves_source(self):
        with mock.patch("organizer._filesystem.os.link", side_effect=OSError(18, "Cross-device link")):
            item = self.organize()["items"][0]
        self.assertEqual(Path(item["video"]).read_bytes(), self.video.read_bytes())
        self.assertNotEqual(Path(item["video"]).stat().st_ino, self.video.stat().st_ino)
        self.assertEqual(self.video.read_bytes(), b"video-data12")

    def test_second_staging_failure_publishes_no_entries(self):
        from organizer._filesystem import SecureFS
        transfer = SecureFS.transfer
        calls = []
        def fail_after_one(fs, *args, **kwargs):
            calls.append(1)
            if len(calls) == 2:
                raise OSError("injected disk failure")
            return transfer(fs, *args, **kwargs)
        with mock.patch.object(SecureFS, "transfer", fail_after_one):
            with self.assertRaises(OrganizerError):
                self.organize()
        self.assertFalse(list(self.output.rglob("*.nfo")))
        self.assertTrue(self.video.exists())

    def test_unicode_directory_names_are_byte_bounded(self):
        message = copy.deepcopy(self.message)
        message["caption"] = "好😀" * 200 + "\n社区作者： #" + "小智" * 100 + "\n正文"
        item = self.organize(message=message)["items"][0]
        directory = Path(item["directory"])
        self.assertLessEqual(len(directory.name.encode("utf-8")), 240)
        self.assertLessEqual(len(directory.parent.name.encode("utf-8")), 240)
        self.assertTrue(Path(item["video"]).is_file())

    def test_chinese_title_video_name_matches_preview_and_actual_layout(self):
        message = copy.deepcopy(self.message)
        message["caption"] = "黄昏纪事（上）\n社区作者： #小智\n正文"
        message["media"][0]["file_name"] = "original.mp4"
        preview = self.engine.preview("emby", message)
        planned_video = next(file for file in preview["items"][0]["files"] if file["role"] == "video")
        self.assertEqual(planned_video["path"], "黄昏纪事（上）.mp4")
        planned_nfo = next(file for file in preview["items"][0]["files"] if file["role"] == "nfo")
        self.assertEqual(planned_nfo["path"], "黄昏纪事（上）.nfo")
        item = self.organize(message=message)["items"][0]
        directory = self.output / "小智" / "黄昏纪事（上）"
        self.assertEqual(Path(item["video"]), directory / "黄昏纪事（上）.mp4")
        self.assertEqual(Path(item["video"]).read_bytes(), self.video.read_bytes())
        self.assertEqual({path.name for path in directory.iterdir()}, {
            "黄昏纪事（上）.mp4", "poster.jpg", "黄昏纪事（上）.nfo", "message.txt", "message.json", ".organizer-item.json",
        })
        self.assertEqual(Path(item["nfo"]).name, "黄昏纪事（上）.nfo")
        self.assertEqual(Path(item["poster"]).read_bytes(), self.poster.read_bytes())

    def test_title_video_filename_sanitizes_illegal_characters_and_traversal(self):
        titles = [
            ("春日/风", "春日_风.MKV"),
            ("../越界\\目录", "_越界_目录.MKV"),
            ('C:\\春日/作品:*?"<>|\x00\x01\x7f. ', None),
            ("..", "未命名作品.MKV"),
            ("CON", "_CON.MKV"),
        ]
        for index, (title, expected_name) in enumerate(titles):
            with self.subTest(title=title):
                message = copy.deepcopy(self.message)
                message["media_group_id"] = "unsafe-title-" + str(index)
                message["caption"] = title + "\n社区作者： #小智\n正文"
                item = self.organize(message=message)["items"][0]
                video = Path(item["video"])
                directory = Path(item["directory"])
                if expected_name is not None:
                    self.assertEqual(video.name, expected_name)
                self.assertNotRegex(video.name, r'[<>:"/\\|?*\x00-\x1f\x7f]')
                self.assertEqual(video.stem, video.stem.strip(" ."))
                self.assertNotIn(video.stem, {"", ".", ".."})
                self.assertEqual(video.suffix, ".MKV")
                self.assertEqual(video.parent, directory)
                self.assertEqual(directory.parent, self.output / "小智")
                self.assertTrue(video.resolve().is_relative_to(self.output.resolve()))
                self.assertEqual(video.read_bytes(), self.video.read_bytes())
                self.assertTrue((directory / (video.stem + ".nfo")).is_file())
                self.assertTrue((directory / "poster.jpg").is_file())
        self.assertEqual(self.video.read_bytes(), b"video-data12")

    def test_long_utf8_title_video_names_are_bounded_deterministic_and_distinct(self):
        videos = []
        for index, ending in enumerate(("甲", "乙")):
            message = copy.deepcopy(self.message)
            title = "好😀" * 200 + ending
            message["caption"] = title + "\n社区作者： #小智\n正文"
            message["media_group_id"] = "long-title-" + str(index)
            message["media"][0]["file_name"] = "source.AbCdEfGhIjKlMnOp"
            preview = self.engine.preview("emby", message)
            planned_video = next(file for file in preview["items"][0]["files"] if file["role"] == "video")
            item = self.organize(message=message)["items"][0]
            video = Path(item["video"])
            self.assertEqual(video.name, planned_video["path"])
            self.assertEqual(video.suffix, ".AbCdEfGhIjKlMnOp")
            self.assertLessEqual(len(video.name.encode("utf-8")), 240)
            self.assertEqual(video.name.encode("utf-8").decode("utf-8"), video.name)
            self.assertNotIn("\ufffd", video.name)
            self.assertTrue(video.stem.startswith("好😀"))
            self.assertRegex(video.stem, r"~[0-9a-f]{10}$")
            self.assertEqual(video.read_bytes(), self.video.read_bytes())
            self.assertEqual(ET.parse(item["nfo"]).findtext("title"), title)
            inode = video.stat().st_ino
            rerun = self.organize(message=message, paths={})["items"][0]
            self.assertEqual(Path(rerun["video"]), video)
            self.assertEqual(Path(rerun["video"]).stat().st_ino, inode)
            videos.append(video)
        self.assertNotEqual(videos[0].name, videos[1].name)

    def test_new_default_does_not_overwrite_initialized_legacy_script(self):
        current = self.engine.plugins.get("emby")
        legacy_code = current["code"].replace(
            'safe_component(item["title"], "未命名作品") + extension', '"movie" + extension',
        )
        self.assertNotEqual(legacy_code, current["code"])
        legacy = self.engine.plugins.update("emby", legacy_code)
        working_script = self.root / "state/data/plugins/emby/settings/emby.py"
        saved = working_script.read_bytes()
        restarted = OrganizerEngine(self.root / "state")
        restored = restarted.plugins.get("emby")
        self.assertEqual(restored["code"], legacy["code"])
        self.assertEqual(restored["version"], legacy["version"])
        self.assertEqual(working_script.read_bytes(), saved)
        old_output = restarted.organize("emby", self.message, self.paths, self.output / "legacy")
        self.assertEqual(Path(old_output["items"][0]["video"]).name, "movie.MKV")
        fresh = OrganizerEngine(self.root / "fresh-state")
        new_output = fresh.organize("emby", self.message, self.paths, self.output / "fresh")
        self.assertEqual(Path(new_output["items"][0]["video"]).name, "春日 & _风_.MKV")


class RegistryCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="organizer-registry-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.engine = OrganizerEngine(self.root / "state", timeout=0.5)
        self.message = {"chat_id": 1, "message_id": 1, "caption": "Test", "media": []}

    def test_stable_id_rename_version_pin_and_rollback(self):
        original = self.engine.plugins.create("stable-id", "First", "first.py", TEXT_PLUGIN)
        pinned = original["version"]
        renamed = self.engine.plugins.rename("stable-id", "Renamed", "renamed.py")
        self.assertEqual(renamed["id"], "stable-id")
        self.assertEqual(self.engine.plugins.get("stable-id")["filename"], "renamed.py")
        edited = TEXT_PLUGIN.replace('"自定义"', '"新版"')
        updated = self.engine.plugins.update("stable-id", edited, expected_version=renamed["version"])
        self.assertEqual(self.engine.preview("stable-id", self.message)["metadata"]["author"], "新版")
        preview = self.engine.preview("stable-id", self.message, {"plugin_version": pinned})
        self.assertEqual(preview["plugin_version"], pinned)
        self.assertEqual(preview["metadata"]["author"], "自定义")
        run = self.engine.organize("stable-id", self.message, {}, self.root / "out", {"plugin_version": pinned})
        self.assertEqual(run["plugin_version"], pinned)
        rollback = self.engine.plugins.rollback("stable-id", pinned)
        self.assertGreater(rollback["version"], updated["version"])
        self.assertEqual(rollback["code"], TEXT_PLUGIN)
        self.assertEqual(rollback["filename"], "renamed.py")
        with self.assertRaises(OrganizerError):
            self.engine.plugins.update("stable-id", edited, expected_version=pinned)
        self.assertNotIn("code", self.engine.plugins.list()[0])

    def test_restart_does_not_replace_customized_emby(self):
        changed = TEXT_PLUGIN
        self.engine.plugins.update("emby", changed)
        restarted = OrganizerEngine(self.root / "state")
        self.assertEqual(restarted.plugins.get("emby")["code"], changed)

    def test_validation_never_executes_and_rejects_capability_escape(self):
        invalid = [
            "import os\n" + TEXT_PLUGIN,
            TEXT_PLUGIN.replace('message["caption"]', 'open("/etc/passwd").read()'),
            TEXT_PLUGIN.replace('message["caption"]', '(1).__class__'),
            TEXT_PLUGIN.replace('message["caption"]', '"{0.__class__}".format(1)'),
            TEXT_PLUGIN.replace('import json', 'from json import __builtins__'),
        ]
        for code in invalid:
            with self.subTest(code=code[:80]):
                self.assertFalse(self.engine.plugins.validate(code)["valid"])
                with self.assertRaises(PluginValidationError):
                    self.engine.plugins.create("unsafe", "Unsafe", "unsafe.py", code)
        looping = "while True:\n    pass\n" + TEXT_PLUGIN
        self.assertTrue(self.engine.plugins.validate(looping)["valid"])

    def test_timeout_does_not_hang_or_publish(self):
        code = TEXT_PLUGIN.replace('return {"metadata":', 'while True:\n        pass\n    return {"metadata":', 1)
        self.engine.plugins.create("loop", "Loop", "loop.py", code)
        with self.assertRaises(PluginTimeoutError):
            self.engine.organize("loop", self.message, {}, self.root / "out")
        self.assertFalse((self.root / "out").exists())

    def test_traversal_and_duplicate_plan_paths_rejected(self):
        for index, directory in enumerate(("../escape", "/absolute", "x/../../escape", "x\\escape", "C:/escape", ".organizer/escape")):
            code = TEXT_PLUGIN.replace('"自定义/笔记"', repr(directory))
            plugin_id = "path-" + str(index)
            self.engine.plugins.create(plugin_id, "Bad", plugin_id + ".py", code)
            with self.subTest(directory=directory):
                with self.assertRaises(OrganizerError):
                    self.engine.organize(plugin_id, self.message, {}, self.root / "out")
        code = TEXT_PLUGIN.replace('"source.json"', '"note.txt"')
        self.engine.plugins.create("duplicate", "Dup", "dup.py", code)
        with self.assertRaises(OrganizerError):
            self.engine.organize("duplicate", self.message, {}, self.root / "out")

    def test_output_and_parent_symlink_escape_rejected(self):
        self.engine.plugins.create("notes", "Notes", "notes.py", TEXT_PLUGIN)
        outside = self.root / "outside"
        outside.mkdir()
        output = self.root / "out"
        output.mkdir()
        (output / "自定义").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OrganizerError):
            self.engine.organize("notes", self.message, {}, output)
        alias = self.root / "alias"
        alias.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(OrganizerError):
            self.engine.organize("notes", self.message, {}, alias / "new-output")
        self.assertEqual(list(outside.iterdir()), [])

    def test_filename_and_id_preserved_not_normalized(self):
        for plugin_id, filename in (("../x", "x.py"), ("ok", "../x.py"), ("bad id", "x.py")):
            with self.assertRaises(OrganizerError):
                self.engine.plugins.create(plugin_id, "Bad", filename, TEXT_PLUGIN)


if __name__ == "__main__":
    unittest.main()
