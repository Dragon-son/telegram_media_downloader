"""Offline archive provenance and reaction-refresh acceptance tests."""
import asyncio
import json
import tempfile
import threading
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from organizer import OrganizerEngine
from organizer_control import ConfigStore, JobStore
from organizer_control.errors import ConflictError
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
        ],
    }]}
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
        self.assertNotEqual("2026-12-02T05:00:00+00:00", stored["reaction_counts_checked_at"])
        self.assertEqual(datetime.fromisoformat(stored["reaction_counts_checked_at"]).tzinfo, datetime.fromisoformat("2026-12-02T05:00:00+00:00").tzinfo)
        self.assertEqual("https://t.me/source_channel/42", refreshed["source_message_url"])

        reloaded_jobs = JobStore(self.root / "jobs.sqlite3", recover=False)
        reloaded = ManagementService(self.config, self.engine, reloaded_jobs,
                                     state_dir=self.root / "control-state")
        item = reloaded.archives()["archives"][0]
        self.assertEqual("来源频道-已更新", item["source_chat_title"])
        self.assertEqual(expected, item["reaction_counts"])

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
