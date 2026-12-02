"""Offline/fake-client integration tests for the optional Telegram runtime."""
import asyncio
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from organizer_control.config import ConfigStore
from organizer_control.jobs import JobStore
from organizer_control.runtime import OrganizerRuntimeService, TelegramRuntime


CHAT_ID = -1001234567890
CAPTION = "A title\n社区作者： #Allowed\nA plot line\nAnother line"


class FakeEngine:
    def __init__(self):
        self.organize_calls = []
        self.preview_calls = []
        self.fail_organize = 0

    def preview(self, plugin_id, message, options=None):
        self.preview_calls.append((plugin_id, message, options))
        author = "Allowed" if "#Allowed" in message.get("caption", "") else "Blocked"
        return {
            "metadata": {"title": "A title", "author": author, "plot": "A plot"},
            "items": [],
            "plugin_id": plugin_id,
            "plugin_version": 1,
        }

    def organize(self, plugin_id, message, media_paths, output_dir, options=None):
        self.organize_calls.append((plugin_id, message, dict(media_paths), output_dir, options))
        if self.fail_organize:
            self.fail_organize -= 1
            raise RuntimeError("temporary organizer failure")
        return {"items": [{"title": "A title"}], "plugin_id": plugin_id}


class FakeTelegramClient:
    def __init__(self, messages=(), connected=True):
        self.is_connected = connected
        self.messages = {message.id: message for message in messages}
        self.album = list(messages)
        self.media_group_calls = []
        self.get_messages_calls = []
        self.history_calls = []

    async def get_messages(self, chat_id, message_ids):
        self.get_messages_calls.append((chat_id, message_ids))
        if isinstance(message_ids, int):
            return self.messages.get(message_ids)
        return [self.messages[mid] for mid in message_ids if mid in self.messages]

    async def get_media_group(self, chat_id, message_id):
        self.media_group_calls.append((chat_id, message_id))
        return list(self.album)

    async def get_chat_history(self, chat_id, limit=1, offset_id=0):
        self.history_calls.append((chat_id, limit, offset_id))
        messages = sorted(self.messages.values(), key=lambda item: item.id, reverse=True)
        if offset_id:
            messages = [message for message in messages if message.id < offset_id]
        for message in messages[:limit]:
            yield message


class TelegramRuntimeIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config_path = self.root / "config.yaml"
        self.config_path.write_text(
            "api_id: 1\n"
            "api_hash: test-secret\n"
            "media_types: [photo, video]\n"
            "file_formats: {video: [all]}\n"
            "chat:\n"
            "  - id: ch_test\n"
            f"    chat_id: {CHAT_ID}\n"
            "    enabled: true\n"
            "    listen: false\n"
            "    organizer: emby\n"
            "    authors: [Allowed]\n"
            f"    output_dir: {self.root / 'out'}\n",
            encoding="utf-8",
        )
        self.config = ConfigStore(self.config_path, state_dir=self.root / "state")
        self.jobs = JobStore(self.root / "state" / "jobs.sqlite3", recover=False)
        self.engine = FakeEngine()
        self.service = OrganizerRuntimeService(self.config, self.jobs, self.engine)
        self.channel = self.config.channels()[0]
        self.photo = SimpleNamespace(
            file_id="photo-file", file_name="poster.jpg", mime_type="image/jpeg", file_size=10
        )
        self.video = SimpleNamespace(
            file_id="video-file", file_name="movie.mp4", mime_type="video/mp4", file_size=20
        )
        self.chat = SimpleNamespace(id=CHAT_ID, title="Test channel")
        self.first = SimpleNamespace(
            id=10, chat=self.chat, chat_id=CHAT_ID, date=datetime.now(timezone.utc),
            media_group_id="album-1", caption=CAPTION, photo=self.photo, video=None,
            document=None, audio=None, animation=None, voice=None, video_note=None,
            text=None, empty=False,
        )
        self.second = SimpleNamespace(
            id=11, chat=self.chat, chat_id=CHAT_ID, date=datetime.now(timezone.utc),
            media_group_id="album-1", caption=None, photo=None, video=self.video,
            document=None, audio=None, animation=None, voice=None, video_note=None,
            text=None, empty=False,
        )
        self.client = FakeTelegramClient([self.first, self.second])
        self.download_calls = []

        async def fake_download(client, message, node):
            self.download_calls.append(message.id)
            suffix = ".jpg" if message.photo else ".mp4"
            return {"status": "success", "path": str(self.root / f"{message.id}{suffix}")}

        self.legacy_download = fake_download
        self.runtime = TelegramRuntime(
            self.service, self.client, legacy_app=SimpleNamespace(download_state="continue"),
            legacy_download=self.legacy_download
        )

    async def asyncTearDown(self):
        await self.runtime.stop()
        self.temp.cleanup()

    async def test_offline_runtime_persists_backfill_without_claiming_connection(self):
        runtime = TelegramRuntime(self.service, None)
        job = await runtime.enqueue_backfill(self.channel["id"], {"start_id": 2, "end_id": 20})
        state = runtime.status()
        self.assertFalse(state["connected"])
        self.assertEqual("offline", state["mode"])
        self.assertEqual("queued", self.jobs.get(job["id"])["status"])
        self.assertEqual(0, len(self.client.get_messages_calls))

    async def test_full_album_is_parsed_and_author_filtered_before_any_download(self):
        blocked = SimpleNamespace(**vars(self.first))
        blocked.caption = "A title\n作者： #Blocked\nplot"
        self.client.album = [blocked, self.second]
        self.client.messages[10] = blocked
        job = await self.runtime.submit_message(CHAT_ID, blocked)
        self.assertEqual("skipped", job["status"])
        self.assertEqual(1, len(self.client.media_group_calls))
        self.assertEqual(2, len(self.engine.preview_calls[0][1]["media"]))
        self.assertEqual([], self.download_calls)

    async def test_accepted_album_downloads_and_organizes_after_full_group(self):
        job = await self.runtime.submit_message(CHAT_ID, self.first)
        self.assertEqual("queued", job["status"])
        self.assertEqual(1, len(self.client.media_group_calls))
        await self.runtime.process_pending_once()
        finished = self.jobs.get(job["id"])
        self.assertEqual("completed", finished["status"])
        self.assertEqual([10, 11], self.download_calls)
        self.assertEqual(2, len(self.engine.organize_calls[0][2]))

    async def test_organize_retry_does_not_redownload_media(self):
        self.engine.fail_organize = 1
        job = await self.runtime.submit_message(CHAT_ID, self.first)
        await self.runtime.process_pending_once()
        failed = self.jobs.get(job["id"])
        self.assertEqual("failed", failed["status"])
        self.assertIn("organ", failed["step"])
        download_count = len(self.download_calls)
        retried = await self.runtime.retry_job(job["id"])
        self.assertEqual("queued", retried["status"])
        await self.runtime.process_pending_once()
        self.assertEqual("completed", self.jobs.get(job["id"])["status"])
        self.assertEqual(download_count, len(self.download_calls))

    async def test_backfill_scans_only_the_explicit_monotonic_id_range(self):
        job = await self.runtime.enqueue_backfill(
            self.channel["id"], {"start_id": 10, "end_id": 11, "limit": 2}
        )
        await self.runtime.process_pending_once()
        self.assertEqual("completed", self.jobs.get(job["id"])["status"])
        ids = [mid for _chat_id, batch in self.client.get_messages_calls for mid in
               (batch if isinstance(batch, list) else [batch])]
        self.assertEqual([10, 11], ids)
        self.assertEqual(11, self.jobs.get_cursor("backfill:" + job["id"], default=0))
        self.assertFalse(any("get_chat_history_v2" in call for call in self.client.history_calls))

    async def test_disconnected_client_never_claims_runtime_processing(self):
        client = FakeTelegramClient([self.first, self.second], connected=False)
        runtime = TelegramRuntime(self.service, client, legacy_download=self.legacy_download)
        await runtime.start()
        self.assertEqual("disconnected", runtime.status()["mode"])
        self.assertFalse(runtime.status()["connected"])
        self.assertFalse(await runtime.process_pending_once())
        await runtime.stop()

    async def test_recheck_author_policy_before_retry_prevents_filter_bypass(self):
        self.engine.fail_organize = 1
        job = await self.runtime.submit_message(CHAT_ID, self.first)
        await self.runtime.process_pending_once()
        self.config.save_channel({"authors": ["Someone"]}, self.channel["id"])
        await self.runtime.retry_job(job["id"])
        before = len(self.download_calls)
        await self.runtime.process_pending_once()
        result = self.jobs.get(job["id"])
        self.assertEqual("skipped", result["status"])
        self.assertEqual(before, len(self.download_calls))

    async def test_download_control_uses_the_legacy_download_state(self):
        self.runtime.set_download_state("pause")
        self.assertEqual("pause", self.runtime.status()["download_state"])
        self.runtime.set_download_state("continue")
        self.assertEqual("continue", self.runtime.status()["download_state"])

    async def test_live_and_backfill_source_identity_dedupes(self):
        first = await self.runtime.submit_message(CHAT_ID, self.first)
        job = await self.runtime.enqueue_backfill(self.channel["id"], {"start_id": 10, "end_id": 11})
        await self.runtime._process_backfill(job)
        messages = [row for row in self.jobs.list()["jobs"] if row["kind"] == "telegram_message"]
        self.assertEqual([first["id"]], [row["id"] for row in messages])

    async def test_incomplete_album_does_not_advance_source_cursor(self):
        self.client.album = []
        with self.assertRaises(Exception):
            await self.runtime._scan_id_range(self.channel, 10, 11, "test-source")
        self.assertEqual(0, self.jobs.get_cursor("test-source"))
        self.assertEqual([], self.download_calls)

    async def test_backfill_restart_continues_after_persisted_page(self):
        job = await self.runtime.enqueue_backfill(self.channel["id"], {"start_id": 1, "end_id": 12})
        self.jobs.set_cursor("backfill:" + job["id"], 9)
        await self.runtime.process_pending_once()
        batch = self.client.get_messages_calls[0][1]
        self.assertEqual([10, 11, 12], batch)

    async def test_poll_start_sets_edge_without_downloading_existing_history(self):
        self.config.save_channel({"listen": True}, self.channel["id"])
        await self.runtime.poll_once()
        self.assertEqual(11, self.jobs.get_cursor(self.channel["id"]))
        self.assertEqual([], self.client.get_messages_calls)
        self.assertEqual([], self.download_calls)

    async def test_parser_failure_is_durable_without_poisoning_next_source(self):
        original = self.engine.preview
        def failing(plugin_id, message, options=None):
            raise ValueError("malformed caption")
        self.engine.preview = failing
        await self.runtime._scan_id_range(self.channel, 10, 11, "cursor-with-parse-failure")
        self.assertEqual(11, self.jobs.get_cursor("cursor-with-parse-failure"))
        messages = [row for row in self.jobs.list()["jobs"] if row["kind"] == "telegram_message"]
        self.assertEqual(1, len(messages))
        self.assertEqual("failed", messages[0]["status"])
        self.assertEqual([], self.download_calls)
        self.engine.preview = original

    async def test_retry_of_parse_failure_runs_policy_before_download(self):
        original = self.engine.preview
        self.engine.preview = lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("parse"))
        job = await self.runtime.submit_message(CHAT_ID, self.first)
        self.assertEqual("failed", job["status"])
        self.engine.preview = original
        await self.runtime.retry_job(job["id"])
        await self.runtime.process_pending_once()
        self.assertEqual("completed", self.jobs.get(job["id"])["status"])

    async def test_shutdown_marks_active_job_interrupted(self):
        waiting = asyncio.Event()
        async def waiting_download(client, message, node):
            waiting.set()
            await asyncio.Event().wait()
        self.runtime.legacy_download = waiting_download
        job = await self.runtime.submit_message(CHAT_ID, self.first)
        await self.runtime.start()
        await asyncio.wait_for(waiting.wait(), timeout=2)
        await self.runtime.stop()
        self.assertEqual("interrupted", self.jobs.get(job["id"])["status"])

    async def test_queue_consumes_jobs_up_to_configured_download_task_limit(self):
        legacy_app = self.runtime.legacy_app
        if legacy_app is None:
            raise AssertionError("test runtime requires a legacy app")
        legacy_app.max_download_task = 2
        started = []
        both_started = asyncio.Event()
        release = asyncio.Event()

        async def concurrent_download(client, message, node):
            started.append(message.id)
            if len(started) == 2:
                both_started.set()
            await release.wait()
            return {"status": "success", "path": str(self.root / f"{message.id}.jpg")}

        self.runtime.legacy_download = concurrent_download
        first = SimpleNamespace(**dict(vars(self.first), media_group_id=None))
        second = SimpleNamespace(**dict(vars(self.first), id=12, media_group_id=None))
        self.client.messages[12] = second
        first_job = await self.runtime.submit_message(CHAT_ID, first)
        second_job = await self.runtime.submit_message(CHAT_ID, second)
        if first_job is None or second_job is None:
            raise AssertionError("test messages must be accepted")

        await self.runtime.start()
        await asyncio.wait_for(both_started.wait(), timeout=2)
        self.assertCountEqual([10, 12], started)
        release.set()
        async def both_completed():
            while True:
                rows = [self.jobs.get(job_id) for job_id in (first_job["id"], second_job["id"])]
                if all(row is not None and row.get("status") == "completed" for row in rows):
                    return
                await asyncio.sleep(0.01)
        await asyncio.wait_for(both_completed(), timeout=2)

    async def test_date_filter_skips_without_downloading(self):
        self.first.date = datetime(2020, 1, 1, tzinfo=timezone.utc)
        self.second.date = self.first.date
        await self.runtime.enqueue_backfill(self.channel["id"], {
            "start_id": 10, "end_id": 11, "date_start": "2024-01-01"
        })
        await self.runtime.process_pending_once()
        messages = [row for row in self.jobs.list()["jobs"] if row["kind"] == "telegram_message"]
        self.assertEqual(1, len(messages))
        self.assertEqual("skipped", messages[0]["status"])
        self.assertEqual([], self.download_calls)

    async def test_channel_without_plugin_is_not_routed_into_organizer(self):
        self.config.save_channel({"organizer": "", "authors": []}, self.channel["id"])
        result = await self.runtime.submit_message(CHAT_ID, self.first)
        self.assertIsNone(result)
        self.assertEqual([], self.engine.preview_calls)
        self.assertEqual([], self.engine.organize_calls)
        self.assertEqual([], self.download_calls)

    async def test_backfill_rejects_unknown_fields_and_nonmonotonic_range(self):
        for spec in ({"start_id": 20, "end_id": 10}, {"start_id": True, "end_id": 10},
                     {"start_id": 1, "end_id": 10, "surprise": "value"}):
            with self.subTest(spec=spec):
                with self.assertRaises(Exception):
                    await self.runtime.enqueue_backfill(self.channel["id"], spec)

    async def test_payload_and_snapshots_never_include_session_objects(self):
        self.first.session = "session-secret"
        self.first.api_hash = "credential-secret"
        job = await self.runtime.submit_message(CHAT_ID, self.first)
        import json
        serialized = json.dumps(job)
        self.assertNotIn("session-secret", serialized)
        self.assertNotIn("credential-secret", serialized)
        self.assertNotIn("test-secret", serialized)

    async def test_management_service_can_inject_runtime_and_share_queued_jobs(self):
        from organizer_control.service import ManagementService
        service = ManagementService(self.config, self.engine, self.jobs, state_dir=self.root / "web-state")
        runtime = TelegramRuntime(service, self.client, legacy_download=self.legacy_download)
        service.runtime = runtime
        # This is the management API's actual persisted payload shape.
        job = self.jobs.enqueue("backfill", self.channel["id"], {"start_id": 10, "end_id": 11, "limit": 2},
                                snapshot=self.channel, plugin_id="emby", plugin_version=1)
        self.assertTrue(await runtime.process_pending_once())
        self.assertEqual("completed", self.jobs.get(job["id"])["status"])
        self.assertEqual("continue", service.downloads()["download_state"])
        await runtime.stop()


if __name__ == "__main__":
    unittest.main()
