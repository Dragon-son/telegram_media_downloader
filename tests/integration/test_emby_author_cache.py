"""Path/author regressions using real adapter bodies and the real Emby engine.

Only Telegram transport and upload notifications are injected. No accounts,
production configuration, network access, or real user captions are used.
"""
import ast
import asyncio
import json
import os
import secrets
import shutil
import sqlite3
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, Mock

from organizer import OrganizerEngine, RuleMatchSkip
from test_legacy_hooks import load_functions


CAPTION = "离线测试作品\n\n海角社区作者： #示例作者\n\n离线合成简介"


class EmbyAuthorLabels(unittest.TestCase):
    def test_saved_rule_upgrade_is_explicit_versioned_and_preserves_old_jobs(self):
        with tempfile.TemporaryDirectory() as root:
            state = Path(root) / "state"
            engine = OrganizerEngine(state)
            current = engine.plugins.get("emby")
            # Model the pre-matcher snapshot, not a new rule with an edited
            # parser. Old queued jobs must retain their permissive legacy API.
            current_code = cast(str, current["code"])
            lines = current_code.splitlines(keepends=True)
            matchers = [node for node in ast.parse(current_code).body
                        if isinstance(node, ast.FunctionDef) and node.name == "match"]
            for node in reversed(matchers):
                del lines[node.lineno - 1:node.end_lineno]
            old_code = "".join(lines).replace("海角社区作者|", "", 1)
            saved = engine.plugins.update("emby", old_code, expected_version=current["version"])
            self.assertFalse(saved["supports_match"])
            restarted = OrganizerEngine(state)
            self.assertEqual(old_code, restarted.plugins.get("emby")["code"])
            message = {"chat_id": -1001234567890, "message_id": 10, "caption": CAPTION,
                       "media": [{"id": "11", "type": "video"}, {"id": "10", "type": "photo"}]}
            self.assertEqual("", restarted.preview("emby", message)["metadata"]["author"])
            upgraded = restarted.plugins.update("emby", current["code"], expected_version=saved["version"])
            self.assertGreater(upgraded["version"], saved["version"])
            self.assertEqual("示例作者", restarted.preview("emby", message)["metadata"]["author"])
            pinned = restarted.preview("emby", message, {"plugin_version": saved["version"]})
            self.assertEqual("", pinned["metadata"]["author"])

    def test_haijiao_label_and_existing_labels_keep_title_author_plot(self):
        with tempfile.TemporaryDirectory() as root:
            engine = OrganizerEngine(Path(root) / "state")
            for label in ("海角社区作者", "社区作者", "作者", "原作者", "创作者"):
                for colon in (":", "："):
                    with self.subTest(label=label, colon=colon):
                        message = {
                            "chat_id": -1001234567890, "message_id": 10,
                            "caption": f"测试作品\n {label}{colon} #示例作者\n测试简介",
                            "media": [{"id": "11", "type": "video"},
                                      {"id": "10", "type": "photo"}],
                        }
                        result = engine.preview("emby", message)
                        self.assertEqual({"title": "测试作品", "author": "示例作者", "plot": "测试简介"}, result["metadata"])

    def test_unlabelled_hashtag_and_sender_are_not_an_author(self):
        with tempfile.TemporaryDirectory() as root:
            engine = OrganizerEngine(Path(root) / "state")
            message = {
                "chat_id": -1001234567890, "message_id": 10,
                "caption": "测试作品\n简介 #不是作者", "sender": "不要推断发送者",
                "media": [{"id": "11", "type": "video"}, {"id": "10", "type": "photo"}],
            }
            decision = engine.match("emby", message)
            self.assertEqual("unmatched", decision["status"])
            metadata = decision.get("metadata", {})
            assert isinstance(metadata, dict)
            self.assertEqual("", metadata.get("author", ""))
            with self.assertRaises(RuleMatchSkip):
                engine.preview("emby", message)


class Status(Enum):
    SuccessDownload = "success"
    SkipDownload = "skip"
    FailedDownload = "failed"


class OrganizerStagingRegressions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.payloads = {10: b"poster-fixture", 11: b"video-fixture"}
        self.app = SimpleNamespace(
            save_path=str(self.root / "downloads"), temp_save_path=str(self.root / "legacy-temp"),
            media_types=["photo", "video"], file_formats={"video": ["all"]},
            date_format="%Y-%m-%d", enable_download_txt=False, hide_file_name=False,
            set_caption_name=Mock(), set_caption_entities=Mock(), set_download_id=Mock(),
            get_caption_name=lambda *args: CAPTION,
            get_file_name=lambda mid, name, caption: f"{mid} - {name}",
            upload_file=AsyncMock(return_value=False),
        )
        self.app.get_file_save_path = Mock(side_effect=lambda kind, title, date:
                                            str(Path(self.app.save_path) / title / kind))
        async def fetch(client, message):
            return message
        async def transfer(message, file_name, **kwargs):
            path = Path(file_name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(self.payloads[message.id])
            return str(path)
        self.client = SimpleNamespace(download_media=AsyncMock(side_effect=transfer))
        self.finish_download_status = Mock()
        self.functions = load_functions(
            "_organizer_legacy_download", "download_task", "download_media", "_get_media_meta",
            "_can_download", "_is_exist", "_move_to_download_path", "_check_download_finish",
            namespace={
                "app": self.app, "asyncio": asyncio, "os": os, "shutil": shutil, "time": time,
                "record_download_status": lambda func: func, "fetch_message": fetch,
                "DownloadStatus": Status, "logger": Mock(), "_t": lambda text: text,
                "validate_title": lambda text: str(text), "truncate_filename": lambda path: path,
                "get_extension": lambda file_id, mime: ".jpg" if mime == "image/jpeg" else ".mp4",
                "update_download_status": Mock(), "finish_download_status": self.finish_download_status,
                "update_cloud_upload_stat": Mock(),
                "upload_telegram_chat": AsyncMock(), "report_bot_download_status": AsyncMock(),
            },
        )
        self.node = SimpleNamespace(
            chat_id=-1001234567890, organizer_policy={"organizer": "emby", "media_types": ["photo", "video"]},
            bot=None, upload_user=None, upload_telegram_chat_id=None, download_status={}, upload_success_count=0,
        )

    def message(self, mid, *, title="Offline channel"):
        kind = "photo" if mid == 10 else "video"
        media = SimpleNamespace(file_name="poster.jpg" if kind == "photo" else "original.MKV",
                                file_id=f"fixture-{mid}", file_size=len(self.payloads[mid]),
                                mime_type="image/jpeg" if kind == "photo" else "video/x-matroska")
        return SimpleNamespace(id=mid, chat=SimpleNamespace(id=self.node.chat_id, title=title), date=datetime(2026, 1, 1),
                               media_group_id="synthetic-album", caption=CAPTION, caption_entities=[],
                               photo=media if kind == "photo" else None, video=media if kind == "video" else None,
                               media=True, text=None)

    async def download(self, message):
        return await self.functions["_organizer_legacy_download"](self.client, message, self.node)

    async def test_real_transfer_and_engine_publish_only_author_title_layout(self):
        paths = {}
        for mid in (10, 11):
            result = await self.download(self.message(mid))
            paths[str(mid)] = result["path"]
            self.assertEqual(Path(self.app.save_path) / ".organizer-cache" / str(self.node.chat_id),
                             Path(result["path"]).parent)
            self.assertEqual(0, Path(result["path"]).parent.stat().st_mode & 0o077)
        self.assertEqual(2, self.finish_download_status.call_count)
        self.assertEqual((-1001234567890, 10, len(self.payloads[10])),
                         self.finish_download_status.call_args_list[0].args)
        self.assertEqual((-1001234567890, 11, len(self.payloads[11])),
                         self.finish_download_status.call_args_list[1].args)
        self.app.get_file_save_path.assert_not_called()
        self.app.set_caption_name.assert_called_with(self.node.chat_id, "synthetic-album", CAPTION)
        self.app.set_caption_entities.assert_called_with(self.node.chat_id, "synthetic-album", [])
        self.assertFalse((Path(self.app.save_path) / "Offline channel").exists())
        engine = OrganizerEngine(self.root / "state")
        result = engine.organize("emby", {
            "chat_id": self.node.chat_id, "chat_title": "Offline channel", "message_id": 10,
            "media_group_id": "synthetic-album", "caption": CAPTION,
            "media": [{"id": "10", "type": "photo", "file_name": "poster.jpg"},
                      {"id": "11", "type": "video", "file_name": "original.MKV"}],
        }, paths, self.root / "library")
        item = result["items"][0]
        self.assertEqual(self.root / "library" / "示例作者" / "离线测试作品", Path(item["directory"]))
        video = Path(item["video"])
        self.assertEqual("离线测试作品.MKV", video.name)
        self.assertEqual(self.payloads[11], video.read_bytes())
        self.assertEqual(Path(paths["11"]).stat().st_ino, video.stat().st_ino)
        nfo = ET.parse(item["nfo"]).getroot()
        self.assertEqual("示例作者", nfo.findtext("director"))
        self.assertEqual("示例作者", nfo.findtext("actor/name"))
        self.assertEqual("离线合成简介", nfo.findtext("plot"))
        self.assertEqual(CAPTION, Path(item["message_txt"]).read_text())
        self.assertEqual("示例作者", result["metadata"]["author"])
        self.assertEqual(2, self.client.download_media.await_count)
        self.assertTrue(all(call.kwargs.get("retain_source") is True for call in self.app.upload_file.await_args_list))

    async def test_cached_plugin_skip_returns_path_without_second_transfer(self):
        first = await self.download(self.message(11))
        second = await self.download(self.message(11))
        self.assertEqual(first["path"], second["path"])
        self.assertTrue(Path(second["path"]).is_file())
        self.assertEqual(1, self.client.download_media.await_count)

    async def test_channel_rename_does_not_change_plugin_cache_or_redownload(self):
        first = await self.download(self.message(11, title="Old title"))
        second = await self.download(self.message(11, title="Renamed title"))
        self.assertEqual(first["path"], second["path"])
        self.assertEqual(1, self.client.download_media.await_count)

    async def test_non_plugin_transfer_keeps_original_channel_layout(self):
        self.node.organizer_policy = {}
        status, path = await self.functions["download_task"](self.client, self.message(11), self.node)
        self.assertIs(Status.SuccessDownload, status)
        self.assertEqual(Path(self.app.save_path) / "Offline channel" / "video" / "11 - original.MKV", Path(path))
        self.assertFalse((Path(self.app.save_path) / ".organizer-cache").exists())
        self.app.get_file_save_path.assert_called_once()
        self.app.set_download_id.assert_called_once()

    async def test_http_backfill_queue_uses_real_runtime_adapter_and_emby(self):
        from module.organizer_web import create_app
        from organizer_control.config import ConfigStore
        from organizer_control.jobs import JobStore
        from organizer_control.runtime import TelegramRuntime
        from organizer_control.service import ManagementService

        state = self.root / "http-state"
        config_path = self.root / "http-config.yaml"
        config_path.write_text("save_path: " + json.dumps(self.app.save_path) + "\nchat: []\n")
        config = ConfigStore(config_path, state_dir=state)
        jobs = JobStore(state / "jobs.sqlite3", recover=False)
        service = ManagementService(config, OrganizerEngine(state), jobs, state_dir=state)
        http = create_app(service).test_client()
        response = http.get("/api/organizer/status")
        csrf = response.get_json()["csrf_token"]
        response = http.post("/api/organizer/auth/setup", json={
            "setup_token": (state / "bootstrap.token").read_text().strip(),
            "password": secrets.token_urlsafe(32),
        }, headers={"X-CSRF-Token": csrf})
        self.assertEqual(200, response.status_code)
        csrf = response.get_json()["csrf_token"]
        headers = {"X-CSRF-Token": csrf}
        output = self.root / "http-library"
        response = http.post("/api/organizer/channels", json={
            "chat_id": self.node.chat_id, "enabled": True, "listen": False,
            "organizer": "emby", "authors": ["示例作者"], "rating": "TV-MA", "output_dir": str(output),
            "media_types": ["photo", "video"],
        }, headers=headers)
        self.assertEqual(201, response.status_code)
        channel = response.get_json()["channel"]
        self.assertEqual("TV-MA", channel["rating"])
        response = http.post("/api/organizer/channels/" + channel["id"] + "/backfill",
                             json={"start_id": 10, "end_id": 11, "limit": 2}, headers=headers)
        self.assertEqual(202, response.status_code)
        backfill_id = response.get_json()["job"]["id"]
        group = [self.message(10), self.message(11)]
        async def get_messages(chat_id, message_ids):
            self.assertEqual(self.node.chat_id, chat_id)
            ids = [message_ids] if isinstance(message_ids, int) else message_ids
            return [message for message in group if message.id in ids]
        self.client.is_connected = True
        self.client.get_messages = get_messages
        self.client.get_media_group = AsyncMock(return_value=group)
        self.app.download_state = "continue"
        runtime = TelegramRuntime(service, self.client, legacy_app=self.app,
                                  legacy_download=self.functions["_organizer_legacy_download"])
        service.runtime = runtime
        try:
            for _ in range(4):
                await runtime.process_pending_once()
            self.assertEqual("completed", jobs.get(backfill_id)["status"])
            with sqlite3.connect(jobs.path) as con:
                ids = [row[0] for row in con.execute("SELECT id FROM jobs WHERE kind='telegram_message'")]
            self.assertEqual(1, len(ids))
            finished = jobs.get(ids[0])
            self.assertEqual("completed", finished["status"], finished.get("error"))
            self.assertEqual("TV-MA", finished["snapshot"]["rating"])
            self.assertEqual("示例作者", finished["result"]["metadata"]["author"])
            item = finished["result"]["items"][0]
            self.assertEqual(output / "示例作者" / "离线测试作品", Path(item["directory"]))
            self.assertEqual(self.payloads[11], Path(item["video"]).read_bytes())
            nfo = ET.parse(item["nfo"])
            self.assertEqual("TV-MA", nfo.findtext("customrating"))
            self.assertIsNone(nfo.find("rating"))
            self.assertEqual("2026-01-01", nfo.findtext("premiered"))
            self.assertEqual("2026", nfo.findtext("year"))
            self.assertEqual(2, self.client.download_media.await_count)
            self.app.get_file_save_path.assert_not_called()
            self.assertFalse((Path(self.app.save_path) / "Offline channel").exists())
        finally:
            await runtime.stop()


if __name__ == "__main__":
    unittest.main()
