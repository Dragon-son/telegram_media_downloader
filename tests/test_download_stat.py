"""Terminal transfer progress stays consistent with verified downloads."""
import time
import unittest
from unittest.mock import Mock, patch

from module import download_stat
from module.app import TaskNode
from organizer_control.queue_groups import group_downloads


class DownloadStatTests(unittest.IsolatedAsyncioTestCase):
    async def test_verified_finish_changes_active_transfer_to_completed(self):
        chat_id, message_id = -1001234567890, 77
        data = {}
        node = TaskNode(chat_id, task_id=123)
        with patch.object(download_stat, "_download_result", data), \
                patch.object(download_stat, "_download_state", download_stat.DownloadState.Downloading):
            await download_stat.update_download_status(
                61, 100, message_id, "77.mp4", time.time() - 2, node, Mock())
            transfer = data[chat_id][message_id]
            self.assertEqual(61, transfer["down_byte"])
            self.assertEqual("downloading", transfer["status"])
            active_group = group_downloads([{
                "chat": str(chat_id), "id": str(message_id), "filename": "77.mp4",
                "total_size": transfer["total_size"], "downloaded": transfer["down_byte"],
                "download_speed": transfer["download_speed"], "status": transfer["status"],
            }], [])
            self.assertEqual("downloading", active_group[0]["files"][0]["status"])
            self.assertTrue(download_stat.finish_download_status(chat_id, message_id, 100))

            transfer = data[chat_id][message_id]
            self.assertEqual(100, transfer["down_byte"])
            self.assertEqual(100, transfer["total_size"])
            self.assertEqual(0, transfer["download_speed"])
            self.assertEqual("completed", transfer["status"])
            grouped = group_downloads([{
                "chat": str(chat_id), "id": str(message_id), "filename": "77.mp4",
                "total_size": transfer["total_size"], "downloaded": transfer["down_byte"],
                "download_speed": transfer["download_speed"], "status": transfer["status"],
            }], [])
            self.assertEqual("completed", grouped[0]["files"][0]["status"])

            await download_stat.update_download_status(
                20, 100, message_id, "77.mp4", time.time() - 2, node, Mock())
            self.assertEqual("downloading", data[chat_id][message_id]["status"])
            restarted = group_downloads([{
                "chat": str(chat_id), "id": str(message_id), "filename": "77.mp4",
                "total_size": data[chat_id][message_id]["total_size"],
                "downloaded": data[chat_id][message_id]["down_byte"],
                "status": data[chat_id][message_id]["status"],
            }], [])
            self.assertEqual("downloading", restarted[0]["files"][0]["status"])

    def test_finish_requires_an_existing_exact_transfer_and_valid_size(self):
        with patch.object(download_stat, "_download_result", {-1001234567890: {}}):
            self.assertFalse(download_stat.finish_download_status(-1001234567890, 77, 100))
            self.assertFalse(download_stat.finish_download_status(-1001234567890, 77, True))
            self.assertFalse(download_stat.finish_download_status(-1001234567890, 77, -1))
