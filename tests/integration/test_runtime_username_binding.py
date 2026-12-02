"""Offline reference binding regressions; real Pyrogram Chat, no client/session."""
import unittest
from types import SimpleNamespace

from pyrogram.enums import ChatType
from pyrogram.types import Chat

import test_telegram_runtime as fixtures
from organizer_control.errors import UnavailableError
from organizer_control.jobs import JobStore
from organizer_control.runtime import TelegramRuntime, _SourceChanged

OTHER = -1002222222222


class UsernameBindingTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.TelegramRuntimeIntegrationTests.asyncSetUp
    asyncTearDown = fixtures.TelegramRuntimeIntegrationTests.asyncTearDown

    def reference(self, value="@fixture_channel", listen=False):
        self.channel = self.config.save_channel({"chat_id": value, "listen": listen}, self.channel["id"])
        self.resolved_id = fixtures.CHAT_ID
        self.resolve_calls = []

        async def get_chat(reference):
            self.resolve_calls.append(reference)
            return Chat(id=self.resolved_id, type=ChatType.CHANNEL, username="fixture_channel", title="Fixture")

        self.client.get_chat = get_chat
        chat = Chat(id=fixtures.CHAT_ID, type=ChatType.CHANNEL, username="fixture_channel", title="Fixture")
        for message in (self.first, self.second):
            message.chat = chat
            del message.chat_id  # Pyrogram Message gets its identity from .chat.
        return self.channel

    def restart(self):
        self.jobs = JobStore(self.jobs.path, recover=False)
        self.service.job_store = self.jobs
        self.runtime = TelegramRuntime(self.service, self.client, legacy_download=self.legacy_download)

    def assert_source_changed(self, job):
        current = self.jobs.get(job["id"])
        self.assertEqual("skipped", current["status"])
        self.assertEqual("source_changed", current["result"]["reason"])
        self.assertEqual([], self.download_calls)

    async def successful_backfill(self, reference):
        self.reference(reference)
        job = await self.runtime.enqueue_backfill(self.channel["id"], {"start_id": 10, "end_id": 10})
        await self.runtime.process_pending_once()
        self.assertEqual("completed", self.jobs.get(job["id"])["status"])
        messages = [j for j in self.jobs.list()["jobs"] if j["kind"] == "telegram_message"]
        binding = self.jobs.get(job["id"])["payload"]["source_binding"]
        self.assertEqual({"chat_id": fixtures.CHAT_ID, "source_reference": "@fixture_channel"}, binding)
        self.assertEqual(1, len(messages))
        self.assertEqual(fixtures.CHAT_ID, messages[0]["source"]["chat_id"])
        await self.runtime.process_pending_once()
        self.assertEqual("completed", self.jobs.get(messages[0]["id"])["status"])
        self.assertEqual([10, 11], self.download_calls)
        self.assertEqual("@fixture_channel", self.config.channels()[0]["chat_id"])

    async def test_username_actual_chat_backfill_downloads_album(self):
        await self.successful_backfill("@fixture_channel")

    async def test_public_link_actual_chat_backfill_downloads_album(self):
        await self.successful_backfill("https://t.me/fixture_channel")

    async def test_numeric_chat_ingress_resolves_username_without_stable_id_shortcut(self):
        self.reference()
        job = await self.runtime.submit_message(fixtures.CHAT_ID, self.first)
        self.assertEqual("queued", job["status"])
        self.restart()
        again = await self.runtime.submit_message(fixtures.CHAT_ID, self.first, source="edit_poll")
        self.assertIsNone(again)  # listen=False still applies at edit ingress.
        await self.runtime.process_pending_once()
        self.assertEqual("completed", self.jobs.get(job["id"])["status"])

    async def test_wrong_chat_even_matching_username_is_rejected_before_download(self):
        self.reference()
        self.first.chat = Chat(id=OTHER, type=ChatType.CHANNEL, username="fixture_channel")
        with self.assertRaises(UnavailableError):
            await self.runtime.submit_message(self.channel["id"], self.first)
        self.assertEqual(0, self.jobs.stats()["total"])
        self.assertEqual([], self.download_calls)

    async def test_rebound_reference_cannot_redirect_persisted_message_after_restart(self):
        self.reference()
        job = await self.runtime.submit_message(self.channel["id"], self.first)
        self.restart()
        self.resolved_id = OTHER
        await self.runtime.process_pending_once()
        self.assert_source_changed(job)
        self.assertEqual([], self.client.get_messages_calls)

    async def test_offline_queued_backfill_pins_known_identity(self):
        self.reference()
        await self.runtime.submit_message(self.channel["id"], self.first)
        offline = TelegramRuntime(self.service, None)
        job = await offline.enqueue_backfill(self.channel["id"], {"start_id": 20, "end_id": 20})
        self.resolved_id = OTHER
        with self.assertRaises(_SourceChanged):
            await self.runtime._process_backfill(self.jobs.get(job["id"]))
        self.assertEqual([], self.client.get_messages_calls)

    async def test_rebound_listener_initializes_new_edge_not_previous_cursor(self):
        self.reference(listen=True)
        self.first.media_group_id = None
        self.first.id = 1000
        self.client.messages = {1000: self.first}
        await self.runtime.poll_once()
        self.restart()
        self.resolved_id = OTHER
        new = SimpleNamespace(**dict(vars(self.first), id=20,
            chat=Chat(id=OTHER, type=ChatType.CHANNEL, username="fixture_channel")))
        self.client.messages = {20: new}
        await self.runtime.poll_once()
        self.assertEqual([], self.client.get_messages_calls)
        self.client.messages[21] = SimpleNamespace(**dict(vars(new), id=21))
        await self.runtime.poll_once()
        self.assertEqual([(OTHER, 21)], self.client.get_messages_calls)
        jobs = self.jobs.list()["jobs"]
        self.assertEqual([OTHER], [job["source"]["chat_id"] for job in jobs])

    async def test_username_empty_zero_survives_restart_and_queues_first_message(self):
        self.reference(listen=True)
        self.client.messages = {}
        await self.runtime.poll_once()
        self.restart()
        self.first.id = 1
        self.first.media_group_id = None
        self.client.messages = {1: self.first}
        await self.runtime.poll_once()
        jobs = self.jobs.list()["jobs"]
        self.assertEqual([1], [j["source"]["message_id"] for j in jobs])

    async def test_resolution_await_rechecks_configuration_before_fetch(self):
        self.reference()
        job = await self.runtime.enqueue_backfill(self.channel["id"], {"start_id": 10, "end_id": 10})
        original = self.client.get_chat
        async def changed(reference):
            chat = await original(reference)
            self.config.save_channel({"chat_id": OTHER}, self.channel["id"])
            return chat
        self.client.get_chat = changed
        await self.runtime.process_pending_once()
        self.assert_source_changed(job)
        self.assertEqual([], self.client.get_messages_calls)

    async def test_wrong_download_response_is_rejected_after_queue(self):
        self.reference()
        job = await self.runtime.submit_message(self.channel["id"], self.first)
        self.first.chat = Chat(id=OTHER, type=ChatType.CHANNEL, username="fixture_channel")
        await self.runtime.process_pending_once()
        self.assertEqual("failed", self.jobs.get(job["id"])["status"])
        self.assertEqual([], self.download_calls)

    async def test_retry_organizing_rechecks_numeric_binding_without_redownload(self):
        self.reference()
        self.engine.fail_organize = 1
        job = await self.runtime.submit_message(self.channel["id"], self.first)
        await self.runtime.process_pending_once()
        self.assertEqual("failed", self.jobs.get(job["id"])["status"])
        self.download_calls.clear()
        self.restart()
        await self.runtime.retry_job(job["id"])
        self.resolved_id = OTHER
        await self.runtime.process_pending_once()
        self.assert_source_changed(job)

    async def test_numeric_configuration_does_not_resolve_chat(self):
        async def forbidden(*args):
            raise AssertionError("numeric source must not need get_chat")
        self.client.get_chat = forbidden
        job = await self.runtime.submit_message(fixtures.CHAT_ID, self.first)
        await self.runtime.process_pending_once()
        self.assertEqual("completed", self.jobs.get(job["id"])["status"])

    async def test_wrong_album_peer_with_same_username_is_rejected(self):
        self.reference()
        wrong = SimpleNamespace(**dict(vars(self.second),
            chat=Chat(id=OTHER, type=ChatType.CHANNEL, username="fixture_channel")))
        self.client.album = [self.first, wrong]
        with self.assertRaises(UnavailableError):
            await self.runtime.submit_message(self.channel["id"], self.first)
        self.assertEqual(0, self.jobs.stats()["total"])
        self.assertEqual([], self.download_calls)

    async def test_unidentified_message_cannot_use_username_as_identity(self):
        self.reference()
        self.first.chat = SimpleNamespace(username="fixture_channel")
        with self.assertRaises(UnavailableError):
            await self.runtime.submit_message(self.channel["id"], self.first)
        self.assertEqual(0, self.jobs.stats()["total"])

    async def test_first_offline_backfill_binding_survives_failed_scan_and_restart(self):
        self.reference()
        offline = TelegramRuntime(self.service, None)
        job = await offline.enqueue_backfill(self.channel["id"], {"start_id": 10, "end_id": 10})
        original = self.client.get_messages
        async def unavailable(*args, **kwargs):
            raise TimeoutError("fixture")
        self.client.get_messages = unavailable
        await self.runtime.process_pending_once()
        failed = self.jobs.get(job["id"])
        self.assertEqual("failed", failed["status"])
        self.assertEqual(fixtures.CHAT_ID, failed["payload"]["source_binding"]["chat_id"])
        self.restart()
        await self.runtime.retry_job(job["id"])
        self.resolved_id = OTHER
        self.client.get_messages = original
        await self.runtime.process_pending_once()
        self.assert_source_changed(job)
        self.assertEqual([], self.client.get_messages_calls)

    async def test_same_identity_organizing_retry_completes_without_redownload(self):
        self.reference()
        self.engine.fail_organize = 1
        job = await self.runtime.submit_message(fixtures.CHAT_ID, self.first)
        await self.runtime.process_pending_once()
        self.assertEqual("failed", self.jobs.get(job["id"])["status"])
        self.download_calls.clear()
        self.restart()
        await self.runtime.retry_job(job["id"])
        await self.runtime.process_pending_once()
        self.assertEqual("completed", self.jobs.get(job["id"])["status"])
        self.assertEqual([], self.download_calls)

    async def test_legacy_username_backfill_and_materialization_use_numeric_peer(self):
        self.reference()
        self.config.save_channel({"organizer": ""}, self.channel["id"])
        calls = []
        async def process(client, group, channel):
            calls.append((channel["chat_id"], [m.id for m in group]))
            return {"accepted": True}
        self.runtime.legacy_process = process
        job = await self.runtime.enqueue_backfill(self.channel["id"], {"start_id": 10, "end_id": 10})
        await self.runtime.process_pending_once()
        self.assertEqual("completed", self.jobs.get(job["id"])["status"])
        await self.runtime.process_pending_once()
        legacy = [j for j in self.jobs.list()["jobs"] if j["kind"] == "legacy_message"][0]
        self.assertEqual("completed", legacy["status"])
        self.assertEqual([(fixtures.CHAT_ID, [10, 11])], calls)
