"""Offline edit-poll fixtures only: no Telegram session or network access."""
import asyncio
import json
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

from organizer import OrganizerEngine
from organizer_control.runtime import TelegramRuntime
from organizer_control.service import ManagementService
import test_telegram_runtime as fixtures


class RuntimeEditPollingTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.TelegramRuntimeIntegrationTests.asyncSetUp
    asyncTearDown = fixtures.TelegramRuntimeIntegrationTests.asyncTearDown

    def messages(self):
        return [j for j in self.jobs.list(limit=1000)["jobs"] if j["kind"] == "telegram_message"]

    async def archived(self, message=None):
        job = await self.runtime.submit_message(self.channel["id"], message or self.first)
        await self.runtime.process_pending_once()
        self.assertEqual("completed", self.jobs.get(job["id"])["status"])
        return self.jobs.get(job["id"])

    def listen(self):
        self.config.save_channel({"listen": True}, self.channel["id"])

    async def test_unchanged_latest_id_refreshes_real_archive_without_source_cache(self):
        self.service.engine = OrganizerEngine(self.root / "real-state")
        async def download(client, message, node):
            self.download_calls.append(message.id)
            media = message.photo or message.video
            path = self.root / media.file_name
            path.write_bytes(b"x" * media.file_size)
            return {"status": "success", "path": str(path)}
        self.runtime.legacy_download = download
        # A late-member caption must be compared only after complete album fetch.
        self.first.caption, self.second.caption = None, fixtures.CAPTION
        original = await self.archived()
        item = original["result"]["items"][0]
        for path in original["payload"]["media_paths"].values():
            Path(path).unlink()
        self.listen()
        await self.runtime.poll_once()
        self.assertEqual(11, self.jobs.get_cursor(self.channel["id"]))
        self.assertEqual(1, len(self.messages()))
        original_caption = self.second.caption
        for caption in ("新标题\n社区作者： #Allowed\n更新正文", "再次编辑\n社区作者： #Allowed\n第二版", original_caption):
            before = len(self.messages())
            self.second.caption = caption
            await self.runtime.poll_once()
            self.assertEqual(before + 1, len(self.messages()))
            refresh = self.messages()[0]
            self.assertEqual("queued", refresh["status"])
            await self.runtime.poll_once()  # pending refresh must not enqueue again
            self.assertEqual(before + 1, len(self.messages()))
            await self.runtime.process_pending_once()
            done = self.jobs.get(refresh["id"])
            self.assertEqual("completed", done["status"], done["error"])
            current = done["result"]["items"][0]
            self.assertEqual(item["directory"], current["directory"])
            self.assertEqual(caption.splitlines()[0], ET.parse(current["nfo"]).findtext("title"))
            self.assertEqual(caption, json.loads((Path(current["directory"]) / "message.json").read_text())["caption"])
            self.assertEqual(b"x" * 20, Path(current["video"]).read_bytes())
            self.assertEqual([10, 11], self.download_calls)
            await self.runtime.poll_once()
            self.assertEqual(before + 1, len(self.messages()))
        # Deletion/unavailability never removes the published archive.
        files = {str(p): p.read_bytes() for p in Path(item["directory"]).rglob("*") if p.is_file()}
        self.client.messages.clear()
        self.client.album.clear()
        await self.runtime.poll_once()
        self.assertEqual(files, {p: Path(p).read_bytes() for p in files})
        self.assertEqual(4, len(self.messages()))

    async def test_direct_real_engine_revision_retries_without_cache_or_redownload(self):
        self.service.engine = OrganizerEngine(self.root / "direct-real-state")
        async def download(client, message, node):
            self.download_calls.append(message.id)
            media = message.photo or message.video
            path = self.root / media.file_name
            path.write_bytes(b"x" * media.file_size)
            return {"status": "success", "path": str(path)}
        self.runtime.legacy_download = download
        original = await self.archived()
        original_item = original["result"]["items"][0]
        inode = Path(original_item["video"]).stat().st_ino
        for path in original["payload"]["media_paths"].values():
            Path(path).unlink()
        self.first.caption = "直接编辑\n社区作者： #Allowed\n更新正文"
        refresh = await self.runtime.submit_message(self.channel["id"], self.first)
        self.assertNotEqual(original["id"], refresh["id"])
        self.assertEqual(original["source"], refresh["source"])
        self.assertEqual("metadata_refresh", refresh["payload"]["stage"])
        self.assertEqual({}, refresh["payload"]["media_paths"])
        duplicate = await self.runtime.submit_message(self.channel["id"], self.first)
        self.assertEqual(refresh["id"], duplicate["id"])
        engine = self.service.engine
        organize = engine.organize
        def fail_once(*args):
            raise RuntimeError("offline fixture: publication temporarily unavailable")
        engine.organize = fail_once
        await self.runtime.process_pending_once()
        failed = self.jobs.get(refresh["id"])
        self.assertEqual("failed", failed["status"])
        self.assertEqual("metadata_refresh", failed["payload"]["stage"])
        duplicate = await self.runtime.submit_message(self.channel["id"], self.first)
        self.assertEqual(refresh["id"], duplicate["id"])
        engine.organize = organize
        self.runtime.legacy_download = None  # refresh must not even require a downloader
        await self.runtime.retry_job(refresh["id"])
        await self.runtime.process_pending_once()
        finished = self.jobs.get(refresh["id"])
        self.assertEqual("completed", finished["status"], finished["error"])
        item = finished["result"]["items"][0]
        self.assertEqual(inode, Path(item["video"]).stat().st_ino)
        self.assertEqual("直接编辑.mp4", Path(item["video"]).name)
        self.assertEqual("直接编辑", ET.parse(item["nfo"]).findtext("title"))
        self.assertEqual("更新正文", ET.parse(item["nfo"]).findtext("plot"))
        self.assertEqual(self.first.caption, (Path(item["directory"]) / "message.txt").read_text())
        self.assertEqual(self.first.caption, json.loads((Path(item["directory"]) / "message.json").read_text())["caption"])
        self.assertEqual([10, 11], self.download_calls)
        self.assertEqual(2, len(self.messages()))

    async def test_incomplete_known_album_does_not_queue_or_download(self):
        await self.archived()
        self.listen()
        self.first.caption += "\n编辑"
        self.client.album = [self.first]
        await self.runtime.poll_once()
        self.assertEqual(1, len(self.messages()))
        self.assertEqual([10, 11], self.download_calls)

    async def test_unchanged_caption_does_not_queue_for_new_plugin_version(self):
        await self.archived()
        self.listen()
        self.engine.plugins = SimpleNamespace(get=lambda name: {"version": 2})
        await self.runtime.poll_once()
        self.assertEqual(1, len(self.messages()))
        self.first.caption += "\n编辑"
        await self.runtime.poll_once()
        self.assertEqual(2, len(self.messages()))
        self.assertEqual(2, self.messages()[0]["plugin_version"])

    async def test_direct_revision_dedupe_does_not_return_old_caption_after_rule_change(self):
        first = await self.runtime.submit_message(self.channel["id"], self.first)
        self.engine.plugins = SimpleNamespace(get=lambda name: {"version": 2})
        versioned = await self.runtime.submit_message(self.channel["id"], self.first)
        self.assertNotEqual(first["id"], versioned["id"])
        self.first.caption += "\n编辑"
        edited = await self.runtime.submit_message(self.channel["id"], self.first)
        self.engine.plugins = SimpleNamespace(get=lambda name: {"version": 1})
        reverted = await self.runtime.submit_message(self.channel["id"], self.first)
        self.assertNotEqual(first["id"], reverted["id"])
        self.assertNotEqual(edited["id"], reverted["id"])
        self.assertEqual(self.first.caption, reverted["payload"]["message"]["caption"])
        self.assertEqual(1, reverted["plugin_version"])
        duplicate = await self.runtime.submit_message(self.channel["id"], self.first)
        self.assertEqual(reverted["id"], duplicate["id"])

    async def test_management_service_and_direct_submit_keep_latest_revision(self):
        self.runtime.service = ManagementService(self.config, self.engine, self.jobs, state_dir=self.root / "web-state")
        await self.archived()
        self.first.caption += "\n编辑"
        refresh = await self.runtime.submit_message(self.channel["id"], self.first)
        self.assertEqual(2, len(self.messages()))
        await self.runtime.process_pending_once()
        self.listen()
        for _ in range(3):
            await self.runtime.poll_once()
        self.assertEqual(2, len(self.messages()))
        self.assertEqual("completed", self.jobs.get(refresh["id"])["status"])
        self.assertEqual([10, 11], self.download_calls)

    async def test_initial_listen_never_fetches_unknown_history(self):
        self.listen()
        for _ in range(3):
            await self.runtime.poll_once()
        self.assertEqual([], self.messages())
        self.assertEqual([], self.client.get_messages_calls)
        self.assertEqual([], self.client.media_group_calls)
        self.assertTrue(all(limit == 1 and offset == 0 for _, limit, offset in self.client.history_calls))

    async def test_queued_unarchived_source_is_not_an_edit_candidate(self):
        await self.runtime.submit_message(self.channel["id"], self.first)
        self.first.caption += "\n编辑"
        self.listen()
        await self.runtime.poll_once()
        self.assertEqual([], self.client.get_messages_calls)
        self.assertEqual(1, len(self.messages()))

    async def test_disabled_or_not_listening_never_checks_archives(self):
        await self.archived()
        self.first.caption += "\n编辑"
        for patch in ({"listen": False}, {"listen": True, "enabled": False}):
            self.config.save_channel(patch, self.channel["id"])
            self.client.get_messages_calls.clear()
            self.client.media_group_calls.clear()
            await self.runtime.poll_once()
            self.assertEqual([], self.client.get_messages_calls)
            self.assertEqual([], self.client.media_group_calls)
        self.assertEqual(1, len(self.messages()))

    async def test_policy_after_album_fetch_still_rejects_edited_author(self):
        await self.archived()
        self.listen()
        self.first.caption += "\n编辑"
        original = self.client.get_media_group
        async def changed_policy(*args):
            result = await original(*args)
            self.config.save_channel({"authors": ["Blocked"]}, self.channel["id"])
            return result
        self.client.get_media_group = changed_policy
        await self.runtime.poll_once()
        self.assertEqual(2, len(self.messages()))
        self.assertEqual("skipped", self.messages()[0]["status"])
        self.assertEqual([10, 11], self.download_calls)
        await self.runtime.poll_once()
        self.assertEqual(2, len(self.messages()))

    async def test_listen_disabled_during_group_fetch_creates_no_refresh(self):
        await self.archived()
        self.listen()
        self.first.caption += "\n编辑"
        original = self.client.get_media_group
        async def disable(*args):
            result = await original(*args)
            self.config.save_channel({"listen": False}, self.channel["id"])
            return result
        self.client.get_media_group = disable
        await self.runtime.poll_once()
        self.assertEqual(1, len(self.messages()))

    async def test_bounded_rotation_survives_restart_and_isolates_missing_sources(self):
        self.first.media_group_id = None
        self.client.messages = {10: self.first}
        for mid in range(10, 15):
            message = SimpleNamespace(**vars(self.first))
            message.id = mid
            self.client.messages[mid] = message
            await self.archived(message)
            message.caption += "\n编辑"
        self.runtime.batch_size = 2
        self.listen()
        original = self.client.get_messages
        async def unavailable(chat_id, message_ids):
            if message_ids == 10:
                self.client.get_messages_calls.append((chat_id, message_ids))
                raise RuntimeError("offline fixture: source is invisible")
            return await original(chat_id, message_ids)
        self.client.get_messages = unavailable
        checked = []
        for _ in range(3):
            self.client.get_messages_calls.clear()
            await self.runtime.poll_once()
            ids = [mid for _, values in self.client.get_messages_calls for mid in (values if isinstance(values, list) else [values])]
            self.assertLessEqual(len(ids), 2)
            checked.extend(ids)
            self.runtime = TelegramRuntime(self.service, self.client, legacy_download=self.legacy_download, batch_size=2)
        self.assertEqual([10, 11, 12, 13, 14], checked)
        self.assertEqual(9, len(self.messages()))
        await self.runtime.poll_once()  # wrapping must not resubmit pending edits
        self.assertEqual(9, len(self.messages()))

    async def test_background_loop_uses_same_error_isolated_poll_as_poll_once(self):
        self.listen()
        other = self.config.save_channel({"chat_id": -100999, "listen": True, "organizer": "emby", "output_dir": str(self.root / "other")})
        called = []
        async def broken(channel):
            if channel["id"] == self.channel["id"]:
                raise RuntimeError("offline fixture")
        async def edits(channel):
            called.append(channel["id"])
            if channel["id"] == other["id"]:
                self.runtime._running = False
                raise asyncio.CancelledError
        self.runtime._poll_channel = broken
        self.runtime._poll_archived_edits = edits
        self.runtime._running = True
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(self.runtime._poll_loop(), timeout=0.2)
        self.assertEqual([self.channel["id"], other["id"]], called)


if __name__ == "__main__":
    unittest.main()
