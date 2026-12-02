"""Organizer inputs survive upload-delete policies; ordinary uploads do not change."""
# Test doubles deliberately implement only the consumed SDK/config attributes.
# pyright: reportArgumentType=false, reportAttributeAccessIssue=false
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from module.app import Application, DownloadStatus
from module.cloud_drive import CloudDrive, CloudDriveConfig
from module.pyrogram_extension import upload_telegram_chat


class OrganizerUploadRetention(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def source(self, name):
        path = self.root / name
        path.write_bytes(b"synthetic-media")
        return path

    async def test_rclone_only_suppresses_source_deletion_for_retention_call(self):
        for retain in (False, True):
            with self.subTest(retain=retain):
                source = self.source(f"rclone-{retain}.mp4")
                config = CloudDriveConfig(enable_upload_file=True, after_upload_file_delete=True,
                                          remote_dir="fixture:library")
                async def stdout():
                    yield b"Transferred: 1 / 1, 100%, 1 / 1\n"
                proc = SimpleNamespace(stdout=stdout(), wait=AsyncMock(return_value=0))
                with patch.object(CloudDrive, "rclone_mkdir"), patch(
                    "module.cloud_drive.asyncio.create_subprocess_shell", AsyncMock(return_value=proc)
                ):
                    result = await CloudDrive.rclone_upload_file(config, str(self.root), str(source),
                                                                 retain_source=retain)
                self.assertTrue(result)
                self.assertEqual(retain, source.exists())
                self.assertTrue(config.after_upload_file_delete)
                self.assertEqual(1, config.total_upload_success_file_count)

    def test_aligo_only_suppresses_source_deletion_for_retention_call(self):
        for retain in (False, True):
            with self.subTest(retain=retain):
                source = self.source(f"aligo-{retain}.mp4")
                config = CloudDriveConfig(enable_upload_file=True, after_upload_file_delete=True,
                                          upload_adapter="aligo", remote_dir="fixture-library")
                config.aligo = SimpleNamespace(get_folder_by_path=Mock(return_value=SimpleNamespace(file_id="folder")),
                                               upload_files=Mock(return_value=[object()]))
                with patch.object(CloudDrive, "aligo_mkdir"):
                    result = CloudDrive.aligo_upload_file(config, str(self.root), str(source), retain_source=retain)
                self.assertTrue(result)
                self.assertEqual(retain, source.exists())
                self.assertTrue(config.after_upload_file_delete)
                self.assertEqual(1, config.total_upload_success_file_count)

    async def test_application_propagates_flag_to_both_upload_adapters(self):
        for adapter in ("rclone", "aligo"):
            for retain in (False, True):
                with self.subTest(adapter=adapter, retain=retain):
                    app = object.__new__(Application)
                    app.cloud_drive_config = CloudDriveConfig(enable_upload_file=True, upload_adapter=adapter)
                    app.save_path, app.loop, app.executor = str(self.root), asyncio.get_running_loop(), None
                    source = self.source(f"dispatch-{adapter}-{retain}.mp4")
                    cloud = AsyncMock(return_value=True) if adapter == "rclone" else Mock(return_value=True)
                    with patch.object(CloudDrive, adapter + "_upload_file", cloud):
                        self.assertTrue(await app.upload_file(str(source), retain_source=retain))
                    args, kwargs = cloud.call_args
                    actual = kwargs.get("retain_source", args[3] if adapter == "aligo" and len(args) > 3 else None)
                    self.assertIs(retain, actual)
                    self.assertTrue(app.cloud_drive_config.after_upload_file_delete)
                    self.assertTrue(source.exists())

    async def test_telegram_upload_keeps_plugin_media_and_preserves_ordinary_delete_policy(self):
        for plugin in ("", "emby"):
            with self.subTest(plugin=plugin):
                source = self.source(f"telegram-{plugin or 'ordinary'}.mp4")
                node = SimpleNamespace(upload_telegram_chat_id=-1001234567890,
                                       organizer_policy={"organizer": plugin})
                app = SimpleNamespace(after_upload_telegram_delete=True)
                upload = AsyncMock()
                with patch("module.pyrogram_extension.upload_telegram_chat_message", upload):
                    await upload_telegram_chat(object(), object(), app, node,
                                               SimpleNamespace(media=True), DownloadStatus.SuccessDownload, str(source))
                upload.assert_awaited_once()
                self.assertEqual(bool(plugin), source.exists())
                self.assertTrue(app.after_upload_telegram_delete)

    async def test_failed_telegram_upload_cannot_remove_plugin_input(self):
        source = self.source("telegram-failure.mp4")
        node = SimpleNamespace(upload_telegram_chat_id=-1001234567890, organizer_policy={"organizer": "emby"})
        with patch("module.pyrogram_extension.upload_telegram_chat_message", AsyncMock(side_effect=RuntimeError("fixture failure"))), \
                patch("module.pyrogram_extension.logger"):
            await upload_telegram_chat(object(), object(), SimpleNamespace(after_upload_telegram_delete=True), node,
                                       SimpleNamespace(media=True), DownloadStatus.SuccessDownload, str(source))
        self.assertTrue(source.exists())

    async def test_concurrent_calls_do_not_toggle_shared_delete_settings(self):
        app = object.__new__(Application)
        app.cloud_drive_config = CloudDriveConfig(enable_upload_file=True, after_upload_file_delete=True)
        app.save_path = str(self.root)
        kept, ordinary = self.source("concurrent-kept.mp4"), self.source("concurrent-ordinary.mp4")
        async def upload(config, save_path, local_path, *args, retain_source=False):
            await asyncio.sleep(0)
            if config.after_upload_file_delete and not retain_source:
                Path(local_path).unlink()
            return True
        with patch.object(CloudDrive, "rclone_upload_file", side_effect=upload):
            self.assertEqual([True, True], await asyncio.gather(app.upload_file(str(kept), retain_source=True),
                                                              app.upload_file(str(ordinary))))
        self.assertTrue(kept.exists())
        self.assertFalse(ordinary.exists())
        self.assertTrue(app.cloud_drive_config.after_upload_file_delete)


if __name__ == "__main__":
    unittest.main()
