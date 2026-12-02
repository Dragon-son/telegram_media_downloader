"""Run the actual legacy adapter bodies; never construct/start a Telegram client."""
import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from datetime import datetime

from test_legacy_hooks import load_functions


class LegacyAdapterRegressions(unittest.IsolatedAsyncioTestCase):
    async def test_cancelled_runtime_transfer_does_not_poison_legacy_retry_cache(self):
        try:
            from module.app import DownloadStatus, TaskNode
            from module.pyrogram_extension import record_download_status, _download_cache
        except ImportError:
            self.skipTest("Legacy dependencies are exercised in the disposable network-none image")
        entered = asyncio.Event()
        @record_download_status
        async def transfer(*args):
            entered.set()
            await asyncio.Event().wait()
        app = SimpleNamespace(media_types=["video"], file_formats={"video": ["all"]})
        state = load_functions("download_task", namespace={"app": app, "download_media": transfer,
                               "asyncio": asyncio, "DownloadStatus": DownloadStatus})
        node = TaskNode(chat_id=987654321)
        node.organizer_managed = True
        message = SimpleNamespace(id=33)
        task = asyncio.create_task(state["download_task"](None, message, node))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertIsNot(DownloadStatus.Downloading, _download_cache[(node.chat_id, message.id)])

    async def test_actual_legacy_metadata_filter_and_naming_helpers(self):
        try:
            from module.app import Application
            from module.filter import Filter
            from module.pyrogram_extension import set_meta_data
            from utils.format import truncate_filename, validate_title
        except ImportError:
            self.skipTest("Legacy dependencies are exercised in the disposable network-none image")
        from utils.meta_data import MetaData
        with tempfile.TemporaryDirectory() as root:
            app = object.__new__(Application)  # no config load, session, client or pre_run
            app.save_path, app.temp_save_path = root, root
            app.file_path_prefix = ["chat_title", "media_type"]
            app.file_name_prefix, app.file_name_prefix_split = ["message_id", "file_name"], " - "
            app.caption_name_dict, app.caption_entities_dict = {}, {}
            app.date_format, app.download_filter = "%Y-%m-%d", Filter()
            media = SimpleNamespace(file_name="original.MKV", mime_type="video/x-matroska", file_size=20,
                                    width=1920, height=1080, duration=30, file_id="unused")
            message = SimpleNamespace(id=11, chat=SimpleNamespace(title="Offline channel"),
                                      date=datetime(2026, 1, 1), media_group_id="album", caption="caption", caption_entities=[],
                                      photo=None, video=media, from_user=None)
            # Extension decoding is a transport concern; original filename has its own suffix.
            from unittest.mock import patch
            with patch("module.pyrogram_extension.get_extension", return_value="mkv"):
                metadata = MetaData()
                set_meta_data(metadata, message, "complete album caption")
            self.assertEqual(1920, metadata.media_width)
            self.assertTrue(Application.exec_filter(app, SimpleNamespace(download_filter="media_type == 'video' and media_width >= 1920"), metadata))
            self.assertFalse(Application.exec_filter(app, SimpleNamespace(download_filter="media_type == 'photo'"), metadata))
            state = load_functions("_get_media_meta", namespace={"app": app, "os": os,
                                   "truncate_filename": truncate_filename, "validate_title": validate_title})
            final, temporary, _format = await state["_get_media_meta"](123, message, media, "video")
            self.assertEqual(str(Path(root) / "Offline channel/video/11 - original.MKV"), final)
            self.assertEqual(str(Path(root) / "Offline channel/11 - original.MKV"), temporary)

    async def test_hot_added_plugin_uses_current_policy_instead_of_stale_application(self):
        runtime = SimpleNamespace(_find_channel=lambda cid: {"enabled": True, "organizer": "emby"},
                                  submit_message=AsyncMock(return_value={"id": "job"}))
        queue = asyncio.Queue()
        app = SimpleNamespace(chat_download_config={123: SimpleNamespace(organizer_plugin="")})
        state = load_functions("add_download_task", "_organizer_channel", "_organizer_plugin_for",
                               namespace={"app": app, "_organizer_runtime": runtime, "queue": queue,
                                          "DownloadStatus": SimpleNamespace(Downloading="downloading"), "logger": Mock()})
        node = SimpleNamespace(chat_id=123, download_status={}, total_task=0)
        self.assertTrue(await state["add_download_task"](SimpleNamespace(empty=False, id=5), node))
        runtime.submit_message.assert_awaited_once()
        self.assertEqual(0, queue.qsize())

    async def test_legacy_adapter_uses_complete_group_but_real_per_message_filter_and_upload(self):
        from utils.meta_data import MetaData
        with tempfile.TemporaryDirectory() as root:
            file = Path(root) / "movie.mp4"
            file.write_bytes(b"video")
            status = SimpleNamespace(SuccessDownload="success", SkipDownload="skip", FailedDownload="failed", Downloading="downloading")
            upload, report = AsyncMock(), AsyncMock()
            app = SimpleNamespace(media_types=["photo", "video"], file_formats={"video": ["all"]},
                                  enable_download_txt=False, hide_file_name=False, set_download_id=Mock(),
                                  set_caption_name=Mock(), set_caption_entities=Mock(),
                                  exec_filter=Mock(side_effect=lambda config, data: data.media_type == "video"),
                                  upload_file=AsyncMock(return_value=True))
            def node_factory(**kwargs):
                return SimpleNamespace(**kwargs, bot=None, upload_user=None, upload_telegram_chat_id=None,
                                       download_status={}, upload_success_count=0, total_task=0)
            def set_metadata(data, message, caption):
                data.message_id, data.message_caption, data.media_type = message.id, caption, message.kind
            download = AsyncMock(return_value=(status.SuccessDownload, str(file)))
            state = load_functions("_organizer_legacy_process", "download_task", namespace={
                "app": app, "TaskNode": node_factory, "MetaData": MetaData, "set_meta_data": set_metadata,
                "validate_title": lambda text: text, "download_media": download, "DownloadStatus": status,
                "upload_telegram_chat": upload, "report_bot_download_status": report,
                "update_cloud_upload_stat": Mock(), "os": os, "_organizer_runtime": None})
            photo = SimpleNamespace(id=10, kind="photo", caption=None, text=None, media=True, media_group_id="group", caption_entities=[])
            video = SimpleNamespace(id=11, kind="video", caption="caption on last member", text=None, media=True, media_group_id="group", caption_entities=[])
            self.assertIn("_organizer_legacy_process", state)
            result = await state["_organizer_legacy_process"](object(), [photo, video], {"chat_id": 123, "organizer": "", "enabled": True, "authors": ["Blocked"], "download_filter": "media_type == 'video'"})
            self.assertTrue(result["accepted"])
            self.assertEqual([10, 11], [call.args[1].message_id for call in app.exec_filter.call_args_list])
            self.assertEqual(1, download.await_count)
            self.assertEqual(2, upload.await_count)  # skipped group member + successful video
            self.assertEqual(1, app.upload_file.await_count)
            app.set_download_id.assert_not_called()  # SQLite runtime is the cursor authority

    async def test_organizer_media_adapter_reuses_download_task_not_a_second_download_path(self):
        with tempfile.TemporaryDirectory() as root:
            file = Path(root) / "legacy-name.MKV"
            file.write_bytes(b"data")
            original = AsyncMock(return_value=("SuccessDownload", str(file)))
            state = load_functions("_organizer_legacy_download", namespace={"download_task": original,
                                   "download_media": AsyncMock(side_effect=AssertionError("must reuse upload helper")),
                                   "app": SimpleNamespace(media_types=["video"], file_formats={"video": ["all"]}), "os": os})
            node = SimpleNamespace(chat_id=123, organizer_policy={"media_types": ["video"]})
            result = await state["_organizer_legacy_download"](object(), SimpleNamespace(video=object()), node)
            self.assertEqual(str(file), result["path"])
            original.assert_awaited_once()

    async def test_plugin_limit_alone_does_not_create_implicit_startup_backfill(self):
        runtime = SimpleNamespace(_find_channel=lambda cid: {"id": "ch", "chat_id": cid, "enabled": True, "organizer": "emby"},
                                  enqueue_backfill=AsyncMock())
        state = load_functions("download_chat_task", "_organizer_plugin_for", "_organizer_channel",
                               namespace={"_organizer_runtime": runtime, "app": SimpleNamespace(chat_download_config={}), "logger": Mock()})
        node = SimpleNamespace(chat_id=123, start_offset_id=0, end_offset_id=0, limit=100, is_running=False)
        config = SimpleNamespace(enabled=True, organizer_plugin="emby", last_read_message_id=0, need_check=False)
        await state["download_chat_task"](object(), config, node)
        runtime.enqueue_backfill.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
