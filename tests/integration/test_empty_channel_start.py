"""Offline empty-channel startup regressions using real config/SQLite stores.

Only OfflineTelegramClient supplies messages; socket connections are forbidden.
No Pyrogram client, credentials, sessions, worker, or downloader is started.
"""
import os
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from organizer_control.config import ConfigStore
from organizer_control.errors import UnavailableError
from organizer_control.jobs import JobStore
from organizer_control.runtime import OrganizerRuntimeService, TelegramRuntime


CHAT_ID = -1001234567890
# Valid cursors are nonnegative; this sentinel distinguishes missing from zero.
MISSING_CURSOR = -1


class OfflineTelegramClient:
    is_connected = True

    def __init__(self):
        self.messages = {}
        self.albums = {}
        self.history_calls = []
        self.message_calls = []
        self.album_calls = []

    async def get_chat_history(self, chat_id, limit=1):
        self.history_calls.append((chat_id, limit))
        for message_id in sorted(self.messages, reverse=True)[:limit]:
            yield self.messages[message_id]

    async def get_messages(self, chat_id, message_ids):
        ids = [message_ids] if isinstance(message_ids, int) else list(message_ids)
        self.message_calls.extend(ids)
        return [self.messages[mid] for mid in ids if mid in self.messages]

    async def get_media_group(self, chat_id, message_id):
        self.album_calls.append(message_id)
        return list(self.albums.get(self.messages[message_id].media_group_id, []))

    async def start(self):
        raise AssertionError("Offline fixture must never start a Telegram client")

    async def stop(self):
        raise AssertionError("Offline fixture must never stop a shared client")


class OfflineEngine:
    def __init__(self):
        self.preview_calls = []

    async def preview(self, plugin_id, message, options=None):
        self.preview_calls.append((plugin_id, message, options))
        return {"metadata": {"author": "Allowed"}, "plugin_version": 1}


class EmptyChannelStartTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        guards = ExitStack()
        self.addCleanup(guards.close)
        for target in ("socket.create_connection", "socket.socket.connect", "socket.socket.connect_ex"):
            guards.enter_context(patch(target, side_effect=AssertionError("Network forbidden in offline fixture")))
        self.temp = tempfile.TemporaryDirectory(prefix="empty-channel-", dir=os.environ["TMPDIR"])
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.config_path = self.root / "config.yaml"
        self.db_path = self.root / "jobs.sqlite3"
        self.config_path.write_text(
            "media_types: [photo, video]\n"
            "chat:\n"
            "  - id: ch_empty\n"
            f"    chat_id: {CHAT_ID}\n"
            "    enabled: true\n"
            "    listen: true\n"
            "    organizer: emby\n"
            "    authors: [Allowed]\n"
            f"    output_dir: {self.root / 'out'}\n",
            encoding="utf-8",
        )
        self.client = OfflineTelegramClient()
        self.engine = OfflineEngine()
        self.reopen()

    def reopen(self):
        """Reconstruct both stores and runtime without starting background work."""
        self.config = ConfigStore(self.config_path, state_dir=self.root / "state")
        self.jobs = JobStore(self.db_path, recover=False)
        self.service = OrganizerRuntimeService(self.config, self.jobs, self.engine)
        self.runtime = TelegramRuntime(self.service, self.client)
        self.channel = self.config.channels()[0]
        self.key = self.channel["id"]

    def add_message(self, message_id, *, album=None, caption="A title\n作者： #Allowed"):
        message = SimpleNamespace(
            id=message_id, chat=SimpleNamespace(id=CHAT_ID, title="Offline channel"),
            chat_id=CHAT_ID, date=datetime(2026, 1, 1, tzinfo=timezone.utc),
            empty=False, media_group_id=album, caption=caption, text=None,
            photo=SimpleNamespace(file_name=f"{message_id}.jpg", mime_type="image/jpeg", file_size=10),
        )
        self.client.messages[message_id] = message
        return message

    def queued_ids(self):
        rows = self.jobs.list()["jobs"]
        self.assertTrue(all(row["kind"] == "telegram_message" and row["status"] == "queued" for row in rows))
        return sorted(row["source"]["message_id"] for row in rows)

    async def test_successful_empty_history_persists_zero_without_jobs_or_id_scan(self):
        self.assertEqual(MISSING_CURSOR, self.jobs.get_cursor(self.key, MISSING_CURSOR))
        await self.runtime.poll_once()
        self.assertEqual(0, self.jobs.get_cursor(self.key, MISSING_CURSOR))
        self.assertEqual([(CHAT_ID, 1)], self.client.history_calls)
        self.assertEqual([], self.client.message_calls)
        self.assertEqual([], self.queued_ids())
        reopened = JobStore(self.db_path, recover=False)
        self.assertEqual(0, reopened.get_cursor(self.key, MISSING_CURSOR))

    async def test_first_message_after_empty_history_is_queued_not_rebased(self):
        await self.runtime.poll_once()
        self.add_message(1)
        await self.runtime.poll_once()
        self.assertEqual([1], self.queued_ids())
        self.assertEqual([1], self.client.message_calls)
        self.assertEqual(1, self.jobs.get_cursor(self.key, MISSING_CURSOR))
        await self.runtime.poll_once()
        self.assertEqual([1], self.queued_ids())
        self.assertEqual([1], self.client.message_calls)

    async def test_first_batch_uses_bounded_pages_and_queues_every_message(self):
        self.runtime.batch_size = 2
        self.runtime.max_poll_ids = 3
        await self.runtime.poll_once()
        for mid in range(1, 6):
            self.add_message(mid)
        await self.runtime.poll_once()
        self.assertEqual([1, 2, 3], self.queued_ids())
        self.assertEqual(3, self.jobs.get_cursor(self.key, MISSING_CURSOR))
        await self.runtime.poll_once()
        self.assertEqual([1, 2, 3, 4, 5], self.queued_ids())
        self.assertEqual([1, 2, 3, 4, 5], self.client.message_calls)
        self.assertEqual(5, self.jobs.get_cursor(self.key, MISSING_CURSOR))

    async def test_restart_after_empty_success_keeps_zero_and_first_batch(self):
        await self.runtime.poll_once()
        self.reopen()
        self.assertEqual(0, self.jobs.get_cursor(self.key, MISSING_CURSOR))
        self.add_message(1)
        self.add_message(2)
        await self.runtime.poll_once()
        self.assertEqual([1, 2], self.queued_ids())
        self.assertEqual(2, self.jobs.get_cursor(self.key, MISSING_CURSOR))
        self.reopen()
        await self.runtime.poll_once()
        self.assertEqual([1, 2], self.queued_ids())
        self.assertEqual([1, 2], self.client.message_calls)

    async def test_preexisting_source_bound_zero_is_not_treated_as_missing_on_restart(self):
        # A saved zero is authoritative only when bound to the original chat.
        # An unstamped legacy channel cursor cannot safely establish ownership.
        source_key = self.runtime._source_cursor_key(self.channel)
        self.jobs.set_cursor(source_key, 0)
        self.reopen()
        self.assertEqual(0, self.jobs.get_cursor(source_key, MISSING_CURSOR))
        self.add_message(1)
        self.add_message(2)
        await self.runtime.poll_once()
        self.assertEqual([1, 2], self.queued_ids())
        self.assertEqual(2, self.jobs.get_cursor(self.key, MISSING_CURSOR))

    async def test_empty_history_does_not_rewind_an_existing_cursor(self):
        for cursor in (0, 7):
            with self.subTest(cursor=cursor):
                self.jobs.set_cursor(self.key, cursor)
                await self.runtime.poll_once()
                self.assertEqual(cursor, self.jobs.get_cursor(self.key, MISSING_CURSOR))
                self.assertEqual([], self.queued_ids())
        self.assertEqual([], self.client.message_calls)

    async def test_history_failures_never_initialize_a_missing_cursor(self):
        def synchronous_failure(*args, **kwargs):
            raise ConnectionError("offline fixture")

        async def await_failure(*args, **kwargs):
            raise TimeoutError("offline fixture")

        async def iteration_failure(*args, **kwargs):
            raise OSError("offline fixture")
            yield  # Exercise failure on iteration, not just invocation/await.

        for getter, error in ((synchronous_failure, ConnectionError),
                              (await_failure, TimeoutError), (iteration_failure, OSError)):
            with self.subTest(getter=getter.__name__), patch.object(self.client, "get_chat_history", getter):
                with self.assertRaises(error):
                    await self.runtime._poll_channel(self.channel)
                self.assertEqual(MISSING_CURSOR, self.jobs.get_cursor(self.key, MISSING_CURSOR))
                self.assertEqual([], self.queued_ids())
        self.assertEqual([], self.client.message_calls)

    async def test_history_failure_keeps_existing_zero_or_positive_cursor(self):
        async def failure(*args, **kwargs):
            raise TimeoutError("offline fixture")

        for cursor in (0, 7):
            with self.subTest(cursor=cursor), patch.object(self.client, "get_chat_history", failure):
                self.jobs.set_cursor(self.key, cursor)
                with self.assertRaises(TimeoutError):
                    await self.runtime._poll_channel(self.channel)
                self.assertEqual(cursor, self.jobs.get_cursor(self.key, MISSING_CURSOR))
                self.assertEqual([], self.queued_ids())

    async def test_public_poll_reports_failure_then_only_success_initializes_zero(self):
        async def failure(*args, **kwargs):
            raise TimeoutError("offline fixture")

        with patch.object(self.client, "get_chat_history", failure):
            await self.runtime.poll_once()
        self.assertEqual("TimeoutError", self.runtime.status()["last_error"])
        self.assertEqual(MISSING_CURSOR, self.jobs.get_cursor(self.key, MISSING_CURSOR))
        await self.runtime.poll_once()
        self.assertEqual(0, self.jobs.get_cursor(self.key, MISSING_CURSOR))
        self.add_message(1)
        await self.runtime.poll_once()
        self.assertEqual([1], self.queued_ids())

    async def test_nonempty_start_uses_current_edge_without_scanning_history(self):
        for mid in range(1, 6):
            self.add_message(mid)
        await self.runtime.poll_once()
        self.assertEqual(5, self.jobs.get_cursor(self.key, MISSING_CURSOR))
        self.assertEqual([], self.queued_ids())
        self.assertEqual([], self.client.message_calls)
        self.add_message(6)
        await self.runtime.poll_once()
        self.assertEqual([6], self.queued_ids())
        self.assertEqual([6], self.client.message_calls)
        self.assertEqual(6, self.jobs.get_cursor(self.key, MISSING_CURSOR))

    async def test_invalid_latest_id_is_not_a_successful_empty_history(self):
        self.add_message(0)
        await self.runtime.poll_once()
        self.assertEqual(MISSING_CURSOR, self.jobs.get_cursor(self.key, MISSING_CURSOR))
        self.assertEqual([], self.queued_ids())

    async def test_first_album_is_complete_before_one_durable_job_is_queued(self):
        await self.runtime.poll_once()
        first = self.add_message(1, album="first-album", caption="")
        second = self.add_message(2, album="first-album")
        self.client.albums["first-album"] = [second, first]
        await self.runtime.poll_once()
        self.assertEqual([1], self.queued_ids())
        job = self.jobs.list()["jobs"][0]
        self.assertEqual([1, 2], job["payload"]["message"]["message_ids"])
        self.assertEqual([1, 2], job["payload"]["media_message_ids"])
        self.assertEqual(second.caption, job["payload"]["message"]["caption"])
        self.assertEqual([1], self.client.album_calls)
        self.assertEqual(2, len(self.engine.preview_calls[0][1]["media"]))
        self.assertEqual(2, self.jobs.get_cursor(self.key, MISSING_CURSOR))

    async def test_incomplete_first_album_keeps_zero_and_can_be_retried(self):
        await self.runtime.poll_once()
        first = self.add_message(1, album="first-album")
        second = self.add_message(2, album="first-album")
        with self.assertRaises(UnavailableError):
            await self.runtime._poll_channel(self.channel)
        self.assertEqual(0, self.jobs.get_cursor(self.key, MISSING_CURSOR))
        self.assertEqual([], self.queued_ids())
        self.client.albums["first-album"] = [first, second]
        await self.runtime.poll_once()
        self.assertEqual([1], self.queued_ids())
        self.assertEqual(2, self.jobs.get_cursor(self.key, MISSING_CURSOR))

    async def test_first_batch_commit_failure_rolls_back_jobs_and_keeps_zero(self):
        await self.runtime.poll_once()
        self.add_message(1)
        # Fail after SQL job insertion, inside the real shared transaction.
        with patch.object(self.jobs, "_set_cursor", side_effect=RuntimeError("commit fixture")):
            with self.assertRaises(RuntimeError):
                await self.runtime._poll_channel(self.channel)
        self.assertEqual(0, self.jobs.get_cursor(self.key, MISSING_CURSOR))
        self.assertEqual([], self.queued_ids())
        await self.runtime.poll_once()
        self.assertEqual([1], self.queued_ids())
        self.assertEqual(1, self.jobs.get_cursor(self.key, MISSING_CURSOR))


if __name__ == "__main__":
    unittest.main()
