"""Offline source-generation and real SQLite contention regressions."""
import asyncio
import contextlib
import sqlite3
import unittest
from types import SimpleNamespace

import test_telegram_runtime as fixtures
from organizer_control.errors import UnavailableError
from organizer_control.runtime import TelegramRuntime, _SourceChanged


OTHER = -100222


class RuntimeRecoveryTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.TelegramRuntimeIntegrationTests.asyncSetUp
    asyncTearDown = fixtures.TelegramRuntimeIntegrationTests.asyncTearDown

    def move(self):
        return self.config.save_channel({"chat_id": OTHER}, self.channel["id"])

    async def until(self, predicate, timeout=3):
        async def wait():
            while not predicate():
                await asyncio.sleep(0.01)
        await asyncio.wait_for(wait(), timeout)

    def assert_superseded(self, job):
        current = self.jobs.get(job["id"])
        self.assertEqual("skipped", current["status"])
        self.assertEqual("source_changed", current["result"]["reason"])
        self.assertEqual([], self.download_calls)
        self.assertEqual([], self.engine.organize_calls)
        self.assertFalse(any(chat == OTHER for chat, _ in self.client.get_messages_calls))

    async def test_queued_backfill_is_bound_to_original_chat(self):
        job = await self.runtime.enqueue_backfill(self.channel["id"], {"start_id": 10, "end_id": 10})
        self.move()
        await self.runtime.process_pending_once()
        self.assert_superseded(job)
        self.assertEqual([], self.client.get_messages_calls)

    async def test_queued_message_is_bound_to_original_chat(self):
        job = await self.runtime.submit_message(self.channel["id"], self.first)
        self.move()
        await self.runtime.process_pending_once()
        self.assert_superseded(job)
        self.assertEqual([], self.client.get_messages_calls)

    async def test_queued_legacy_message_is_bound_to_original_chat(self):
        self.config.save_channel({"organizer": ""}, self.channel["id"])
        await self.runtime._scan_id_range(self.service.get_channel(self.channel["id"]), 10, 10, "legacy")
        job = self.jobs.list()["jobs"][0]
        self.client.get_messages_calls.clear()
        self.move()
        await self.runtime.process_pending_once()
        self.assert_superseded(job)
        self.assertEqual([], self.client.get_messages_calls)

    async def test_backfill_change_during_range_resolution_is_skipped(self):
        job = await self.runtime.enqueue_backfill(self.channel["id"], {"start_id": 10, "end_id": 10})
        original = self.runtime._resolve_backfill_range
        async def resolving(*args):
            result = await original(*args)
            self.move()
            return result
        self.runtime._resolve_backfill_range = resolving
        await self.runtime.process_pending_once()
        self.assert_superseded(job)

    async def test_backfill_change_during_fetch_does_not_persist_mixed_identity(self):
        job = await self.runtime.enqueue_backfill(self.channel["id"], {"start_id": 10, "end_id": 10})
        original = self.client.get_messages
        async def fetching(*args, **kwargs):
            messages = await original(*args, **kwargs)
            self.move()
            return messages
        self.client.get_messages = fetching
        await self.runtime.process_pending_once()
        self.assert_superseded(job)
        self.assertEqual(1, self.jobs.stats()["total"])
        self.assertIsNone(self.jobs.get_cursor("backfill:" + job["id"], None))

    async def test_album_await_cannot_rebind_old_message_to_new_channel(self):
        original = self.client.get_media_group
        async def album(*args):
            group = await original(*args)
            self.move()
            return group
        self.client.get_media_group = album
        with self.assertRaises(_SourceChanged):
            await self.runtime.submit_message(self.channel["id"], self.first)
        self.assertEqual(0, self.jobs.stats()["total"])

    async def test_album_matching_group_id_but_wrong_chat_is_rejected(self):
        self.client.album = [SimpleNamespace(**dict(vars(item), chat=SimpleNamespace(id=OTHER), chat_id=OTHER))
                             for item in (self.first, self.second)]
        with self.assertRaises(UnavailableError):
            await self.runtime.submit_message(self.channel["id"], self.first)
        self.assertEqual(0, self.jobs.stats()["total"])

    async def test_message_change_during_preview_skips_before_telegram_fetch(self):
        job = await self.runtime.submit_message(self.channel["id"], self.first)
        async def preview(*args):
            self.move()
            return {"metadata": {"author": "Allowed"}}
        self.engine.preview = preview
        await self.runtime.process_pending_once()
        self.assert_superseded(job)
        self.assertEqual([], self.client.get_messages_calls)

    async def test_new_source_starts_at_edge_then_scans_only_next_messages(self):
        self.config.save_channel({"listen": True}, self.channel["id"])
        self.first.media_group_id = None
        self.first.id = 1000
        self.client.messages = {1000: self.first}
        await self.runtime.poll_once()
        self.move()
        self.first = SimpleNamespace(**dict(vars(self.first), id=20, chat_id=OTHER, chat=SimpleNamespace(id=OTHER)))
        self.client.messages = {20: self.first}
        await self.runtime.poll_once()
        self.assertEqual([], self.client.get_messages_calls)
        self.client.messages[30] = SimpleNamespace(**dict(vars(self.first), id=30))
        await self.runtime.poll_once()
        self.assertEqual([(OTHER, list(range(21, 31)))], self.client.get_messages_calls)
        current = self.service.get_channel(self.channel["id"])
        self.assertEqual(30, self.jobs.get_cursor(self.runtime._source_cursor_key(current)))
        self.assertEqual(1000, self.jobs.get_cursor(self.channel["id"]))  # legacy monotonic aggregate, not authority
        jobs = self.jobs.list()["jobs"]
        self.assertEqual([OTHER], [job["source"]["chat_id"] for job in jobs])

    async def test_legacy_zero_without_chat_stamp_is_not_a_source_marker(self):
        self.config.save_channel({"listen": True}, self.channel["id"])
        self.jobs.set_cursor(self.channel["id"], 0)
        self.move()
        self.first = SimpleNamespace(**dict(vars(self.first), id=20, media_group_id=None,
                                           chat_id=OTHER, chat=SimpleNamespace(id=OTHER)))
        self.client.messages = {20: self.first}
        await self.runtime.poll_once()
        self.assertEqual([], self.client.get_messages_calls)
        self.assertEqual(20, self.jobs.get_cursor(self.runtime._source_cursor_key(self.service.get_channel(self.channel["id"]))))

    async def test_date_history_change_stops_before_next_page_or_scan(self):
        job = await self.runtime.enqueue_backfill(self.channel["id"], {"date_end": "2030-01-01", "limit": 2})
        self.runtime.batch_size = 1
        async def history(chat_id, **kwargs):
            self.client.history_calls.append((chat_id, kwargs))
            self.move()
            yield self.first
        self.client.get_chat_history = history
        await self.runtime.process_pending_once()
        self.assert_superseded(job)
        self.assertEqual(1, len(self.client.history_calls))
        self.assertEqual([], self.client.get_messages_calls)

    async def test_history_iterator_change_is_checked_before_consuming_another_item(self):
        job = await self.runtime.enqueue_backfill(self.channel["id"], {"date_end": "2030-01-01", "limit": 2})
        async def history(chat_id, **kwargs):
            self.move()
            yield self.first
            raise AssertionError("stale iterator was advanced after source changed")
        self.client.get_chat_history = history
        await self.runtime.process_pending_once()
        self.assert_superseded(job)
        self.assertEqual([], self.client.get_messages_calls)

    async def test_legacy_materialization_change_stops_before_album_fetch(self):
        self.config.save_channel({"organizer": ""}, self.channel["id"])
        await self.runtime._scan_id_range(self.service.get_channel(self.channel["id"]), 10, 10, "legacy")
        job = self.jobs.list()["jobs"][0]
        self.client.media_group_calls.clear()
        original = self.client.get_messages
        async def changing(*args, **kwargs):
            result = await original(*args, **kwargs)
            self.move()
            return result
        self.client.get_messages = changing
        await self.runtime.process_pending_once()
        self.assert_superseded(job)
        self.assertEqual([], self.client.media_group_calls)

    async def test_change_during_download_stops_remaining_media_and_organization(self):
        job = await self.runtime.submit_message(self.channel["id"], self.first)
        original = self.runtime.legacy_download
        async def changing(*args):
            result = await original(*args)
            self.move()
            return result
        self.runtime.legacy_download = changing
        await self.runtime.process_pending_once()
        current = self.jobs.get(job["id"])
        self.assertEqual("skipped", current["status"])
        self.assertEqual("source_changed", current["result"]["reason"])
        self.assertEqual([10], self.download_calls)
        self.assertEqual([], self.engine.organize_calls)
        self.assertFalse(any(chat == OTHER for chat, _ in self.client.get_messages_calls))

    async def test_unstamped_legacy_cursor_never_imports_unknown_history(self):
        self.config.save_channel({"listen": True}, self.channel["id"])
        self.jobs.set_cursor(self.channel["id"], 1)
        await self.runtime.poll_once()
        self.assertEqual([], self.client.get_messages_calls)
        self.assertEqual(0, self.jobs.stats()["total"])

    async def test_same_source_restart_preserves_edge_even_when_latest_regresses(self):
        self.config.save_channel({"listen": True}, self.channel["id"])
        self.first.media_group_id = None
        self.client.messages = {10: self.first}
        await self.runtime.poll_once()
        from organizer_control.jobs import JobStore
        self.jobs = JobStore(self.jobs.path, recover=False)
        self.service.job_store = self.jobs
        self.runtime = TelegramRuntime(self.service, self.client, legacy_download=self.legacy_download)
        self.client.messages = {}
        await self.runtime.poll_once()
        self.client.messages = {12: SimpleNamespace(**dict(vars(self.first), id=12))}
        await self.runtime.poll_once()
        self.assertEqual([(fixtures.CHAT_ID, [11, 12])], self.client.get_messages_calls)

    async def test_poll_change_during_latest_does_not_initialize_new_source_with_old_edge(self):
        self.config.save_channel({"listen": True}, self.channel["id"])
        original = self.runtime._latest_message
        async def latest(chat):
            result = await original(chat)
            self.move()
            return result
        self.runtime._latest_message = latest
        await self.runtime.poll_once()
        self.assertIsNone(self.jobs.get_cursor(self.channel["id"], None))

    async def test_real_sqlite_writer_lock_recovers_without_runtime_restart(self):
        job = await self.runtime.enqueue_backfill(self.channel["id"], {"start_id": 50, "end_id": 50})
        original = self.jobs._connection
        @contextlib.contextmanager
        def short_busy_timeout():
            with original() as conn:
                conn.execute("PRAGMA busy_timeout=20")
                yield conn
        self.jobs._connection = short_busy_timeout
        lock = sqlite3.connect(str(self.jobs.path), timeout=0)
        lock.execute("BEGIN IMMEDIATE")
        try:
            await self.runtime.start()
            await self.until(lambda: self.runtime.status()["last_error"] is not None)
            self.assertEqual("OperationalError", self.runtime.status()["last_error"])
            self.assertFalse(self.runtime._worker_tasks[0].done())
            self.assertEqual("queued", self.jobs.get(job["id"])["status"])
            self.assertFalse(self.runtime.status()["consuming"])
        finally:
            lock.rollback()
            lock.close()
        await self.until(lambda: self.jobs.get(job["id"])["status"] == "completed")
        self.assertTrue(self.runtime.status()["worker_alive"])

    async def test_dead_worker_and_poller_are_rebuilt_without_duplicates(self):
        await self.runtime.start()
        old_worker = self.runtime._worker_tasks[0]
        old_worker.cancel()
        await asyncio.gather(old_worker, return_exceptions=True)
        self.assertFalse(self.runtime.status()["running"])
        old_poller = self.runtime._poll_task
        await self.runtime.start()
        replacement = self.runtime._worker_tasks[0]
        self.assertIsNot(old_worker, replacement)
        self.assertIs(old_poller, self.runtime._poll_task)
        await asyncio.gather(self.runtime.start(), self.runtime.start())
        self.assertEqual([replacement], self.runtime._worker_tasks)
        old_poller.cancel()
        await asyncio.gather(old_poller, return_exceptions=True)
        self.assertFalse(self.runtime.status()["listening"])
        await self.runtime.start()
        self.assertIs(replacement, self.runtime._worker_tasks[0])
        self.assertIsNot(old_poller, self.runtime._poll_task)
        job = await self.runtime.enqueue_backfill(self.channel["id"], {"start_id": 50, "end_id": 50})
        await self.until(lambda: self.jobs.get(job["id"])["status"] == "completed")
        self.assertEqual(1, len(self.client.get_messages_calls))

    async def test_retry_error_is_type_only_and_stop_interrupts_backoff(self):
        attempts = []
        def locked():
            attempts.append(asyncio.get_running_loop().time())
            error = sqlite3.OperationalError("token=do-not-expose")
            error.sqlite_errorcode = sqlite3.SQLITE_BUSY
            raise error
        self.service.claim = locked
        await self.runtime.start()
        await self.until(lambda: len(attempts) >= 3)
        self.assertGreaterEqual(attempts[1] - attempts[0], 0.08)
        self.assertGreaterEqual(attempts[2] - attempts[1], 0.18)
        self.assertEqual("OperationalError", self.runtime.status()["last_error"])
        self.assertNotIn("do-not-expose", str(self.runtime.status()))
        await asyncio.wait_for(self.runtime.stop(), 0.3)
        self.assertFalse(self.runtime.status()["running"])

    async def test_nonrecoverable_claim_error_stops_instead_of_busy_loop(self):
        attempts = []
        def broken():
            attempts.append(1)
            raise sqlite3.ProgrammingError("secret detail")
        self.service.claim = broken
        await self.runtime.start()
        await self.until(lambda: self.runtime._worker_tasks[0].done())
        self.assertEqual([1], attempts)
        self.assertFalse(self.runtime.status()["running"])
        self.assertEqual("ProgrammingError", self.runtime.status()["last_error"])

    async def test_disconnect_reports_stopped_loops_and_start_recovers(self):
        await self.runtime.start()
        workers = list(self.runtime._worker_tasks)
        self.client.is_connected = False
        self.runtime.wake()
        self.assertFalse(self.runtime.status()["running"])
        await self.until(lambda: all(task.done() for task in workers) and self.runtime._poll_task.done())
        self.client.is_connected = True
        await self.runtime.start()
        self.assertTrue(self.runtime.status()["running"])
        self.assertIsNot(workers[0], self.runtime._worker_tasks[0])
