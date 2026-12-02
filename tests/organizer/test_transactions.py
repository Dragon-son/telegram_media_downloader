"""Failure injection and process-crash acceptance tests for publication."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from organizer import OrganizerEngine, OrganizerError
from organizer._filesystem import SecureFS


class TransactionCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="organizer-transactions-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.engine = OrganizerEngine(self.root / "state")
        self.out = self.root / "out"
        self.message = {"chat_id": 7, "message_id": 1, "media_group_id": "group", "caption": "作品\n社区作者： #作者\n旧正文", "media": [
            {"id": "1", "type": "video", "file_name": "a.mp4", "size": 3},
            {"id": "2", "type": "video", "file_name": "b.mov", "size": 3},
            {"id": "3", "type": "photo", "file_name": "p.jpg", "size": 3},
        ]}
        self.paths = {}
        for media in self.message["media"]:
            path = self.root / media["file_name"]
            path.write_bytes(b"123")
            self.paths[media["id"]] = str(path)

    def run_archive(self, message=None, paths=None):
        return self.engine.organize("emby", message or self.message, self.paths if paths is None else paths, self.out)

    def fail_second_publish(self, original):
        calls = []
        def injected(fs, source, target):
            if "/new/" in source and not target.startswith(".organizer/"):
                calls.append(target)
                if len(calls) == 2:
                    raise OSError("Injected publication failure")
            return original(fs, source, target)
        return injected

    def test_second_publish_failure_removes_every_new_movie(self):
        original = SecureFS.rename
        with mock.patch.object(SecureFS, "rename", self.fail_second_publish(original)):
            with self.assertRaises(OrganizerError):
                self.run_archive()
        self.assertEqual(list(self.out.rglob("*.nfo")), [])
        self.assertEqual(list((self.out / ".organizer/staging").iterdir()), [])
        self.assertTrue(all(Path(path).exists() for path in self.paths.values()))

    def test_failed_metadata_publish_restores_entire_previous_post(self):
        first = self.run_archive()
        original_nfos = {item["nfo"]: Path(item["nfo"]).read_bytes() for item in first["items"]}
        changed = copy.deepcopy(self.message)
        changed["caption"] = "作品\n社区作者： #作者\n新正文"
        with mock.patch.object(SecureFS, "rename", self.fail_second_publish(SecureFS.rename)):
            with self.assertRaises(OrganizerError):
                self.run_archive(message=changed, paths={})
        self.assertEqual({path: Path(path).read_bytes() for path in original_nfos}, original_nfos)
        with SecureFS(self.out) as fs:
            index = fs.read_json(".organizer/index.json")
        self.assertEqual(next(iter(index["archives"].values()))["metadata"]["plot"], "旧正文")

    def _crash_during_publish(self, message, paths):
        script = '''import json, os, sys
from organizer import OrganizerEngine
from organizer._filesystem import SecureFS
state, out, message, paths = json.loads(sys.argv[1])
original = SecureFS.rename
def crash(fs, source, target):
    result = original(fs, source, target)
    if "/new/" in source and not target.startswith(".organizer/"):
        os._exit(71)
    return result
SecureFS.rename = crash
OrganizerEngine(state).organize("emby", message, paths, out)
'''
        result = subprocess.run([sys.executable, "-c", script, json.dumps([str(self.root / "state"), str(self.out), message, paths])], capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 71, result.stderr.decode())

    def _recover(self):
        with SecureFS(self.out) as fs, fs.lock(".organizer/archive.lock"):
            self.engine._recover(fs, fs.read_json(".organizer/index.json", {"schema": 1, "archives": {}}))

    def test_real_process_crash_first_post_recovers_without_half_post(self):
        self._crash_during_publish(self.message, self.paths)
        self.assertEqual(len(list(self.out.rglob("*.nfo"))), 2)  # one public, one private staging
        self._recover()
        self.assertEqual(list(self.out.rglob("*.nfo")), [])
        self.assertEqual(len(self.run_archive()["items"]), 2)

    def test_real_process_crash_refresh_restores_previous_post(self):
        first = self.run_archive()
        old = {item["nfo"]: Path(item["nfo"]).read_bytes() for item in first["items"]}
        changed = copy.deepcopy(self.message)
        changed["caption"] = "作品\n社区作者： #作者\n新正文"
        self._crash_during_publish(changed, {})
        self._recover()
        self.assertEqual({path: Path(path).read_bytes() for path in old}, old)
        self.assertEqual(len(list(self.out.rglob("*.nfo"))), 2)

    def test_shrunken_album_cannot_delete_previously_archived_movies(self):
        first = self.run_archive()
        incomplete = copy.deepcopy(self.message)
        incomplete["media"] = [incomplete["media"][0], incomplete["media"][2]]
        with self.assertRaises(OrganizerError):
            self.run_archive(message=incomplete, paths={})
        for item in first["items"]:
            self.assertTrue(Path(item["video"]).is_file())
            self.assertTrue(Path(item["nfo"]).is_file())

    def test_real_process_crash_after_commit_retains_entire_new_post(self):
        self.run_archive()
        changed = copy.deepcopy(self.message)
        changed["caption"] = "作品\n社区作者： #作者\n新正文"
        script = '''import json, os, sys
from organizer import OrganizerEngine
from organizer._filesystem import SecureFS
state, out, message = json.loads(sys.argv[1])
original = SecureFS.write_json
def crash(fs, path, value):
    original(fs, path, value)
    if path == ".organizer/index.json":
        os._exit(73)
SecureFS.write_json = crash
OrganizerEngine(state).organize("emby", message, {}, out)
'''
        result = subprocess.run([sys.executable, "-c", script, json.dumps([str(self.root / "state"), str(self.out), changed])], capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 73, result.stderr.decode())
        self._recover()
        self.assertEqual(len(list(self.out.rglob("*.nfo"))), 2)
        self.assertEqual(list((self.out / ".organizer/staging").iterdir()), [])
        with SecureFS(self.out) as fs:
            index = fs.read_json(".organizer/index.json")
        self.assertEqual(next(iter(index["archives"].values()))["metadata"]["plot"], "新正文")

    def test_concurrent_posts_same_title_are_serialized_without_overwrite(self):
        from concurrent.futures import ThreadPoolExecutor
        second = copy.deepcopy(self.message)
        second["media_group_id"] = "second-source"
        second["message_id"] = 2
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.run_archive, message) for message in (self.message, second)]
            results = [future.result(timeout=10) for future in futures]
        directories = [item["directory"] for result in results for item in result["items"]]
        self.assertEqual(len(set(directories)), 4)
        nfos = [Path(item["nfo"]) for result in results for item in result["items"]]
        self.assertTrue(all(path.is_file() for path in nfos))
        self.assertEqual(len({path.name for path in nfos}), 2)

    def test_index_capacity_failure_rolls_back_new_post_and_keeps_old_index(self):
        first = self.run_archive()
        old_index = (self.out / ".organizer/index.json").read_bytes()
        other = copy.deepcopy(self.message)
        other["media_group_id"] = "capacity-source"
        other["caption"] = "作品\n社区作者： #作者\n" + "新正文" * 1000
        with mock.patch("organizer._filesystem.MAX_MANAGED_JSON_BYTES", len(old_index) + 128):
            with self.assertRaises(OrganizerError):
                self.run_archive(message=other)
        self.assertEqual((self.out / ".organizer/index.json").read_bytes(), old_index)
        self.assertEqual(len(list(self.out.rglob("*.nfo"))), 2)
        self.assertTrue(all(Path(item["video"]).exists() for item in first["items"]))

    def test_source_symlinks_and_symlink_parent_are_rejected(self):
        linked = self.root / "linked.mp4"
        linked.symlink_to(self.paths["1"])
        with self.assertRaises(OrganizerError):
            self.run_archive(paths={**self.paths, "1": str(linked)})
        directory = self.root / "alias"
        directory.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(OrganizerError):
            self.run_archive(paths={**self.paths, "1": str(directory / "a.mp4")})
        self.assertEqual(list(self.out.rglob("*.nfo")), [])

    def test_expected_album_count_is_enforced_before_io(self):
        with self.assertRaises(OrganizerError):
            self.engine.organize("emby", self.message, self.paths, self.out, {"expected_media_count": 4})
        self.assertFalse(self.out.exists())

    def test_metadata_failure_does_not_modify_prior_archive(self):
        first = self.run_archive()
        nfo = Path(first["items"][0]["nfo"])
        old = nfo.read_bytes()
        changed = copy.deepcopy(self.message)
        changed["caption"] = "作品\n社区作者： #作者\n新正文"
        with mock.patch.object(SecureFS, "transfer", side_effect=OSError("disk full")):
            with self.assertRaises(OrganizerError):
                self.run_archive(message=changed, paths={})
        self.assertEqual(nfo.read_bytes(), old)


if __name__ == "__main__":
    unittest.main()
