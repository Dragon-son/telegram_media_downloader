"""Offline regression coverage for bounded jobs and real engine publication."""
import asyncio
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import xml.etree.ElementTree as ET

from organizer import OrganizerEngine
from organizer_control.errors import ValidationError
from organizer_control.runtime import _date_matches, _validate_backfill_spec
import test_telegram_runtime as fixtures


class RuntimeRegressions(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.TelegramRuntimeIntegrationTests.asyncSetUp
    asyncTearDown = fixtures.TelegramRuntimeIntegrationTests.asyncTearDown

    async def test_limit_alone_or_empty_dates_never_authorize_history(self):
        for spec in ({}, {"limit": 1}, {"limit": 2, "date_start": ""}, {"date_end": None}):
            with self.subTest(spec=spec), self.assertRaises(ValidationError):
                _validate_backfill_spec(spec)
        self.assertEqual([], self.client.history_calls)

    async def test_timestamp_range_order_is_not_truncated_to_days(self):
        with self.assertRaises(ValidationError):
            _validate_backfill_spec({"date_start": "2026-01-01T18:00:00Z", "date_end": "2026-01-01T10:00:00Z"})
        self.assertTrue(_date_matches("2026-01-01T17:30:00+08:00", "2026-01-01T09:00:00Z", "2026-01-01T10:00:00Z"))
        self.assertFalse(_date_matches("2026-01-01T18:30:00+08:00", None, "2026-01-01T10:00:00Z"))
        self.assertTrue(_date_matches("2026-01-01T23:59:59Z", None, "2026-01-01"))
        self.assertFalse(_date_matches(None, "2026-01-01", None))

    async def test_ordinary_backfill_ignores_author_and_calls_legacy_processor(self):
        self.config.save_channel({"organizer": "", "authors": ["Blocked"]}, self.channel["id"])
        processed = []
        async def legacy(client, group, channel):
            processed.extend(item.id for item in group)
            return {"accepted": True, "downloaded": len(group)}
        self.runtime.legacy_process = legacy
        backfill = await self.runtime.enqueue_backfill(self.channel["id"], {"start_id": 10, "end_id": 11})
        await self.runtime.process_pending_once()
        self.assertEqual("completed", self.jobs.get(backfill["id"])["status"])
        await self.runtime.process_pending_once()
        self.assertEqual([10, 11], processed)
        self.assertEqual([], self.engine.preview_calls)

    async def test_backfill_identity_includes_current_rule_and_plugin_version(self):
        self.engine.plugins = SimpleNamespace(get=lambda name: {"version": 1})
        first = await self.runtime.enqueue_backfill(self.channel["id"], {"start_id": 10})
        self.engine.plugins = SimpleNamespace(get=lambda name: {"version": 2})
        second = await self.runtime.enqueue_backfill(self.channel["id"], {"start_id": 10})
        self.assertNotEqual(first["id"], second["id"])
        self.config.save_channel({"authors": ["Another"]}, self.channel["id"])
        third = await self.runtime.enqueue_backfill(self.channel["id"], {"start_id": 10})
        self.assertNotEqual(second["id"], third["id"])

    async def test_one_broken_source_does_not_starve_the_next(self):
        self.config.save_channel({"listen": True}, self.channel["id"])
        other = self.config.save_channel({"chat_id": -100999, "listen": True, "organizer": "emby", "output_dir": str(self.root / "other")})
        called = []
        async def poll(channel):
            called.append(channel["id"])
            if channel["id"] == self.channel["id"]:
                raise RuntimeError("source unavailable")
        self.runtime._poll_channel = poll
        await self.runtime.poll_once()
        self.assertIn(other["id"], called)

    async def test_current_policy_is_reread_after_album_fetch(self):
        original = self.client.get_media_group
        async def changing(chat_id, message_id):
            group = await original(chat_id, message_id)
            self.config.save_channel({"authors": ["Blocked"]}, self.channel["id"])
            return group
        self.client.get_media_group = changing
        job = await self.runtime.submit_message(self.channel["id"], self.first)
        self.assertEqual("skipped", job["status"])
        self.assertEqual([], self.download_calls)

    async def test_same_album_seed_must_be_in_complete_group(self):
        self.client.album = [self.second]
        with self.assertRaises(Exception):
            await self.runtime._scan_id_range(self.channel, 10, 11, "incomplete")
        self.assertEqual(0, self.jobs.get_cursor("incomplete"))

    async def test_date_history_is_paged_and_never_scans_huge_id_gaps(self):
        self.first.media_group_id = self.second.media_group_id = None
        self.first.id, self.second.id = 1, 1000000
        self.first.date = self.second.date = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.client.messages = {1: self.first, 1000000: self.second}
        self.runtime.batch_size = 1
        async def history(chat_id, limit=1, offset_id=0):
            self.client.history_calls.append((chat_id, limit, offset_id))
            for item in sorted(self.client.messages.values(), key=lambda item: -item.id):
                if not offset_id or item.id < offset_id:
                    yield item
                    return
        self.client.get_chat_history = history
        job = await self.runtime.enqueue_backfill(self.channel["id"], {"date_end": "2026-01-01", "limit": 2})
        await self.runtime.process_pending_once()
        self.assertEqual("failed", self.jobs.get(job["id"])["status"])
        self.assertEqual([], self.client.get_messages_calls)
        self.assertLessEqual(len(self.client.history_calls), 2)

    async def test_disconnected_start_can_be_started_after_connection(self):
        self.client.is_connected = False
        await self.runtime.start()
        self.assertFalse(self.runtime.status()["listening"])
        self.client.is_connected = True
        await self.runtime.start()
        self.assertTrue(self.runtime.status()["listening"])

    async def test_shutdown_waits_for_active_sync_engine_before_marking_interrupted(self):
        started, release = threading.Event(), threading.Event()
        original = self.engine.organize
        def blocking(*args):
            started.set()
            release.wait(3)
            return original(*args)
        self.engine.organize = blocking
        job = await self.runtime.submit_message(self.channel["id"], self.first)
        await self.runtime.start()
        self.assertTrue(await asyncio.to_thread(started.wait, 2))
        stopping = asyncio.create_task(self.runtime.stop())
        try:
            await asyncio.sleep(0.05)
            self.assertFalse(stopping.done(), "stop returned while engine was still publishing")
        finally:
            release.set()
            await stopping
        self.assertEqual("interrupted", self.jobs.get(job["id"])["status"])

    async def test_real_engine_pins_full_album_then_publishes_without_telegram(self):
        self.service.engine = OrganizerEngine(self.root / "real-state")
        async def download(client, message, node):
            self.download_calls.append(message.id)
            media = message.photo or message.video
            path = self.root / media.file_name
            path.write_bytes(b"x" * media.file_size)
            return {"status": "success", "path": str(path)}
        self.runtime.legacy_download = download
        # Caption only on the last member: the first media cannot decide the author.
        self.first.caption, self.second.caption = None, "原始标题\n社区作者： #Allowed\n第一行\n第二行 #NotAuthor"
        job = await self.runtime.submit_message(self.channel["id"], self.first)
        self.assertEqual("queued", job["status"])
        current = self.service.engine.plugins.get("emby")
        updated = self.service.engine.plugins.update("emby", current["code"] + "\n# new revision\n")
        self.assertNotEqual(job["plugin_version"], updated["version"])
        await self.runtime.process_pending_once()
        finished = self.jobs.get(job["id"])
        self.assertEqual("completed", finished["status"], finished["error"])
        self.assertEqual(job["plugin_version"], finished["result"]["plugin_version"])
        item = finished["result"]["items"][0]
        self.assertTrue(Path(item["video"]).is_file())
        self.assertTrue(Path(item["poster"]).is_file())
        self.assertEqual("Allowed", ET.parse(item["nfo"]).findtext("director"))
        self.assertEqual("第一行\n第二行 #NotAuthor", ET.parse(item["nfo"]).findtext("plot"))
        self.assertEqual([10, 11], self.download_calls)
        self.assertTrue((Path(item["directory"]) / "message.json").is_file())


if __name__ == "__main__":
    unittest.main()
