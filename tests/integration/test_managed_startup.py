"""Startup policy regressions using real config/application and AST hook bodies.

No downloader module import, Telegram client, session or production config is used.
"""
import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from organizer_control import ConfigStore
from test_legacy_hooks import load_functions

try:
    from module.app import Application, DownloadStatus, TaskNode
except ImportError as exc:
    raise unittest.SkipTest("Legacy dependencies require the offline test image") from exc

BASE_CONFIG = """api_id: 12345
api_hash: offline-fixture
media_types: [video]
file_formats: {video: [all]}
chat: []
"""


class ManagedStartupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "config.yaml"
        self.path.write_text(BASE_CONFIG, encoding="utf-8")
        self.store = ConfigStore(self.path)

    def state(self, *, runtime_enabled=False):
        app = Application(str(self.path), str(self.path.with_name("data.yaml")))
        # Only config assignment is needed; never run pre_run/load_config/client code.
        app.loop.close()
        asyncio.set_event_loop(asyncio.get_running_loop())
        self.addCleanup(app.executor.shutdown, wait=True)
        app.config = ConfigStore(self.path).read()
        app.assign_config(app.config)
        app.exec_filter = Mock(return_value=True)
        queue = asyncio.Queue()
        queue.put = AsyncMock(wraps=queue.put)
        message = SimpleNamespace(empty=False, id=42, caption=None, media_group_id=None)

        async def history(*args, **kwargs):
            yield message

        history_api = Mock(side_effect=history)
        runtime = SimpleNamespace(
            _find_channel=lambda cid: next((c for c in ConfigStore(self.path).channels()
                                           if c["chat_id"] == cid), None),
            enqueue_backfill=AsyncMock(), submit_message=AsyncMock(return_value={"id": "job"}),
        ) if runtime_enabled else None
        logger = Mock()
        state = load_functions(
            "download_all_chat", "download_chat_task", "add_download_task",
            "_organizer_channel", "_organizer_plugin_for",
            namespace={"app": app, "TaskNode": TaskNode, "DownloadStatus": DownloadStatus,
                       "queue": queue, "logger": logger, "_organizer_runtime": runtime,
                       "get_chat_history_v2": history_api, "MetaData": Mock(),
                       "set_meta_data": Mock(), "_t": lambda text: text},
        )
        client = SimpleNamespace(get_messages=AsyncMock(return_value=[message]))
        return SimpleNamespace(app=app, queue=queue, history=history_api, runtime=runtime,
                               logger=logger, functions=state, client=client)

    async def assert_quiet_startup(self, state):
        await state.functions["download_all_chat"](state.client)
        state.history.assert_not_called()
        state.client.get_messages.assert_not_awaited()
        state.queue.put.assert_not_awaited()
        self.assertTrue(state.queue.empty())
        for config in state.app.chat_download_config.values():
            self.assertTrue(config.need_check)
            self.assertTrue(config.node.is_running)
        if state.runtime:
            state.runtime.enqueue_backfill.assert_not_awaited()
            state.runtime.submit_message.assert_not_awaited()
        # download_all_chat catches exceptions: do not mistake a broken stub for safety.
        state.logger.warning.assert_not_called()

    async def test_default_new_ordinary_task_never_scans_on_startup(self):
        channel = self.store.save_channel({"chat_id": -100123})
        self.assertTrue(channel["enabled"])
        self.assertFalse(channel["listen"])
        self.assertEqual("", channel["organizer"])
        await self.assert_quiet_startup(self.state())

    async def test_new_task_startup_is_independent_of_runtime_and_media_flags(self):
        for listen in (False, True):
            for plugin in ("", "emby"):
                for enabled in (False, True):
                    for media in ([], ["video"]):
                        for runtime_enabled in (False, True):
                            with self.subTest(listen=listen, plugin=plugin, enabled=enabled,
                                              media=media, runtime=runtime_enabled):
                                self.path.write_text(BASE_CONFIG, encoding="utf-8")
                                self.store.save_channel({"chat_id": -100123, "listen": listen,
                                    "organizer": plugin, "enabled": enabled, "media_types": media})
                                await self.assert_quiet_startup(self.state(runtime_enabled=runtime_enabled))

    async def test_restart_and_updates_preserve_explicit_only_policy(self):
        channel = self.store.save_channel({"chat_id": -100123})
        for listen in (True, False):
            store = ConfigStore(self.path)
            store.save_channel({"title": "renamed", "listen": listen}, channel["id"])
            store.merge_runtime({"chat": [{"id": channel["id"], "last_read_message_id": 40,
                                            "ids_to_retry": [7]}]})
            state = self.state()
            state.app.assign_app_data({"chat": store.read()["chat"]})
            self.assertEqual("explicit_only", state.app.chat_download_config[-100123].startup_history_policy)
            await self.assert_quiet_startup(state)

    async def test_policy_is_server_owned_and_set_only_on_creation(self):
        channel = self.store.save_channel({"chat_id": -100123, "startup_history_policy": "legacy_resume"})
        self.assertEqual("explicit_only", channel["startup_history_policy"])
        self.store.save_channel({"startup_history_policy": "legacy_resume"}, channel["id"])
        self.assertEqual("explicit_only", ConfigStore(self.path).read()["chat"][0]["startup_history_policy"])
        self.path.write_text(BASE_CONFIG.replace("chat: []", "chat:\n- chat_id: -100234"), encoding="utf-8")
        legacy = self.store.channels()[0]
        self.store.save_channel({"startup_history_policy": "explicit_only", "title": "edited"}, legacy["id"])
        self.assertNotIn("startup_history_policy", self.store.read()["chat"][0])

    async def test_legacy_import_gets_stable_id_but_retains_history_and_retries(self):
        for organizer in ("", "  organizer: \"\"\n"):
            for runtime_enabled in (False, True):
                with self.subTest(organizer=organizer, runtime=runtime_enabled):
                    self.path.write_text(BASE_CONFIG.replace("chat: []", "chat:\n- chat_id: -100234\n"
                        "  last_read_message_id: 40\n  ids_to_retry: [7]\n" + organizer), encoding="utf-8")
                    legacy = self.store.channels()[0]
                    self.store.save_channel({"title": "edited legacy"}, legacy["id"])
                    self.assertNotIn("startup_history_policy", ConfigStore(self.path).read()["chat"][0])
                    state = self.state(runtime_enabled=runtime_enabled)
                    state.app.assign_app_data({"chat": self.store.read()["chat"]})
                    await state.functions["download_all_chat"](state.client)
                    state.history.assert_called_once_with(state.client, -100234, limit=0,
                                                           max_id=0, offset_id=40, reverse=True)
                    state.client.get_messages.assert_awaited_once_with(chat_id=-100234, message_ids=[7])
                    self.assertEqual(2, state.queue.qsize())
                    self.assertEqual(2, state.queue.put.await_count)
                    state.logger.warning.assert_not_called()

    async def test_single_chat_legacy_migration_still_resumes_history(self):
        self.path.write_text(BASE_CONFIG.replace("chat: []", "chat_id: -100234\nlast_read_message_id: 40"),
                             encoding="utf-8")
        self.store.channels()
        state = self.state()
        await state.functions["download_all_chat"](state.client)
        state.history.assert_called_once_with(state.client, -100234, limit=0,
                                               max_id=0, offset_id=40, reverse=True)
        self.assertEqual(1, state.queue.qsize())
        state.logger.warning.assert_not_called()

    async def test_limit_alone_does_not_authorize_managed_history(self):
        self.store.save_channel({"chat_id": -100123})
        state = self.state()
        config = state.app.chat_download_config[-100123]
        await state.functions["download_chat_task"](state.client, config, TaskNode(-100123, limit=5))
        state.history.assert_not_called()
        state.queue.put.assert_not_awaited()

    async def test_explicit_managed_ordinary_range_still_downloads(self):
        for runtime_enabled in (False, True):
            with self.subTest(runtime=runtime_enabled):
                self.path.write_text(BASE_CONFIG, encoding="utf-8")
                self.store.save_channel({"chat_id": -100123})
                state = self.state(runtime_enabled=runtime_enabled)
                config = state.app.chat_download_config[-100123]
                config.last_read_message_id = 40
                node = TaskNode(-100123, start_offset_id=40, end_offset_id=42, limit=2)
                await state.functions["download_chat_task"](state.client, config, node)
                state.history.assert_called_once_with(state.client, -100123, limit=2,
                                                       max_id=42, offset_id=40, reverse=True)
                state.queue.put.assert_awaited_once()
                self.assertTrue(config.need_check)

    async def test_explicit_managed_plugin_range_still_enqueues_bounded_backfill(self):
        self.store.save_channel({"chat_id": -100123, "listen": True, "organizer": "emby"})
        state = self.state(runtime_enabled=True)
        config = state.app.chat_download_config[-100123]
        node = TaskNode(-100123, start_offset_id=40, end_offset_id=42, limit=3)
        await state.functions["download_chat_task"](state.client, config, node)
        channel = self.store.channels()[0]
        state.runtime.enqueue_backfill.assert_awaited_once_with(channel["id"],
            {"start_id": 40, "end_id": 42, "limit": 3})
        state.history.assert_not_called()
        state.queue.put.assert_not_awaited()

    async def test_legacy_explicit_download_keeps_existing_limit_only_semantics(self):
        self.path.write_text(BASE_CONFIG.replace("chat: []", "chat:\n- chat_id: -100234"), encoding="utf-8")
        state = self.state()
        config = state.app.chat_download_config[-100234]
        await state.functions["download_chat_task"](state.client, config, TaskNode(-100234, limit=2))
        state.history.assert_called_once_with(state.client, -100234, limit=2,
                                               max_id=0, offset_id=0, reverse=True)
        state.queue.put.assert_awaited_once()

    async def test_managed_writer_preserves_fresh_settings_channels_and_identity_cursors(self):
        self.path.write_text(BASE_CONFIG.replace("chat: []", "chat:\n- chat_id: -100234\n"
            "  last_read_message_id: 40\n- chat_id: -100345\n  last_read_message_id: 80"), encoding="utf-8")
        old_channels = self.store.channels()
        state = self.state()
        # This is the same shared store binding installed by the opt-in builder.
        state.app.organizer_config_store = self.store
        state.app.chat_download_config = dict(reversed(list(state.app.chat_download_config.items())))
        for chat_id, cursor in ((-100234, 60), (-100345, 90)):
            config = state.app.chat_download_config[chat_id]
            config.last_read_message_id, config.finish_task = cursor, 1
            config.node.download_status[7] = DownloadStatus.FailedDownload
        self.store.update_settings({"web_port": 5019, "save_path": "/new/ui/path", "unknown": {"new": 2}})
        self.store.save_channel({"last_read_message_id": 200, "title": "fresh"}, old_channels[0]["id"])
        added = self.store.save_channel({"chat_id": -100456, "listen": True})
        state.app.update_config()
        current = ConfigStore(self.path).read()
        self.assertEqual(5019, current.get("web_port"))
        self.assertEqual("/new/ui/path", current["save_path"])
        self.assertEqual({"new": 2}, current["unknown"])
        channels = {c["chat_id"]: c for c in current["chat"]}
        self.assertEqual({-100234, -100345, -100456}, set(channels))
        self.assertEqual(200, channels[-100234]["last_read_message_id"])
        self.assertEqual("fresh", channels[-100234]["title"])
        self.assertEqual(91, channels[-100345]["last_read_message_id"])
        self.assertEqual([7], channels[-100345]["ids_to_retry"])
        self.assertEqual(added["id"], channels[-100456]["id"])
        self.assertEqual("explicit_only", channels[-100456]["startup_history_policy"])

    async def test_managed_writer_does_not_resurrect_deleted_channel(self):
        self.path.write_text(BASE_CONFIG.replace("chat: []", "chat:\n- chat_id: -100234"), encoding="utf-8")
        old = self.store.channels()[0]
        state = self.state()
        state.app.organizer_config_store = self.store
        config = state.app.chat_download_config[-100234]
        config.last_read_message_id, config.finish_task = 60, 1
        self.store.delete_channel(old["id"])
        added = self.store.save_channel({"chat_id": -100456})
        state.app.update_config()
        self.assertEqual([added["id"]], [c["id"] for c in ConfigStore(self.path).channels()])

    async def test_managed_writer_deferred_update_does_not_persist(self):
        self.store.save_channel({"chat_id": -100123})
        state = self.state()
        state.app.organizer_config_store = self.store
        self.store.update_settings({"web_port": 5019})
        before = self.path.read_bytes()
        state.app.update_config(immediate=False)
        self.assertEqual(before, self.path.read_bytes())

    async def test_unbound_legacy_writer_keeps_existing_settings_and_cursor_behavior(self):
        self.path.write_text(BASE_CONFIG.replace("chat: []", "chat:\n- chat_id: -100234"), encoding="utf-8")
        state = self.state()
        config = state.app.chat_download_config[-100234]
        config.last_read_message_id, config.finish_task = 60, 1
        state.app.save_path = "/explicit/legacy/path"
        state.app.update_config()
        current = ConfigStore(self.path).read()
        self.assertEqual("/explicit/legacy/path", current["save_path"])
        self.assertEqual(61, current["chat"][0]["last_read_message_id"])

    async def test_live_builder_binds_the_same_config_store_only_when_opted_in(self):
        for enabled in ("0", "1"):
            with self.subTest(enabled=enabled):
                state = self.state()
                runtime = SimpleNamespace()
                runtime_factory = Mock(return_value=runtime)
                service = SimpleNamespace()
                functions = load_functions("_build_organizer_runtime", "_organizer_runtime_enabled",
                    namespace={"os": os, "app": state.app, "TelegramRuntime": runtime_factory,
                               "_organizer_legacy_download": AsyncMock(),
                               "_organizer_legacy_process": AsyncMock()})
                with patch.dict(os.environ, {"TDL_ORGANIZER_RUNTIME": enabled,
                        "TDL_ORGANIZER_STATE_DIR": str(self.path.parent / "state")}), \
                     patch("organizer.OrganizerEngine"), \
                     patch("organizer_control.jobs.JobStore"), \
                     patch("organizer_control.service.ManagementService", return_value=service) as factory:
                    result = functions["_build_organizer_runtime"](object())
                if enabled == "1":
                    self.assertIs(runtime, result)
                    self.assertIs(factory.call_args.args[0], state.app.organizer_config_store)
                    self.assertIs(runtime, service.runtime)
                else:
                    self.assertIsNone(result)
                    self.assertIsNone(getattr(state.app, "organizer_config_store", None))
                    factory.assert_not_called()
