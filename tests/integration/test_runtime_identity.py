"""Generation-safe legacy runtime writes; real stores/app, no Telegram/session."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from organizer_control import ConfigStore
from organizer_control.runtime import TelegramRuntime
from test_legacy_hooks import load_functions

try:
    from module.app import Application, DownloadStatus
except ImportError as exc:
    raise unittest.SkipTest("Legacy dependencies require the offline test image") from exc


BASE_CONFIG = """api_id: 12345
api_hash: offline-fixture
media_types: [video]
file_formats: {video: [all]}
chat: []
"""
CHAT = -100234


class RuntimeIdentityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "config.yaml"
        self.path.write_text(BASE_CONFIG, encoding="utf-8")
        self.store = ConfigStore(self.path)

    def application(self, snapshot=None):
        app = Application(str(self.path), str(self.path.with_name("data.yaml")))
        app.loop.close()
        self.addCleanup(app.executor.shutdown, wait=True)
        app.config = self.store.read() if snapshot is None else snapshot
        app.assign_config(app.config)
        for task in app.chat_download_config.values():
            task.ids_to_retry = [7]
            task.last_read_message_id, task.finish_task = 60, 1
            task.node.download_status[7] = DownloadStatus.FailedDownload
        return app

    def build(self, app):
        functions = load_functions(
            "_build_organizer_runtime", "_organizer_runtime_enabled",
            namespace={"os": os, "app": app, "TelegramRuntime": TelegramRuntime,
                       "_organizer_legacy_download": None, "_organizer_legacy_process": None},
        )
        with patch.dict(os.environ, {"TDL_ORGANIZER_RUNTIME": "1",
                "TDL_ORGANIZER_STATE_DIR": str(self.path.parent / "state")}):
            runtime = functions["_build_organizer_runtime"](None)
        self.assertIs(runtime.service.config, app.organizer_config_store)
        return runtime

    def test_assign_preserves_existing_stable_identity(self):
        channel = self.store.save_channel({"chat_id": CHAT})
        app = self.application()
        self.assertEqual(channel["id"], app.chat_download_config[CHAT].organizer_channel_id)

    def test_deleted_recreated_chat_never_inherits_old_runtime(self):
        for with_cursor in (False, True):
            with self.subTest(with_cursor=with_cursor):
                self.path.write_text(BASE_CONFIG, encoding="utf-8")
                old = self.store.save_channel({"chat_id": CHAT})
                app = self.application()
                self.build(app)
                node = app.chat_download_config[CHAT].node
                self.store.delete_channel(old["id"])
                patch_data = {"chat_id": CHAT, "ids_to_retry": [101]}
                if with_cursor:
                    patch_data["last_read_message_id"] = 100
                new = self.store.save_channel(patch_data)
                before = self.store.read()
                self.assertNotEqual(old["id"], new["id"])
                app.update_config()
                app.update_config()
                self.assertEqual(before, self.store.read())
                self.assertIs(node, app.chat_download_config[CHAT].node)
                self.assertEqual("explicit_only", self.store.channels()[0]["startup_history_policy"])

    def test_initial_idless_legacy_binds_once_via_actual_builder(self):
        for single_chat in (False, True):
            with self.subTest(single_chat=single_chat):
                legacy = "chat_id: -100234\nlast_read_message_id: 40" if single_chat else (
                    "chat:\n- chat_id: -100234\n  last_read_message_id: 40")
                self.path.write_text(BASE_CONFIG.replace("chat: []", legacy), encoding="utf-8")
                app = self.application()
                task = app.chat_download_config[CHAT]
                self.assertFalse(getattr(task, "organizer_channel_id", None))
                node = task.node
                self.build(app)
                old = self.store.channels()[0]
                self.assertEqual(old["id"], task.organizer_channel_id)
                app.update_config()
                self.assertEqual(61, self.store.channels()[0]["last_read_message_id"])
                self.assertEqual([7], self.store.channels()[0]["ids_to_retry"])
                self.assertEqual("legacy_resume", task.startup_history_policy)
                self.store.delete_channel(old["id"])
                self.store.save_channel({"chat_id": CHAT, "ids_to_retry": [101]})
                before = self.store.read()
                self.build(app)
                task.last_read_message_id = 80
                app.update_config()
                self.assertEqual(before, self.store.read())
                self.assertEqual(old["id"], task.organizer_channel_id)
                self.assertIs(node, task.node)

    def test_same_stable_id_moved_to_other_chat_rejects_old_chat_runtime(self):
        channel = self.store.save_channel({"chat_id": CHAT})
        app = self.application()
        self.build(app)
        self.store.save_channel({"chat_id": -100345, "ids_to_retry": [101]}, channel["id"])
        before = self.store.read()
        app.update_config()
        self.assertEqual(before, self.store.read())

    def test_idless_application_writer_is_strict_without_lazy_binding(self):
        self.path.write_text(BASE_CONFIG.replace("chat: []", "chat:\n- chat_id: -100234"), encoding="utf-8")
        app = self.application()
        app.organizer_config_store = self.store
        self.store.channels()
        before = self.store.read()
        app.update_config()
        self.assertEqual(before, self.store.read())

    def test_builder_does_not_later_bind_a_missing_initial_identity(self):
        self.path.write_text(BASE_CONFIG.replace("chat: []", "chat:\n- chat_id: -100234"), encoding="utf-8")
        app = self.application()
        self.path.write_text(BASE_CONFIG, encoding="utf-8")
        self.build(app)
        self.store.save_channel({"chat_id": CHAT, "ids_to_retry": [101]})
        before = self.store.read()
        self.build(app)
        app.update_config()
        self.assertEqual(before, self.store.read())
        self.assertFalse(getattr(app.chat_download_config[CHAT], "organizer_channel_id", None))

    def test_strict_merge_requires_both_matching_id_and_chat(self):
        channel = self.store.save_channel({"chat_id": CHAT, "ids_to_retry": [101]})
        before = self.store.read()
        for identity in ({"chat_id": CHAT}, {"id": channel["id"]},
                         {"id": "ch_unknown", "chat_id": CHAT},
                         {"id": channel["id"], "chat_id": -100345}):
            with self.subTest(identity=identity):
                self.store.merge_runtime({"chat": [dict(identity, last_read_message_id=61,
                                                        ids_to_retry=[7])]}, require_identity=True)
                self.assertEqual(before, self.store.read())
        self.store.merge_runtime({"chat": [{"id": channel["id"], "chat_id": CHAT,
            "last_read_message_id": 61, "ids_to_retry": [7]}]}, require_identity=True)
        self.assertEqual(61, self.store.channels()[0]["last_read_message_id"])
        self.assertEqual([7], self.store.channels()[0]["ids_to_retry"])
        self.store.delete_channel(channel["id"])
        self.store.merge_runtime({"chat": [{"id": channel["id"], "chat_id": CHAT,
            "last_read_message_id": 80, "ids_to_retry": [7]}]}, require_identity=True)
        self.assertEqual([], self.store.channels())

    def test_public_legacy_merge_keeps_chat_only_and_id_only_contracts(self):
        channel = self.store.save_channel({"chat_id": CHAT})
        self.store.merge_runtime({"chat": [{"chat_id": CHAT, "last_read_message_id": 61,
                                            "ids_to_retry": [7]}]})
        self.store.merge_runtime({"chat": [{"id": channel["id"], "last_read_message_id": 50}]})
        self.assertEqual(61, self.store.channels()[0]["last_read_message_id"])
        self.assertEqual([7], self.store.channels()[0]["ids_to_retry"])
