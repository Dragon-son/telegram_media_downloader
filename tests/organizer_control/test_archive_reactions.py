"""Offline archive provenance and reaction-refresh acceptance tests."""
import asyncio
import json
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from organizer import OrganizerEngine
from organizer_control import ConfigStore, JobStore
from organizer_control.errors import ConflictError, UnavailableError
from organizer_control.runtime import TelegramRuntime
from organizer_control.service import ManagementService


PLUGIN = '''
def parse(message, options):
    title = message["caption"].splitlines()[0]
    return {"metadata": {"title": title, "author": "测试作者", "plot": "测试简介"}}

def plan(message, parsed, options):
    return {"items": [{
        "key": "fixture-work",
        "title": parsed["metadata"]["title"],
        "directory": "Test Library/" + parsed["metadata"]["title"],
        "metadata": {"view_label": "Fixture-owned data", "layout": {"kind": "poster"}},
        "files": [
            {"path": "poster.jpg", "text": "fixture-poster", "role": "poster"},
            {"path": "description.txt", "text": message["caption"], "role": "text"},
            {"path": "fixture.nfo", "text": '<movie><!--keep-comment--><?fixture keep?><title>Before &amp; after</title><rating>4.5</rating><customrating>PG</customrating><plot>Keep &amp; unchanged</plot></movie>', "role": "nfo"},
        ],
    }]}
'''

MULTI_ITEM_PLUGIN = '''
def parse(message, options):
    title = message["caption"].splitlines()[0]
    return {"metadata": {"title": title, "author": "测试作者", "plot": "测试简介"}}

def plan(message, parsed, options):
    files = [
        {"path": "poster.jpg", "text": "fixture-poster", "role": "poster"},
        {"path": "description.txt", "text": message["caption"], "role": "text"},
        {"path": "fixture.nfo", "text": '<movie><title>Before &amp; after</title><rating>4.5</rating><customrating>PG</customrating><plot>Keep &amp; unchanged</plot></movie>', "role": "nfo"},
    ]
    return {"items": [
        {"key": "fixture-work", "title": parsed["metadata"]["title"],
         "directory": "Test Library/" + parsed["metadata"]["title"], "files": files},
        {"key": "fixture-sibling", "title": "Sibling",
         "directory": "Test Library/Sibling", "files": files},
    ]}
'''


class ArchiveReactionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="archive-reactions-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config = ConfigStore(self.root / "config.yaml")
        self.jobs = JobStore(self.root / "jobs.sqlite3", recover=False)
        self.engine = OrganizerEngine(self.root / "engine-state")
        if any(plugin["id"] == "emby" for plugin in self.engine.plugins.list()):
            current = self.engine.plugins.get("emby")
            saved = self.engine.plugins.update("emby", PLUGIN, expected_version=current["version"])
        else:
            saved = self.engine.plugins.create("emby", "Fixture", "fixture.py", PLUGIN)
        self.plugin_version = saved["version"]
        self.output = self.root / "library"
        self.message = {
            "chat_id": -1001234567890,
            "chat_title": "来源频道",
            "message_id": 42,
            "source_url": "https://t.me/source_channel/42",
            "reaction_counts": [{"emoji": "👍", "count": 4}],
            "reaction_counts_checked_at": "2026-12-02T05:00:00+00:00",
            "caption": "测试作品\n正文",
            "media": [],
        }
        result = self.engine.organize("emby", self.message, {}, self.output,
                                      {"plugin_version": self.plugin_version})
        self.job = self.jobs.enqueue(
            "organize", source={key: self.message[key] for key in
                                 ("chat_id", "chat_title", "message_id", "source_url")},
            snapshot={"output_dir": str(self.output)},
        )
        self.job = self.jobs.update(self.job["id"], status="completed", result=result)
        self.service = ManagementService(
            self.config, self.engine, self.jobs, state_dir=self.root / "control-state"
        )

    def _nfo_path(self, index=0):
        files = self.job["result"]["items"][index]["files"]
        return Path(next(file["path"] for file in files if file.get("role") == "nfo"))

    def _reaction_value(self, counts, checked_at="2026-12-04T06:00:00+00:00"):
        return {
            "chat_id": self.message["chat_id"], "message_id": self.message["message_id"],
            "chat_title": "来源频道-已刷新", "source_url": self.message["source_url"],
            "reaction_counts": counts, "reaction_counts_checked_at": checked_at,
        }

    def test_archive_list_exposes_source_and_initial_reaction_snapshot(self):
        listing = self.service.archives()
        self.assertEqual(1, listing["total"])
        item = listing["archives"][0]
        self.assertEqual("emby", item["plugin_id"])
        self.assertEqual(self.plugin_version, item["plugin_version"])
        self.assertEqual(1, item["plugin_data"]["schema_version"])
        self.assertEqual({"view_label": "Fixture-owned data", "layout": {"kind": "poster"}},
                         item["plugin_data"]["card"]["metadata"])
        self.assertEqual("来源频道", item["source_chat_title"])
        self.assertEqual(-1001234567890, item["source_chat_id"])
        self.assertEqual(42, item["source_message_id"])
        self.assertEqual("https://t.me/source_channel/42", item["source_message_url"])
        self.assertEqual([{"emoji": "👍", "count": 4}], item["reaction_counts"])
        self.assertEqual("2026-12-02T05:00:00+00:00", item["reaction_counts_checked_at"])

    def test_pre_provider_legacy_archive_uses_emby_renderer_without_rewriting_history(self):
        directory = self.output / "legacy-work"
        directory.mkdir()
        poster = directory / "poster.jpg"
        poster.write_bytes(b"legacy-poster")
        item = {"title": "旧归档", "author": "旧作者", "plot": "旧简介",
                "directory": str(directory), "poster": str(poster)}
        (directory / "manifest.json").write_text(json.dumps(item), encoding="utf-8")
        old_job = {"id": "legacy-job", "status": "completed", "snapshot": {"output_dir": str(self.output)},
                   "result": {"items": [item]}}
        with mock.patch.object(self.service, "_all_jobs", return_value=[old_job]):
            listing = self.service.archives()
        self.assertEqual(1, listing["total"])
        self.assertEqual("emby", listing["archives"][0]["plugin_id"])
        self.assertEqual(1, listing["archives"][0]["plugin_data"]["schema_version"])
        self.assertEqual("旧归档", listing["archives"][0]["plugin_data"]["card"]["title"])
        self.assertNotIn("plugin_id", old_job["result"])

    def test_refresh_uses_existing_event_loop_and_persists_readback(self):
        requested = []
        expected_chat_id = self.message["chat_id"]
        nfo_path = self._nfo_path()
        original_nfo = nfo_path.read_bytes()
        sidecars = {file["role"]: Path(file["path"]).read_bytes()
                    for file in self.job["result"]["items"][0]["files"] if file.get("role") != "nfo"}

        class Client:
            is_connected = True

            async def get_messages(inner, chat_id, message_ids):
                requested.append((chat_id, message_ids))
                self.assertEqual(expected_chat_id, chat_id)
                self.assertEqual(42, message_ids)
                chat = SimpleNamespace(id=chat_id, title="来源频道-已更新", username="source_channel")
                reactions = SimpleNamespace(results=[
                    SimpleNamespace(count=9, reaction=SimpleNamespace(emoji="❤️")),
                    {"count": 2, "reaction": {"emoticon": "🎉"}},
                ])
                return [SimpleNamespace(id=42, chat=chat, reactions=reactions,
                                        link="https://t.me/source_channel/42")]

        runtime = TelegramRuntime(SimpleNamespace(job_store=self.jobs), Client())
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def serve_loop():
            asyncio.set_event_loop(loop)
            ready.set()
            loop.run_forever()

        thread = threading.Thread(target=serve_loop, name="archive-reaction-test-loop")
        thread.start()
        self.assertTrue(ready.wait(3), "test event loop did not start")
        runtime._loop = loop
        self.service.runtime = runtime
        try:
            refreshed = self.service.refresh_archive_reactions(self.job["id"], 0)
        finally:
            loop.call_soon_threadsafe(loop.stop)
            thread.join(3)
            if not loop.is_closed():
                loop.close()

        expected = [{"emoji": "❤️", "count": 9}, {"emoji": "🎉", "count": 2}]
        self.assertEqual([(expected_chat_id, 42)], requested)
        self.assertEqual("来源频道-已更新", refreshed["source_chat_title"])
        self.assertEqual(expected, refreshed["reaction_counts"])
        stored = self.jobs.get(self.job["id"])["result"]["source"]
        self.assertEqual(expected, stored["reaction_counts"])
        self.assertNotEqual(original_nfo, nfo_path.read_bytes())
        nfo_bytes = nfo_path.read_bytes()
        nfo_root = ET.fromstring(nfo_bytes)
        self.assertEqual("1.1", nfo_root.findtext("rating"))
        self.assertEqual("PG", nfo_root.findtext("customrating"))
        self.assertEqual("Before & after", nfo_root.findtext("title"))
        self.assertEqual("Keep & unchanged", nfo_root.findtext("plot"))
        self.assertIn(b"<!--keep-comment-->", nfo_bytes)
        self.assertIn(b"<?fixture keep?>", nfo_bytes)
        self.assertEqual(sidecars, {file["role"]: Path(file["path"]).read_bytes()
                                    for file in self.job["result"]["items"][0]["files"] if file.get("role") != "nfo"})
        self.assertNotEqual("2026-12-02T05:00:00+00:00", stored["reaction_counts_checked_at"])
        self.assertEqual(datetime.fromisoformat(stored["reaction_counts_checked_at"]).tzinfo, datetime.fromisoformat("2026-12-02T05:00:00+00:00").tzinfo)
        self.assertEqual("https://t.me/source_channel/42", refreshed["source_message_url"])

        reloaded_jobs = JobStore(self.root / "jobs.sqlite3", recover=False)
        reloaded = ManagementService(self.config, self.engine, reloaded_jobs,
                                     state_dir=self.root / "control-state")
        item = reloaded.archives()["archives"][0]
        self.assertEqual("来源频道-已更新", item["source_chat_title"])
        self.assertEqual(expected, item["reaction_counts"])

    def test_known_empty_and_large_reaction_totals_write_uncapped_decimal_ratings(self):
        cases = (([], "0.0"), ([{"emoji": "👍", "count": 150}], "15.0"),
                 ([{"emoji": "🔥", "count": 1500000000000}], "150000000000.0"))
        for index, (counts, expected_rating) in enumerate(cases):
            with self.subTest(counts=counts):
                checked = "2026-12-04T06:{:02d}:00+00:00".format(index)
                value = self._reaction_value(counts, checked)
                self.service.runtime = SimpleNamespace(
                    refresh_archive_reactions=lambda job_id, item_index, value=value: value)
                self.service.refresh_archive_reactions(self.job["id"], 0)
                root = ET.parse(self._nfo_path()).getroot()
                self.assertEqual(expected_rating, root.findtext("rating"))
                self.assertEqual("PG", root.findtext("customrating"))
                self.assertEqual(counts, self.jobs.get(self.job["id"])["result"]["source"]["reaction_counts"])

    def test_unknown_reaction_data_is_not_written_as_zero(self):
        original_nfo = self._nfo_path().read_bytes()
        original_source = self.jobs.get(self.job["id"])["result"]["source"]
        self.service.runtime = SimpleNamespace(
            refresh_archive_reactions=lambda job_id, item_index: self._reaction_value(None))

        with self.assertRaises(UnavailableError):
            self.service.refresh_archive_reactions(self.job["id"], 0)

        self.assertEqual(original_nfo, self._nfo_path().read_bytes())
        self.assertEqual(original_source, self.jobs.get(self.job["id"])["result"]["source"])

    def test_numeric_and_string_chat_message_ids_remain_supported(self):
        representations = (
            (self.message["chat_id"], self.message["message_id"]),
            (str(self.message["chat_id"]), self.message["message_id"]),
            (self.message["chat_id"], str(self.message["message_id"])),
            (str(self.message["chat_id"]), str(self.message["message_id"])),
        )
        self.service.runtime = SimpleNamespace(
            refresh_archive_reactions=lambda job_id, item_index: self._reaction_value(
                [{"emoji": "👍", "count": 11}]))
        for chat_id, message_id in representations:
            with self.subTest(chat_id_type=type(chat_id).__name__, message_id_type=type(message_id).__name__):
                result = self.jobs.get(self.job["id"])["result"]
                result["source"]["chat_id"] = chat_id
                result["source"]["message_id"] = message_id
                self.jobs.update(self.job["id"], result=result)
                self.service.refresh_archive_reactions(self.job["id"], 0)
                saved = self.jobs.get(self.job["id"])["result"]["source"]
                self.assertEqual(chat_id, saved["chat_id"])
                self.assertEqual(message_id, saved["message_id"])
                self.assertIs(type(chat_id), type(saved["chat_id"]))
                self.assertIs(type(message_id), type(saved["message_id"]))
                self.assertEqual("1.1", ET.parse(self._nfo_path()).getroot().findtext("rating"))

    def test_sqlite_failure_is_explicit_and_does_not_update_nfo(self):
        original_nfo = self._nfo_path().read_bytes()
        original_source = self.jobs.get(self.job["id"])["result"]["source"]
        self.service.runtime = SimpleNamespace(
            refresh_archive_reactions=lambda job_id, item_index: self._reaction_value(
                [{"emoji": "👍", "count": 9}]))
        with mock.patch.object(self.jobs, "update_archive_reactions",
                               side_effect=OSError("synthetic SQLite failure")):
            with self.assertRaises(UnavailableError) as raised:
                self.service.refresh_archive_reactions(self.job["id"], 0)
        self.assertIn("SQLite 写入", str(raised.exception))
        self.assertIn("NFO 尚未更新", str(raised.exception))
        self.assertEqual(original_nfo, self._nfo_path().read_bytes())
        self.assertEqual(original_source, self.jobs.get(self.job["id"])["result"]["source"])

    def test_nfo_index_failure_reports_saved_reactions_and_allows_safe_retry(self):
        original_nfo = self._nfo_path().read_bytes()
        value = self._reaction_value([{"emoji": "👍", "count": 7}])
        self.service.runtime = SimpleNamespace(
            refresh_archive_reactions=lambda job_id, item_index: value)

        with mock.patch.object(self.engine, "update_archive_text",
                               side_effect=OSError("synthetic index persistence failure"), create=True):
            with self.assertRaises(UnavailableError) as raised:
                self.service.refresh_archive_reactions(self.job["id"], 0)
        self.assertIn("反应快照已保存", str(raised.exception))
        self.assertIn("可安全重试", str(raised.exception))
        self.assertTrue(getattr(raised.exception, "reaction_snapshot_saved", False))
        self.assertEqual([{"emoji": "👍", "count": 7}],
                         self.jobs.get(self.job["id"])["result"]["source"]["reaction_counts"])
        self.assertEqual(original_nfo, self._nfo_path().read_bytes())

        self.service.refresh_archive_reactions(self.job["id"], 0)
        self.assertEqual("0.7", ET.parse(self._nfo_path()).getroot().findtext("rating"))

    def test_public_http_refresh_rejects_body_paths_and_reads_back_archive(self):
        from module.organizer_web import create_app

        client = create_app(self.service).test_client()
        prefix = "/api/organizer"
        csrf = client.get(prefix + "/status").get_json()["csrf_token"]
        setup_token = self.service.auth.bootstrap_path.read_text(encoding="utf-8").strip()
        response = client.post(prefix + "/auth/setup", json={
            "setup_token": setup_token, "password": "isolated-http-nfo-password",
        }, headers={"X-CSRF-Token": csrf})
        self.assertEqual(200, response.status_code, response.get_json())
        headers = {"X-CSRF-Token": response.get_json()["csrf_token"]}
        entry = self.service.archives()["archives"][0]
        endpoint = prefix + "/archive-items/{}/actions/refresh_reactions".format(entry["archive_id"])
        original_nfo = self._nfo_path().read_bytes()
        calls = []
        value = self._reaction_value([{"emoji": "👍", "count": 9}])
        self.service.runtime = SimpleNamespace(refresh_archive_reactions=lambda job_id, item_index: (
            calls.append((job_id, item_index)) or value))

        rejected = client.post(endpoint, json={"path": "/etc/passwd"}, headers=headers)
        self.assertEqual(400, rejected.status_code)
        self.assertEqual([], calls)
        self.assertEqual(original_nfo, self._nfo_path().read_bytes())

        response = client.post(endpoint, json={}, headers=headers)
        self.assertEqual(200, response.status_code, response.get_json())
        self.assertEqual([(self.job["id"], 0)], calls)
        self.assertEqual("0.9", response.get_json()["nfo_rating"])
        latest = client.get(prefix + "/archives").get_json()["archives"][0]
        self.assertEqual(entry["archive_id"], latest["archive_id"])
        self.assertEqual(latest["deletion_revision"], response.get_json()["archive"]["deletion_revision"])
        self.assertEqual([{"emoji": "👍", "count": 9}], latest["reaction_counts"])
        nfo_after_first = self._nfo_path().read_bytes()

        value["reaction_counts_checked_at"] = "2026-12-04T06:01:00+00:00"
        repeated = client.post(endpoint, json={}, headers=headers)
        self.assertEqual(200, repeated.status_code, repeated.get_json())
        self.assertEqual("0.9", repeated.get_json()["nfo_rating"])
        self.assertEqual(nfo_after_first, self._nfo_path().read_bytes())
        self.assertEqual(2, len(calls))
        latest_again = client.get(prefix + "/archives").get_json()["archives"][0]
        self.assertEqual(latest["deletion_revision"], latest_again["deletion_revision"])

        representations = (
            (self.message["chat_id"], self.message["message_id"]),
            (str(self.message["chat_id"]), self.message["message_id"]),
            (self.message["chat_id"], str(self.message["message_id"])),
            (str(self.message["chat_id"]), str(self.message["message_id"])),
        )
        for chat_id, message_id in representations:
            with self.subTest(chat_id_type=type(chat_id).__name__, message_id_type=type(message_id).__name__):
                result = self.jobs.get(self.job["id"])["result"]
                result["source"]["chat_id"] = chat_id
                result["source"]["message_id"] = message_id
                self.jobs.update(self.job["id"], result=result)
                response = client.post(endpoint, json={}, headers=headers)
                self.assertEqual(200, response.status_code, response.get_json())
                saved = self.jobs.get(self.job["id"])["result"]["source"]
                self.assertEqual(chat_id, saved["chat_id"])
                self.assertEqual(message_id, saved["message_id"])
                self.assertIs(type(chat_id), type(saved["chat_id"]))
                self.assertIs(type(message_id), type(saved["message_id"]))
                current = client.get(prefix + "/archives").get_json()["archives"][0]
                self.assertEqual(current["deletion_revision"], response.get_json()["archive"]["deletion_revision"])

    def test_refresh_updates_only_the_selected_item_nfo(self):
        current = self.engine.plugins.get("emby")
        saved = self.engine.plugins.update(
            "emby", MULTI_ITEM_PLUGIN, expected_version=current["version"])
        result = self.engine.organize(
            "emby", self.message, {}, self.output, {"plugin_version": saved["version"]})
        self.job = self.jobs.update(self.job["id"], result=result)
        nfo_paths = [self._nfo_path(index) for index in range(2)]
        original_nfos = [path.read_bytes() for path in nfo_paths]
        other_files = {file["path"]: Path(file["path"]).read_bytes()
                       for item in self.job["result"]["items"] for file in item["files"]
                       if file.get("role") != "nfo"}
        self.service.runtime = SimpleNamespace(
            refresh_archive_reactions=lambda job_id, item_index: self._reaction_value(
                [{"emoji": "👍", "count": 9}]))

        self.service.refresh_archive_reactions(self.job["id"], 1)

        self.assertEqual(original_nfos[0], nfo_paths[0].read_bytes())
        self.assertNotEqual(original_nfos[1], nfo_paths[1].read_bytes())
        self.assertEqual("4.5", ET.parse(nfo_paths[0]).getroot().findtext("rating"))
        self.assertEqual("0.9", ET.parse(nfo_paths[1]).getroot().findtext("rating"))
        self.assertEqual(other_files, {file["path"]: Path(file["path"]).read_bytes()
                                       for item in self.job["result"]["items"] for file in item["files"]
                                       if file.get("role") != "nfo"})

    def test_changed_source_during_telegram_read_rejects_stale_reaction_write(self):
        runtime = SimpleNamespace()

        def fetch(job_id, index):
            self.assertEqual((self.job["id"], 0), (job_id, index))
            changed = self.jobs.get(job_id)["result"]
            changed["source"]["message_id"] = 99
            self.jobs.update(job_id, result=changed)
            return {
                "chat_id": self.message["chat_id"], "message_id": 42,
                "chat_title": "来源频道", "source_url": "https://t.me/source_channel/42",
                "reaction_counts": [{"emoji": "👍", "count": 8}],
                "reaction_counts_checked_at": "2026-12-02T05:02:00+00:00",
            }

        runtime.refresh_archive_reactions = fetch
        self.service.runtime = runtime
        with self.assertRaises(ConflictError):
            self.service.refresh_archive_reactions(self.job["id"], 0)
        saved = self.jobs.get(self.job["id"])["result"]["source"]
        self.assertEqual(99, saved["message_id"])
        self.assertEqual([{"emoji": "👍", "count": 4}], saved["reaction_counts"])
        self.assertEqual("2026-12-02T05:00:00+00:00", saved["reaction_counts_checked_at"])

    def test_delete_after_reaction_refresh_uses_same_archive_folder(self):
        self.service.runtime = SimpleNamespace(refresh_archive_reactions=lambda job_id, index: {
            "chat_id": self.message["chat_id"],
            "message_id": self.message["message_id"],
            "chat_title": "来源频道-已更新",
            "source_url": "https://t.me/source_channel/42",
            "reaction_counts": [{"emoji": "❤️", "count": 9}],
            "reaction_counts_checked_at": "2026-12-02T05:02:00+00:00",
        })
        refreshed = self.service.refresh_archive_reactions(self.job["id"], 0)
        self.assertEqual([{"emoji": "❤️", "count": 9}], refreshed["reaction_counts"])
        entry = self.service.archives()["archives"][0]
        deleted = self.service.delete_archive(self.job["id"], 0, {
            "delete_files": True, "expected_revision": entry["deletion_revision"]})
        self.assertTrue(deleted["deleted"])
        self.assertFalse(Path(entry["directory"]).exists())
        self.assertEqual(0, self.service.archives()["total"])


if __name__ == "__main__":
    unittest.main()
