"""Offline numeric ingress isolation using real Pyrogram Chat identities."""
import asyncio
import unittest

from pyrogram.enums import ChatType
from pyrogram.types import Chat

import test_runtime_username_binding as binding
import test_telegram_runtime as fixtures
from organizer_control.errors import NotFoundError, UnavailableError


class SourceIsolationTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = binding.UsernameBindingTests.asyncSetUp
    asyncTearDown = binding.UsernameBindingTests.asyncTearDown
    reference = binding.UsernameBindingTests.reference

    def candidates(self, mode="positive"):
        self.reference("@unrelated_source")
        unrelated = self.channel
        self.channel = self.config.save_channel({
            "chat_id": "@fixture_channel", "organizer": "emby",
            "authors": ["Allowed"], "output_dir": str(self.root / "out"),
            "enabled": True, "listen": False,
        })
        if mode == "disabled":
            self.config.save_channel({"enabled": False}, unrelated["id"])
        if mode == "no_organizer":
            self.config.save_channel({"organizer": ""}, unrelated["id"])

        async def get_chat(reference):
            self.resolve_calls.append(reference)
            await asyncio.sleep(0)  # Exercise the actual await/recheck boundary.
            if reference == "@unrelated_source":
                if mode == "timeout":
                    raise TimeoutError("credential-shaped-fixture-secret")
                if mode == "cancel":
                    raise asyncio.CancelledError()
                if mode == "disabled_during_await":
                    self.config.save_channel({"enabled": False}, unrelated["id"])
                if mode == "source_changed":
                    self.config.save_channel({"chat_id": "@replacement_source"}, unrelated["id"])
                return Chat(id=binding.OTHER, type=ChatType.CHANNEL, username="unrelated_source")
            return Chat(id=fixtures.CHAT_ID, type=ChatType.CHANNEL, username="fixture_channel")

        self.client.get_chat = get_chat

    async def assert_album_completes(self):
        job = await self.runtime.submit_message(fixtures.CHAT_ID, self.first)
        self.assertEqual(self.channel["id"], job["channel_id"])
        self.assertEqual("queued", job["status"])
        self.assertEqual(fixtures.CHAT_ID, job["source"]["chat_id"])
        self.assertEqual([10, 11], job["payload"]["message"]["message_ids"])
        self.assertEqual(1, self.jobs.stats()["total"])
        await self.runtime.process_pending_once()
        self.assertEqual("completed", self.jobs.get(job["id"])["status"])
        self.assertEqual([10, 11], self.download_calls)

    def assert_no_jobs(self):
        self.assertEqual(0, self.jobs.stats()["total"])
        self.assertEqual([], self.download_calls)

    async def test_normal_unrelated_candidate_keeps_album_control(self):
        self.candidates()
        await self.assert_album_completes()

    async def test_unrelated_timeout_continues_and_logs_only_error_type(self):
        self.candidates("timeout")
        with self.assertLogs("organizer_control.runtime", level="WARNING") as logs:
            await self.assert_album_completes()
        self.assertEqual(
            ["Organizer ingress candidate resolution failed (TimeoutError)"],
            [record.getMessage() for record in logs.records],
        )
        self.assertTrue(all(record.exc_info is None for record in logs.records))

    async def test_disabled_candidate_is_not_resolved(self):
        self.candidates("disabled")
        await self.assert_album_completes()
        self.assertNotIn("@unrelated_source", self.resolve_calls)

    async def test_candidate_disabled_during_await_does_not_block_target(self):
        self.candidates("disabled_during_await")
        await self.assert_album_completes()

    async def test_candidate_source_changed_during_await_does_not_block_target(self):
        self.candidates("source_changed")
        await self.assert_album_completes()

    async def test_candidate_without_organizer_is_not_resolved(self):
        self.candidates("no_organizer")
        await self.assert_album_completes()
        self.assertNotIn("@unrelated_source", self.resolve_calls)

    async def test_candidate_cancellation_propagates_before_any_job(self):
        self.candidates("cancel")
        with self.assertRaises(asyncio.CancelledError):
            await self.runtime.submit_message(fixtures.CHAT_ID, self.first)
        self.assertNotIn("@fixture_channel", self.resolve_calls)
        self.assert_no_jobs()

    async def test_explicit_target_resolution_failure_is_not_swallowed(self):
        self.reference()

        async def unavailable(reference):
            raise TimeoutError("target fixture failure")

        self.client.get_chat = unavailable
        with self.assertRaises(TimeoutError):
            await self.runtime.submit_message(self.channel["id"], self.first)
        self.assert_no_jobs()

    async def test_discovered_target_resolution_failure_is_not_swallowed(self):
        self.reference()
        original = self.client.get_chat

        async def unavailable_on_recheck(reference):
            if self.resolve_calls:
                raise TimeoutError("identified target fixture failure")
            return await original(reference)

        self.client.get_chat = unavailable_on_recheck
        with self.assertRaises(TimeoutError):
            await self.runtime.submit_message(fixtures.CHAT_ID, self.first)
        self.assert_no_jobs()

    async def test_wrong_numeric_message_chat_rejected_even_with_matching_username(self):
        self.candidates("timeout")
        self.first.chat = Chat(id=binding.OTHER, type=ChatType.CHANNEL, username="fixture_channel")
        with self.assertRaises(UnavailableError):
            await self.runtime.submit_message(fixtures.CHAT_ID, self.first)
        self.assert_no_jobs()

    async def test_missing_target_remains_not_found(self):
        self.reference()
        with self.assertRaises(NotFoundError):
            await self.runtime.submit_message(binding.OTHER, self.first)
        self.assert_no_jobs()
